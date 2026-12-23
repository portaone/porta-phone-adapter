import asyncio
import hashlib
import logging
import re
import time
import uuid
from inspect import isawaitable
from datetime import datetime, timedelta, UTC
from typing import AsyncIterator, Awaitable, Callable, Final, Optional, Dict, List, Set, Union

import urllib3
from urllib.parse import urlsplit
from jwt import ExpiredSignatureError, PyJWTError

from app_config import AppConfig
from bss.adapters import BSSAdapter
from bss.models import (
    DeliveryChannel,
    SipServer,
    CustomRequest,
    CustomResponse,
    CustomPage,
    UserId,
    OtpId,
    AccessToken, SessionResponse,
    Crm,
)
from bss.types import (
    CallRecordingId,
    Capabilities,
    CDRInfo,
    ContactInfo,
    EndUser,
    OTPCreateResponse,
    OTPVerifyRequest,
    SessionInfo,
    UserInfo,
    safely_extract_scalar_value,
    UserVoicemailsResponse,
    UserVoicemailMessagePatch,
    VoicemailMessageDetails,
    VoicemailMessageType,
    CallQueue,
    UserCallQueuesResponse,
    CallRefusalCause,
    UserCallRefusalCausesResponse,
    UserEventGroup,
    UserEventType,
)
from localization import get_translation_func
from report_error import WebTritErrorException
from request_trace import sanitize_data
from .api import AccountAPI, AdminAPI
from .call_events import CallEventsHub, CallEventsUnavailable, company_customer, company_key, xdr_leg
from .config import Settings
from .failover import SiteState
from .exceptions import (
    method_not_found_error,
    external_api_issue_error,
    not_found_user_error,
    incorrect_otp_code_error,
    otp_expired_error,
    not_found_contact_error,
    not_found_recording_error,
    not_found_transcription_error,
    forbidden_recording_error,
    invalid_recording_id_error,
    incorrect_credentials_error,
    user_authentication_error,
    delivery_channel_unspecified_error,
    password_change_required_error,
    access_token_expired_error,
    access_token_invalid_error,
    unsupported_file_format_error,
    missing_tokens_error,
    session_close_error,
    refresh_token_invalid_error,
    addon_required_error,
    session_upgrade_needed_error,
    voicemail_not_configured,
    not_found_call_queue_error,
    not_found_voicemail_message_error,
    recording_links_not_configured_error,
    not_found_recording_link_error,
    expired_recording_link_error,
    not_found_linked_transcription_error,
    ambiguous_user_error,
    sip_credentials_missing_error,
    self_care_login_missing_error,
)
from .recording_link import RecordingLinkExpired, RecordingLinkInvalid, RecordingLinkSigner
from .serializer import Serializer
from .stale_ttl_cache import StaleTtlCache, StaleTtlCacheReadError
from .types import (
    PortaSwitchSignInCredentialsType,
    PortaSwitchContactsSelectingMode,
    PortaSwitchDualVersionSystem,
    PortaSwitchMailboxMessageFlag,
    PortaSwitchMailboxMessageFlagAction,
    PortaSwitchMailboxMessageAttachmentFormat,
    PORTASWITCH_FAX_ATTACHMENT_FORMATS,
    PORTASWITCH_FAX_MIME_TYPES,
)
from .otp_storage import configure_otp_storage
from .utils import generate_otp_id, extract_fault_code, generate_hash_dictionary, encrypt_secret, decrypt_secret

PORTASWITCH_VERSION_WITH_TOKEN: Final[str] = "MR128"
#: str: First release whose get_xdr_list no longer sets bit_flags bit 64 for a recorded
#: call (IUN-1014), so recordings are found by a second get_xdr_list with
#: call_recording=1, which reads the Call_Recordings table (WT-2283). Earlier releases
#: keep the bit (WT-2241).
PORTASWITCH_VERSION_RECORDING_REGISTRY: Final[str] = "MR129"
#: int: Smallest limit of the call_recording=1 lookup of a history page. Calls of other
#: pages that share its first or last second also fall in the range, and the lookup
#: is a cheap database query.
RECORDED_XDR_LOOKUP_MIN_LIMIT: Final[int] = 100
#: int: Seconds to reuse the PortaSwitch version read for call history. Long enough that
#: history pays no admin round trip per request, short enough that an MR upgrade or a
#: switch to a DR site on another release is picked up within the hour, without a restart.
PORTASWITCH_VERSION_CACHE_TTL: Final[int] = 3600
#: int: Seconds before a failed version read is tried again.
PORTASWITCH_VERSION_RETRY_AFTER: Final[int] = 60
#: int: Seconds the version read may take. It runs inside a history request, so an admin
#: realm that hangs must not hold that request for the whole API timeout.
PORTASWITCH_VERSION_READ_TIMEOUT: Final[int] = 5

#: str: Raised by CallControl.get_sip_calls_list when the API session has no call state
#: subscription for the requested scope yet.
CALL_CONTROL_NOT_SUBSCRIBED_FAULT: Final[str] = "Server.CallControl.sip.disabled_api_notifications"

#: tuple: Fault codes that mean the caller's PortaBilling access token is no longer usable.
EXPIRED_TOKEN_FAULTS: Final[tuple] = ("Client.Session.check_auth.failed_to_process_access_token",)

#: int: Upper bound on the per-process call queue counter cache, so a switch with many
#: customers cannot grow it without limit.
CALL_QUEUE_COUNTERS_CACHE_MAX: Final[int] = 512

#: int: Page size for reading hunt groups. PortaBilling caps list methods server-side,
#: so the list has to be paged or queues past the cap would silently disappear from the
#: agent's screen - and, worse, from the membership check behind log in / log out.
HUNTGROUP_PAGE_LIMIT: Final[int] = 500

#: int: Safety bound on hunt group paging, so a switch answering oddly cannot spin here.
HUNTGROUP_MAX_PAGES: Final[int] = 20

#: int: Seconds to reuse the live "callers waiting" counters before asking the switch
#: again. The clients poll the queue list while the screen is open, so without this a
#: room full of agents would multiply the load on the switch by the number of open
#: screens. Sized to cover the 5-10s client poll interval.
CALL_QUEUE_COUNTERS_TTL: Final[int] = 5

#: int: Seconds to reuse the environment's notification email from Env/get_env_info.
#: It is an environment setting, the same for every account, and changes rarely if
#: ever, so OTP sign-ins don't pay a switch round trip for it each time (WT-1663).
ENV_EMAIL_CACHE_TTL: Final[int] = 3600

#: tuple: AccessControl/create_otp's faults for an account it cannot send the code to by
#: the channel asked for: no email, no Alt. phone (phone2) for an SMS. Only these move an
#: OTP request on to the next configured channel (WT-2443); PortaBilling drops the code of
#: a refused try, so the account never holds two.
OTP_NO_RECIPIENT_FAULTS: Final[tuple] = (
    "Server.AccessControl.empty_rec_and_bcc",
    "Server.AccessControl.empty_rec_phone_num",
)

#: object: Sentinel telling "nothing usable in the cache" apart from a cached None,
#: which legitimately means "the counters are unknown for this customer right now".
_COUNTERS_CACHE_MISS: Final = object()

#: str: PortaBilling custom fields, on the account or the customer, holding the device
#: and session limits Core enforces (WT-2005).
MAX_DEVICES_CUSTOM_FIELD: Final[str] = "portaphone_max_devices"
MAX_DEVICE_SWITCHES_CUSTOM_FIELD: Final[str] = "portaphone_max_device_switches"

#: int: Upper bound on each device-limit cache (one per i_account, one per i_customer),
#: so a switch with many accounts cannot grow them without limit.
DEVICE_LIMITS_CACHE_MAX: Final[int] = 10_000

#: int: Seconds to reuse a company's CRM address (WT-2109). Core asks for the user info of
#: every employee, and the address is the same for all of them.
CRM_HOST_CACHE_TTL: Final[int] = 300

#: int: Seconds a token PortaBilling confirmed is taken as valid without asking it again.
#: The token's claims are not signed by anything the adapter can check, so the account
#: a request acts for comes from PortaBilling, not from the token.
VERIFIED_TOKEN_TTL: Final[int] = 60

#: int: Upper bound on the confirmed-token cache (one entry per active token).
VERIFIED_TOKEN_CACHE_MAX: Final[int] = 10000

#: int: The confirmed-token cache drops its expired entries once in this many writes.
VERIFIED_TOKEN_PURGE_EVERY: Final[int] = 256

#: int: Upper bound on the CRM address cache (one entry per i_customer).
CRM_HOST_CACHE_MAX: Final[int] = 10_000

#: int: Seconds a CRM address read may take. The user info waits for it, and a switch that does
#: not answer must cost the CRM address, not the whole request.
CRM_HOST_READ_TIMEOUT: Final[int] = 5

#: int: Seconds a company's CRM address is not read again after a failed read, so a switch in
#: trouble is not asked, and waited for, on every user info.
CRM_HOST_RETRY_AFTER: Final[int] = 30

#: int: Upper bound on each of the two caches behind the causes of refusing a call (one
#: entry per i_account, one per i_service_policy). How long an entry is reused is a
#: setting: CALL_REFUSAL_POLICY_CACHE_TTL and CALL_REFUSAL_CAUSES_CACHE_TTL.
CALL_REFUSAL_CAUSES_CACHE_MAX: Final[int] = 10_000

#: int: Seconds each of the two reads behind the causes of refusing a call may take.
CALL_REFUSAL_CAUSES_READ_TIMEOUT: Final[int] = 5

#: int: Seconds an account's policy, or a policy's rules, are not read again after a
#: failed read, so a switch in trouble is not asked, and waited for, on every request.
CALL_REFUSAL_CAUSES_RETRY_AFTER: Final[int] = 30

#: int: Seconds past which a policy or its rules, last read before the switch began to
#: fail, are no longer served: an hour-old table of causes may name the wrong reason, and
#: Core, told "cannot tell", keeps what it has and the app shows its neutral message.
CALL_REFUSAL_CAUSES_MAX_STALE: Final[int] = 3600

#: int: PortaBilling's i_office_type of a branch office, which takes its main office's
#: CRM address when its own field is blank.
BRANCH_OFFICE_TYPE: Final[int] = 2

#: Default fan-out concurrency for parallel PortaSwitch API calls (replaces the
#: former ThreadPoolExecutor(max_workers=10) pools). WT-1720.
FANOUT_LIMIT: Final[int] = 10

#: int: Rows of call history read past each edge of the requested page, so that the
#: voicemail leg of a call is matched with its incoming leg on the neighbouring page
#: (WT-2281). The list is ordered by bill_time and the two legs are seconds apart.
CALL_HISTORY_PAIR_MARGIN: Final[int] = 10

#: datetime: Lower bound of the call history before WT-1932 gave it a default window.
#: It survives as the floor the window is clamped to, so a client-supplied `time_to`
#: near the edge of the datetime type cannot make the subtraction overflow, and as
#: half of the pair CALL_HISTORY_DEFAULT_WINDOW_HOURS=0 restores.
CALL_HISTORY_MIN_DATE: Final[datetime] = datetime(1970, 1, 1)

#: datetime: The matching upper bound, sent only when the window is switched off.
CALL_HISTORY_MAX_DATE: Final[datetime] = datetime(9000, 1, 1)

#: Fields of a PortaBilling account record that the contacts path reads — the
#: local filter, the serializer, and the alias/master lookups. The full record
#: has 57 fields and costs ~2.9 KB per account as Python objects against ~0.5 KB
#: for this projection, and the lists being cached run to thousands of rows
#: (WT-1922). Anything added to Serializer.get_contact_info_by_account has to be
#: added here too; test_37 fails if the two drift apart. `billing_model` travels
#: with `i_master_account`: without it `_is_beneficiary` is False for every cached
#: row, and a beneficiary would be resolved to its sponsor like an alias (WT-2209).
ACCOUNT_CACHE_FIELDS: Final[tuple] = (
    "i_account", "i_customer", "id", "firstname", "lastname", "companyname",
    "email", "extension_id", "extension_name", "sip_status", "status",
    "dual_version_system", "did_number", "i_master_account", "billing_model",
)

#: Nested lists worth keeping, trimmed to the single key each consumer reads.
ACCOUNT_CACHE_LIST_FIELDS: Final[dict] = {
    "alias_list": "id",
    "alias_did_number_list": "did_number",
}

#: Past this multiple of CONTACTS_CACHE_TTL an entry is too old to serve at all,
#: so the caller waits for a fresh read rather than being handed stale contacts.
ACCOUNTS_CACHE_STALE_FACTOR: Final[int] = 10

#: Ceiling on cached rows across all customers, ~0.5 KB each after projection.
#: Deliberately not configurable — the `evicted` counter says if it ever bites.
ACCOUNTS_CACHE_MAX_ROWS: Final[int] = 100_000

#: int: Rows per Account/get_account_list page when a customer's accounts are read whole:
#: the most the method returns (a larger limit is refused with `too_big.limit`).
ACCOUNT_LIST_PAGE: Final[int] = 1000

#: int: Upper bound on each office hierarchy cache (one entry per customer asked about).
OFFICE_HIERARCHY_CACHE_MAX: Final[int] = 10_000

#: int: Seconds after the last contacts request from anybody in a group of offices (a
#: hierarchy, or one customer) that the group stops being kept warm (WT-2117). Longer than
#: the apps' slowest contacts poll, 30 minutes with hybrid presence, so that such a poll
#: still finds the list readable without a read of the switch. Only a group costly to
#: read is kept warm at all (PortaSwitchAdapter._is_costly_to_read).
CONTACTS_GROUP_IDLE_TIMEOUT: Final[int] = 3600

#: int: AccountInfo.billing_model of a beneficiary account, one that has a sponsor.
#: PortaBilling fills i_master_account for it too - with the sponsor, not a master
#: as for an alias (billing_model 2) - so the two must not be confused (WT-2209).
BILLING_MODEL_BENEFICIARY: Final[int] = 4


#: A sign-in identifier that may be an email; anything else is never looked up by email.
#: `%` is refused: PortaBilling turns an email filter holding one into an unauthenticated
#: LIKE search across every customer, and `%@%` would list them all. `_` stays: it is
#: literal in the exact match, and real addresses carry it.
_EMAIL_RE: Final = re.compile(r"^[^@\s,%]+@[^@\s,%]+\.[^@\s,%]+$")


#: Rows read per Account/get_account_list page by the email lookup, and the
#: most it reads for one address before refusing rather than picking from a partial list.
EMAIL_LOOKUP_PAGE: Final[int] = 1000
EMAIL_LOOKUP_MAX_ROWS: Final[int] = 10000


def _has_email(account_row: dict, email: str) -> bool:
    """Tell whether the row's email field is `email`, compared without case.

    The search already matches the whole field; this keeps a row that does not from
    being picked if the switch ever answers with one. A field listing several
    addresses, or one in the `Name <address>` form, is not the address (WT-2279).
    """
    return (account_row.get("email") or "").strip().casefold() == email.casefold()


def _is_beneficiary(account_info: dict) -> bool:
    """Tell a beneficiary row, whose i_master_account is its sponsor, from an alias."""
    return account_info.get("billing_model") == BILLING_MODEL_BENEFICIARY


def _record_cache_event(event: str) -> None:
    """Count one account-list cache outcome (WT-1922).

    Imported lazily, like the pool-timeout counter, so this adapter keeps working
    and stays importable on its own when the metrics stack is unavailable.
    """
    try:
        from metrics import record_contacts_cache

        record_contacts_cache(event)
    except Exception as e:
        logging.debug(f"Could not record a contacts cache event: {e}")


def _project_account(account: dict) -> dict:
    """Reduce an account record to the fields the contacts path consumes.

    Absent fields stay absent, and the two nested lists are always present as
    lists: every consumer reads them through ``.get(..., [])``, so an empty list
    and a missing key are the same to them.

    One deliberate difference from the uncached path: a nested row missing the
    key that is kept is dropped here, where the serializer would have indexed it
    and raised. A malformed row therefore costs one number instead of the whole
    request — better, but it does mean the cached and live answers are not
    identical for that input.
    """
    projected = {key: account[key] for key in ACCOUNT_CACHE_FIELDS if key in account}
    for field, kept in ACCOUNT_CACHE_LIST_FIELDS.items():
        projected[field] = [
            {kept: row[kept]}
            for row in account.get(field) or []
            if isinstance(row, dict) and kept in row
        ]
    return projected


async def _gather_limited(coros: List[Awaitable], limit: int = FANOUT_LIMIT,
                          return_exceptions: bool = False) -> list:
    """Run the given coroutines concurrently, capped at `limit` in flight.

    Async replacement for ThreadPoolExecutor(max_workers=limit) + executor.map.
    A FRESH semaphore is created per call, so nested fan-outs (e.g.
    _get_all_accounts_by_customer invoked inside another fan-out) each get their
    own budget and cannot dead-lock each other on a shared global semaphore.
    Result order matches input order (like executor.map / asyncio.gather).
    """
    if not coros:
        return []
    sem = asyncio.Semaphore(limit)

    async def _guard(coro: Awaitable):
        async with sem:
            return await coro

    return await asyncio.gather(*(_guard(c) for c in coros), return_exceptions=return_exceptions)


def _positive_int(value) -> Optional[int]:
    """An i_account / i_customer as an int, or None when it is not a positive integer."""
    if isinstance(value, bool):
        return None
    try:
        number = int(str(value).strip())
    except (TypeError, ValueError):
        return None
    return number if number > 0 else None


class PortaSwitchAdapter(BSSAdapter):
    """Bridges WebTrit Core with PortaSwitch APIs.

    Provides authentication (password, OTP, auto-provision), session lifecycle management,
    SIP credential retrieval, contacts, call history, voicemail, notifications, and other
    capabilities required by WebTrit clients.
    """

    VERSION: Final[str] = "1.9.0"
    # Served in /system-info; the apps pick the sign-in field's wording and keyboard from
    # it. An email is accepted too, looked up when no account has it as its id (WT-2212).
    OTP_LOGIN_IDENTIFIERS = ('phone_number', 'email')
    CAPABILITIES: Final[Capabilities] = [
        Capabilities.signup,
        Capabilities.otpSignin,
        Capabilities.passwordSignin,
        Capabilities.recordings,
        Capabilities.callHistory,
        Capabilities.extensions,
        Capabilities.voicemail,
        Capabilities.customMethods,
        Capabilities.internal_messaging,
        Capabilities.sms_messaging,
        Capabilities.notifications,
        Capabilities.notifications_push,
        # Presence exchanged between WebTrit apps over Core's own PubSub, never
        # touching SIP or PortaSwitch. Core requires this entry: without it a
        # controller neither publishes its own status nor reads anyone else's,
        # so unlike `conference` this is a real switch, not advertising (WT-1834).
        Capabilities.direct_presence,
        Capabilities.sip_presence,
        Capabilities.sip_dialogs,
        # Core subscribes to `message-summary` for the user's own number. PortaSwitch
        # sends the message waiting indication only to subscribers unless
        # MediaServer.mwi_backward_compatibility is on, which it is not by default
        # since mr113 (WT-2224).
        Capabilities.sip_mwi,
        # Merging calls into a conference happens entirely in Core and Janus -
        # nothing is signalled to PortaSwitch - so this only tells the client
        # whether the deployment offers it (WT-783).
        Capabilities.conference,
        # Muting one conversation is stored and enforced by Core alone - PortaSwitch
        # knows nothing about it - so this only tells the client whether the deployment
        # is new enough to offer it (WT-1880).
        Capabilities.conversation_mute,
        # "My Queues" call center screen (WT-1881).
        Capabilities.call_center,
        # Letting a user choose how long an unused session of theirs lives is stored and
        # enforced by Core alone - PortaSwitch knows nothing about it (WT-1789).
        Capabilities.session_auto_terminate,
        # Keeping a voicemail message is the IMAP \Flagged flag on the mailbox
        # message, so this one is genuinely backed by PortaSwitch (WT-1878).
        Capabilities.voicemail_save,
        # The mailbox has no trash and no forward API. Both are implemented and
        # stored by Core alone - PortaSwitch knows nothing about them - so these
        # only tell the client whether the deployment offers them (WT-1878).
        Capabilities.voicemail_trash,
        Capabilities.voicemail_forward,
        # Speech-to-text of a call recording. A PortaSwitch service feature the
        # deployment pays for, so it is off unless switched on (WT-1963).
        Capabilities.transcription,
        # Which SIP response code stands for which reason of refusing an outgoing
        # call, read from the account's Voice calls service policy. Only tells
        # anything where the operator overrode the codes there; on by default, the
        # deployment switches it off with CAPABILITIES_CALL_REFUSAL_CAUSES.
        Capabilities.call_refusal_causes,
    ]
    # Which mailbox flag backs each patchable voicemail attribute (WT-1878).
    VOICEMAIL_PATCH_FLAGS: Final[dict[str, PortaSwitchMailboxMessageFlag]] = {
        "seen": PortaSwitchMailboxMessageFlag.SEEN,
        "saved": PortaSwitchMailboxMessageFlag.FLAGGED,
    }

    def __init__(self, config: AppConfig):
        super().__init__(config)

        self._settings = Settings()
        self._portaswitch_settings = self._settings.PORTASWITCH_SETTINGS
        self._otp_settings = self._settings.OTP_SETTINGS

        if not self._portaswitch_settings.VERIFY_HTTPS:
            # HTTPS verification is intentionally disabled (e.g. self-signed PortaBilling
            # cert); silence urllib3's per-request InsecureRequestWarning to avoid log spam.
            urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)

        # Disaster-recovery failover (WT-1654): a single active-site tracker shared
        # by both connectors (both sites fail and recover together). Enabled only
        # when BOTH standby URLs are set — a partial config would flip the shared
        # state to standby while the un-configured realm kept hitting the dead
        # main, reintroducing the very timeouts this feature removes.
        admin_standby = self._portaswitch_settings.ADMIN_API_URL_STANDBY
        account_standby = self._portaswitch_settings.ACCOUNT_API_URL_STANDBY
        site_state = None
        if admin_standby and account_standby:
            site_state = SiteState(
                recheck_interval=self._portaswitch_settings.SITE_RECHECK_INTERVAL,
                switch_back_threshold=self._portaswitch_settings.SITE_SWITCH_BACK_THRESHOLD,
                poll_interval=self._portaswitch_settings.SITE_POLL_INTERVAL,
                main_down_threshold=self._portaswitch_settings.SITE_MAIN_DOWN_THRESHOLD,
            )
            if self._portaswitch_settings.VERIFY_HTTPS_STANDBY is False:
                logging.warning(
                    "PortaSwitch DR: HTTPS certificate verification is disabled for the standby site; "
                    "give it a domain name with a valid certificate and re-enable it."
                )
        elif admin_standby or account_standby:
            logging.warning(
                "PortaSwitch DR: only one of ADMIN_API_URL_STANDBY / ACCOUNT_API_URL_STANDBY "
                "is set; DR failover is disabled. Set both (same secondary site) to enable it."
            )

        self._admin_api = AdminAPI(self._portaswitch_settings, site_state=site_state)
        self._recording_link_signer = (
            RecordingLinkSigner(
                self._settings.SECRET_KEY_BASE,
                # The host alone: a trailing slash or a scheme change must not void links.
                (urlsplit(self._portaswitch_settings.ADMIN_API_URL).hostname or "").lower(),
            )
            if self._settings.SECRET_KEY_BASE
            else None
        )
        self._account_api = AccountAPI(self._portaswitch_settings, site_state=site_state)

        if site_state is not None:
            # Out-of-band probes: read each site's operating_mode (BA-47641) via the
            # admin connector, without touching live traffic. The main-site probe
            # also drives the reactive switch-back; with both set, the site monitor
            # runs and takes over when the sites report a mode.
            site_state.set_probe(
                lambda: self._admin_api.get_operating_mode(self._portaswitch_settings.ADMIN_API_URL)
            )
            site_state.set_standby_probe(lambda: self._admin_api.get_operating_mode(admin_standby))
        self._sip_server = SipServer(
            host=self._portaswitch_settings.SIP_SERVER_HOST, port=self._portaswitch_settings.SIP_SERVER_PORT
        )
        self._init_call_events_state(site_state)

        self._init_call_queue_state()
        self._init_contacts_cache_state()
        self._init_verified_tokens_state()
        self._init_env_email_cache_state()
        self._init_device_limits_cache_state()
        self._init_crm_host_cache_state()
        self._init_call_refusal_causes_cache_state()
        self._init_portaswitch_version_cache_state()

        self._otp_storage = configure_otp_storage(self._otp_settings)
        self._cached_capabilities = self.calculate_capabilities()
        self._hash_dictionary = generate_hash_dictionary() if self._settings.ENABLE_ON_DEMAND_SESSION_MIGRATION else {}

    def _init_call_queue_state(self) -> None:
        """Sets up the per-process state behind the "My Queues" screen (WT-1881).

        Its own method so tests that bypass __init__ still go through the real
        initialisation instead of hand-rolling equivalent attributes.
        """
        # Live call queue counters per customer: i_customer -> (monotonic ts, waiting map
        # or None). The clients poll the queue list while the screen is open.
        self._call_queue_counters_cache: Dict[int, tuple] = {}
        # One lock per customer so a burst of polls costs one switch request, not N.
        self._call_queue_counters_locks: Dict[int, asyncio.Lock] = {}

    def _init_verified_tokens_state(self) -> None:
        """Sets up the cache of access tokens PortaBilling confirmed.

        token hash -> (i_account, i_customer, monotonic expiry); a token being confirmed
        right now has its request in `_verified_tokens_inflight`, which a burst of
        requests with the same token waits on instead of asking again.
        """
        self._verified_tokens: Dict[str, tuple] = {}
        self._verified_tokens_inflight: Dict[str, asyncio.Future] = {}
        self._verified_tokens_writes = 0

    def _init_contacts_cache_state(self) -> None:
        """Sets up the account-list cache behind contacts (WT-1922).

        Its own method for the same reason as _init_call_queue_state: tests that
        bypass __init__ still get the real attributes.
        """
        # i_customer -> (monotonic ts, projected account list).
        self._accounts_cache: Dict[int, tuple] = {}
        # One lock per customer, so a burst of contacts requests costs one read.
        self._accounts_cache_locks: Dict[int, asyncio.Lock] = {}
        # In-flight background refreshes, one per group of offices (WT-2117), kept
        # referenced: the event loop only holds a weak reference to a task.
        self._accounts_refresh_tasks: Dict[int, asyncio.Task] = {}
        # Groups of offices kept warm (WT-2117), keyed by the main office (the customer
        # itself outside a hierarchy): its offices, when anybody in it last asked for
        # contacts, and the task that keeps it warm.
        self._contacts_groups: Dict[int, List[int]] = {}
        self._contacts_group_last_used: Dict[int, float] = {}
        self._contacts_group_warm_tasks: Dict[int, asyncio.Task] = {}
        # Set by shutdown(): from then on no background task is started.
        self._contacts_cache_stopped = False
        # Office hierarchies (WT-2117): i_customer -> (monotonic ts, its main office or
        # None), main office -> (monotonic ts, its offices); one lock per key.
        self._office_main_cache: Dict[int, tuple] = {}
        self._office_list_cache: Dict[int, tuple] = {}
        self._office_hierarchy_locks: Dict[tuple, asyncio.Lock] = {}

    def _init_env_email_cache_state(self) -> None:
        """Sets up the cache of the environment's notification email (WT-1663).

        Its own method for the same reason as _init_call_queue_state: tests that
        bypass __init__ still get the real attributes.
        """
        # (monotonic ts, email) of the last successful Env/get_env_info, or None.
        self._env_email_cache: Optional[tuple] = None

    def _init_device_limits_cache_state(self) -> None:
        """Sets up the caches of the device-limit custom fields (WT-2005).

        Its own method for the same reason as _init_call_queue_state: tests that
        bypass __init__ still get the real attributes.
        """
        # i_account / i_customer -> (monotonic ts, (max_devices, max_device_switches)).
        # Kept apart because one customer read serves every account of that customer.
        self._account_limits_cache: Dict[int, tuple] = {}
        self._customer_limits_cache: Dict[int, tuple] = {}

    def _init_crm_host_cache_state(self) -> None:
        """Sets up the cache of the companies' CRM addresses (WT-2109).

        Its own method for the same reason as _init_call_queue_state: tests that
        bypass __init__ still get the real attributes.
        """
        # i_customer -> address or None.
        self._crm_host_cache = StaleTtlCache(
            max_size=CRM_HOST_CACHE_MAX, retry_after=CRM_HOST_RETRY_AFTER, read_timeout=CRM_HOST_READ_TIMEOUT
        )

    def _init_call_refusal_causes_cache_state(self) -> None:
        """Sets up the caches behind the causes of refusing an outgoing call.

        Its own method for the same reason as _init_call_queue_state: tests that
        bypass __init__ still get the real attributes.
        """
        limits = dict(
            max_size=CALL_REFUSAL_CAUSES_CACHE_MAX,
            retry_after=CALL_REFUSAL_CAUSES_RETRY_AFTER,
            read_timeout=CALL_REFUSAL_CAUSES_READ_TIMEOUT,
            max_stale=CALL_REFUSAL_CAUSES_MAX_STALE,
        )
        # i_account -> i_service_policy or None.
        self._call_refusal_policy_cache = StaleTtlCache(**limits)
        # i_service_policy -> list of CallRefusalCause. Kept apart because one policy
        # read serves every account the policy is assigned to.
        self._call_refusal_causes_cache = StaleTtlCache(**limits)

    def _init_portaswitch_version_cache_state(self) -> None:
        """Sets up the cache of the PortaSwitch release read for call history (WT-2241).

        Its own method for the same reason as _init_call_queue_state: tests that
        bypass __init__ still get the real attributes.
        """
        # (monotonic ts, release as a list of ints, or None when the read failed).
        self._portaswitch_version_cache: Optional[tuple] = None

    async def _portaswitch_release(self) -> Optional[List[int]]:
        """Returns the PortaSwitch release as a list of ints ("MR120-3" -> [120, 3]),
        or None when Generic/get_version cannot be read or holds no number.

        Cached for PORTASWITCH_VERSION_CACHE_TTL; a failure for
        PORTASWITCH_VERSION_RETRY_AFTER, so a switch that does not answer is not asked
        again on every history request.
        """
        cached = self._portaswitch_version_cache
        if cached is not None:
            ttl = PORTASWITCH_VERSION_CACHE_TTL if cached[1] is not None else PORTASWITCH_VERSION_RETRY_AFTER
            if time.monotonic() - cached[0] < ttl:
                return cached[1]

        release = None
        try:
            version = await asyncio.wait_for(self._admin_api.get_version(), PORTASWITCH_VERSION_READ_TIMEOUT)
            release = [int(d) for d in re.findall(r"\d+", version or "")] or None
            if release is None:
                logging.warning(f"Generic/get_version returned no release number: {version!r}")
        except Exception as e:
            logging.warning(f"Failed to read the PortaSwitch version from Generic/get_version: {e!r}")

        self._portaswitch_version_cache = (time.monotonic(), release)
        return release

    async def _recordings_by_registry(self) -> bool:
        """Tells how call history detects a recorded call (WT-2241, WT-2283).

        From PORTASWITCH_VERSION_RECORDING_REGISTRY on, by a second get_xdr_list with
        call_recording=1 (see _recorded_xdrs): bit_flags bit 64 is not set there
        anymore (WT-1939). Before that release, by bit 64. When the version cannot be
        read, by the second request too: before MR129 call_recording=1 filters by that
        same bit, so it is correct on every release.
        """
        release = await self._portaswitch_release()
        if release is None:
            return True
        return release >= [int(d) for d in re.findall(r"\d+", PORTASWITCH_VERSION_RECORDING_REGISTRY)]

    async def _recorded_xdrs(self, access_token: str, xdr_list: List[dict]) -> Set[int]:
        """Returns the i_xdr of the recorded calls among xdr_list, one history page (WT-2283).

        Asks get_xdr_list again with call_recording=1, a database filter, instead of
        with_cr_download_ids=1, which lists the recording storage over SFTP for every
        recorded call and took up to a minute per page. The range is narrowed to the
        bill_time of the page's own rows, the field from_date/to_date filter on: the
        page's range with offset 0 would return the newest recorded calls of the
        whole range, not this page's. to_date is exclusive, hence the extra second.
        The list is ordered by bill_time, so the narrowed range holds the page plus
        only the calls that share its first or last second; the limit leaves room
        for them, at least RECORDED_XDR_LOOKUP_MIN_LIMIT for a short page.

        A failure leaves the page without recordings rather than failing history.
        """
        bill_times = []
        for xdr in xdr_list:
            try:
                bill_times.append(datetime.strptime(xdr["bill_time"], "%Y-%m-%d %H:%M:%S"))
            except (KeyError, TypeError, ValueError):
                logging.warning(f"xDR {xdr.get('i_xdr')} has no usable bill_time: {xdr.get('bill_time')!r}")
                return set()
        if not bill_times:
            return set()

        try:
            result = await self._account_api.get_xdr_list(
                access_token=access_token,
                page=1,
                items_per_page=max(2 * len(xdr_list), RECORDED_XDR_LOOKUP_MIN_LIMIT),
                time_from=min(bill_times),
                time_to=max(bill_times) + timedelta(seconds=1),
                call_recording=True,
                get_total=False,
            )
        except WebTritErrorException as error:
            # account.py has already mapped a refused session token to this one.
            if error.code == "access_token_expired":
                raise
            logging.warning(f"Failed to read the recorded calls of the history page: {error!r}")
            return set()
        except Exception as e:
            logging.warning(f"Failed to read the recorded calls of the history page: {e!r}")
            return set()

        page_xdrs = {int(xdr["i_xdr"]) for xdr in xdr_list if xdr.get("i_xdr") is not None}
        return {int(xdr["i_xdr"]) for xdr in result.get("xdr_list", []) if xdr.get("i_xdr") is not None} & page_xdrs

    async def _notification_email(self) -> Optional[str]:
        """Returns the email OTP codes are sent from, or None if it cannot be read.

        Best effort: the address is only shown to the user, so a failed lookup
        must not fail the OTP request. Failures are not cached.
        """
        cached = self._env_email_cache
        if cached is not None and time.monotonic() - cached[0] < ENV_EMAIL_CACHE_TTL:
            return cached[1]

        try:
            email = (await self._admin_api.get_env_info()).get("email")
        except Exception as e:
            logging.warning(f"Failed to read the notification email from Env/get_env_info: {e}")
            return None

        self._env_email_cache = (time.monotonic(), email)
        return email

    @classmethod
    def name(cls) -> str:
        """Returns the name of the adapter."""
        return cls.__name__

    @classmethod
    def version(cls) -> str:
        """Returns the version of the adapter."""
        return cls.VERSION

    def get_capabilities(self) -> list[Capabilities]:
        """Returns the capabilities of this API adapter."""
        return self._cached_capabilities

    async def authenticate(self, user: UserInfo, password: str = None) -> SessionInfo:
        """Authenticate a PortaSwitch account with login and password.

        Parameters:
            user (UserInfo): The information about the account to be logged in.
            password (str): The password of the account to be verified.

        Returns:
            SessionInfo: The object with the obtained session tokens and expiration information.

        Raises:
            WebTritErrorException: If authentication fails or the account is not authorized.
        """
        try:
            is_sip_credentials = self._portaswitch_settings.SIGNIN_CREDENTIALS == PortaSwitchSignInCredentialsType.SIP
            login_attr = "id" if is_sip_credentials else "login"
            password_attr = "h323_password" if is_sip_credentials else "password"

            account_info = (await self._admin_api.get_account_info(**{login_attr: user.login})).get("account_info")

            # If the provided identifier refers to an alias, resolve to the master account.
            # A beneficiary signs in as itself: its i_master_account is its sponsor (WT-2209).
            if account_info and not _is_beneficiary(account_info) and (
                master_id := account_info.get("i_master_account")
            ):
                account_info = (await self._admin_api.get_account_info(i_account=master_id)).get("account_info")

            # PortaBilling leaves an empty password out of the record (WT-2196).
            stored_password = account_info.get(password_attr) if account_info else None
            if not stored_password or stored_password != password:
                raise incorrect_credentials_error()

            if self._portaswitch_settings.ALLOWED_ADDONS:
                self._check_allowed_addons(account_info)

            device_limits = await self._read_device_limits(account_info)
            session_data = await self._login_account(account_info)

            return SessionInfo(
                user_id=UserId(str(account_info["i_account"])),
                access_token=AccessToken(session_data["access_token"]),
                refresh_token=session_data["refresh_token"],
                expires_at=datetime.now() + timedelta(seconds=session_data["expires_in"]),
                expires_in=session_data["expires_in"],
                **device_limits,
            )

        except WebTritErrorException as error:
            fault_code = extract_fault_code(error)
            if fault_code in (
                    "Server.Session.auth_failed",
                    "Server.Session.cannot_login_brute_force_activity",
                    "Client.Session.check_auth.failed_to_process_access_token",
            ):
                raise user_authentication_error()

            raise error

    async def generate_otp(self, user: UserInfo) -> OTPCreateResponse:
        """Requests PortaSwitch to generate and send an OTP code to the user.

        The code goes by the first of PORTASWITCH_OTP_DELIVERY_CHANNELS the account can
        receive (WT-2443).

        Parameters:
            user (UserInfo): The object containing the user identifier.

        Returns:
            OTPCreateResponse: Information about the created OTP, including the OTP ID,
                the channel it was sent by, and, for an email, the sender address.

        Raises:
            WebTritErrorException: If the account is not found, no configured channel can
                reach it, or OTP generation fails.
        """
        channels = self._portaswitch_settings.OTP_DELIVERY_CHANNELS
        # The notification email is read before create_otp, not after it: once the
        # code is sent, a slow or failed switch call would turn the request into an
        # error, and the client's retry would send the user a second code (WT-1663).
        # It is only shown for an email, so it is not read when no email can be sent.
        account_resp, notification_email = await asyncio.gather(
            self._admin_api.get_account_info(id=user.user_id),
            self._notification_email() if DeliveryChannel.email in channels else asyncio.sleep(0),
        )
        account_info = account_resp.get("account_info")
        if not account_info:
            account_info = await self._find_account_by_email(user.user_id)
        if not account_info:
            raise not_found_user_error(user.user_id)

        # If the provided identifier refers to an alias, resolve to the master account,
        # as authenticate does: add-ons are assigned to the master, and the OTP has to
        # be created for it as well (WT-1926). A beneficiary is not resolved: the OTP
        # is its own, and its row already carries the add-ons it inherits (WT-2209).
        if not _is_beneficiary(account_info) and (master_id := account_info.get("i_master_account")):
            account_info = (await self._admin_api.get_account_info(i_account=master_id)).get("account_info")
            if not account_info:
                raise not_found_user_error(user.user_id)

        if self._portaswitch_settings.ALLOWED_ADDONS:
            self._check_allowed_addons(account_info)

        i_account = account_info["i_account"]
        channel = await self._create_otp_by_first_reachable_channel(i_account, channels)

        otp_id: str = generate_otp_id()
        # WT-1686: remember the admin session that created this OTP so that
        # verification can run under the same PortaSwitch session even when a
        # different adapter replica handles otp-verify. The session token is
        # encrypted at rest (key derived from ADMIN_API_TOKEN).
        bss_token = self._admin_api.current_access_token()
        stored_token = encrypt_secret(bss_token, self._portaswitch_settings.ADMIN_API_TOKEN) if bss_token else None
        # OTP storage may be Firestore-backed (blocking I/O) — keep it off the loop.
        await asyncio.to_thread(self._otp_storage.store, otp_id, i_account, user.user_id, stored_token)

        # Core types delivery_from as an email; the SMS sender is not readable over the API.
        return OTPCreateResponse(
            otp_id=OtpId(otp_id),
            delivery_channel=channel,
            delivery_from=notification_email if channel == DeliveryChannel.email else None,
        )

    async def _create_otp_by_first_reachable_channel(
        self, i_account: int, channels: List[DeliveryChannel]
    ) -> DeliveryChannel:
        """Has PortaBilling send the OTP by the first channel that reaches the account.

        A channel is passed over only when create_otp refuses it for a missing recipient
        (OTP_NO_RECIPIENT_FAULTS). Every other error ends the request, and so does an
        answer without success: trying the next channel then could send the user a second
        code. Delivery itself is not known: for an SMS, success means PortaBilling handed
        the message to PortaSIP.

        Returns:
            DeliveryChannel: The channel the code was sent by.

        Raises:
            WebTritErrorException: 422 delivery_channel_unspecified when every channel was
                refused for a missing recipient, or the error of the failed try.
        """
        for channel in channels:
            try:
                success: int = (await self._admin_api.create_otp(i_account, channel))["success"]
            except WebTritErrorException as error:
                if extract_fault_code(error) not in OTP_NO_RECIPIENT_FAULTS:
                    raise
                logging.info(f"Account {i_account} has no recipient for an OTP by {channel.value}")
                continue

            if not success:
                # Likely a switch that cannot send by this channel (for SMS: Notifications.SendSmsVia);
                # the client only sees a generic 500, so the channel is named here.
                logging.warning(f"create_otp by {channel.value} for account {i_account} answered success=0")
                raise external_api_issue_error()
            return channel

        raise delivery_channel_unspecified_error()

    async def _find_account_by_email(self, user_ref: str) -> Optional[dict]:
        """Resolve an OTP sign-in identifier that is no account id as the account's email (WT-2212).

        An id match always wins, so this runs only after that lookup found nothing: in
        PortaBilling an account id can itself be an address. Exactly one open account
        must have the email as its whole email field (WT-2279). With none the caller
        answers 404; with several no account is picked and the sign-in is refused, so no
        code is sent to anyone.

        The pages are read until they run out, stopping at a second match; past
        EMAIL_LOOKUP_MAX_ROWS the sign-in is refused instead of picking an account from
        a partial list.

        get_account_list leaves out assigned_addons, so the match is read again with
        get_account_info: the alias resolution and the add-on gate need the full row.

        Returns:
            Optional[dict]: The matching account_info, or None when nothing matches or
                the identifier is no address.

        Raises:
            WebTritErrorException: 422 ambiguous_user_ref when several accounts match,
                or when there are too many rows to tell.
        """
        email = user_ref.strip()
        if not _EMAIL_RE.match(email):
            return None

        matches = set()
        offset = 0
        while True:
            resp = await self._admin_api.find_accounts_by_email(email, limit=EMAIL_LOOKUP_PAGE, offset=offset)
            rows = resp.get("account_list") or []
            matches.update(row["i_account"] for row in rows if _has_email(row, email))
            if len(matches) > 1:
                logging.info(f"OTP sign-in by email refused: {len(matches)} accounts share the address")
                raise ambiguous_user_error()

            offset += len(rows)
            if len(rows) < EMAIL_LOOKUP_PAGE:
                break
            if offset >= EMAIL_LOOKUP_MAX_ROWS:
                logging.warning(f"OTP sign-in by email refused: {offset} or more accounts listed")
                raise ambiguous_user_error()

        if not matches:
            return None

        return (await self._admin_api.get_account_info(i_account=matches.pop())).get("account_info")

    async def validate_otp(self, otp: OTPVerifyRequest) -> SessionInfo:
        """Validates the OTP code provided by the user and creates a session.

        Parameters:
            otp (OTPVerifyRequest): The object containing the OTP token to be verified.

        Returns:
            SessionInfo: Session information including access token, refresh token, and user ID.

        Raises:
            WebTritErrorException: If the OTP code is invalid or expired, or if authentication fails.
        """
        try:
            # PortaSwitch API does not operate with otp_id.
            # We need the otp_id only for storing the i_account.
            otp_id = safely_extract_scalar_value(otp.otp_id)

            i_account, user_ref, stored_token = await asyncio.to_thread(self._otp_storage.retrieve, otp_id)
            if not i_account:
                # Core answers unknown and used otp_ids itself, so a miss here is an
                # entry the storage TTL (or a restart of in-memory storage) dropped.
                raise otp_expired_error()

            # WT-1686: verify under the same PortaSwitch admin session that
            # created the OTP (decrypted from storage), so verification succeeds
            # regardless of which replica handles this request.
            bss_token = decrypt_secret(stored_token, self._portaswitch_settings.ADMIN_API_TOKEN) if stored_token else None
            data: dict = await self._admin_api.verify_otp(otp_token=otp.code, bss_token=bss_token)
            if user_ref not in self._otp_settings.IGNORE_ACCOUNTS and not data["success"]:
                raise incorrect_otp_code_error(otp.code)

            await asyncio.to_thread(self._otp_storage.delete, otp_id)

            i_account = str(i_account)
            # The account record is read here rather than inside _emulate_account_login,
            # so the device limits reuse it instead of paying for a second lookup.
            account_info = (await self._admin_api.get_account_info(i_account=i_account)).get("account_info")
            if not account_info:
                raise not_found_user_error(i_account)

            device_limits = await self._read_device_limits(account_info)
            session_data = await self._login_account(account_info)

            return SessionInfo(
                user_id=UserId(i_account),
                access_token=session_data["access_token"],
                refresh_token=session_data["refresh_token"],
                expires_at=datetime.now() + timedelta(seconds=session_data["expires_in"]),
                expires_in=session_data["expires_in"],
                **device_limits,
            )

        except WebTritErrorException as error:
            fault_code = extract_fault_code(error)
            if fault_code in ("Server.Session.alert_You_must_change_password",):
                raise password_change_required_error()

            raise error

    async def validate_session(self, access_token: str) -> SessionInfo:
        """Validates whether the provided access token is still valid.

        Parameters:
            access_token (str): The token used to access PortaSwitch API.

        Returns:
            SessionInfo: The object containing the validated session information.

        Raises:
            WebTritErrorException: If the token is invalid, expired, or cannot be verified.
        """
        # The token is read, not verified: the adapter has no key to check its signature.
        # It only tells an expired token (so that Core refreshes) from garbage.
        try:
            data = self._account_api.decode_and_verify_access_token_expiration(access_token)
        except ExpiredSignatureError:
            raise access_token_expired_error()
        except PyJWTError:
            if self._settings.ENABLE_ON_DEMAND_SESSION_MIGRATION:
                raise session_upgrade_needed_error()
            raise access_token_invalid_error()

        claimed = data.get("i_account")
        if claimed is not None and not _positive_int(claimed):
            raise access_token_invalid_error()

        i_account, _ = await self._token_account(access_token, data.get("exp"))
        if claimed is not None and _positive_int(claimed) != i_account:
            raise access_token_invalid_error()

        return SessionInfo(user_id=UserId(str(i_account)), access_token=AccessToken(access_token))

    async def _token_account(self, access_token: str, exp=None) -> tuple[int, Optional[int]]:
        """(i_account, i_customer) of the account the token is a session of.

        Asked of PortaBilling with the token itself in the account realm
        (Account/get_account_info), never taken from the unsigned i_account claim, which
        anyone can write: a token of another realm (customer, admin) or of no session is
        refused there. A confirmed token is remembered briefly, and requests that arrive
        together with the same token wait for one answer.
        """
        key = hashlib.sha256(access_token.encode()).hexdigest()
        cached = self._verified_tokens.get(key)
        if cached and cached[2] > time.monotonic():
            return cached[0], cached[1]

        pending = self._verified_tokens_inflight.get(key)
        if pending is None:
            pending = asyncio.ensure_future(self._read_token_account(access_token))
            self._verified_tokens_inflight[key] = pending
            pending.add_done_callback(lambda _: self._verified_tokens_inflight.pop(key, None))
        i_account, i_customer = await asyncio.shield(pending)

        ttl = VERIFIED_TOKEN_TTL
        if isinstance(exp, (int, float)):
            ttl = max(min(ttl, exp - time.time()), 0)
        self._remember_verified_token(key, (i_account, i_customer, time.monotonic() + ttl))
        return i_account, i_customer

    async def _read_token_account(self, access_token: str) -> tuple[int, Optional[int]]:
        try:
            account_info = (await self._account_api.get_account_info(access_token)).get("account_info") or {}
        except WebTritErrorException as error:
            fault_code = extract_fault_code(error) or ""
            # A session PortaBilling no longer has (logged out, terminated, expired on its
            # side, unknown after a failover) is reported as expired, so that Core tries a
            # refresh first and signs the user out only when that fails too (WT-1814).
            if error.status_code == 401 or ".Session." in fault_code or "check_auth" in fault_code \
                    or "session_id_does_not_exist" in fault_code:
                raise access_token_expired_error()
            # The token is a session, but not of an account (another realm).
            if fault_code.startswith("Client.Account."):
                raise access_token_invalid_error()
            raise

        i_account = _positive_int(account_info.get("i_account"))
        if i_account is None:
            raise access_token_invalid_error()
        return i_account, _positive_int(account_info.get("i_customer"))

    def _remember_verified_token(self, key: str, entry: tuple) -> None:
        cache = self._verified_tokens
        self._verified_tokens_writes += 1
        if self._verified_tokens_writes % VERIFIED_TOKEN_PURGE_EVERY == 0 or len(cache) >= VERIFIED_TOKEN_CACHE_MAX:
            now = time.monotonic()
            for k in [k for k, value in cache.items() if value[2] <= now]:
                del cache[k]
        while len(cache) >= VERIFIED_TOKEN_CACHE_MAX:
            del cache[next(iter(cache))]
        cache.pop(key, None)
        cache[key] = entry

    def _forget_verified_token(self, access_token: str) -> None:
        self._verified_tokens.pop(hashlib.sha256(access_token.encode()).hexdigest(), None)

    async def refresh_session(self, refresh_token: str) -> SessionInfo:
        """Refreshes the PortaSwitch account session.

        Parameters:
            refresh_token (str): The token used to refresh the session or hashed i_account in case of on-demand session migration

        Returns:
            (SessionInfo): The object with the obtained session tokens.

        """
        try:

            if self._settings.ENABLE_ON_DEMAND_SESSION_MIGRATION and refresh_token.isdigit():
                # On-demand session migration is enabled. We need to emulate account login to get a new access token
                i_account = self._hash_dictionary.get(refresh_token, refresh_token)
                logging.info(f"On-demand session migration is enabled. Trying to emulate {i_account} account login")
                session_data = await self._emulate_account_login(str(i_account))
            else:
                session_data = await self._account_api.refresh(refresh_token)

            access_token: str = session_data["access_token"]
            account_info: dict = await self._refreshed_account_info(access_token)
            i_customer = account_info.get("i_customer")

            return SessionInfo(
                user_id=UserId(str(account_info["i_account"])),
                access_token=session_data["access_token"],
                refresh_token=session_data["refresh_token"],
                expires_at=datetime.now() + timedelta(seconds=session_data["expires_in"]),
                expires_in=session_data["expires_in"],
                # The customer only, not the limits: Core learns the customer of accounts
                # signed in before the device limits existed this way (WT-2137), and a
                # custom-field read failing here would otherwise hand Core no limits at all.
                customer_id=str(i_customer) if i_customer is not None else None,
            )

        except WebTritErrorException as error:
            fault_code = extract_fault_code(error)
            if fault_code in (
                    "Server.Session.refresh_access_token.refresh_failed",
                    "Client.Session.check_auth.failed_to_process_access_token",
            ):
                raise refresh_token_invalid_error()

            raise error

    async def _refreshed_account_info(self, access_token: str) -> dict:
        """The account a just-refreshed session belongs to.

        PortaSwitch has already rotated the tokens by now, so a failure here would leave
        Core holding the spent refresh token, and its next refresh would end the session
        (WT-2259). The account comes from the new token itself; the account read only adds
        the customer, and is required only for a token that does not name its account.
        """
        try:
            i_account = AccountAPI.decode_and_verify_access_token_expiration(access_token).get("i_account")
        except PyJWTError:
            i_account = None

        try:
            return (await self._account_api.get_account_info(access_token=access_token))["account_info"]
        except WebTritErrorException as error:
            if i_account is None:
                raise
            logging.warning(
                f"Could not read account {i_account} after refreshing its session, "
                f"its customer is left unreported: {error}"
            )
            return {"i_account": i_account}

    async def close_session(self, access_token: str) -> bool:
        """Closes the PortaSwitch account session.

        Parameters:
            access_token (str): The token used to close the session.

        Returns:
            bool: True if the session was closed or had already expired, False otherwise.

        Raises:
            WebTritErrorException: If the session cannot be closed.
        """
        # A token signed out of is not a session any more, also within the cache's minute.
        self._forget_verified_token(access_token)
        try:
            return (await self._account_api.logout(access_token=access_token))["success"] == 1

        except WebTritErrorException as error:
            fault_code = extract_fault_code(error)
            if fault_code in ("Client.Session.logout.failed_to_process_access_token",):
                raise session_close_error()
            # The session has already expired on PortaBilling: "already gone" is
            # the end state a logout asks for, so it is not an error (WT-2111).
            if fault_code == "Server.Session.logout.session_id_does_not_exists":
                logging.info("PortaSwitch session is already expired or gone; treating logout as done")
                return True

            raise error

    async def retrieve_user(self, session: SessionInfo, user: UserInfo) -> EndUser:
        """Returns information about the PortaSwitch account in WebTrit representation.

        Parameters:
            session (SessionInfo): The session of the PortaSwitch account.
            user (UserInfo): The information about the PortaSwitch account.

        Returns:
            EndUser: Fetched information about the PortaSwitch account including SIP credentials,
                aliases, and balance information.

        Raises:
            WebTritErrorException: If the user is not found or the session is invalid.
        """
        try:
            access_token = safely_extract_scalar_value(session.access_token)
            # Two independent read calls — fetch them concurrently on the loop.
            account_info_resp, alias_resp = await asyncio.gather(
                self._account_api.get_account_info(access_token=access_token),
                self._account_api.get_alias_list(access_token=access_token),
            )
            account_info: dict = account_info_resp["account_info"]
            aliases: list = alias_resp["alias_list"]

            # PortaBilling leaves an empty SIP password out of the record (WT-2196).
            if not account_info.get("h323_password"):
                raise sip_credentials_missing_error()

            return Serializer.get_end_user(
                account_info,
                aliases,
                self._sip_server,
                self._portaswitch_settings.HIDE_BALANCE_IN_USER_INFO,
                self._settings.JANUS_SIP_FORCE_TCP,
                crm=await self._read_crm(account_info),
            )

        except WebTritErrorException as error:
            fault_code = extract_fault_code(error)
            if fault_code in ("Client.Session.check_auth.failed_to_process_access_token",):
                raise access_token_expired_error()

            raise error

    async def retrieve_contacts(self, session: SessionInfo, user: UserInfo) -> list[ContactInfo]:
        """Returns information about contacts based on the configured selection mode.

        Supports multiple selection modes: EXTENSIONS, ACCOUNTS, PHONEBOOK, or PHONE_DIRECTORY.

        Parameters:
            session (SessionInfo): The session of the PortaSwitch account.
            user (UserInfo): The information about the PortaSwitch account.

        Returns:
            list[ContactInfo]: List of contacts in WebTrit representation, including custom entries
                if configured.

        Raises:
            WebTritErrorException: If the user is not found or the session is invalid.
        """
        try:
            access_token = safely_extract_scalar_value(session.access_token)
            account_info = (await self._account_api.get_account_info(access_token))["account_info"]
            i_customer = int(account_info["i_customer"])
            i_account = int(account_info["i_account"])
            main_i_customer, all_i_customers = await self._get_office_customer_ids(i_customer)
            is_hierarchy = len(all_i_customers) > 1

            contacts = []
            match self._portaswitch_settings.CONTACTS_SELECTING:
                case PortaSwitchContactsSelectingMode.EXTENSIONS:
                    allowed_ext_types = {
                        type.value for type in
                        self._portaswitch_settings.CONTACTS_SELECTING_EXTENSION_TYPES
                    }
                    accounts_per_customer = await self._get_group_accounts(main_i_customer, all_i_customers)
                    accounts = [acc for accs in accounts_per_customer for acc in accs]
                    account_to_aliases = {account["i_account"]: account.get("alias_list", []) for account in accounts}
                    extensions = (await self._admin_api.get_extensions_list(
                        main_i_customer, get_main_office_extensions=is_hierarchy
                    ))["extensions_list"]

                    for ext in extensions:
                        if ext["type"] in allowed_ext_types and ext.get("i_account") != i_account:
                            aliases = account_to_aliases.get(ext.get("i_account"), [])
                            contacts.append(Serializer.get_contact_info_by_extension(ext, aliases, i_account))
                case PortaSwitchContactsSelectingMode.ACCOUNTS:
                    # Fetch accounts from all offices in the hierarchy
                    accounts_per_customer = await self._get_group_accounts(main_i_customer, all_i_customers)
                    accounts = [acc for accs in accounts_per_customer for acc in accs]

                    # When filtering by extension and in a hierarchy, use the unified extensions list
                    # (get_main_office_extensions returns extensions across all offices) as the filter
                    extension_i_accounts: set[int] = set()
                    if self._portaswitch_settings.CONTACTS_SKIP_WITHOUT_EXTENSION and is_hierarchy:
                        ext_list = (await self._admin_api.get_extensions_list(
                            main_i_customer, get_main_office_extensions=True
                        ))["extensions_list"]
                        extension_i_accounts = {ext["i_account"] for ext in ext_list if ext.get("i_account")}

                    for account in accounts:
                        if (status := account.get("status")) and status == "blocked":
                            continue
                        dual_version_system = PortaSwitchDualVersionSystem(account.get("dual_version_system"))
                        if dual_version_system != PortaSwitchDualVersionSystem.SOURCE:
                            has_extension = account.get("extension_id") or (
                                is_hierarchy and account["i_account"] in extension_i_accounts
                            )
                            if (not self._portaswitch_settings.CONTACTS_SKIP_WITHOUT_EXTENSION or has_extension) \
                                    and account["i_account"] != i_account:
                                contacts.append(Serializer.get_contact_info_by_account(account, i_account))
                case PortaSwitchContactsSelectingMode.PHONEBOOK:
                    phonebook = []
                    pb_page = 1
                    PHONEBOOK_BATCH = 1000
                    while True:
                        batch = (await self._account_api.get_phonebook_list(
                            access_token, pb_page, PHONEBOOK_BATCH
                        )).get('phonebook_rec_list', [])
                        phonebook.extend(batch)
                        if len(batch) < PHONEBOOK_BATCH:
                            break
                        pb_page += 1

                    # Extract phone numbers from phonebook records
                    phonebook_numbers = set()
                    for record in phonebook:
                        phone_number = record.get("phone_number", "").replace("+", "")
                        if phone_number:
                            phonebook_numbers.add(phone_number)

                    # Get account mapping only for phonebook numbers (on-demand)
                    number_to_accounts = await self._get_number_to_customer_accounts_map_for_numbers(
                        phonebook_numbers, main_i_customer, all_i_customers
                    )

                    for record in phonebook:
                        # Normalize phone number by removing the '+' prefix
                        phonebook_record_number = record.get("phone_number").replace("+", "")
                        phonebook_contact_info = Serializer.get_contact_info_by_phonebook_record(record)

                        if account := number_to_accounts.get(phonebook_record_number):
                            # If we found a matching account, use its contact info but update with phonebook data
                            contact = Serializer.get_contact_info_by_account(account, i_account)
                            contact.alias_name = phonebook_contact_info.alias_name
                            contact.numbers.main = phonebook_record_number
                        else:
                            # No matching account found, use phonebook contact info as is
                            contact = phonebook_contact_info
                            if contact.numbers.main:
                                contact.numbers.main = contact.numbers.main.replace("+", "")

                        if contact.is_current_user is not True:
                            contacts.append(contact)

                case PortaSwitchContactsSelectingMode.PHONE_DIRECTORY:
                    phone_directories = (await self._account_api.get_phone_directory_list(access_token, 1, 100))[
                        'phone_directory_list']

                    # Fetch each directory once, collect phone numbers and cache results
                    phone_directory_numbers = set()
                    fetched_directory_infos = {}
                    for directory in phone_directories:
                        directory_info = (await self._account_api.get_phone_directory_info(
                            access_token,
                            directory['i_ua_config_directory'],
                            1,
                            10_000
                        ))['phone_directory_info']
                        fetched_directory_infos[directory['i_ua_config_directory']] = directory_info
                        for record in directory_info['directory_records']:
                            office_number = record.get("office_number", "").replace("+", "")
                            if office_number:
                                phone_directory_numbers.add(office_number)

                    # Get account mapping only for phone directory numbers (on-demand)
                    number_to_accounts = await self._get_number_to_customer_accounts_map_for_numbers(
                        phone_directory_numbers, main_i_customer, all_i_customers
                    )

                    for directory in phone_directories:
                        directory_info = fetched_directory_infos[directory['i_ua_config_directory']]
                        for record in directory_info['directory_records']:
                            # Normalize phone number by removing the '+' prefix
                            phone_directory_record_number = record.get("office_number").replace("+", "")
                            phone_directory_contact_info = Serializer.get_contact_info_by_phone_directory_record(record,
                                                                                                                 directory_info[
                                                                                                                     'name'])

                            if account := number_to_accounts.get(phone_directory_record_number):
                                # If we found a matching account, use its contact info but update with phone directory data
                                contact = Serializer.get_contact_info_by_account(account, i_account)
                                contact.first_name = phone_directory_contact_info.first_name
                                contact.last_name = phone_directory_contact_info.last_name
                                contact.numbers.main = phone_directory_record_number
                            else:
                                # No matching account found, use phone directory contact info as is
                                contact = phone_directory_contact_info
                                if contact.numbers.main:
                                    contact.numbers.main = contact.numbers.main.replace("+", "")

                            if contact.is_current_user is not True:
                                contacts.append(contact)

            # Extend the contact list with custom entries
            contacts.extend([Serializer.get_contact_info_by_custom_entry(entry) for entry in
                             self._portaswitch_settings.CONTACTS_CUSTOM])

            return contacts

        except WebTritErrorException as error:
            fault_code = extract_fault_code(error)
            if fault_code in ("Client.Session.check_auth.failed_to_process_access_token",):
                raise access_token_expired_error()

            raise error

    async def retrieve_contacts_v2(
            self, session: SessionInfo,
            user: UserInfo,
            search: Optional[str] = None,
            phone_numbers: List[str] = [],
            page: Optional[int] = 1,
            items_per_page: Optional[int] = 100,
            sms_capable: bool = False,
    ) -> tuple[List[ContactInfo], int]:
        """Returns information about contacts based on the configured selection mode with pagination

        Supports multiple selection modes: EXTENSIONS, ACCOUNTS, PHONEBOOK, or PHONE_DIRECTORY.

        Parameters:
            session (SessionInfo): The session of the PortaSwitch account.
            user (UserInfo): The information about the PortaSwitch account.
            search (str | None): The Value to search specific contact by firstname, lastname, alias, or email address.
            page (int): The page number of the contact list to return.
            items_per_page (int): The number of items per page.
            sms_capable (bool): Return only contacts that have at least one SMS number (a DID),
                counted in the total as such. Not applied to a `phone_numbers` lookup.

        Returns:
            tuple[List[ContactInfo], int]: List of contacts in WebTrit representation and total count.

        Raises:
            WebTritErrorException: If the user is not found or the session is invalid.
        """
        try:
            access_token = safely_extract_scalar_value(session.access_token)
            account_info = (await self._account_api.get_account_info(access_token))["account_info"]
            i_customer = int(account_info["i_customer"])
            i_account = int(account_info["i_account"])
            main_i_customer, all_i_customers = await self._get_office_customer_ids(i_customer)
            is_hierarchy = len(all_i_customers) > 1

            def _sms_only(items: List[ContactInfo]) -> List[ContactInfo]:
                """Drop contacts without an SMS number when sms_capable is asked for (WT-1609)."""
                if not sms_capable:
                    return items
                return [c for c in items if c.numbers and c.numbers.sms]

            # Normalize and prepare phone numbers if provided
            normalized_phone_numbers: set[str] = set[str]()
            if phone_numbers:
                for number in phone_numbers:
                    if not number:
                        continue
                    normalized_phone_numbers.add(number.replace("+", "").strip())

            async def _enrich_with_aliases(account: dict) -> dict:
                """Re-fetch account via get_account_list to populate alias_list (additional numbers).
                get_account_info omits alias_list; get_account_list includes it via with_aliases=1."""
                if account.get("id") and account.get("i_customer"):
                    try:
                        enriched = (await self._admin_api.get_account_list(
                            int(account["i_customer"]), get_total=False, id=account["id"]
                        )).get("account_list", [])
                        if enriched:
                            return enriched[0]
                    except Exception as e:
                        logging.debug(f"Failed to enrich account {account.get('i_account')} with aliases: {e}")
                return account

            async def _resolve_master(account: dict) -> dict:
                """Follow an alias's i_master_account to the real owner account, enriched with
                alias_list. A beneficiary is a contact of its own: its i_master_account is its
                sponsor (WT-2209)."""
                if not _is_beneficiary(account) and (master_id := account.get("i_master_account")):
                    try:
                        master = (await self._admin_api.get_account_info(i_account=master_id)).get("account_info")
                        if master:
                            return await _enrich_with_aliases(master)
                    except Exception as e:
                        logging.debug(f"Failed to resolve master account {master_id}: {e}")
                return account

            def _is_own_customer(account: dict) -> bool:
                """get_account_info(id=...) searches the whole switch, not the user's customer:
                keep only an account of the user's customer or its office hierarchy (WT-2333).
                An alias shares its master's i_customer; a beneficiary keeps its own."""
                try:
                    return int(account["i_customer"]) in all_i_customers
                except (KeyError, TypeError, ValueError):
                    return False

            # If phone_numbers search is provided, ignore generic `search` and use a unified implementation
            if normalized_phone_numbers:
                found_accounts: dict[int, dict] = {}  # keyed by i_account to deduplicate

                # 0. With the account cache on and the whole group in it, a number of a cached
                # account is answered from the cache, without a request (WT-2117). The rest -
                # an external number, an account added since the last read, every number
                # while an office is not cached - is looked up on the switch below.
                from_cache = self._cached_accounts_by_number(all_i_customers, normalized_phone_numbers)
                for accounts in from_cache.values():
                    for account in accounts:
                        found_accounts[int(account["i_account"])] = account
                numbers_list = [n for n in normalized_phone_numbers if n not in from_cache]

                # Build extension number → i_account index once for all customers
                ext_number_to_i_account: dict[str, int] = {}
                if numbers_list:
                    try:
                        extensions = (await self._admin_api.get_extensions_list(
                            main_i_customer, get_main_office_extensions=is_hierarchy
                        ))["extensions_list"]
                        ext_number_to_i_account = {
                            ext["id"]: int(ext["i_account"])
                            for ext in extensions
                            if ext.get("id") and ext.get("i_account")
                        }
                    except Exception as e:
                        logging.debug(f"Failed to fetch extensions for phone_numbers lookup: {e}")

                async def _account_by_number(number: str) -> Optional[dict]:
                    """The contact `number` belongs to - the account whose main number or alias it
                    is, in the user's customer or hierarchy - as get_account_list returns it.

                    get_account_info(id=...) finds a number on the whole switch in one request;
                    asking get_account_list of every office for it cost one request per office,
                    one after another: 416 for each number in a hierarchy of 416 offices
                    (WT-2117). An alias is followed to its owner, a beneficiary stays itself
                    (WT-2209), and the owner must be of the user's customer or hierarchy
                    (WT-2333). The row is then read with get_account_list in its own office: for
                    the aliases and the status get_account_info does not return, and for the
                    filters of the list, so that a closed account is still not a contact."""
                    try:
                        account = (await self._admin_api.get_account_info(id=number)).get("account_info")
                        if account and not _is_beneficiary(account) and account.get("i_master_account"):
                            account = (await self._admin_api.get_account_info(
                                i_account=account["i_master_account"]
                            )).get("account_info")
                        if not account or not _is_own_customer(account):
                            return None
                        rows = (await self._admin_api.get_account_list(
                            int(account["i_customer"]), get_total=False, id=account["id"]
                        )).get("account_list") or []
                    except Exception as e:
                        logging.debug(f"Failed to look up the account of phone number {number}: {e}")
                        return None
                    return next((row for row in rows if int(row["i_account"]) == int(account["i_account"])), None)

                async def _lookup_number(number: str) -> dict[int, dict]:
                    result: dict[int, dict] = {}
                    # 1. The account whose number - main or alias - it is
                    account = await _account_by_number(number)
                    if account:
                        result[int(account["i_account"])] = account
                    # 2. Search by extension number (short dial)
                    if number in ext_number_to_i_account:
                        ext_i_account = ext_number_to_i_account[number]
                        if ext_i_account not in result:
                            try:
                                account = (await self._admin_api.get_account_info(i_account=ext_i_account)).get("account_info")
                                if account:
                                    account = await _enrich_with_aliases(account)
                                    result[int(account["i_account"])] = account
                            except Exception as e:
                                logging.debug(f"Failed to fetch account for extension number {number}: {e}")
                    return result

                lookup_results = await _gather_limited(
                    [_lookup_number(n) for n in numbers_list], return_exceptions=True
                )
                for number, res in zip(numbers_list, lookup_results):
                    if isinstance(res, Exception):
                        logging.debug(f"Parallel number lookup error for {number}: {res}")
                        continue
                    found_accounts.update(res)

                contacts: list[ContactInfo] = [
                    Serializer.get_contact_info_by_account(account, i_account)
                    for account in found_accounts.values()
                ]

                # Add matching custom contacts (check main, ext, and additional numbers)
                custom_contacts = [
                    Serializer.get_contact_info_by_custom_entry(entry)
                    for entry in self._portaswitch_settings.CONTACTS_CUSTOM
                ]
                for contact in custom_contacts:
                    if contact.numbers:
                        contact_numbers = {
                            (contact.numbers.main or "").replace("+", "").strip(),
                            (contact.numbers.ext or "").replace("+", "").strip(),
                            *((n or "").replace("+", "").strip() for n in (contact.numbers.additional or [])),
                        } - {""}
                        if contact_numbers & normalized_phone_numbers:
                            contacts.append(contact)

                total_count = len(contacts)
                start_idx = (page - 1) * items_per_page
                end_idx = start_idx + items_per_page

                return contacts[start_idx:end_idx], total_count

            contacts = []
            match self._portaswitch_settings.CONTACTS_SELECTING:
                case PortaSwitchContactsSelectingMode.EXTENSIONS:
                    allowed_ext_types = {
                        type.value for type in
                        self._portaswitch_settings.CONTACTS_SELECTING_EXTENSION_TYPES
                    }

                    # For EXTENSIONS mode, we need to get extensions first
                    extensions = (await self._admin_api.get_extensions_list(
                        main_i_customer, get_main_office_extensions=is_hierarchy
                    ))["extensions_list"]

                    # Filter extensions by allowed types and exclude current user
                    filtered_extensions = [
                        ext for ext in extensions
                        if ext["type"] in allowed_ext_types and ext.get("i_account") != i_account
                    ]

                    # If search is provided, filter extensions
                    if search:
                        search_fields = ["id", "firstname", "lastname", "name", "email"]

                        filtered_extensions = [
                            ext for ext in filtered_extensions
                            if any(search.lower() in ext.get(field, "").lower() for field in search_fields)
                        ]

                    # Fetch the accounts only for extensions that survived filtering: extension rows
                    # carry neither aliases nor DIDs, the account does
                    async def _get_account_for_ext(ext):
                        i_acc = ext.get("i_account")
                        if not i_acc:
                            return None
                        try:
                            account = (await self._admin_api.get_account_info(
                                i_account=int(i_acc)
                            )).get("account_info")
                            if account:
                                return await _enrich_with_aliases(account)
                        except Exception as e:
                            logging.debug(f"Failed to fetch the account of extension {ext.get('id')}: {e}")
                        return None

                    if filtered_extensions:
                        account_per_ext = await _gather_limited(
                            [_get_account_for_ext(ext) for ext in filtered_extensions]
                        )
                        for ext, account in zip(filtered_extensions, account_per_ext):
                            contacts.append(Serializer.get_contact_info_by_extension(
                                ext, (account or {}).get("alias_list", []), i_account, account
                            ))

                    # Add custom contacts before pagination
                    custom_contacts = [Serializer.get_contact_info_by_custom_entry(entry) for entry in
                                       self._portaswitch_settings.CONTACTS_CUSTOM]
                    if search:
                        search_lower = search.lower()
                        custom_contacts = [
                            contact for contact in custom_contacts
                            if (search_lower in (contact.first_name or "").lower() or
                                search_lower in (contact.last_name or "").lower() or
                                search_lower in (contact.alias_name or "").lower() or
                                search_lower in (contact.email or "").lower() or
                                search_lower in (contact.numbers.main or "").lower())
                        ]
                    contacts.extend(custom_contacts)
                    contacts = _sms_only(contacts)

                    # Apply pagination
                    total_count = len(contacts)
                    start_idx = (page - 1) * items_per_page
                    end_idx = start_idx + items_per_page
                    contacts = contacts[start_idx:end_idx]

                case PortaSwitchContactsSelectingMode.ACCOUNTS:
                    # Get custom contacts (needed for both search and non-search modes)
                    custom_contacts = [Serializer.get_contact_info_by_custom_entry(entry) for entry in
                                       self._portaswitch_settings.CONTACTS_CUSTOM]

                    # When filtering by extension and in a hierarchy, use the unified extensions list
                    # (get_main_office_extensions returns extensions across all offices) as the filter
                    extension_i_accounts: set[int] = set()
                    if self._portaswitch_settings.CONTACTS_SKIP_WITHOUT_EXTENSION and is_hierarchy:
                        ext_list = (await self._admin_api.get_extensions_list(
                            main_i_customer, get_main_office_extensions=True
                        ))["extensions_list"]
                        extension_i_accounts = {ext["i_account"] for ext in ext_list if ext.get("i_account")}

                    MAX_API_LIMIT = 1000
                    FILTER_BUFFER = 10

                    def _passes_filter(account: dict) -> bool:
                        if (status := account.get("status")) and status == "blocked":
                            return False
                        if PortaSwitchDualVersionSystem(account.get("dual_version_system")) == PortaSwitchDualVersionSystem.SOURCE:
                            return False
                        has_extension = account.get("extension_id") or (
                            is_hierarchy and account["i_account"] in extension_i_accounts
                        )
                        if self._portaswitch_settings.CONTACTS_SKIP_WITHOUT_EXTENSION and not has_extension:
                            return False
                        return account["i_account"] != i_account

                    # With the account cache on, a search runs over the cached directory in memory:
                    # the total is exact and a keystroke costs no PortaBilling calls (one extensions
                    # list in an office hierarchy). The field queries below cost five requests per
                    # office for every keystroke - 2,080 for a hierarchy of 416 offices (WT-2117) -
                    # and may need a second, 1000-row round (WT-1609).
                    search_in_cache = bool(search) and self._portaswitch_settings.CONTACTS_CACHE_TTL > 0
                    search_truncated = False
                    search_fetch_limit = MAX_API_LIMIT

                    async def _search_cached_accounts(accounts: list[dict]) -> list[dict]:
                        """The in-memory counterpart of the field queries and the extension and
                        alias-DID lookups of the search branch below, in their order: an account
                        matched by its number comes before one matched by its name, as the field
                        queries list them."""
                        needle = search.lower()
                        did = search.replace("+", "").strip()
                        # In an office hierarchy extensions live on the main office, so an
                        # account's own extension_id can be absent: match the extension list too
                        ext_i_accounts: set[int] = set()
                        if is_hierarchy:
                            try:
                                extensions = (await self._admin_api.get_extensions_list(
                                    main_i_customer, get_main_office_extensions=True
                                ))["extensions_list"]
                                ext_i_accounts = {
                                    int(ext["i_account"]) for ext in extensions
                                    if ext.get("i_account") and needle in ext.get("id", "").lower()
                                }
                            except Exception as e:
                                logging.debug(f"Failed to fetch extensions for search: {e}")

                        fields = ("id", "firstname", "lastname", "extension_name", "email", "extension_id")

                        def _rank(account: dict) -> Optional[int]:
                            """The position of the first thing `account` matches by, None if none."""
                            for position, field in enumerate(fields):
                                if needle in str(account.get(field) or "").lower():
                                    return position
                            if int(account["i_account"]) in ext_i_accounts:
                                return len(fields)
                            if did and any(alias.get("id") == did for alias in account.get("alias_list", [])):
                                return len(fields) + 1
                            return None

                        ranked = [(rank, a) for a in accounts if (rank := _rank(a)) is not None]
                        # sorted() is stable: within one rank the order of `accounts` stays
                        return [a for _, a in sorted(ranked, key=lambda pair: pair[0])]

                    if search and not search_in_cache:
                        # Search mode: run all (customer × field) combinations in parallel.
                        # Fetch only enough records per field to support in-memory pagination up
                        # to the current page. Without this cap, _get_all_accounts_by_customer
                        # paginates through every matching record — O(matches/1000) sequential
                        # API calls per field — which times out on broad queries against large
                        # accounts (e.g. 7000 matches × 5 fields = 35 sequential API calls).
                        # With this cap, cost is always O(5) parallel API calls regardless of
                        # total match count, matching the WT-1595 pattern.
                        search_fetch_limit = min(page * items_per_page + FILTER_BUFFER, MAX_API_LIMIT)
                        search_pattern = f"%{search}%"
                        accounts_dict: dict[int, dict] = {}
                        search_total_from_api = 0

                        search_tasks = [
                            (cust_id, param, value)
                            for cust_id in all_i_customers
                            for param, value in [
                                ("id", search_pattern),
                                ("firstname", search_pattern),
                                ("lastname", search_pattern),
                                ("extension_name", search_pattern),
                                ("email", search_pattern),
                            ]
                        ]

                        async def _fetch_field(task, limit):
                            cust_id, param, value = task
                            resp = await self._admin_api.get_account_list(
                                cust_id, limit=limit, offset=0, **{param: value}
                            )
                            if isinstance(resp, dict):
                                return resp.get("account_list") or [], resp.get("total", 0)
                            return [], 0

                        async def _run_field_queries(limit) -> bool:
                            """Merge one round of the field queries into accounts_dict.
                            Returns whether any field had more matches than it fetched."""
                            nonlocal search_total_from_api
                            truncated = False
                            for accs, field_total in await _gather_limited(
                                [_fetch_field(t, limit) for t in search_tasks]
                            ):
                                for account in accs:
                                    accounts_dict[account["i_account"]] = account
                                if field_total > search_total_from_api:
                                    search_total_from_api = field_total
                                if len(accs) >= limit or field_total > len(accs):
                                    truncated = True
                            return truncated

                        search_truncated = await _run_field_queries(search_fetch_limit)

                        # The limit counts raw rows, pages count filtered ones: when the filters
                        # leave the page short, one more round at the API maximum fills it.
                        if search_truncated and search_fetch_limit < MAX_API_LIMIT:
                            usable_matches = sum(
                                1 for a in accounts_dict.values()
                                if _passes_filter(a) and (not sms_capable or Serializer._parse_sms_numbers(a))
                            )
                            if usable_matches <= page * items_per_page:
                                search_fetch_limit = MAX_API_LIMIT
                                search_truncated = await _run_field_queries(search_fetch_limit)

                        # Also search by extension number (short dial / extension_id)
                        try:
                            extensions = (await self._admin_api.get_extensions_list(
                                main_i_customer, get_main_office_extensions=is_hierarchy
                            ))["extensions_list"]
                            search_lower = search.lower()
                            missing_ext_i_accounts = [
                                int(ext["i_account"])
                                for ext in extensions
                                if search_lower in ext.get("id", "").lower()
                                and ext.get("i_account")
                                and int(ext["i_account"]) not in accounts_dict
                            ]

                            async def _fetch_ext_account(i_acc):
                                try:
                                    account = (await self._admin_api.get_account_info(
                                        i_account=i_acc
                                    )).get("account_info")
                                    if account:
                                        return await _enrich_with_aliases(account)
                                except Exception as e:
                                    logging.debug(f"Failed to fetch account for extension i_account={i_acc}: {e}")
                                return None

                            if missing_ext_i_accounts:
                                for account in await _gather_limited(
                                    [_fetch_ext_account(i_acc) for i_acc in missing_ext_i_accounts]
                                ):
                                    if account:
                                        accounts_dict[int(account["i_account"])] = account
                        except Exception as e:
                            logging.debug(f"Failed to fetch extensions for search: {e}")

                        # Also search by alias/additional DID (exact match only —
                        # substring scan would require fetching all accounts)
                        search_stripped = search.replace("+", "").strip()
                        if search_stripped:
                            try:
                                alias_account = (await self._admin_api.get_account_info(
                                    id=search_stripped
                                )).get("account_info")
                                if alias_account and alias_account.get("i_master_account"):
                                    resolved = await _resolve_master(alias_account)
                                    i_acc = int(resolved["i_account"])
                                    if _is_own_customer(resolved) and i_acc not in accounts_dict:
                                        accounts_dict[i_acc] = resolved
                            except Exception as e:
                                logging.debug(f"Failed to search by alias DID {search_stripped}: {e}")

                        accounts = list(accounts_dict.values())
                    else:
                        # Also a search over the cache (search_in_cache), filtered after the read.
                        # Non-search: fetch every account of every office in parallel chunks of
                        # 1000 and paginate in-memory. API-level LIMIT/OFFSET cannot be used here
                        # (WT-1774): the offset would have to be expressed in raw PortaBilling
                        # rows, while pages are counted in post-`_passes_filter` contacts. Mixing
                        # the two made consecutive pages overlap by a margin that grew with the
                        # page number. For a customer outside an office hierarchy
                        # all_i_customers == [main_i_customer], so this is a single fan-out.
                        accounts_per_customer = await self._get_group_accounts(main_i_customer, all_i_customers)
                        # Order deterministically: get_account_list is never sent an ORDER BY,
                        # so the row order of separate calls — the parallel chunks here, and the
                        # next page's own request — is unspecified. Sorting on i_account makes
                        # page boundaries reproducible across requests. Search results are left
                        # alone: their order is relevance, the fields being probed in priority
                        # order (id, firstname, lastname, extension_name, email).
                        accounts = sorted(
                            (acc for accs in accounts_per_customer for acc in accs),
                            key=lambda a: int(a["i_account"]),
                        )

                        if search_in_cache:
                            accounts = await _search_cached_accounts(accounts)

                    # Filter accounts
                    filtered_accounts = [a for a in accounts if _passes_filter(a)]

                    # Build contacts from accounts
                    account_contacts = []
                    for account in filtered_accounts:
                        account_contacts.append(Serializer.get_contact_info_by_account(account, i_account))

                    # Filter custom contacts if search is provided
                    if search:
                        search_lower = search.lower()
                        custom_contacts = [
                            contact for contact in custom_contacts
                            if (search_lower in (contact.first_name or "").lower() or
                                search_lower in (contact.last_name or "").lower() or
                                search_lower in (contact.alias_name or "").lower() or
                                search_lower in (contact.email or "").lower() or
                                search_lower in (contact.numbers.main or "").lower())
                        ]

                    # Add custom contacts; they tail the directory on the last page
                    account_contacts.extend(custom_contacts)
                    account_contacts = _sms_only(account_contacts)

                    # Apply pagination. One code path for every sub-mode so that the slice offset
                    # and items_total always describe the same row set (WT-1774): reporting
                    # PortaBilling's unfiltered total made the client build pages that do not
                    # exist, hence the empty last page.
                    # Below the fetch cap only the rows up to this page are in hand, so the total is
                    # an estimate that never promises more than a field can deliver (WT-1921).
                    if search_truncated and search_fetch_limit < MAX_API_LIMIT:
                        dropped = len(accounts) + len(custom_contacts) - len(account_contacts)
                        total_count = max(
                            min(search_total_from_api, MAX_API_LIMIT) + len(custom_contacts) - dropped,
                            len(account_contacts),
                        )
                    else:
                        total_count = len(account_contacts)
                    start_idx = (page - 1) * items_per_page
                    end_idx = start_idx + items_per_page
                    contacts = account_contacts[start_idx:end_idx]

                case PortaSwitchContactsSelectingMode.PHONEBOOK:
                    custom_contacts = [Serializer.get_contact_info_by_custom_entry(entry) for entry in
                                       self._portaswitch_settings.CONTACTS_CUSTOM]
                    custom_contacts_count = len(custom_contacts)

                    async def _build_phonebook_contacts(phonebook_records):
                        pb_numbers = {
                            r.get("phone_number", "").replace("+", "")
                            for r in phonebook_records if r.get("phone_number")
                        }
                        num_to_acc = await self._get_number_to_customer_accounts_map_for_numbers(
                            pb_numbers, main_i_customer, all_i_customers
                        )
                        result = []
                        for record in phonebook_records:
                            pb_number = record.get("phone_number").replace("+", "")
                            pb_contact = Serializer.get_contact_info_by_phonebook_record(record)
                            if account := num_to_acc.get(pb_number):
                                contact = Serializer.get_contact_info_by_account(account, i_account)
                                contact.alias_name = pb_contact.alias_name
                                contact.numbers.main = pb_number
                            else:
                                contact = pb_contact
                                if contact.numbers.main:
                                    contact.numbers.main = contact.numbers.main.replace("+", "")
                            if contact.is_current_user is not True:
                                result.append(contact)
                        return result

                    if search or sms_capable:
                        # Fetch all phonebook records for in-memory search; also for sms_capable,
                        # as API-level pagination cannot account for the contacts it drops
                        phonebook = []
                        pb_page = 1
                        PHONEBOOK_BATCH = 1000
                        while True:
                            batch = (await self._account_api.get_phonebook_list(
                                access_token, pb_page, PHONEBOOK_BATCH
                            )).get('phonebook_rec_list', [])
                            phonebook.extend(batch)
                            if len(batch) < PHONEBOOK_BATCH:
                                break
                            pb_page += 1

                        contacts = await _build_phonebook_contacts(phonebook)
                        search_lower = (search or "").lower()
                        filtered_custom = [
                            c for c in custom_contacts
                            if any(search_lower in str(v or "").lower() for v in [
                                c.numbers.main if c.numbers else None,
                                c.numbers.ext if c.numbers else None,
                                c.first_name, c.last_name, c.alias_name, c.email,
                            ]) or (c.numbers and any(
                                search_lower in str(n or "").lower()
                                for n in (c.numbers.additional or [])
                            ))
                        ]
                        contacts.extend(filtered_custom)
                        contacts = _sms_only(contacts)
                        total_count = len(contacts)
                        start_idx = (page - 1) * items_per_page
                        end_idx = start_idx + items_per_page
                        contacts = contacts[start_idx:end_idx]
                    else:
                        # API-level pagination: resolve accounts only for the current page.
                        # Custom contacts occupy the first custom_contacts_count slots on page 1,
                        # so the phonebook offset and limit must be adjusted accordingly:
                        #   page 1: offset=0,                    limit=items_per_page-cc
                        #   page N: offset=(N-1)*ipp - cc,       limit=items_per_page
                        if custom_contacts_count > 0:
                            if page == 1:
                                pb_offset = 0
                                pb_limit = max(1, items_per_page - custom_contacts_count)
                            else:
                                pb_offset = (page - 1) * items_per_page - custom_contacts_count
                                pb_limit = items_per_page
                            pb_result = await self._account_api.get_phonebook_list(
                                access_token, page, items_per_page,
                                offset=pb_offset, limit=pb_limit,
                            )
                        else:
                            pb_result = await self._account_api.get_phonebook_list(access_token, page, items_per_page)
                        phonebook = pb_result.get('phonebook_rec_list', [])
                        pb_total = pb_result.get('total', 0)

                        contacts = await _build_phonebook_contacts(phonebook)
                        if page == 1:
                            contacts = custom_contacts + contacts
                        total_count = pb_total + custom_contacts_count

                case PortaSwitchContactsSelectingMode.PHONE_DIRECTORY:
                    phone_directories = (await self._account_api.get_phone_directory_list(access_token, 1, 100))[
                        'phone_directory_list']

                    # Single pass: collect numbers and cache directory infos to avoid double-fetching
                    phone_directory_numbers = set()
                    directory_infos = {}
                    for directory in phone_directories:
                        dir_id = directory['i_ua_config_directory']
                        directory_info = (await self._account_api.get_phone_directory_info(
                            access_token, dir_id, 1, 10_000
                        ))['phone_directory_info']
                        directory_infos[dir_id] = directory_info
                        for record in directory_info['directory_records']:
                            office_number = record.get("office_number", "").replace("+", "")
                            if office_number:
                                phone_directory_numbers.add(office_number)

                    # Get account mapping only for phone directory numbers (on-demand)
                    number_to_accounts = await self._get_number_to_customer_accounts_map_for_numbers(
                        phone_directory_numbers, main_i_customer, all_i_customers
                    )

                    # Build contacts using cached directory infos — no second API call
                    for directory in phone_directories:
                        directory_info = directory_infos[directory['i_ua_config_directory']]
                        for record in directory_info['directory_records']:
                            phone_directory_record_number = record.get("office_number").replace("+", "")
                            phone_directory_contact_info = Serializer.get_contact_info_by_phone_directory_record(
                                record, directory_info['name']
                            )

                            if account := number_to_accounts.get(phone_directory_record_number):
                                contact = Serializer.get_contact_info_by_account(account, i_account)
                                contact.first_name = phone_directory_contact_info.first_name
                                contact.last_name = phone_directory_contact_info.last_name
                                contact.numbers.main = phone_directory_record_number
                            else:
                                contact = phone_directory_contact_info
                                if contact.numbers.main:
                                    contact.numbers.main = contact.numbers.main.replace("+", "")

                            if contact.is_current_user is not True:
                                contacts.append(contact)

                    # Add custom contacts before filtering and pagination
                    custom_contacts = [Serializer.get_contact_info_by_custom_entry(entry) for entry in
                                       self._portaswitch_settings.CONTACTS_CUSTOM]
                    contacts.extend(custom_contacts)

                    # Apply search filter if provided
                    if search:
                        search_lower = search.lower()
                        contacts = [
                            contact for contact in contacts
                            if any(search_lower in str(value or "").lower() for value in [
                                contact.numbers.main if contact.numbers else None,
                                contact.numbers.ext if contact.numbers else None,
                                contact.first_name,
                                contact.last_name,
                                contact.alias_name,
                                contact.email,
                            ]) or (
                                contact.numbers and any(
                                    search_lower in str(n or "").lower()
                                    for n in (contact.numbers.additional or [])
                                )
                            )
                        ]

                    contacts = _sms_only(contacts)

                    # Apply pagination
                    total_count = len(contacts)
                    start_idx = (page - 1) * items_per_page
                    end_idx = start_idx + items_per_page
                    contacts = contacts[start_idx:end_idx]

            return contacts, total_count

        except WebTritErrorException as error:
            fault_code = extract_fault_code(error)
            if fault_code in ("Client.Session.check_auth.failed_to_process_access_token",):
                raise access_token_expired_error()

            raise error

    async def retrieve_contact_by_user_id(self, session: SessionInfo, user: UserInfo, user_id: str) -> ContactInfo:
        """Retrieve contact information by user ID in the PortaSwitch system.

        Parameters:
            session (SessionInfo): The session of the PortaSwitch account.
            user (UserInfo): The information about the requesting account.
            user_id (str): The unique identifier of the account to retrieve.

        Returns:
            ContactInfo: Contact information for the specified user.

        Raises:
            WebTritErrorException: If no account exists with the specified ID.
        """
        target = _positive_int(user_id)
        if target is None:
            raise not_found_contact_error(user_id)

        access_token = safely_extract_scalar_value(session.access_token)
        caller = (await self._account_api.get_account_info(access_token)).get("account_info") or {}
        caller_id = _positive_int(caller.get("i_account"))
        if caller_id is None:
            raise not_found_contact_error(user_id)
        if target == caller_id:
            return Serializer.get_contact_info_by_account(caller, caller_id)

        # The account is read with the admin token, which sees every customer on the
        # switch: give it out only when the user's contact list would show it - same
        # customer or office hierarchy (or a customer the operator added to the contacts),
        # same selection rules. Anything else is "not found", so its existence is not
        # revealed either. A few requests whatever the size of the customer: the target
        # is checked against the rules, the list is not built.
        account = (await self._admin_api.get_account_info(i_account=target)).get("account_info")
        if not account or not await self._is_listed_contact(access_token, caller, account):
            raise not_found_contact_error(user_id)

        return Serializer.get_contact_info_by_account(account, caller_id)

    async def _is_listed_contact(self, access_token: str, caller: dict, account: dict) -> bool:
        """Whether retrieve_contacts would list the account for the caller."""
        caller_customer = _positive_int(caller.get("i_customer"))
        target_customer = _positive_int(account.get("i_customer"))
        if caller_customer is None or target_customer is None:
            return False
        main_i_customer, offices = await self._get_office_customer_ids(caller_customer)
        mode = self._portaswitch_settings.CONTACTS_SELECTING
        allowed = {int(c) for c in offices}
        if mode in (PortaSwitchContactsSelectingMode.PHONEBOOK, PortaSwitchContactsSelectingMode.PHONE_DIRECTORY):
            # The listed customers widen only these modes' lists (WT-2518)
            allowed |= {
                n for n in (_positive_int(c) for c in self._portaswitch_settings.CONTACTS_SELECTING_CUSTOMER_IDS) if n
            }
        if target_customer not in allowed:
            return False

        is_hierarchy = len(offices) > 1
        target = int(account["i_account"])
        if mode in (PortaSwitchContactsSelectingMode.PHONEBOOK, PortaSwitchContactsSelectingMode.PHONE_DIRECTORY):
            # Listed only through an entry of the user's phonebook or phone directory
            numbers = await self._listed_entry_numbers(access_token, mode)
            aliases = account.get("alias_list")
            if aliases is None:
                # get_account_info leaves the aliases out; the list row carries them
                rows = (await self._admin_api.get_account_list(
                    target_customer, get_total=False, id=account.get("id")
                )).get("account_list") or []
                aliases = rows[0].get("alias_list") or [] if rows else []
            own = {str(account.get("id") or "").replace("+", "")}
            own |= {str(alias.get("id") or "").replace("+", "") for alias in aliases}
            return bool((own - {""}) & numbers)

        if mode == PortaSwitchContactsSelectingMode.EXTENSIONS:
            allowed_types = {t.value for t in self._portaswitch_settings.CONTACTS_SELECTING_EXTENSION_TYPES}
            extensions = (await self._admin_api.get_extensions_list(
                main_i_customer, get_main_office_extensions=is_hierarchy
            ))["extensions_list"]
            return any(ext.get("i_account") == target and ext.get("type") in allowed_types for ext in extensions)

        # ACCOUNTS, as retrieve_contacts filters the account list
        if account.get("status") == "blocked" or account.get("blocked") in ("Y", 1, True):
            return False
        if PortaSwitchDualVersionSystem(account.get("dual_version_system")) == PortaSwitchDualVersionSystem.SOURCE:
            return False
        if not self._portaswitch_settings.CONTACTS_SKIP_WITHOUT_EXTENSION or account.get("extension_id"):
            return True
        if not is_hierarchy:
            return False
        extensions = (await self._admin_api.get_extensions_list(
            main_i_customer, get_main_office_extensions=True
        ))["extensions_list"]
        return any(ext.get("i_account") == target for ext in extensions)

    async def _listed_entry_numbers(self, access_token: str, mode) -> set[str]:
        """The numbers of the user's own phonebook or phone directory entries."""
        numbers: set[str] = set()
        if mode == PortaSwitchContactsSelectingMode.PHONEBOOK:
            page, batch = 1, 1000
            while True:
                rows = (await self._account_api.get_phonebook_list(access_token, page, batch)).get(
                    "phonebook_rec_list", [])
                numbers |= {str(r.get("phone_number") or "").replace("+", "") for r in rows}
                if len(rows) < batch:
                    break
                page += 1
        else:
            directories = (await self._account_api.get_phone_directory_list(access_token, 1, 100))[
                "phone_directory_list"]
            for directory in directories:
                info = (await self._account_api.get_phone_directory_info(
                    access_token, directory["i_ua_config_directory"], 1, 10_000
                ))["phone_directory_info"]
                numbers |= {str(r.get("office_number") or "").replace("+", "") for r in info["directory_records"]}
        return numbers - {""}

    def _call_history_range(
            self, time_from: datetime | None, time_to: datetime | None, time_floor: datetime | None = None
    ) -> tuple[datetime, datetime]:
        """Resolves the call history date range that is sent to PortaBilling.

        `get_xdr_list` requires both `from_date` and `to_date` (they are optional only
        alongside an `h323_conf_id`, which does not apply to a history list), so a range
        always has to be supplied. The adapter used to supply 1970-01-01 .. 9000-01-01,
        which is every CDR partition the switch has - see WT-1932 and
        CALL_HISTORY_DEFAULT_WINDOW_HOURS.

        Only the bounds the client left out are filled in. A range the client asked for
        explicitly is never narrowed, because narrowing it would silently hide records
        the user went looking for; the window is how far back we look when nobody said,
        not a limit on how far back we can look.

        Both bounds are returned as naive UTC. PortaBilling's API "expects to receive
        datetimes in the UTC time zone (unless the method description explicitly mentions
        otherwise)", and `get_xdr_list`'s description mentions nothing of the sort - an
        account's `time_zone_name` governs how its self-care interface displays a time,
        not how the API reads one. Naive is also what `get_xdr_list` sends: it formats
        with `strftime`, which drops an aware datetime's offset and would put its wall
        clock on the wire unshifted. On top of that Core hands us aware datetimes (its
        OpenAPI `date-time` cast) while our own defaults are naive, and mixing the two
        raises TypeError on the first comparison - which nothing here would turn into
        anything but a 500.

        `time_floor` is applied last, after the window, so it can only narrow the range: it
        is the moment the user cleared their history (WT-2154), and taking it for `time_from`
        would widen the default window back to everything since then. It is rounded up to
        the second, the precision PortaBilling is sent, so a call of the second the history
        was cleared in stays cleared.

        Parameters:
            time_from (datetime | None): Start of the range as the client asked for it.
            time_to (datetime | None): End of the range as the client asked for it.
            time_floor (datetime | None): Nothing earlier than this may be returned.

        Returns:
            tuple[datetime, datetime]: The naive-UTC range to filter the CDRs by.
        """
        window_hours = self._portaswitch_settings.CALL_HISTORY_DEFAULT_WINDOW_HOURS

        time_from = self._as_naive_utc(time_from)
        time_to = self._as_naive_utc(time_to)

        if time_to is None:
            # With the window switched off the pair has to stay exactly what it was
            # before WT-1932, upper bound included, or "0 restores the old behaviour"
            # would quietly stop being true.
            time_to = datetime.now(UTC).replace(tzinfo=None) if window_hours else CALL_HISTORY_MAX_DATE

        if time_from is None:
            time_from = self._call_history_window_start(time_to, window_hours)

        time_floor = self._as_naive_utc(time_floor)
        if time_floor is not None:
            if time_floor.microsecond and time_floor < datetime.max.replace(microsecond=0):
                time_floor = time_floor.replace(microsecond=0) + timedelta(seconds=1)
            time_from = max(time_from, time_floor)

        return time_from, time_to

    @staticmethod
    def _call_history_window_start(time_to: datetime, window_hours: int) -> datetime:
        """Returns the start of the default window ending at `time_to`.

        Subtracting from a datetime raises OverflowError near the type's edges, and
        `time_to` can come straight off the query string, so a `time_to` in year 1 would
        otherwise reach the client as a bare 500. The range is empty either way in that
        case, so clamping to the floor loses nothing.

        Parameters:
            time_to (datetime): End of the range, already resolved.
            window_hours (int): The configured window; 0 means no window at all.

        Returns:
            datetime: The lower bound to filter the CDRs by.
        """
        if not window_hours:
            return CALL_HISTORY_MIN_DATE

        window = timedelta(hours=window_hours)
        if time_to - CALL_HISTORY_MIN_DATE <= window:
            return CALL_HISTORY_MIN_DATE

        return time_to - window

    @staticmethod
    def _as_naive_utc(value: datetime | None) -> datetime | None:
        """Converts an aware datetime to naive UTC, leaving a naive one alone.

        Parameters:
            value (datetime | None): The datetime to normalise.

        Returns:
            datetime | None: The same moment expressed as a naive UTC datetime.
        """
        if value is None or value.tzinfo is None:
            return value

        try:
            return value.astimezone(UTC).replace(tzinfo=None)
        except OverflowError:
            # A bound at the very edge of the datetime type cannot be shifted by its
            # own offset. The client asked for something outside any range the switch
            # holds, so its wall clock is as close as we can get without raising.
            return value.replace(tzinfo=None)

    async def retrieve_calls(
            self,
            session: SessionInfo,
            user: UserInfo,
            page: Optional[int] = 1,
            items_per_page: Optional[int] = 100,
            time_from: datetime | None = None,
            time_to: datetime | None = None,
            time_floor: datetime | None = None,
    ) -> tuple[list[CDRInfo], int]:
        """Returns the CDR history of the logged-in PortaSwitch account.

        Parameters:
            session (SessionInfo): The session of the PortaSwitch account.
            user (UserInfo): The information about the PortaSwitch account.
            page (int): The page number of the CDR history to return.
            items_per_page (int): The number of items per page.
            time_from (datetime | None): Start of the time range filter. When omitted it
                defaults to CALL_HISTORY_DEFAULT_WINDOW_HOURS before the end of the range.
            time_to (datetime | None): End of the time range filter. Defaults to now.
            time_floor (datetime | None): Lower bound applied after the default window, so
                it only ever narrows the range (WT-2154).

        Returns:
            tuple[list[CDRInfo], int]: A tuple containing the list of CDR records and the total
                count of records available (without pagination).

        Raises:
            WebTritErrorException: If the user is not found or the session is invalid.
        """
        try:
            time_from, time_to = self._call_history_range(time_from, time_to, time_floor)
            if time_floor is not None and time_from >= time_to:
                # Cleared up to the end of the range: nothing the switch could return.
                return [], 0

            access_token = safely_extract_scalar_value(session.access_token)
            # The page plus CALL_HISTORY_PAIR_MARGIN rows on each side, which only serve
            # to find the incoming leg of a voicemail leg on the page (WT-2281).
            offset = items_per_page * (page - 1)
            before = min(CALL_HISTORY_PAIR_MARGIN, offset)
            result: dict = await self._account_api.get_xdr_list(
                access_token=access_token,
                page=page,
                items_per_page=items_per_page,
                time_from=time_from,
                time_to=time_to,
                offset=offset - before,
                limit=before + items_per_page + CALL_HISTORY_PAIR_MARGIN,
            )
            window = result["xdr_list"]
            xdr_list = window[before:before + items_per_page]

            recorded_xdrs = (
                await self._recorded_xdrs(access_token, xdr_list)
                if await self._recordings_by_registry()
                else None
            )
            # total stays the switch's count: lowering it by the rows hidden on this page
            # would leave the last page out of a client's page count.
            return [
                Serializer.get_cdr_info(cdr, recorded_xdrs=recorded_xdrs)
                for cdr in Serializer.drop_own_number_forwards(xdr_list, window)
            ], result["total"]

        except WebTritErrorException as error:
            fault_code = extract_fault_code(error)
            if fault_code in ("Client.Session.check_auth.failed_to_process_access_token",):
                raise access_token_expired_error()

            raise error

    async def retrieve_call_recording(self, session: SessionInfo, call_recording: CallRecordingId) -> tuple[str, AsyncIterator]:
        """Returns the binary representation of a recorded call.

        Parameters:
            session (SessionInfo): The session of the PortaSwitch account.
            call_recording (CallRecordingId): The identifier of the call recording record.

        Returns:
            tuple[str, Iterator]: A tuple containing the content-type and an iterator over the
                raw bytes of the recording.

        Raises:
            WebTritErrorException: If the recording is not found or the ID is invalid.
        """
        recording_id = safely_extract_scalar_value(call_recording)
        # The id carries both billing keys since WT-1963; the download needs the i_xdr
        # half of it. An id minted before that is the bare i_xdr and passes through.
        try:
            i_xdr, _ = Serializer.parse_recording_id(recording_id)
        except ValueError:
            raise invalid_recording_id_error(recording_id)

        try:
            return await self._account_api.get_call_recording(
                access_token=safely_extract_scalar_value(session.access_token), recording_id=i_xdr
            )

        except WebTritErrorException as error:
            fault_code = extract_fault_code(error)
            if fault_code in ("Client.Session.check_auth.failed_to_process_access_token",):
                raise access_token_expired_error()
            if fault_code in ("Server.CDR.xdr_not_found", "Server.CDR.invalid_call_recording_id",):
                raise not_found_recording_error(recording_id)
            # The id names a call of another account, e.g. one user's recording_id
            # sent with another user's token.
            if fault_code in ("Server.CDR.forbidden_account_access",):
                raise forbidden_recording_error(recording_id)

            raise error

    async def retrieve_call_transcription(
        self,
        session: SessionInfo,
        call_recording: CallRecordingId,
        format: Optional[str] = None,
        check_only: bool = False,
    ) -> Union[dict, tuple[str, AsyncIterator]]:
        """Returns the transcription of a recorded call.

        Parameters:
            session (SessionInfo): The session of the PortaSwitch account.
            call_recording (CallRecordingId): The identifier of the call recording,
                as GET /user/history handed it out.
            format (Optional[str]): "json" for the structured transcription,
                "text" for the transcribed text only.
            check_only (bool): Only report whether a transcription exists.

        Returns:
            dict|tuple[str, AsyncIterator]: PortaBilling's answer as it came - the
                parsed JSON, or (content-type, iterator over the raw bytes).

        Raises:
            WebTritErrorException: If the id is not one this adapter minted, carries
                no transcription key, or names a recording PortaBilling cannot find.
        """
        recording_id = safely_extract_scalar_value(call_recording)
        try:
            _, call_recording_id = Serializer.parse_recording_id(recording_id)
        except ValueError:
            raise invalid_recording_id_error(recording_id)

        # An id minted before WT-1963 carries the i_xdr alone, and no PortaBilling
        # method turns that into a call_recording_id. Re-reading the call history
        # yields an id that has one.
        if not call_recording_id:
            raise not_found_transcription_error(recording_id)

        try:
            return await self._account_api.get_call_transcription(
                call_recording_id=call_recording_id,
                access_token=safely_extract_scalar_value(session.access_token),
                format=format,
                check_only=check_only,
            )

        except WebTritErrorException as error:
            fault_code = extract_fault_code(error)
            if fault_code in ("Client.Session.check_auth.failed_to_process_access_token",):
                raise access_token_expired_error()
            # The two faults get_call_recording answers with, plus the one this method
            # has of its own: a call that is recorded but not transcribed - because the
            # service was off when it happened, or because the transcript is still
            # being produced - is a 404, not a server error.
            if fault_code in (
                "Server.CDR.xdr_not_found",
                "Server.CDR.invalid_call_recording_id",
                "Server.CDR.transcription_not_found",
            ):
                raise not_found_transcription_error(recording_id)
            # Another account's call: a 403, so a client polling for the transcript
            # stops instead of waiting for one it will never be given.
            if fault_code in ("Server.CDR.forbidden_account_access",):
                raise forbidden_recording_error(recording_id)

            raise error

    async def issue_recording_link(
        self, session: SessionInfo, call_recording: CallRecordingId, ttl: Optional[int] = None
    ) -> tuple[str, bool]:
        """Returns a link_id that opens the recording, and its transcript, with no session (WT-1993),
        and whether the transcript is reachable through it.

        The link is served with the admin token, which can read any account's calls, so
        it is issued only for the caller's own: each half of the recording_id is first
        requested with the caller's own token, and PortaBilling refuses another
        account's call. The recording exists by now - the call history shows a
        recording_id only for a call that has one - while the transcript may still be
        on its way, and the link starts serving it once it is ready.

        Raises:
            WebTritErrorException: 403 for another account's call, 404 for a recording
                PortaBilling cannot find, 501 without SECRET_KEY_BASE.
        """
        if self._recording_link_signer is None:
            raise recording_links_not_configured_error()

        recording_id = safely_extract_scalar_value(call_recording)
        try:
            i_xdr, call_recording_id = Serializer.parse_recording_id(recording_id)
        except ValueError:
            raise invalid_recording_id_error(recording_id)

        await self._discard(await self.retrieve_call_recording(session, call_recording))

        if call_recording_id and Capabilities.transcription in self.get_capabilities():
            call_recording_id = await self._own_call_recording_id(session, recording_id, call_recording_id)
        else:
            call_recording_id = None

        link_id = self._recording_link_signer.sign(int(i_xdr), call_recording_id, ttl)
        return link_id, call_recording_id is not None

    async def _own_call_recording_id(
        self, session: SessionInfo, recording_id: str, call_recording_id: str
    ) -> Optional[str]:
        """The transcript key, if it may go into a link; None if it may not.

        Checked on its own, because nothing ties it to the i_xdr checked before it: the
        id can glue the caller's own xDR to another call's key. Only the two answers that
        speak about this very transcript keep it - there is one, or there is none yet -
        and only "forbidden" is an error; any other not-found drops the key, leaving a
        link to the audio alone.
        """
        try:
            await self._discard(
                await self._account_api.get_call_transcription(
                    call_recording_id=call_recording_id,
                    access_token=safely_extract_scalar_value(session.access_token),
                    check_only=True,
                )
            )
            return call_recording_id
        except WebTritErrorException as error:
            fault_code = extract_fault_code(error)
            if fault_code in ("Client.Session.check_auth.failed_to_process_access_token",):
                raise access_token_expired_error()
            if fault_code in ("Server.CDR.forbidden_account_access",):
                raise forbidden_recording_error(recording_id)
            if fault_code in ("Server.CDR.transcription_not_found",):
                return call_recording_id
            if fault_code in ("Server.CDR.xdr_not_found", "Server.CDR.invalid_call_recording_id"):
                return None
            raise

    async def retrieve_linked_call_recording(self, link_id: str) -> tuple[str, AsyncIterator]:
        """Returns the recording behind a public link, fetched with the admin token (WT-1993)."""
        link = self._verify_recording_link(link_id)

        try:
            result = await self._admin_api.get_call_recording(link.i_xdr)
        except WebTritErrorException as error:
            if extract_fault_code(error) in ("Server.CDR.xdr_not_found", "Server.CDR.invalid_call_recording_id"):
                raise not_found_recording_link_error()
            raise

        if not isinstance(result, tuple):
            raise not_found_recording_link_error()
        return result

    async def retrieve_linked_call_transcription(
        self, link_id: str, format: Optional[str] = None, check_only: bool = False
    ) -> Union[dict, tuple[str, AsyncIterator]]:
        """Returns the transcript behind a public link, fetched with the admin token (WT-1993)."""
        link = self._verify_recording_link(link_id)
        # The link is good, the transcript is what is missing - not yet produced, or
        # never will be - and a CRM polling for it has to tell that from a dead link.
        if not link.call_recording_id:
            raise not_found_linked_transcription_error()

        try:
            return await self._admin_api.get_call_transcription(link.call_recording_id, format, check_only)
        except WebTritErrorException as error:
            fault_code = extract_fault_code(error)
            if fault_code in ("Server.CDR.xdr_not_found",):
                raise not_found_recording_link_error()
            if fault_code in ("Server.CDR.invalid_call_recording_id", "Server.CDR.transcription_not_found"):
                raise not_found_linked_transcription_error()
            raise

    def _verify_recording_link(self, link_id: str):
        if self._recording_link_signer is None:
            raise recording_links_not_configured_error()
        try:
            return self._recording_link_signer.verify(link_id)
        except RecordingLinkInvalid:
            raise not_found_recording_link_error()
        except RecordingLinkExpired:
            raise expired_recording_link_error()

    @staticmethod
    async def _discard(result) -> None:
        """Releases a streamed answer nobody is going to read."""
        if isinstance(result, tuple):
            iterator = result[1]
            # Started first: closing a generator that never ran skips its finally,
            # which is what releases the connection.
            try:
                await iterator.__anext__()
            except StopAsyncIteration:
                return
            await iterator.aclose()

    async def retrieve_voicemails(
        self,
        session: SessionInfo,
        user: UserInfo,
        from_date: Optional[str] = None,
        to_date: Optional[str] = None,
    ) -> UserVoicemailsResponse:
        """Returns the user's voicemail messages.

        Parameters:
            session (SessionInfo): The session of the PortaSwitch account.
            user (UserInfo): The information about the PortaSwitch account.
            from_date (Optional[str]): Return messages delivered on or after this date ("YYYY-MM-DD").
            to_date (Optional[str]): Return messages delivered before this date ("YYYY-MM-DD").

        Returns:
            UserVoicemailsResponse: Structure containing voicemail messages and a new message flag.

        Raises:
            WebTritErrorException: If the user is not found or the session is invalid.
        """
        try:
            mailbox_messages = await self._account_api.get_mailbox_messages(
                safely_extract_scalar_value(session.access_token),
                from_date=from_date,
                to_date=to_date,
            )
            voicemail_messages = [Serializer.get_voicemail_message(message) for message in mailbox_messages]

            return UserVoicemailsResponse(
                messages=voicemail_messages, has_new_messages=any(not message.seen for message in voicemail_messages)
            )

        except WebTritErrorException as error:
            fault_code = extract_fault_code(error)
            if fault_code in ("Client.Session.check_auth.failed_to_process_access_token",):
                raise access_token_expired_error()
            elif fault_code in ("Server.Account.unified_messaging_disabled",):
                raise voicemail_not_configured()

            raise error

    async def retrieve_voicemail_message_details(
            self, session: SessionInfo, user: UserInfo, message_id: str
    ) -> VoicemailMessageDetails:
        """Returns detailed information about a specific voicemail message.

        Parameters:
            session (SessionInfo): The session of the PortaSwitch account.
            user (UserInfo): The information about the PortaSwitch account.
            message_id (str): The unique ID of the voicemail message.

        Returns:
            VoicemailMessageDetails: Detailed information about the voicemail message.

        Raises:
            WebTritErrorException: If the user is not found or the session is invalid.
        """
        return await self._read_voicemail_message_details(session, message_id)

    async def _read_voicemail_message_details(self, session: SessionInfo, message_id: str) -> VoicemailMessageDetails:
        try:
            message_details = await self._account_api.get_mailbox_message_details(
                safely_extract_scalar_value(session.access_token), message_id
            )

        except WebTritErrorException as error:
            fault_code = extract_fault_code(error)
            if fault_code in ("Client.Session.check_auth.failed_to_process_access_token",):
                raise access_token_expired_error()
            elif fault_code in ("Server.Account.unified_messaging_disabled",):
                raise voicemail_not_configured()

            raise error

        # A message deleted outside WebTrit - over the IVR, say - while the client's list
        # is still stale is not reported as missing: PortaBilling answers 200 describing
        # another message of the mailbox (WT-1992). Checked outside the `except` above on
        # purpose - extract_fault_code re-raises anything carrying no fault trace, so a
        # 404 raised inside it would pass through only by accident.
        if not Serializer.is_voicemail_message_details_for(message_details, message_id):
            logging.warning(
                f"PortaSwitch returned no usable details for the voicemail message {message_id} "
                f"(the answer describes message {message_details.get('message_uid')}); "
                f"reporting the message as not found"
            )
            raise not_found_voicemail_message_error(message_id)

        return Serializer.get_voicemail_message_details(message_details)

    async def retrieve_voicemail_message_attachment(
            self, session: SessionInfo, message_id: str, file_format: str
    ) -> tuple[str, AsyncIterator]:
        """
        Retrieve the binary attachment of a voicemail message.

        Parameters:
            session (SessionInfo): The session object for the PortaSwitch account.
            message_id (str): The unique identifier of the voicemail message.
            file_format (str): 'wav', 'mp3' or 'au' for a voice message; 'pdf', 'tiff' ('tif') or 'png'
                for a fax. None returns a voice message as 'wav' and a fax as its own document.

        Returns:
            tuple[str, Iterator]: A tuple containing the content-type and an iterator over the raw bytes of the attachment.

        Raises:
            WebTritErrorException: 422 unsupported_file_format for a format the message does not have,
                an audio format for a fax included.
        """

        file_format = file_format and file_format.lower()
        is_audio_format = bool(file_format) and PortaSwitchMailboxMessageAttachmentFormat.has_value(file_format)
        if file_format and not is_audio_format and file_format not in PORTASWITCH_FAX_ATTACHMENT_FORMATS:
            raise unsupported_file_format_error()

        if is_audio_format:
            attachment = await self._fetch_voicemail_message_attachment(session, message_id, file_format)
            # PortaBilling ignores `format` for a fax fetched without a file name and
            # answers with a ZIP of all its files; nothing else comes back as a ZIP.
            if self._is_zip(attachment):
                await self._discard(attachment)
                raise unsupported_file_format_error()
            return attachment

        # A fax format, or none: only the details tell a fax from a voice message, and
        # name the fax file to ask for (WT-2227).
        details = await self._read_voicemail_message_details(session, message_id)
        if details.type != VoicemailMessageType.FAX:
            if file_format:
                raise unsupported_file_format_error()
            return await self._fetch_voicemail_message_attachment(
                session, message_id, PortaSwitchMailboxMessageAttachmentFormat.WAV.value
            )

        fax_files = [
            attachment for attachment in details.attachments
            if f"{attachment.type}/{attachment.subtype}" in PORTASWITCH_FAX_MIME_TYPES
        ]
        if file_format:
            wanted = PORTASWITCH_FAX_ATTACHMENT_FORMATS[file_format]
            fax_files = [
                attachment for attachment in fax_files if f"{attachment.type}/{attachment.subtype}" in wanted
            ]
            if not fax_files:
                raise unsupported_file_format_error()

        # One file is the fax document. A fax filed as one file per page has no single
        # document to return, and the adapter cannot merge pages, so it keeps the ZIP
        # PortaBilling builds of them all rather than serve page one as the whole fax.
        file_name = fax_files[0].filename if len(fax_files) == 1 else None
        return await self._fetch_voicemail_message_attachment(
            session, message_id, PortaSwitchMailboxMessageAttachmentFormat.WAV.value, file_name
        )

    async def _fetch_voicemail_message_attachment(
        self, session: SessionInfo, message_id: str, file_format: str, file_name: Optional[str] = None
    ) -> tuple[str, AsyncIterator]:
        try:
            attachment = await self._account_api.get_mailbox_message_attachment(
                safely_extract_scalar_value(session.access_token), message_id, file_format, file_name
            )

        except WebTritErrorException as error:
            fault_code = extract_fault_code(error)
            if fault_code in ("Client.Session.check_auth.failed_to_process_access_token",):
                raise access_token_expired_error()
            elif fault_code in ("Server.Account.unified_messaging_disabled",):
                raise voicemail_not_configured()

            raise error

        # For a message deleted outside WebTrit PortaBilling answers this call with a JSON
        # body instead of the media file, and decode_response hands a JSON body back as a
        # dict - which the route then unpacks as a (content_type, iterator) pair and fails
        # on (WT-1992). The message is simply not in the mailbox any more. A fax file
        # asked for by a name PortaBilling cannot match answers the same way.
        if not isinstance(attachment, tuple):
            logging.warning(
                f"PortaSwitch returned no attachment for the voicemail message {message_id} "
                f"but a {type(attachment).__name__} with the keys "
                f"{sorted(attachment) if isinstance(attachment, dict) else 'n/a'}; "
                f"reporting the message as not found"
            )
            raise not_found_voicemail_message_error(message_id)

        return attachment

    @staticmethod
    def _is_zip(attachment: tuple) -> bool:
        content_type = attachment[0] or ""
        return content_type.split(";")[0].strip().lower() == "application/zip"

    async def patch_voicemail_message(
            self, session: SessionInfo, message_id: str, body: UserVoicemailMessagePatch
    ) -> UserVoicemailMessagePatch:
        """Update attributes for a user's voicemail message.

        Only the attributes present in the request are applied. `seen` and `saved` are
        the IMAP \\Seen and \\Flagged flags on the mailbox message, and each is set or
        cleared with its own PortaBilling call, so an omitted attribute must be skipped
        rather than sent as false - a patch that only saves a message must not also mark
        it unseen (WT-1878).

        Parameters:
            session (SessionInfo): The session of the PortaSwitch account.
            message_id (str): The unique ID of the voicemail message.
            body (UserVoicemailMessagePatch): Attributes to update (`seen`, `saved`).

        Returns:
            UserVoicemailMessagePatch: The attributes that were changed, and only those.

        Raises:
            WebTritErrorException: If the user is not found or the session is invalid.
        """
        # `seen=False` is a request to clear the flag, while an absent `seen` is a
        # request to leave it as it is - so presence decides, not truthiness.
        # exclude_none as well as exclude_unset: an explicit null is "not specified"
        # too. Clients that serialise unset optionals as null are common, and reading
        # such a null as false would silently destroy the flag it did not mention.
        requested = body.model_dump(exclude_unset=True, exclude_none=True)

        try:
            for attribute, flag in self.VOICEMAIL_PATCH_FLAGS.items():
                if attribute not in requested:
                    continue

                await self._account_api.set_mailbox_message_flag(
                    safely_extract_scalar_value(session.access_token),
                    message_id,
                    flag,
                    PortaSwitchMailboxMessageFlagAction.SET if requested[attribute]
                    else PortaSwitchMailboxMessageFlagAction.UNSET,
                )

            return UserVoicemailMessagePatch(**requested)

        except WebTritErrorException as error:
            fault_code = extract_fault_code(error)
            if fault_code in ("Client.Session.check_auth.failed_to_process_access_token",):
                raise access_token_expired_error()
            elif fault_code in ("Server.Account.unified_messaging_disabled",):
                raise voicemail_not_configured()

            raise error

    async def delete_voicemail_message(self, session: SessionInfo, message_id: str) -> None:
        """Delete an existing voicemail message.

        Parameters:
            session (SessionInfo): The session of the PortaSwitch account.
            message_id (str): The unique ID of the voicemail message.

        Raises:
            WebTritErrorException: If the user is not found or the session is invalid.
        """
        try:
            await self._account_api.delete_mailbox_message(safely_extract_scalar_value(session.access_token), message_id)

        except WebTritErrorException as error:
            fault_code = extract_fault_code(error)
            if fault_code in ("Client.Session.check_auth.failed_to_process_access_token",):
                raise access_token_expired_error()
            elif fault_code in ("Server.Account.unified_messaging_disabled",):
                raise voicemail_not_configured()

            raise error

    def create_user_event(self, user: UserInfo, timestamp: datetime, group: UserEventGroup, type: UserEventType,
                          data: Optional[dict] = None) -> None:
        """Create a user event (not implemented for PortaSwitch adapter).

        Parameters:
            user (UserInfo): The user information.
            timestamp (datetime): The timestamp of the event.
            group (UserEventGroup): The event group.
            type (UserEventType): The event type.
            data (Optional[dict]): Additional event data.

        Raises:
            NotImplementedError: This method is not implemented for PortaSwitch.
        """
        raise NotImplementedError()

    def create_new_user(self, user_data, tenant_id: str = None):
        """Create a new user as part of the sign-up process (not implemented).

        Parameters:
            user_data: The user data for account creation.
            tenant_id (str | None): The tenant identifier.

        Raises:
            NotImplementedError: This method is not implemented for PortaSwitch.
        """
        raise NotImplementedError()

    async def signup(self, user_data, tenant_id: str = None) -> SessionResponse:
        """Complete the sign-up process using existing PortaSwitch access tokens.

        Parameters:
            user_data: User data containing access_token and refresh_token from PortaSwitch.
            tenant_id (str | None): The tenant identifier (unused).

        Returns:
            SessionInfo: Session information including user ID and tokens.

        Raises:
            WebTritErrorException: If required tokens are missing or invalid, or user is not found.
        """
        user_data = user_data.model_dump()
        access_token = user_data.get("access_token")
        refresh_token = user_data.get("refresh_token")

        if not access_token or not refresh_token:
            raise missing_tokens_error()

        try:
            account_info = (await self._account_api.get_account_info(access_token=access_token))["account_info"]
            device_limits = await self._read_device_limits(account_info)

            return SessionResponse(
                user_id=UserId(str(account_info["i_account"])),
                access_token=AccessToken(access_token),
                refresh_token=refresh_token,
                expires_in=AccountAPI.access_token_expires_in(access_token),
                **device_limits,
            )
        except WebTritErrorException as error:
            if extract_fault_code(error) == "Client.Session.check_auth.failed_to_process_access_token":
                raise access_token_expired_error()

            raise error

    def delete_user(self, user: UserInfo):
        # Session invalidation is handled by close_session in the controller;
        # PortaSwitch accounts cannot be deleted via the Adapter.
        pass

    # region call center - "My Queues" (WT-1881)

    @staticmethod
    def _call_center_error(error: WebTritErrorException) -> WebTritErrorException:
        """Maps a PortaSwitch fault raised by a call center call to a domain error.

        Errors raised by the adapter itself (the membership 404, the read-only guard)
        carry no PortaSwitch fault and are passed through untouched.
        """
        try:
            fault_code = extract_fault_code(error)
        except WebTritErrorException:
            return error

        return access_token_expired_error() if fault_code in EXPIRED_TOKEN_FAULTS else error

    async def _load_account_context(self, session: SessionInfo) -> dict:
        """Returns the account_info of the session owner (i_account, i_customer, id)."""
        access_token = safely_extract_scalar_value(session.access_token)
        return (await self._account_api.get_account_info(access_token=access_token))["account_info"]

    async def _load_agent_queues(self, account_info: dict) -> List[dict]:
        """Returns the hunt groups that have a call queue and include this agent.

        Read through the admin realm on purpose: the account realm returns only the
        caller's own membership row and strips account_id/id/name from it, so the
        per-queue agent counters cannot be built there (WT-1881).
        """
        agent_account_id = account_info["id"]
        return [
            huntgroup for huntgroup in await self._read_huntgroups(account_info["i_customer"])
            if Serializer.is_call_queue(huntgroup)
            and Serializer.is_huntgroup_member(huntgroup, agent_account_id)
        ]

    async def _read_huntgroups(self, i_customer: int) -> List[dict]:
        """Reads every hunt group of a customer, one page at a time."""
        huntgroups: List[dict] = []
        offset = 0

        for _ in range(HUNTGROUP_MAX_PAGES):
            response = await self._admin_api.get_huntgroup_list(
                i_customer, limit=HUNTGROUP_PAGE_LIMIT, offset=offset
            )
            page = response.get("huntgroup_list") or []
            huntgroups.extend(page)

            total = response.get("total")
            if len(page) < HUNTGROUP_PAGE_LIMIT:
                break
            if total is not None and len(huntgroups) >= int(total):
                break

            offset += HUNTGROUP_PAGE_LIMIT
        else:
            logging.warning(
                f"Stopped paging hunt groups for i_customer={i_customer} after "
                f"{HUNTGROUP_MAX_PAGES} pages; the queue list may be incomplete"
            )

        return huntgroups

    async def _fetch_callers_waiting(self, i_customer: int) -> Optional[Dict[str, int]]:
        """Returns hunt group number -> callers waiting, or None when unavailable.

        None and an empty dict mean different things: None is "we do not know" (Call
        Control unreachable, or the call state subscription was only just created and
        has not caught up), and surfaces as a null in the API; an empty dict means the
        switch answered and nobody is queued.
        """
        cached = self._cached_callers_waiting(i_customer)
        if cached is not _COUNTERS_CACHE_MISS:
            return cached

        # When a shift starts and every agent opens the screen at once, only the first
        # request reaches the switch; the rest wait here and read what it cached.
        async with self._counters_lock(i_customer):
            cached = self._cached_callers_waiting(i_customer)
            if cached is not _COUNTERS_CACHE_MISS:
                return cached

            waiting = await self._read_callers_waiting(i_customer)
            # Failures are cached too: on an installation without Call Control access
            # every poll would otherwise cost two failing requests and a warning.
            self._store_callers_waiting(i_customer, waiting)
            return waiting

    async def _read_callers_waiting(self, i_customer: int) -> Optional[Dict[str, int]]:
        """One attempt at the live counters. None when the answer cannot be trusted."""
        try:
            calls_list, subscription_created = await self._get_sip_calls_list(i_customer)
        except WebTritErrorException as error:
            # A missing Call Control permission or an unreachable switch must not take
            # the whole queue list down - the counters are the optional part.
            logging.warning(f"Call queue counters unavailable for i_customer={i_customer}: {error}")
            return None

        if subscription_created:
            # PortaSIP tracks call state from the moment of subscription, so the first
            # read after (re)subscribing cannot see calls that were already queued.
            # Report "unknown" instead of a confident zero.
            return None

        return Serializer.count_callers_waiting(calls_list)

    def _cached_callers_waiting(self, i_customer: int):
        """Returns the cached counters, or _COUNTERS_CACHE_MISS when there are none."""
        entry = self._call_queue_counters_cache.get(i_customer)
        if entry and (time.monotonic() - entry[0]) < CALL_QUEUE_COUNTERS_TTL:
            return entry[1]

        return _COUNTERS_CACHE_MISS

    def _store_callers_waiting(self, i_customer: int, waiting: Optional[Dict[str, int]]) -> None:
        """Caches the counters (including a failed lookup) for the configured TTL."""
        cache = self._call_queue_counters_cache
        cache[i_customer] = (time.monotonic(), waiting)

        if len(cache) > CALL_QUEUE_COUNTERS_CACHE_MAX:
            stalest = sorted(cache, key=lambda key: cache[key][0])
            for key in stalest[:len(cache) - CALL_QUEUE_COUNTERS_CACHE_MAX]:
                cache.pop(key, None)

    def _counters_lock(self, i_customer: int) -> asyncio.Lock:
        """The single-flight lock for one customer's counters."""
        locks = self._call_queue_counters_locks
        lock = locks.get(i_customer)
        if lock is None:
            lock = locks[i_customer] = asyncio.Lock()
            if len(locks) > CALL_QUEUE_COUNTERS_CACHE_MAX:
                for key in [k for k, v in locks.items() if k != i_customer and not v.locked()]:
                    locks.pop(key, None)
        return lock

    async def _get_sip_calls_list(self, i_customer: int) -> tuple:
        """Reads the calls in progress, (re)creating the call state subscription if needed.

        Returns (calls_list, subscription_created). The subscription is bound to the admin
        API session, so it is lost whenever that session is re-established; recreate it on
        demand rather than at startup. A second failure is not retried - it propagates and
        the counters degrade to "unknown".
        """
        try:
            result = await self._admin_api.get_sip_calls_list(i_customer)
            return result.get("calls_list") or [], False
        except WebTritErrorException as error:
            if extract_fault_code(error) != CALL_CONTROL_NOT_SUBSCRIBED_FAULT:
                raise

        logging.info(f"Subscribing the admin session to call state notifications for {i_customer}")
        await self._admin_api.enable_api_notifications(i_customer)
        result = await self._admin_api.get_sip_calls_list(i_customer)
        return result.get("calls_list") or [], True

    def _build_queues(self, huntgroups: List[dict], agent_account_id: str,
                      waiting: Optional[Dict[str, int]]) -> List[CallQueue]:
        """Turns raw hunt groups into the API representation."""
        if waiting and huntgroups and not any(Serializer.call_queue_key(hg) in waiting for hg in huntgroups):
            # Both sides are stringified ints: the counters are keyed by the CallControl
            # queue_info.i_c_queue and looked up by assigned_callqueue.i_c_queue. If those
            # ever diverge, every queue would silently report 0 - say so instead.
            logging.warning(
                "Call queue counters match none of the agent's queues "
                f"(queued i_c_queue: {sorted(waiting)}, agent queues: "
                f"{[Serializer.call_queue_key(hg) for hg in huntgroups]})"
            )

        return [
            Serializer.get_call_queue(
                huntgroup,
                agent_account_id,
                None if waiting is None else waiting.get(Serializer.call_queue_key(huntgroup), 0),
            )
            for huntgroup in huntgroups
        ]

    async def retrieve_call_queues(self, session: SessionInfo, user: UserInfo) -> UserCallQueuesResponse:
        """Returns the call queues this agent is assigned to, with their live load.

        Parameters:
            session (SessionInfo): The session of the PortaSwitch account.
            user (UserInfo): The information about the PortaSwitch account.

        Returns:
            UserCallQueuesResponse: The agent's queues. Empty when the user is not a
                call center agent, which is how the clients decide to hide the screen.

        Raises:
            WebTritErrorException: If the session is invalid or PortaSwitch fails.
        """
        try:
            account_info = await self._load_account_context(session)
            huntgroups = await self._load_agent_queues(account_info)
            waiting = await self._fetch_callers_waiting(account_info["i_customer"])

            return UserCallQueuesResponse(
                items=self._build_queues(huntgroups, account_info["id"], waiting)
            )
        except WebTritErrorException as error:
            raise self._call_center_error(error)

    async def set_call_queue_login(self, session: SessionInfo, user: UserInfo,
                                   queue_id: str, logged_in: bool) -> CallQueue:
        """Logs the agent in to / out of a single call queue.

        Parameters:
            session (SessionInfo): The session of the PortaSwitch account.
            user (UserInfo): The information about the PortaSwitch account.
            queue_id (str): The hunt group number of the queue.
            logged_in (bool): True to log in, False to log out.

        Returns:
            CallQueue: The queue with its state after the change.

        Raises:
            WebTritErrorException: If the agent is not a member of that queue, the
                session is invalid, or PortaSwitch fails.
        """
        try:
            account_info = await self._load_account_context(session)
            huntgroups = await self._load_agent_queues(account_info)

            if not any(huntgroup["id"] == queue_id for huntgroup in huntgroups):
                # The subscription update runs under the admin session, which may touch any
                # hunt group, so membership has to be enforced here rather than by PortaSwitch.
                raise not_found_call_queue_error(queue_id)

            await self._update_subscription(account_info["i_account"], [queue_id], logged_in)

            huntgroups = await self._load_agent_queues(account_info)
            waiting = await self._fetch_callers_waiting(account_info["i_customer"])
            queues = self._build_queues(huntgroups, account_info["id"], waiting)

            queue = next((item for item in queues if item.id == queue_id), None)
            if queue is None:
                # The queue is gone from the agent's list right after the update. Report
                # it as such: a bare next() would raise StopIteration, which asyncio turns
                # into an opaque RuntimeError that no error handler here would recognise.
                logging.warning(f"Call queue {queue_id} disappeared right after updating its subscription")
                raise not_found_call_queue_error(queue_id)

            self._warn_on_unapplied_subscription([queue], logged_in)
            return queue
        except WebTritErrorException as error:
            raise self._call_center_error(error)

    async def set_all_call_queues_login(self, session: SessionInfo, user: UserInfo,
                                        logged_in: bool) -> UserCallQueuesResponse:
        """Logs the agent in to / out of every call queue they are assigned to.

        Parameters:
            session (SessionInfo): The session of the PortaSwitch account.
            user (UserInfo): The information about the PortaSwitch account.
            logged_in (bool): True to log in to all queues, False to log out of all.

        Returns:
            UserCallQueuesResponse: The agent's queues with their state after the change.

        Raises:
            WebTritErrorException: If the session is invalid or PortaSwitch fails.
        """
        try:
            account_info = await self._load_account_context(session)
            huntgroups = await self._load_agent_queues(account_info)

            queue_ids = [huntgroup["id"] for huntgroup in huntgroups]
            if queue_ids:
                # PortaSwitch accepts the whole list in one request, so this stays a
                # single switch call no matter how many queues the agent serves.
                await self._update_subscription(account_info["i_account"], queue_ids, logged_in)
                huntgroups = await self._load_agent_queues(account_info)

            waiting = await self._fetch_callers_waiting(account_info["i_customer"])
            queues = self._build_queues(huntgroups, account_info["id"], waiting)

            if queue_ids:
                self._warn_on_unapplied_subscription(queues, logged_in)

            return UserCallQueuesResponse(items=queues)
        except WebTritErrorException as error:
            raise self._call_center_error(error)

    @staticmethod
    def _warn_on_unapplied_subscription(queues: List[CallQueue], logged_in: bool) -> None:
        """Logs when the switch reported success but the state did not actually change.

        update_huntgroups_subscription answers {"success": 1} regardless, so a wrong
        request shape (hunt groups are addressed by their string id, not by i_c_group)
        would look like a silent no-op without this.
        """
        unapplied = [queue.id for queue in queues if queue.logged_in != logged_in]
        if unapplied:
            logging.warning(
                f"Hunt group subscription reported success but logged_in is still "
                f"{not logged_in} for {unapplied}"
            )

    async def _update_subscription(self, i_account: int, queue_ids: List[str], logged_in: bool) -> None:
        """Applies a hunt group subscription change for the agent."""
        await self._admin_api.update_huntgroups_subscription(
            i_account=i_account,
            subscribe=queue_ids if logged_in else None,
            unsubscribe=None if logged_in else queue_ids,
        )

    # endregion

    async def custom_method_public(
            self,
            method_name: str,
            data: CustomRequest,
            headers: Optional[Dict] = None,
            tenant_id: str = None,
            lang: str = None,
    ) -> CustomResponse:
        attr_name = method_name.replace("-", "_")
        if method := getattr(self, attr_name, None):
            logging.debug(f"Processing custom public method {method_name} with {sanitize_data(data)} request")

            result = method(data=data, lang=lang)
            # Handlers are dispatched dynamically and may be sync or async.
            return await result if isawaitable(result) else result
        else:
            raise method_not_found_error(method_name)

    async def custom_method_private(
            self,
            session: SessionInfo,
            user_id: str,
            method_name: str,
            data: CustomRequest,
            headers: Optional[Dict] = None,
            tenant_id: str = None,
            lang: str = None,
    ) -> CustomResponse:
        attr_name = f"_{method_name.replace('-', '_')}"
        if method := getattr(self, attr_name, None):
            logging.debug(f"Processing custom private method {method_name} from user {user_id} with {sanitize_data(data)} request")

            result = method(user_id=user_id, data=data, lang=lang)
            # Handlers are dispatched dynamically and may be sync or async.
            return await result if isawaitable(result) else result
        else:
            raise method_not_found_error(method_name)

    # region custom methods handlers

    async def _custom_pages(self, user_id: str, data: CustomRequest, lang: str = None) -> CustomResponse:
        _ = get_translation_func(lang)
        session_data = await self._emulate_account_login(user_id)

        pages = []
        if self._portaswitch_settings.SELF_CONFIG_PORTAL_URL:
            token = session_data['access_token']
            expires_at = datetime.now(UTC) + timedelta(seconds=session_data["expires_in"])

            pages.append(CustomPage(
                title=_("Self-config Portal"),
                url=f"{self._portaswitch_settings.SELF_CONFIG_PORTAL_URL}?token={token}",
                expires_at=expires_at,
                extra_data=dict(token=token, expires_at=expires_at)
            ))

        return CustomResponse(pages=pages)

    async def _external_page_access_token(self, user_id: str, data: CustomRequest, lang: str = None) -> CustomResponse:
        session_data = await self._emulate_account_login(user_id)

        return CustomResponse(
            access_token=AccessToken(session_data['access_token']),
            refresh_token=session_data['refresh_token'],
            expires_at=datetime.now(UTC) + timedelta(seconds=session_data["expires_in"])
        )

    # endregion

    async def _read_device_limits(self, account_info: dict) -> dict:
        """Read the device and session limits Core enforces for this account (WT-2005).

        The limits are PortaBilling custom fields of the account (an alias's master) and
        of its customer. An account field missing or blank falls back to the configured default;
        a customer field has no default and stays None. None means "no limit", and so does
        0, whether it comes from a field or from a default.

        A read that fails never blocks the sign-in: its fields count as unset, with a
        warning, while whatever the other read returned is still used.

        Parameters:
            account_info (dict): The account record the user signs in with. An alias row
                carries no custom fields of its own, so it is resolved to its master first;
                a beneficiary has its own and is read as is (WT-2209).

        Returns:
            dict: customer_id and the four limit fields, ready to spread into SessionInfo.
        """
        settings = self._portaswitch_settings
        i_customer = account_info.get("i_customer")
        account_limits, customer_limits = (None, None), (None, None)

        try:
            # A beneficiary keeps custom fields of its own; its i_master_account is its
            # sponsor, whose limits are not inherited (WT-2209).
            if not _is_beneficiary(account_info) and (master_id := account_info.get("i_master_account")):
                master_info = (await self._admin_api.get_account_info(i_account=master_id))["account_info"]
                i_customer = master_info["i_customer"]
                account_info = master_info
        except Exception as e:
            logging.warning(f"Device limits unavailable for i_account={account_info.get('i_account')}: "
                            f"cannot resolve its master account, using the defaults: {e}")
        else:
            account_read, customer_read = await asyncio.gather(
                self._cached_field_limits(
                    self._account_limits_cache, account_info["i_account"],
                    self._admin_api.get_account_custom_fields_values,
                ),
                self._cached_field_limits(
                    self._customer_limits_cache, i_customer,
                    self._admin_api.get_customer_custom_fields_values,
                ),
                return_exceptions=True,
            )
            if isinstance(account_read, Exception):
                logging.warning(f"Cannot read the custom fields of i_account={account_info['i_account']}, "
                                f"using the default device limits: {account_read}")
            else:
                account_limits = account_read
            if isinstance(customer_read, Exception):
                logging.warning(f"Cannot read the custom fields of i_customer={i_customer}, "
                                f"signing in without customer device limits: {customer_read}")
            else:
                customer_limits = customer_read

        account_max_devices, account_max_device_switches = account_limits
        customer_max_devices, customer_max_device_switches = customer_limits

        # 0 means "no limit", like an unset value - but an account's own 0 still wins over
        # the default, so the fallback is decided before 0 is turned into None.
        return dict(
            customer_id=str(i_customer) if i_customer is not None else None,
            account_max_devices=(
                account_max_devices if account_max_devices is not None else settings.DEFAULT_ACCOUNT_MAX_DEVICES
            ) or None,
            customer_max_devices=customer_max_devices or None,
            account_max_device_switches=(
                account_max_device_switches if account_max_device_switches is not None
                else settings.DEFAULT_ACCOUNT_MAX_DEVICE_SWITCHES
            ) or None,
            customer_max_device_switches=customer_max_device_switches or None,
        )

    async def _cached_field_limits(self, cache: dict, key: int, read: Callable) -> tuple:
        """Returns (max_devices, max_device_switches) parsed from one custom-fields read.

        Served from `cache` within DEVICE_LIMITS_CACHE_TTL. A failed read raises
        and is not cached, so the next sign-in tries again. Concurrent cold misses may
        each read the switch once; nothing awaits between the lookup and the store, so
        the cache itself stays consistent.
        """
        ttl = self._portaswitch_settings.DEVICE_LIMITS_CACHE_TTL
        if ttl:
            entry = cache.get(key)
            if entry and time.monotonic() - entry[0] < ttl:
                return entry[1]

        values = self._custom_field_values(await read(key))
        limits = (
            self._parse_device_limit(values, MAX_DEVICES_CUSTOM_FIELD),
            self._parse_device_limit(values, MAX_DEVICE_SWITCHES_CUSTOM_FIELD),
        )

        if ttl:
            # Re-inserting keeps the dict in store order, so the first key is the stalest.
            cache.pop(key, None)
            cache[key] = (time.monotonic(), limits)
            while len(cache) > DEVICE_LIMITS_CACHE_MAX:
                cache.pop(next(iter(cache)))
        return limits

    async def _read_crm(self, account_info: dict) -> Optional[Crm]:
        """The CRM of the account's company, from a customer custom field (WT-2109).

        A branch office whose field is blank takes its main office's address. The answer is
        reused for CRM_HOST_CACHE_TTL. None means the adapter cannot tell - the lookup is
        switched off, or the read failed with nothing cached - and Core keeps what it knew;
        a failed read serves the last answer for the company, however old, and is not tried
        again for CRM_HOST_RETRY_AFTER.
        """
        field = (self._portaswitch_settings.CRM_HOST_CUSTOM_FIELD or "").strip()
        if not field or account_info.get("i_customer") is None:
            return None

        i_customer = int(account_info["i_customer"])
        try:
            host = await self._crm_host_cache.get(
                i_customer,
                lambda: self._customer_crm_host(i_customer, field),
                CRM_HOST_CACHE_TTL,
                f"the CRM address of i_customer={i_customer}",
            )
        except StaleTtlCacheReadError:
            return None
        return Crm(host=host)

    async def retrieve_call_refusal_causes(
        self, session: SessionInfo, user: UserInfo
    ) -> UserCallRefusalCausesResponse:
        """Returns which SIP response code stands for which reason of refusing the
        account's outgoing call.

        PortaSIP answers every refusal with 403 unless the account's Voice calls service
        policy overrides the code per reason (`sip.response_code_overrides`), and what
        the operator entered there is what this reads.

        Parameters:
            session (SessionInfo): The session of the PortaSwitch account.
            user (UserInfo): The information about the PortaSwitch account.

        Returns:
            UserCallRefusalCausesResponse: One entry per code that means one cause.
                Empty when the account has no policy or the policy overrides nothing.

        Raises:
            WebTritErrorException: If the session is invalid, or PortaSwitch cannot be
                read and no earlier answer is known - an empty list would tell Core
                that there is no mapping, and Core would keep that.
        """
        # The account validate_session confirmed with PortaBilling: never the unsigned
        # i_account claim of the token, and no request of its own.
        i_account = int(safely_extract_scalar_value(session.user_id))

        # Each read is reused for its own setting, where 0 reads the switch on every
        # request. A failed read serves the last answer while it is at most
        # CALL_REFUSAL_CAUSES_MAX_STALE old; with none the request fails, because
        # "cannot tell" must not reach Core as "nothing is mapped".
        try:
            i_service_policy = await self._call_refusal_policy_cache.get(
                i_account,
                lambda: self._account_voice_service_policy(i_account),
                self._portaswitch_settings.CALL_REFUSAL_POLICY_CACHE_TTL,
                f"the service policy of i_account={i_account}",
            )
            if i_service_policy is None:
                return UserCallRefusalCausesResponse(items=[])

            items = await self._call_refusal_causes_cache.get(
                i_service_policy,
                lambda: self._service_policy_refusal_causes(i_service_policy),
                self._portaswitch_settings.CALL_REFUSAL_CAUSES_CACHE_TTL,
                f"the response codes of i_service_policy={i_service_policy}",
            )
        except StaleTtlCacheReadError:
            raise external_api_issue_error()
        return UserCallRefusalCausesResponse(items=list(items))

    async def _account_voice_service_policy(self, i_account: int) -> Optional[int]:
        """The Voice calls service policy in effect for the account, None when it has none."""
        response = await self._admin_api.get_account_service_features(i_account)
        return Serializer.voice_service_policy_id(response["account_info"])

    async def _service_policy_refusal_causes(self, i_service_policy: int) -> List[CallRefusalCause]:
        """The SIP response code -> cause list the service policy stands for."""
        response = await self._admin_api.get_service_policy_info(i_service_policy)
        return Serializer.get_call_refusal_causes(response["service_policy_info"])

    async def _customer_crm_host(self, i_customer: int, field: str) -> Optional[str]:
        """The customer's own CRM address, or its main office's when it is a branch without one."""
        # Both at once: a company without an address of its own needs its office type next.
        values, info = await asyncio.gather(
            self._admin_api.get_customer_custom_fields_values(i_customer),
            self._admin_api.get_customer_info(i_customer),
            return_exceptions=True,
        )
        if isinstance(values, BaseException):
            raise values
        host = self._crm_host_value(values, field)
        if host:
            return host
        if isinstance(info, BaseException):
            raise info

        customer_info = info.get("customer_info") or {}
        main_office = customer_info.get("i_main_office")
        if customer_info.get("i_office_type") != BRANCH_OFFICE_TYPE or not main_office:
            return None
        return self._crm_host_value(await self._admin_api.get_customer_custom_fields_values(int(main_office)), field)

    @classmethod
    def _crm_host_value(cls, response: dict, field: str) -> Optional[str]:
        value = cls._custom_field_values(response).get(field)
        if value is None:
            return None
        return str(value).strip() or None

    @staticmethod
    def _custom_field_values(response: dict) -> dict:
        """Map name -> db_value out of a get_custom_fields_values response."""
        return {
            field["name"]: field.get("db_value")
            for field in (response or {}).get("custom_fields_values") or []
            if field.get("name")
        }

    @staticmethod
    def _parse_device_limit(values: dict, name: str) -> Optional[int]:
        """Read one limit field: missing or blank is None, and so is garbage, with a warning."""
        value = values.get(name)
        if value is None or not str(value).strip():
            return None
        try:
            limit = int(str(value).strip())
        except ValueError:
            limit = -1
        if limit < 0:
            logging.warning(f"Ignoring custom field {name}={value!r}: not a non-negative integer")
            return None
        return limit

    def _check_allowed_addons(self, account_info: dict):
        """Verify that the account has at least one of the required add-ons.

        Parameters:
            account_info (dict): Account information of the MASTER account, including an
                assigned_addons list. An alias carries no add-ons of its own, so callers
                resolve i_master_account first (WT-1926).

        Raises:
            WebTritErrorException: If the account doesn't have any of the required add-ons.
        """
        allowed_addons = set(self._portaswitch_settings.ALLOWED_ADDONS)

        assigned_addons = account_info.get("assigned_addons", [])
        assigned_addon_names = {addon.get("name") for addon in assigned_addons if "name" in addon}

        logging.info(f"Check add-ons {assigned_addon_names} for access. Allowed add-ons: {allowed_addons}")

        if not allowed_addons.intersection(assigned_addon_names):
            raise addon_required_error()

    async def _get_number_to_customer_accounts_map_for_numbers(
            self, target_numbers: set[str], main_i_customer: int, all_i_customers: List[int]
    ) -> dict[str, dict]:
        """Map the numbers of the user's phonebook or phone directory entries to accounts.

        An entry is matched only to an account of the user's customer, an office of its
        hierarchy or a customer of CONTACTS_SELECTING_CUSTOMER_IDS - the rule of the lookup
        by id (_is_listed_contact). The number of any other account stays a plain entry
        (WT-2518).

        1. With CONTACTS_SELECTING_CUSTOMER_IDS: the account lists of the user's offices
           (_get_group_accounts, from the cache when it is on), then of each listed
           customer, in batches. The user's offices used to be left out, so a colleague
           stayed a plain entry unless the operator listed the user's own customer. An
           alias has no row in the list (get_only_real_accounts): its number is found in
           its master's alias_list and shows the master, as a number lookup does
           (_account_by_number). Only the main number used to match, so an alias found
           without the setting was lost with it. A listed customer that is one of the
           user's offices is skipped only when the offices were read: operators listed
           their own customer to get colleagues matched before WT-2518.
        2. Without it: each number with get_account_info(id=...), FANOUT_LIMIT at a time,
           which searches the whole switch, so the account's customer is checked here.
           Without the check an entry with the number of another customer's account
           showed that account's name, email and SIP status. An alias is followed to its
           master, a beneficiary stays itself (WT-2209), as in 1.; the alias row was shown
           as it was, so the user's own alias was listed as somebody else.

        Args:
            target_numbers: Set of phone numbers to search for
            main_i_customer: The main office of the user's hierarchy, or its customer
            all_i_customers: The user's customer and the offices of its hierarchy

        Returns:
            Dictionary mapping phone numbers to account information
        """
        if not target_numbers:
            return {}

        number_to_accounts = {}
        offices = {int(c) for c in all_i_customers}
        listed = [
            n for n in (_positive_int(c) for c in self._portaswitch_settings.CONTACTS_SELECTING_CUSTOMER_IDS) if n
        ]

        if listed:
            # Use batch search through customer accounts
            remaining_numbers = target_numbers.copy()

            def match(accounts: list[dict]) -> None:
                """Map the remaining numbers that are an account's main number or alias."""
                for account in accounts:
                    own_numbers = [account.get("id")]
                    own_numbers += [alias.get("id") for alias in account.get("alias_list") or []]
                    for number in own_numbers:
                        number = str(number or "").replace("+", "")
                        if number in remaining_numbers:
                            number_to_accounts[number] = account
                            remaining_numbers.remove(number)

            read_offices: set[int] = set()
            try:
                for accounts in await self._get_group_accounts(main_i_customer, all_i_customers):
                    match(accounts)
                read_offices = offices
            except Exception as e:
                logging.warning(f"Error fetching accounts of the offices of customer {main_i_customer}: {e}")

            # Search through each customer's accounts
            for customer_id in listed:
                if not remaining_numbers:
                    break  # All numbers found no need to continue
                if customer_id in read_offices:
                    continue  # read above

                try:
                    # Get accounts for this customer in batches
                    offset = 0
                    limit = 1000

                    while remaining_numbers and offset < 10000:  # Safety limit to prevent infinite loops
                        # No total: a short page ends the walk, and the count costs a scan of
                        # every account of the installation on MySQL (WT-2117).
                        accounts = await self._admin_api.get_account_list(
                            customer_id, get_total=False, limit=limit, offset=offset
                        )
                        page = accounts.get("account_list", []) if isinstance(accounts, dict) else []

                        # Process accounts in this batch
                        match(page)

                        # Stop if we've processed all accounts or found all target numbers
                        if not remaining_numbers or len(page) < limit:
                            break

                        offset += limit

                except Exception as e:
                    logging.warning(f"Error fetching accounts for customer {customer_id}: {e}")
                    continue
        else:
            async def lookup(number: str) -> Optional[dict]:
                try:
                    account = (await self._admin_api.get_account_info(id=number, detailed_info=1)).get("account_info")
                    if account and not _is_beneficiary(account) and account.get("i_master_account"):
                        account = (await self._admin_api.get_account_info(
                            i_account=account["i_master_account"], detailed_info=1
                        )).get("account_info")
                except Exception as e:
                    logging.debug(f"Account not found for number {number}: {e}")
                    return None
                # A beneficiary keeps its own i_customer
                if account and _positive_int(account.get("i_customer")) in offices:
                    return account
                return None

            numbers = list(target_numbers)
            for number, account in zip(numbers, await _gather_limited([lookup(n) for n in numbers])):
                if account:
                    number_to_accounts[number] = account

        logging.debug(f"Found {len(number_to_accounts)} accounts out of {len(target_numbers)} target numbers")
        return number_to_accounts

    async def _get_office_customer_ids(self, i_customer: int) -> tuple[int, list[int]]:
        """Resolves the main office customer ID and the full list of customer IDs in the hierarchy.

        PortaSwitch supports a hierarchy where a main office manages extensions for all its branch
        offices. Branch offices cannot create their own extensions.

        Office types (i_office_type):
            1 = none (regular customer, no office hierarchy)
            2 = branch_office (extensions managed by main office via i_main_office)
            3 = main_office (manages extensions for itself and all branch offices)

        Parameters:
            i_customer (int): The customer ID of the currently authenticated user.

        Returns:
            tuple[int, list[int]]: A tuple of (main_i_customer, all_i_customers) where:
                - main_i_customer: the main office's i_customer — used for get_extensions_list
                  (with get_main_office_extensions=True) to get extensions across all offices
                - all_i_customers: list of all customer IDs (main + branches) — used to fetch
                  accounts from every office. Contains only [i_customer] when not in a hierarchy.

        With the account-list cache on, both halves - the customer's main office and the
        main office's list of offices - are reused for OFFICE_HIERARCHY_CACHE_TTL (WT-2117):
        without that every contacts request spent two requests on them, a cache hit
        included. A read that fails is not cached: the request falls back as it always
        has, and the next one asks again.
        """
        try:
            main_id = await self._cached_office_lookup(
                "main", i_customer, lambda: self._read_main_office(i_customer)
            )
        except Exception as e:
            logging.warning(f"Failed to resolve office type for i_customer={i_customer}: {e}")
            return i_customer, [i_customer]
        if main_id is None:
            return i_customer, [i_customer]

        try:
            offices = await self._cached_office_lookup(
                "offices", main_id, lambda: self._read_office_list(main_id)
            )
        except Exception as e:
            logging.warning(f"Failed to get branch customers for main office {main_id}: {e}")
            return main_id, [main_id]
        return main_id, list(offices)

    async def _read_main_office(self, i_customer: int) -> Optional[int]:
        """The main office of `i_customer`'s hierarchy: itself for a main office, its
        i_main_office for a branch, None outside a hierarchy."""
        customer_info = (await self._admin_api.get_customer_info(i_customer)).get("customer_info", {})
        i_office_type = customer_info.get("i_office_type")

        if i_office_type == BRANCH_OFFICE_TYPE:  # branch_office: delegate to main office's hierarchy
            i_main_office = customer_info.get("i_main_office")
            if i_main_office:
                main_id = int(i_main_office)
                logging.debug(f"Customer {i_customer} is a branch office; resolving via main office {main_id}")
                return main_id
        elif i_office_type == 3:  # main_office: collect main + all branches
            logging.debug(f"Customer {i_customer} is a main office; collecting all branch customers")
            return i_customer
        return None

    async def _read_office_list(self, main_i_customer: int) -> tuple[int, ...]:
        """The main office and all its branch offices, the main office first."""
        result = await self._admin_api.get_customer_list(main_i_customer)
        branch_ids = [
            int(c["i_customer"])
            for c in result.get("customer_list", [])
            if c.get("i_customer")
        ]
        logging.debug(f"Main office {main_i_customer} has branch offices: {branch_ids}")
        return (main_i_customer, *branch_ids)

    async def _cached_office_lookup(self, kind: str, key: int, read: Callable[[], Awaitable]):
        """`read()`'s answer for `key`, reused for OFFICE_HIERARCHY_CACHE_TTL (WT-2117).

        `kind` is "main" (a customer's main office) or "offices" (a main office's offices).
        Only while the account-list cache is on: CONTACTS_CACHE_TTL=0 promises a live read
        on every request, and that includes which offices there are - and with it off no
        cache state is touched at all. OFFICE_HIERARCHY_CACHE_TTL=0 asks for the same of
        the hierarchy alone. One read at a time per key, so a burst after the
        entry expires costs one. A failed read raises and leaves nothing behind.
        """
        ttl = self._portaswitch_settings.OFFICE_HIERARCHY_CACHE_TTL
        if self._portaswitch_settings.CONTACTS_CACHE_TTL <= 0 or ttl <= 0:
            return await read()
        cache = self._office_main_cache if kind == "main" else self._office_list_cache

        def _fresh(entry) -> bool:
            return entry is not None and time.monotonic() - entry[0] < ttl

        entry = cache.get(key)
        if _fresh(entry):
            return entry[1]
        lock = self._office_hierarchy_locks.setdefault((kind, key), asyncio.Lock())
        async with lock:
            entry = cache.get(key)
            if _fresh(entry):
                return entry[1]
            value = await read()
            cache[key] = (time.monotonic(), value)
            if len(cache) > OFFICE_HIERARCHY_CACHE_MAX:
                oldest = min(cache, key=lambda k: cache[k][0])
                del cache[oldest]
                # Bounded alongside the entry it guarded, like the account-list locks.
                # One that is held stays: its holder and those waiting on it still
                # need it to keep the read to one at a time.
                evicted = self._office_hierarchy_locks.get((kind, oldest))
                if evicted is not None and not evicted.locked():
                    del self._office_hierarchy_locks[(kind, oldest)]
            return value

    async def _get_all_accounts_by_customer(self, i_customer: int, **search_params) -> list[dict]:
        """All accounts of a customer, served from the cache when one is enabled.

        Without a cache every contacts request re-reads the whole list from the
        switch, which is what saturated the connection pool in WT-1922. With
        CONTACTS_CACHE_TTL set, that read happens once per TTL per customer no
        matter how many requests arrive.

        Search results are never cached: they are already bounded to the page
        being asked for, and their key space (field x pattern) is unbounded.

        A customer read this way is a group of one office; the contacts paths read
        a whole hierarchy through _get_group_accounts.
        """
        ttl = self._portaswitch_settings.CONTACTS_CACHE_TTL
        if ttl <= 0 or search_params:
            return await self._fetch_accounts_by_customer(i_customer, **search_params)
        return (await self._get_group_accounts(i_customer, [i_customer]))[0]

    def _cached_accounts_by_number(self, offices: List[int], numbers: set[str]) -> dict[str, List[dict]]:
        """The cached accounts of `offices` that `numbers` belong to, by number (WT-2117).

        A number is an account's main number, one of its aliases or its extension, as the
        lookup by number on the switch matches them. It can belong to two accounts, as the
        extension of one and the main number or an alias of another, so every match is kept.

        Only when every office has an entry still servable, and none is read anew: with an
        office missing, an account of it could own a number another office's account also
        has, and answering from the rest would hide it. Then, and with the cache off, the
        answer is empty and every number is left to the switch. A number none of the cached
        accounts has is left to the switch too.
        """
        ttl = self._portaswitch_settings.CONTACTS_CACHE_TTL
        if ttl <= 0 or not numbers:
            return {}
        now = time.monotonic()
        cached: List[list] = []
        for office in offices:
            entry = self._accounts_cache.get(office)
            if entry is None or now - entry[0] >= ttl * ACCOUNTS_CACHE_STALE_FACTOR:
                return {}
            cached.append(entry[1])
        found: dict[str, List[dict]] = {}
        for accounts in cached:
            for account in accounts:
                own = (
                    account.get("id"),
                    account.get("extension_id"),
                    *(alias.get("id") for alias in account.get("alias_list") or []),
                )
                for number in own:
                    number = str(number or "").replace("+", "").strip()
                    if number in numbers:
                        matches = found.setdefault(number, [])
                        if all(match is not account for match in matches):
                            matches.append(account)
        return found

    async def _get_group_accounts(self, group: int, offices: List[int]) -> list[list[dict]]:
        """The account lists of a group of offices, one per office in the order of `offices`.

        A group is an office hierarchy, keyed by its main office, or one customer outside
        a hierarchy, keyed by itself (WT-2117). Every office keeps its own cache entry;
        what is per group is how the entries are refreshed:

        - a fresh entry is served; a stale one is served too, and all the stale offices
          of the request are re-read behind it by one task, FANOUT_LIMIT at a time. One
          task per office started them all at once, hundreds for a large hierarchy,
          bounded only by the connection pool's admission limit;
        - only an office with no entry, or one past the stale window, is read inside
          the request, as before;
        - a group costly to read (_is_costly_to_read) is kept warm while anybody in it
          asks for contacts (_keep_group_warm), so that a request finds its entries
          servable instead of waiting for a read of every office. A cheap one is read
          by the request once its entries are past the stale window, as before.

        Without the cache (CONTACTS_CACHE_TTL=0) every office is read, as before.
        """
        ttl = self._portaswitch_settings.CONTACTS_CACHE_TTL
        if ttl <= 0:
            return await _gather_limited([self._fetch_accounts_by_customer(c) for c in offices])

        self._note_group_use(group, offices)
        stale: List[int] = []

        async def _one(i_customer: int) -> list[dict]:
            entry = self._accounts_cache.get(i_customer)
            if entry is not None:
                age = time.monotonic() - entry[0]
                if age < ttl:
                    _record_cache_event("hit")
                    return entry[1]
                if age < ttl * ACCOUNTS_CACHE_STALE_FACTOR:
                    # Hand back what we have and re-read behind the request: making a
                    # burst of clients wait on one slow read of the whole list is how
                    # the deadline cancellations of WT-1922 got started.
                    _record_cache_event("stale")
                    stale.append(i_customer)
                    return entry[1]
            return await self._read_accounts_into_cache(i_customer)

        try:
            return await _gather_limited([_one(c) for c in offices])
        finally:
            # Also when the request's deadline cancels it while it reads missing offices:
            # the stale ones it already served still get their refresh.
            if stale:
                self._schedule_accounts_refresh(group, stale)

    def _note_group_use(self, group: int, offices: List[int]) -> None:
        """Record a contacts request of `group` and make sure the group is kept warm, if
        it is costly to read. A cheap group leaves nothing behind."""
        if self._contacts_cache_stopped:
            return
        task = self._contacts_group_warm_tasks.get(group)
        running = task is not None and not task.done()
        if not running and not self._is_costly_to_read(offices):
            return
        self._contacts_groups[group] = list(offices)
        self._contacts_group_last_used[group] = time.monotonic()
        if running:
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:  # no loop: nothing to schedule onto
            return
        task = loop.create_task(self._keep_group_warm(group))
        self._contacts_group_warm_tasks[group] = task
        task.add_done_callback(
            lambda finished, key=group: self._forget_task(self._contacts_group_warm_tasks, key, finished)
        )

    def _is_costly_to_read(self, offices: List[int]) -> bool:
        """Whether a request reading `offices` itself would wait for more than one call.

        Up to FANOUT_LIMIT offices of less than a page each are read in one parallel round
        of one page each, about as long as a single call. Keeping such a group warm buys a
        request nothing it would wait for, and costs it freshness: a poll every 30 minutes
        would be served a list the warm task read up to (factor - 1) x TTL ago, where
        without it the entries are past the stale window and the poll reads them anew.
        A customer of a page or more counts once its entry shows it.
        """
        if len(offices) > FANOUT_LIMIT:
            return True
        for i_customer in offices:
            entry = self._accounts_cache.get(i_customer)
            if entry is not None and len(entry[1]) >= ACCOUNT_LIST_PAGE:
                return True
        return False

    async def _keep_group_warm(self, group: int) -> None:
        """Re-read a group's offices before their entries leave the stale window (WT-2117).

        An entry is servable up to ACCOUNTS_CACHE_STALE_FACTOR x TTL; past that the next
        request reads the office inside itself, and for a hierarchy that is a read of
        every office, which is what timed out at the customer of WT-2117. So while the
        group is in use the offices are re-read once they are (factor - 1) x TTL old:
        a group asked for often never gets there, the stale refresh of its requests
        keeps it younger; one asked for rarely, every 30 minutes with hybrid presence,
        costs a read of its offices every (factor - 1) x TTL, in the background,
        FANOUT_LIMIT at a time, instead of one inside every request. Only a group costly
        to read (_is_costly_to_read) is worth that.

        The task ends CONTACTS_GROUP_IDLE_TIMEOUT after the group's last request, when
        the group is no longer costly to read, or when the cache is switched off. A
        failed office is retried a TTL later, not at once.
        """
        while True:
            ttl = self._portaswitch_settings.CONTACTS_CACHE_TTL
            now = time.monotonic()
            last_used = self._contacts_group_last_used.get(group)
            if (
                ttl <= 0
                or last_used is None
                or now - last_used >= CONTACTS_GROUP_IDLE_TIMEOUT
                or not self._is_costly_to_read(self._contacts_groups.get(group, []))
            ):
                # No await since the check: a request cannot have used the group meanwhile.
                self._contacts_groups.pop(group, None)
                self._contacts_group_last_used.pop(group, None)
                return

            warm_age = ttl * (ACCOUNTS_CACHE_STALE_FACTOR - 1)
            due: List[int] = []
            wait = warm_age
            for i_customer in self._contacts_groups.get(group, []):
                entry = self._accounts_cache.get(i_customer)
                if entry is None:
                    # Kept warm means kept from expiring: an office with no entry is being
                    # read by a request, failed its read, or was evicted, and the next
                    # request reads it as it always has.
                    continue
                left = warm_age - (now - entry[0])
                if left <= 0:
                    due.append(i_customer)
                else:
                    wait = min(wait, left)

            if due:
                await self._refresh_group_now(group, due)
                wait = ttl
            # Wake for the idle timeout too, so that an unused group does not linger.
            wait = min(wait, CONTACTS_GROUP_IDLE_TIMEOUT - (now - last_used))
            await asyncio.sleep(max(wait, 1.0))

    async def _refresh_group_now(self, group: int, offices: List[int]) -> None:
        """Re-read `offices` of `group` through the group's refresh task and wait for it.

        Shares the task with the stale refresh of the requests, so the two together
        still read FANOUT_LIMIT offices at a time. A refresh already running is waited
        for instead; offices it did not cover are found due again on the next round.
        """
        task = self._accounts_refresh_tasks.get(group)
        if task is None or task.done():
            self._schedule_accounts_refresh(group, offices)
            task = self._accounts_refresh_tasks.get(group)
        if task is not None:
            # asyncio.wait, not await: cancelling the warm task must not cancel the refresh.
            await asyncio.wait({task})

    async def _read_accounts_into_cache(self, i_customer: int) -> list[dict]:
        """Read one customer's accounts under a per-customer lock and cache them.

        The lock is the single-flight: concurrent callers wait for the first read
        instead of each starting their own, and re-check the cache afterwards.
        """
        lock = self._accounts_cache_locks.setdefault(i_customer, asyncio.Lock())
        async with lock:
            ttl = self._portaswitch_settings.CONTACTS_CACHE_TTL
            entry = self._accounts_cache.get(i_customer)
            if entry is not None and (time.monotonic() - entry[0]) < ttl:
                # Someone read it while we waited: counted apart from `hit` so
                # that `miss` stays "requests that actually waited on a read".
                _record_cache_event("coalesced")
                return entry[1]

            _record_cache_event("miss")
            # A customer that filled a page last time reads as it always did (WT-2117).
            expect_large = entry is not None and len(entry[1]) >= ACCOUNT_LIST_PAGE
            accounts = [
                _project_account(account)
                for account in await self._fetch_accounts_by_customer(i_customer, expect_large=expect_large)
            ]
            self._store_accounts(i_customer, accounts)
            return accounts

    def _schedule_accounts_refresh(self, group: int, offices: List[int]) -> None:
        """Start a background re-read of a group's `offices`, at most one per group.

        A detached task on purpose: ``asyncio.wait_for`` in ``call_bss`` cancels
        the request's own task tree, and a task started with ``create_task`` is
        not part of it — so the refresh survives the deadline of whichever
        request happened to trigger it. While one runs, a request finding other
        stale offices of the group starts nothing: the next request after it does.
        """
        if self._contacts_cache_stopped:
            return
        task = self._accounts_refresh_tasks.get(group)
        if task is not None and not task.done():
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:  # no loop: nothing to schedule onto
            return
        task = loop.create_task(self._refresh_accounts(list(offices)))
        self._accounts_refresh_tasks[group] = task
        task.add_done_callback(
            lambda finished, key=group: self._forget_task(self._accounts_refresh_tasks, key, finished)
        )

    async def shutdown(self) -> None:
        """Cancel the contacts cache's background tasks and wait for them (WT-2117).

        The application closes the shared HTTP clients right after this. A refresh
        still running then has its requests cut off, logs a warning for each, and
        opens a new client for the offices left in its round, which nothing closes.
        The warm tasks first, then the refreshes: a warm task only waits for a refresh
        (_refresh_group_now), so cancelling it does not cancel the refresh. The cache
        itself needs nothing, it ends with the process.
        """
        self._contacts_cache_stopped = True
        await self._call_events.shutdown()
        tasks = [*self._contacts_group_warm_tasks.values(), *self._accounts_refresh_tasks.values()]
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        self._contacts_group_warm_tasks.clear()
        self._accounts_refresh_tasks.clear()

    def _init_call_events_state(self, site_state=None) -> None:
        """The company feeds of call state events (WT-2352); a socket opens on the first stream."""
        self._site_state = site_state
        self._call_events = CallEventsHub(self._call_events_target, self._call_events_credentials)

    def call_events_secret(self) -> Optional[str]:
        return (self._portaswitch_settings.CRM_EVENTS_SECRET or "").strip() or None

    async def call_events_company(self, user_id: str) -> str:
        """The feed key of the account's company (WT-2352).

        Read straight from the switch with no fallback: unlike the contacts list, which may
        settle for the account's own customer when the hierarchy cannot be read, a wrong
        key here would subscribe a branch office by itself - which PortaBilling refuses -
        and split one company's calls between two feeds.
        """
        account_info = (await self._admin_api.get_account_info(i_account=int(user_id))).get("account_info") or {}
        if account_info.get("i_customer") is None:
            raise WebTritErrorException(404, f"Account {user_id} not found", code="user_not_found")
        i_customer = int(account_info["i_customer"])
        return company_key(i_customer, await self._read_main_office(i_customer))

    async def open_call_events(self, company: str) -> AsyncIterator[dict]:
        try:
            return await self._call_events.open(company)
        except ValueError as error:
            raise WebTritErrorException(422, str(error), code="validation_error")
        except CallEventsUnavailable as error:
            raise WebTritErrorException(503, f"Call events of {company} are not available: {error}")

    async def call_events_xdrs(self, company: str, call_ids: List[str], since: datetime) -> dict:
        """The billed legs of a customer call, and the company's hunt groups (WT-2352).

        Core's fallback for a call whose events it missed. Only connected legs have xDRs, so an
        agent who just rang has none; the caller's leg has one only once the whole call is over.
        A main office's xDRs are read through the main office, like its events.
        """
        try:
            i_customer = company_customer(company)
        except ValueError as error:
            raise WebTritErrorException(422, str(error), code="validation_error")

        # A day either side: the Call-IDs keep the query narrow, and a time zone PortaBilling might
        # read the range in cannot leave out a call that just ended.
        since = since.astimezone(UTC).replace(tzinfo=None) if since.tzinfo else since
        from_date = (since - timedelta(days=1)).strftime("%Y-%m-%d %H:%M:%S")
        to_date = (datetime.now(UTC).replace(tzinfo=None) + timedelta(days=1)).strftime("%Y-%m-%d %H:%M:%S")

        results = await asyncio.gather(
            *(self._admin_api.get_customer_xdrs(i_customer, call_id, from_date, to_date) for call_id in call_ids)
        )
        legs = [
            xdr_leg(call_id, xdr) for call_id, result in zip(call_ids, results) for xdr in result.get("xdr_list") or []
        ]

        listed = (await self._admin_api.get_huntgroup_list(i_customer)).get("huntgroup_list") or []
        groups = [group for group in listed if group.get("id")]
        return {
            "legs": legs,
            "groups": sorted({str(group["id"]) for group in groups}),
            # Whom each group rings, so Core can tell a queue nobody answered: its own leg to the
            # group is billed only once an agent takes the call.
            "members": {
                str(group["id"]): {
                    "queue": Serializer.is_call_queue(group),
                    "accounts": [
                        str(member["account_id"])
                        for member in group.get("assigned_extensions") or []
                        if member.get("account_id")
                    ],
                }
                for group in groups
            },
        }

    def _call_events_target(self) -> tuple[str, bool]:
        """The admin API URL of the active site and whether to verify its certificate."""
        settings = self._portaswitch_settings
        url = settings.ADMIN_API_URL
        if self._site_state is not None and settings.ADMIN_API_URL_STANDBY:
            url = self._site_state.next_targets(url, settings.ADMIN_API_URL_STANDBY)[0]
        if url == settings.ADMIN_API_URL or settings.VERIFY_HTTPS_STANDBY is None:
            return url, bool(settings.VERIFY_HTTPS)
        return url, bool(settings.VERIFY_HTTPS_STANDBY)

    def _call_events_credentials(self) -> dict:
        settings = self._portaswitch_settings
        return {"login": settings.ADMIN_API_LOGIN, "token": settings.ADMIN_API_TOKEN}

    def _forget_refresh_task(self, group: int, finished: asyncio.Task) -> None:
        """Drop a finished refresh task of `group`, see _forget_task."""
        self._forget_task(self._accounts_refresh_tasks, group, finished)

    @staticmethod
    def _forget_task(tasks: Dict[int, asyncio.Task], key: int, finished: asyncio.Task) -> None:
        """Drop a finished task, but only if it is still the current one.

        A callback on an already-finished task runs via call_soon, so another
        coroutine can schedule a replacement first; popping blindly would delete
        that replacement and drop the strong reference the loop does not hold.
        """
        if tasks.get(key) is finished:
            del tasks[key]

    async def _refresh_accounts(self, offices: List[int]) -> None:
        """Re-read the accounts of `offices` in the background, FANOUT_LIMIT at a time.

        Every failure keeps the existing entry: a switch hiccup must not turn a
        list we could still serve into an error for every client. Exceptions are
        swallowed here rather than left on the task, which would only surface as
        "Task exception was never retrieved".
        """

        async def _one(i_customer: int) -> None:
            try:
                await self._read_accounts_into_cache(i_customer)
                _record_cache_event("refresh")
            except Exception as e:
                _record_cache_event("refresh_failed")
                logging.warning(
                    f"Failed to refresh the cached account list for i_customer={i_customer}: {e}"
                )

        await _gather_limited([_one(c) for c in offices])

    def _store_accounts(self, i_customer: int, accounts: list[dict]) -> None:
        self._accounts_cache[i_customer] = (time.monotonic(), accounts)
        self._evict_accounts_over_limit(i_customer)

    def _evict_accounts_over_limit(self, just_stored: int) -> None:
        """Drop the oldest entries until the cached row count is back in bounds.

        The entry just stored is never the one dropped: a customer larger than
        the whole budget is served rather than re-read on every request, which
        would be the exact behaviour the cache exists to remove.
        """
        total = sum(len(cached) for _, cached in self._accounts_cache.values())
        while total > ACCOUNTS_CACHE_MAX_ROWS and len(self._accounts_cache) > 1:
            oldest = min(
                (customer for customer in self._accounts_cache if customer != just_stored),
                key=lambda customer: self._accounts_cache[customer][0],
                default=None,
            )
            if oldest is None:
                break
            freed = len(self._accounts_cache[oldest][1])
            if not freed:
                # An empty entry frees nothing; carrying on would delete every
                # other customer to no effect.
                break
            total -= freed
            del self._accounts_cache[oldest]
            lock = self._accounts_cache_locks.get(oldest)
            if lock is not None and not lock.locked():
                # Bounded alongside the entry it guarded; a held lock is left to
                # its holder, which will simply repopulate the entry.
                del self._accounts_cache_locks[oldest]
            _record_cache_event("evicted")
        if total > ACCOUNTS_CACHE_MAX_ROWS:
            logging.warning(
                f"Cached account rows ({total}) exceed the {ACCOUNTS_CACHE_MAX_ROWS} budget "
                f"with i_customer={just_stored} alone; lower CONTACTS_CACHE_TTL or the fan-out"
            )

    async def _fetch_accounts_by_customer(self, i_customer: int, expect_large: bool = False,
                                          **search_params) -> list[dict]:
        """Fetch all accounts for a customer, the pages after the first in parallel.

        The first page is asked for without `get_total`: on MySQL that flag makes
        PortaBilling count the accounts of the whole installation on every call
        (WT-2117), and a page shorter than the limit already says it is the last one -
        the rule this method has always decided by for a short first page. Only a full
        first page asks for the total, once, with a one-row request, so that the other
        pages can still be read in parallel. Asking it with the second page instead
        would put a whole page of wait before the parallel ones. A customer of up to
        1000 accounts, which is nearly every office of a hierarchy, costs one request
        without the count.

        A customer already known to fill a page (`expect_large`, from the cached list)
        asks for the total with its first page, as it always did: the count is paid
        anyway, and the separate request would only add a round trip before the
        parallel pages.

        Parameters:
            i_customer (int): The unique identifier of the customer.
            expect_large (bool): The customer had at least a page of accounts last time.
            **search_params: Optional search parameters forwarded to get_account_list
                (e.g. firstname="%john%", id="%555%").

        Returns:
            list[dict]: List of all account records for the specified customer.
        """
        limit = ACCOUNT_LIST_PAGE

        def _rows(resp) -> list[dict]:
            return resp.get("account_list", []) if isinstance(resp, dict) else []

        def _total(resp) -> Optional[int]:
            return int(resp["total"]) if isinstance(resp, dict) and resp.get("total") is not None else None

        async def _fetch_page(offset: int, get_total: bool = False):
            return await self._admin_api.get_account_list(
                i_customer, get_total=get_total, limit=limit, offset=offset, **search_params
            )

        first = await _fetch_page(0, get_total=expect_large)
        first_page = _rows(first)
        # Not `== limit`: a dual-version system appends the source system's rows to the
        # page, so a page can be longer than the limit; that one is read on, as before.
        if len(first_page) < limit:
            return first_page

        total = _total(first)
        if total is None:
            total = _total(await self._admin_api.get_account_list(
                i_customer, get_total=True, limit=1, offset=0, **search_params
            ))
        pages = [first_page]

        if total is not None:
            # Own semaphore per call (see _gather_limited) so this nested fan-out —
            # itself invoked concurrently across customers — can't dead-lock.
            pages.extend(_rows(r) for r in await _gather_limited(
                [_fetch_page(offset) for offset in range(limit, total, limit)]
            ))
        else:
            # No total after all: read on one page at a time until a short one. A page
            # that brings nothing new stops it too, so a switch ignoring the offset
            # cannot keep it going.
            seen = {int(account["i_account"]) for account in first_page}
            offset = limit
            while True:
                page = _rows(await _fetch_page(offset))
                fresh = {int(account["i_account"]) for account in page} - seen
                pages.append(page)
                if len(page) < limit or not fresh:
                    break
                seen |= fresh
                offset += limit

        # De-duplicate by i_account: the chunks are separate LIMIT/OFFSET queries and
        # get_account_list is never sent an ORDER BY, so an unstable row order between
        # them could otherwise repeat a record in the assembled list (WT-1774). This
        # bounds the damage but is not a cure — a row that lands in no chunk at all
        # would still be missed; that needs a server-side ORDER BY.
        by_i_account: dict[int, dict] = {}
        for account in (acc for page in pages for acc in page):
            by_i_account[int(account["i_account"])] = account

        return list(by_i_account.values())

    async def _get_or_create_api_token(self, account_info: dict) -> Optional[str]:
        """Return the account's api_token, creating and persisting one if absent."""
        api_token = account_info.get("api_token")
        if not api_token:
            api_token = str(uuid.uuid4())
            try:
                await self._admin_api.update_account(account_info["i_account"], api_token=api_token)
                logging.info(f"Created new api_token for i_account={account_info['i_account']}")
            except Exception as e:
                logging.warning(f"Failed to create new api_token for i_account={account_info['i_account']}: {e}")
                return None
        return api_token

    async def _emulate_account_login(self, i_account: str) -> dict:
        """Emulate a login for a PortaSwitch account."""
        account_info = (await self._admin_api.get_account_info(i_account=i_account)).get("account_info")
        return await self._login_account(account_info)

    async def _login_account(self, account_info: dict) -> dict:
        """Open an account realm session for an already read account record."""
        # PortaBilling leaves an empty self-care login or password out of the record (WT-2196).
        # Session/login cannot open a session without the login; a missing password is just
        # not sent, and PortaBilling refuses the login with its own fault.
        login = account_info.get("login")
        if not login:
            raise self_care_login_missing_error()
        password = account_info.get("password")
        if await self._is_portaswitch_version_with_token():
            token = await self._get_or_create_api_token(account_info)
            if token:
                return await self._account_api.login(login, token=token)
            else:
                return await self._account_api.login(login, password)
        else:
            return await self._account_api.login(login, password, token=password)

    async def _is_portaswitch_version_with_token(self) -> bool:
        """Check if the actual version of PortaSwitch is a version with token support."""
        version = await self._admin_api.get_version()
        actual_portaswitch_mr = [int(d) for d in re.findall(r'\d+', version)]
        expected_portaswitch_mr_with_token_support = [int(d) for d in
                                                      re.findall(r'\d+', PORTASWITCH_VERSION_WITH_TOKEN)]

        return actual_portaswitch_mr >= expected_portaswitch_mr_with_token_support
