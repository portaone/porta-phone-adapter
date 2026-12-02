import base64
import json
import logging
import re
from datetime import datetime, timezone
from typing import Optional, Set

from pydantic import EmailStr, TypeAdapter, ValidationError

from bss.models import Crm, SIPTransport, UserId
from bss.types import (
    Balance,
    BalanceType,
    CDRInfo,
    ConnectStatus,
    ContactInfo,
    EndUser,
    Numbers,
    SIPInfo,
    SIPRegistrationStatus,
    SIPServer,
    UserServiceActiveStatus,
    VoicemailMessage,
    VoicemailMessageType,
    VoicemailMessageDetails,
    VoicemailMessageAttachment,
    Direction,
    CallQueue,
    CallRefusalCause,
)
from .types import PortaSwitchExtensionType, PortaSwitchMailboxMessageFlag

#: dict: Contains a map between a PortaSwitch AccountInfo.billing_model and BalanceType.
BILLING_MODEL_MAP: dict = {
    -1: BalanceType.prepaid,  # debit account
    0: BalanceType.inapplicable,  # voucher
    1: BalanceType.postpaid,  # credit account
    2: BalanceType.unknown,  # alias
    4: BalanceType.unknown,  # beneficiary
}

#: str: Joins the two PortaBilling keys inside a WebTrit recording_id (WT-1963).
#: Not a character `h323_conf_id` (hex quads and spaces) or a number can contain.
RECORDING_ID_SEPARATOR: str = "|"

#: dict: The causes of refusing an outgoing call the clients are told about, each with
#: the PortaBilling explanation ids that mean it. The ids are the ones a Voice calls
#: service policy maps to SIP response codes in `sip.response_code_overrides`. An id
#: listed nowhere here has no cause. To teach the adapter a new id or a new cause, add
#: it here and nowhere else.
CALL_REFUSAL_CAUSE_EXPLANATIONS: dict = {
    "destination_not_covered": ("cld_blocked",),
    "payment_required": (
        "zero_balance",
        "insufficient_balance",
        "credit_limit",
        "funds_locked",
        "spend_limit_exceeded",
    ),
}

#: dict: The same table read the other way: explanation id -> cause.
_CALL_REFUSAL_CAUSE_BY_EXPLANATION: dict = {
    explanation: cause
    for cause, explanations in CALL_REFUSAL_CAUSE_EXPLANATIONS.items()
    for explanation in explanations
}

#: frozenset: SIP codes a call also ends with for reasons that are not billing ones: 403,
#: what PortaSIP answers for every reason the policy does not override, and the codes of
#: an ordinary call outcome - a number that does not exist, nobody answering, a busy or
#: declining callee, a failing route. Core adds the cause to every hangup with a listed
#: code, so a rule that gives one of these codes to a billing reason would name that
#: reason for an ordinary failed call; such a code is never reported.
CALL_OUTCOME_CODES: frozenset = frozenset({
    403, 404, 408, 410, 480, 484, 486, 487, 488,
    500, 502, 503, 504,
    600, 603, 604, 606, 607, 608,
})

#: str: The service feature of an account that names its Voice calls service policy.
VOICE_SERVICE_POLICY_FEATURE: str = "voice_service_policy"

_EMAIL_ADAPTER = TypeAdapter(EmailStr)


class Serializer:
    """Converts PortaSwitch API objects to WebTrit ones."""

    @staticmethod
    def _first_email(value: Optional[str]) -> Optional[str]:
        """Return the first email from a potentially comma-separated string.

        PortaBilling stores addresses email-validator rejects (`test@test`,
        `user@host.local`, bare-IP domains); such an address is left out rather
        than failing the whole user info or contact list (WT-2194)."""
        if not value:
            return None
        email = value.split(",")[0].strip()
        if not email:
            return None
        try:
            return _EMAIL_ADAPTER.validate_python(email)
        except ValidationError:
            logging.debug(f"Ignoring account e-mail that is not a valid address: {email!r}")
            return None

    @staticmethod
    def get_end_user(
            account_info: dict,
            aliases: list,
            sip_server: SIPServer,
            hide_balance: bool,
            force_tcp: bool,
            crm: Optional[Crm] = None,
    ) -> EndUser:
        """Forms EndUser based on the input account_info and its aliases.

        Parameters:
            account_info :dict: The information about the account to be added to EndUser.
            aliases :list: The information about aliases of the account to be added to EndUser.
            hide_balance :bool: Ensures that the end user object hides balance
            crm :Crm: The CRM of the account's company, or None when it cannot be told.

        Returns:
            Response :EndUser: The filled structure of EndUser.
        """
        return EndUser(
            alias_name=account_info.get("extension_name"),
            balance=(
                None
                if hide_balance or account_info.get("i_account_balance_control_type") == 3
                else Balance(
                    amount=account_info["balance"],
                    balance_type=BILLING_MODEL_MAP.get(account_info["billing_model"], BalanceType.unknown),
                    credit_limit=account_info.get("credit_limit"),
                    currency=account_info["iso_4217"],
                )
            ),
            company_name=account_info.get("customer_name"),
            email=Serializer._first_email(account_info.get("email")),
            first_name=account_info.get("firstname"),
            last_name=account_info.get("lastname"),
            numbers=Numbers(
                additional=[alias["id"] for alias in aliases],
                ext=account_info.get("extension_id"),
                main=account_info["id"],
                sms=Serializer._parse_sms_numbers(account_info),
            ),
            sip=SIPInfo(
                username=account_info["id"],
                auth_username=account_info["id"],
                password=account_info["h323_password"],
                display_name=Serializer.compose_display_name(
                    account_info.get("firstname"), account_info.get("lastname")
                ),
                sip_server=sip_server,
                transport=SIPTransport.TCP if force_tcp else SIPTransport.UDP,
            ),
            status=(
                UserServiceActiveStatus.active if account_info["is_active"] == 1 else UserServiceActiveStatus.blocked
            ),
            time_zone=account_info["time_zone_name"],
            crm=crm,
        )

    @staticmethod
    def get_contact_info_by_account(account_info: dict, current_user: int) -> ContactInfo:
        """Forms ContactInfo based on the input account_info.
        Parameters:
            account_info: dict: The information about the account to be added to ContactInfo.
            current_user: int: i_account of the current user who making the request.

        Returns:
            ContactInfo: The filled structure of ContactInfo.
        """

        return ContactInfo(
            user_id=UserId(str(account_info["i_account"])),
            is_current_user=account_info["i_account"] == current_user,
            alias_name=account_info.get("extension_name"),
            company_name=account_info.get("companyname", ""),
            email=Serializer._first_email(account_info.get("email")),
            first_name=account_info.get("firstname", ""),
            last_name=account_info.get("lastname", ""),
            numbers=Numbers(
                additional=[alias["id"] for alias in account_info.get("alias_list", [])],
                ext=account_info.get("extension_id", ""),
                main=account_info["id"],
                sms=Serializer._parse_sms_numbers(account_info),
            ),
            sip_status=(
                SIPRegistrationStatus.registered
                if account_info["sip_status"] == 1
                else SIPRegistrationStatus.notregistered
            ),
        )

    @staticmethod
    def get_contact_info_by_extension(extension_info: dict, aliases: list, current_user: int,
                                      account_info: Optional[dict] = None) -> ContactInfo:
        """Forms ContactInfo based on the input extension_info.
        Parameters:
            extension_info: dict: The information about the extensions to be added to ContactInfo.
            aliases: list: List of additional numbers.
            current_user: int: i_account of the current user who making the request.
            account_info: dict | None: The extension's account; extension rows carry no DIDs,
                so the SMS numbers are taken from it when given.

        Returns:
            ContactInfo: The filled structure of ContactInfo.
        """

        i_account = extension_info.get("i_account")

        return ContactInfo(
            user_id=UserId(str(i_account)) if i_account else None,
            is_current_user=i_account == current_user,
            alias_name=extension_info.get("name", ""),
            first_name=extension_info.get("firstname", ""),
            last_name=extension_info.get("lastname", ""),
            numbers=Numbers(
                additional=[alias["id"] for alias in aliases],
                main=extension_info.get("id"),
                sms=Serializer._parse_sms_numbers(account_info or extension_info),
            ),
        )

    @staticmethod
    def get_contact_info_by_phonebook_record(phonebook_record_info: dict) -> ContactInfo:
        """Forms ContactInfo based on the input phonebook_record.
        Parameters:
            phonebook_record_info: dict: The information about the phonebook record to be added to ContactInfo.

        Returns:
            ContactInfo: The filled structure of ContactInfo.
        """

        return ContactInfo(
            alias_name=phonebook_record_info.get("name", ""),
            numbers=Numbers(
                main=phonebook_record_info.get("phone_number"),
            ),
        )

    @staticmethod
    def get_contact_info_by_phone_directory_record(phone_directory_record_info: dict, company_name: str) -> ContactInfo:
        """Forms ContactInfo based on the input phonebook_record.
        Parameters:
            phone_directory_record_info: dict: The information about the phone directory record to be added to ContactInfo.
            company_name: str: The name of the phone directory.

        Returns:
            ContactInfo: The filled structure of ContactInfo.
        """
        additional_numbers = [
            phone_directory_record_info.get("mobile_number"),
            phone_directory_record_info.get("other_number"),
        ]

        return ContactInfo(
            company_name=company_name,
            first_name=phone_directory_record_info.get("first_name"),
            last_name=phone_directory_record_info.get("last_name"),
            numbers=Numbers(
                main=phone_directory_record_info.get("office_number"),
                additional=list(filter(lambda x: x not in (None, ""), additional_numbers))
            ),
        )

    @staticmethod
    def get_contact_info_by_custom_entry(custom_entry: dict) -> ContactInfo:
        """Forms ContactInfo based on the input custom_entry.
        Parameters:
            custom_entry: dict: The information about the custom entry to be added to ContactInfo.

        Returns:
            ContactInfo: The filled structure of ContactInfo.
        """

        return ContactInfo(
            alias_name=custom_entry.get("name", ""),
            numbers=Numbers(
                main=custom_entry.get("number"),
            ),
        )

    @staticmethod
    def is_call_queue(huntgroup: dict) -> bool:
        """Tells whether a PortaSwitch hunt group actually has a call queue attached.

        This is the only reliable test: `activity_monitoring` is a separate per-group
        toggle that is commonly left off even on queue-backed groups (WT-1881).
        `assigned_callqueue` has no required fields, so an empty object is schema-valid -
        check for the queue identifier rather than for the key.
        """
        return bool((huntgroup.get("assigned_callqueue") or {}).get("i_c_queue"))

    @staticmethod
    def _huntgroup_account_members(huntgroup: dict) -> list[dict]:
        """Members of a hunt group that are real accounts (agents).

        A hunt group can also hold Group and Unassigned extensions, which are not agents.
        PortaSwitch reports those without an `account_id`, so keying on `account_id`
        rather than on `type` also fails safe: were `type` ever missing or renamed, a
        `type`-based filter would silently report "not an agent" for every user.
        """
        return [
            ext for ext in (huntgroup.get("assigned_extensions") or [])
            if ext.get("account_id")
            and ext.get("type", PortaSwitchExtensionType.ACCOUNT.value)
            == PortaSwitchExtensionType.ACCOUNT.value
        ]

    @staticmethod
    def is_huntgroup_member(huntgroup: dict, agent_account_id: str) -> bool:
        """Tells whether the given account is an agent of this hunt group."""
        return any(
            ext.get("account_id") == agent_account_id
            for ext in Serializer._huntgroup_account_members(huntgroup)
        )

    @staticmethod
    def count_callers_waiting(calls_list: list) -> dict[str, int]:
        """Maps a call queue (`i_c_queue`, as a string) to the number of callers waiting in it.

        Built from CallControl.get_sip_calls_list: a caller sitting in a queue is a call
        in the "queued" state, and queue_info.i_c_queue is the queue it waits in.
        callee.huntgroup_id is no substitute: it marks the callee's hunt group membership,
        not routing, so a call queued via an auto attendant has none (WT-2293).
        PortaBilling sends a missing i_c_queue as 0, which matches no queue.
        """
        waiting: dict[str, int] = {}
        for call in calls_list or []:
            if call.get("state") != "queued":
                continue
            i_c_queue = (call.get("queue_info") or {}).get("i_c_queue")
            if i_c_queue:
                key = str(i_c_queue)
                waiting[key] = waiting.get(key, 0) + 1
        return waiting

    @staticmethod
    def call_queue_key(huntgroup: dict) -> str:
        """The key count_callers_waiting uses for this hunt group's call queue."""
        return str(huntgroup["assigned_callqueue"]["i_c_queue"])

    @staticmethod
    def get_call_queue(huntgroup: dict, agent_account_id: str,
                       callers_waiting: Optional[int] = None) -> CallQueue:
        """Forms a CallQueue out of a PortaSwitch hunt group.

        Parameters:
            huntgroup: dict: A hunt group as returned by Customer/get_huntgroup_list.
            agent_account_id: str: The `id` of the account whose view this is.
            callers_waiting: Optional[int]: Live queue depth, None when unavailable.

        Returns:
            CallQueue: The filled structure of CallQueue.
        """
        members = Serializer._huntgroup_account_members(huntgroup)
        own = next((ext for ext in members if ext.get("account_id") == agent_account_id), None)

        return CallQueue(
            id=huntgroup["id"],
            name=huntgroup.get("name") or huntgroup["id"],
            # hunt_active is the agent's per-queue login state: *41/*42 and
            # Account/update_huntgroups_subscription both toggle exactly this flag.
            logged_in=(own or {}).get("hunt_active") == "Y",
            agents_total=len(members),
            agents_logged_in=sum(1 for ext in members if ext.get("hunt_active") == "Y"),
            callers_waiting=callers_waiting,
        )

    @staticmethod
    def voice_service_policy_id(account_info: dict) -> Optional[int]:
        """The Voice calls service policy in effect for an account, None when it has none.

        Parameters:
            account_info: dict: An account as returned by Account/get_account_info
                with its service features.

        Returns:
            Optional[int]: The i_service_policy, or None.
        """
        for feature in account_info.get("service_features") or []:
            if feature.get("name") != VOICE_SERVICE_POLICY_FEATURE:
                continue
            if feature.get("effective_flag_value") == "N":
                return None
            for attribute in feature.get("attributes") or []:
                if attribute.get("name") != "id":
                    continue
                values = attribute.get("effective_values") or []
                try:
                    return int(values[0]) if values and values[0] is not None else None
                except (TypeError, ValueError):
                    logging.warning(f"Ignoring a service policy id that is not a number: {values[0]!r}")
                    return None
        return None

    @staticmethod
    def get_call_refusal_causes(service_policy_info: dict) -> list[CallRefusalCause]:
        """Forms the SIP response code -> cause list out of a Voice calls service policy.

        The policy holds the rules the other way round, explanation id -> code, in its
        `sip.response_code_overrides` attribute, each rule a JSON string. A code is
        reported only when it can mean one cause: a code shared by ids of different
        causes, or by an id with a cause and an id without one, is left out, and so is a
        code of CALL_OUTCOME_CODES. A rule that cannot be read, or whose code is not a SIP
        failure code, is skipped.

        Parameters:
            service_policy_info: dict: A policy as returned by
                ServicePolicy/get_service_policy_info.

        Returns:
            list[CallRefusalCause]: One entry per code, ordered by code.
        """
        causes_by_code: dict[int, set] = {}
        for attribute in service_policy_info.get("attributes") or []:
            if attribute.get("group_name") != "sip" or attribute.get("name") != "response_code_overrides":
                continue
            for value in attribute.get("values") or []:
                try:
                    rule = json.loads(value) if isinstance(value, str) else value
                    explanation = rule["id"]
                    code = rule["sip_response_code"]
                    if not isinstance(explanation, str) or isinstance(code, bool):
                        raise ValueError("unexpected type of id or sip_response_code")
                    code = int(code)
                except (TypeError, ValueError, KeyError) as e:
                    logging.debug(f"Ignoring a response code override that cannot be read: {value!r} ({e!r})")
                    continue
                if not 400 <= code <= 699:
                    logging.debug(f"Ignoring a response code override outside 400-699: {value!r}")
                    continue
                if code in CALL_OUTCOME_CODES:
                    logging.debug(f"Ignoring a response code override to an ordinary call outcome code: {value!r}")
                    continue
                causes_by_code.setdefault(code, set()).add(_CALL_REFUSAL_CAUSE_BY_EXPLANATION.get(explanation))

        items = []
        for code in sorted(causes_by_code):
            causes = causes_by_code[code]
            cause = next(iter(causes))
            if len(causes) > 1:
                logging.debug(f"Leaving out SIP code {code}: its explanation ids do not share one cause")
            elif cause is not None:
                items.append(CallRefusalCause(code=code, cause=cause))
        return items

    @staticmethod
    def get_voicemail_message(mailbox_message: dict) -> VoicemailMessage:
        """
        Forms VoicemailMessage based on the input mailbox_message.
            Parameters:
                mailbox_message: dict: The message from the account mailbox.

             Returns:
                VoicemailMessage: The filled structure of VoicemailMessage.
        """

        return VoicemailMessage(
            id=str(mailbox_message["message_uid"]),
            type=VoicemailMessageType.FAX if mailbox_message.get("fax_pages") else VoicemailMessageType.VOICE,
            duration=mailbox_message.get("voicemail_duration"),
            size=mailbox_message["size"],
            date=datetime.strptime(mailbox_message["delivery_date"], "%d-%b-%Y %H:%M:%S %z"),
            seen=f"\\{PortaSwitchMailboxMessageFlag.SEEN.value}" in mailbox_message.get("flags", []),
            # The mailbox has no folders, so "saved" is carried by the IMAP \Flagged
            # flag - the only free flag PortaBilling lets us set (WT-1878).
            saved=f"\\{PortaSwitchMailboxMessageFlag.FLAGGED.value}" in mailbox_message.get("flags", []),
            # The list row carries the same headers as the details, so clients need not
            # fetch the details per message for them (WT-2068). A row without them is
            # still listed, just without a sender.
            sender=Serializer._list_user_ref(
                mailbox_message.get("from"), Serializer.parse_voicemail_message_sender_user_ref
            ),
            receiver=Serializer._list_user_ref(
                mailbox_message.get("to"), Serializer.parse_voicemail_message_receiver_user_ref
            ),
            sender_name=Serializer._list_user_ref(
                mailbox_message.get("from"), Serializer.parse_voicemail_message_sender_name
            ),
        )

    @staticmethod
    def _list_user_ref(header, parse) -> Optional[str]:
        if not isinstance(header, str) or not header.strip():
            return None

        return parse(header) or None

    @staticmethod
    def is_voicemail_message_details_for(mailbox_message_details: dict, message_id: str) -> bool:
        """Tells whether this details record really describes the message that was asked for.

        PortaBilling does not report a message_uid that has left the mailbox as missing:
        it answers 200 carrying another message of the same mailbox, stripped of
        `subject`, `from`, `to` and `voicemail_duration` (WT-1992). The remaining fields
        are all `get_voicemail_message` needs, so such a record serializes happily as far
        as `from` - which is where it used to raise KeyError. Both halves of the test
        matter: the id keeps a complete foreign record from being served under the
        requested id, and the fields keep a stripped one from crashing.

        Parameters:
            mailbox_message_details: dict: The details as returned by PortaBilling.
            message_id: str: The id the request asked for.

        Returns:
            bool: True when the record is the requested message and is usable.
        """
        if not isinstance(mailbox_message_details, dict):
            return False

        returned_id = mailbox_message_details.get("message_uid")
        if returned_id is None:
            return False

        # PortaBilling answers with an int while the id travels the URL as a string;
        # compare numerically when both sides parse, textually when they do not.
        try:
            same_message = int(returned_id) == int(str(message_id).strip())
        except (TypeError, ValueError):
            same_message = str(returned_id).strip() == str(message_id).strip()

        return same_message and "from" in mailbox_message_details and "to" in mailbox_message_details

    @staticmethod
    def get_voicemail_message_details(mailbox_message_details: dict) -> VoicemailMessageDetails:
        """
        Forms VoicemailMessageDetails based on the input mailbox_message_details.
            Parameters:
                mailbox_message_details: dict: The unique ID of the message.

             Returns:
                VoicemailMessageDetails: The filled structure of VoicemailMessageDetails.
        """
        voicemail_message = Serializer.get_voicemail_message(mailbox_message_details)

        return VoicemailMessageDetails(
            **voicemail_message.model_dump(exclude={"sender", "receiver"}),
            sender=Serializer.parse_voicemail_message_sender_user_ref(mailbox_message_details["from"]),
            receiver=Serializer.parse_voicemail_message_receiver_user_ref(mailbox_message_details["to"]),
            attachments=[
                Serializer.get_voicemail_message_attachment(att)
                for att in mailbox_message_details["body_structures"]
                if "file_name" in att
            ],
        )

    @staticmethod
    def get_voicemail_message_attachment(attachment_body_structure: dict) -> VoicemailMessageAttachment:
        """
        Forms VoicemailMessageAttachment based on the input attachment_body_structure.
            Parameters:
                attachment_body_structure: dict: Details of all message attachments.

             Returns:
                VoicemailMessageAttachment: The filled structure of VoicemailMessageAttachment.
        """

        return VoicemailMessageAttachment(
            type=attachment_body_structure["bodytype"],
            subtype=attachment_body_structure["bodysubtype"],
            size=attachment_body_structure["bodysize"],
            filename=attachment_body_structure["file_name"],
        )

    @staticmethod
    def get_cdr_info(cdr_info: dict, recorded_xdrs: Optional[Set[int]] = None) -> CDRInfo:
        """Forms CDRInfo based on the input cdr_info.

        Parameters:
            :cdr_info (dict): The information about the CDR to be added to CDRInfo.
            :recorded_xdrs (Set[int] | None): How a recording is detected, see _call_recording_exist.

        Returns:
            :(CDRInfo): The filled structure of CDRInfo.

        """
        return CDRInfo(
            call_id=cdr_info.get("call_id", None),  # sometimes 'call_id' field may be missing in cdr_info
            caller=cdr_info["CLI"],
            callee=cdr_info["CLD"],
            connect_time=datetime.fromtimestamp(int(cdr_info["unix_connect_time"]), timezone.utc),
            direction=Serializer.parse_cdr_direction(cdr_info),
            disconnect_reason=cdr_info["disconnect_reason"],
            disconnect_time=datetime.fromtimestamp(
                int(cdr_info["unix_disconnect_time"]), timezone.utc
            ),
            duration=cdr_info["charged_quantity"],
            recording_id=(
                Serializer.compose_recording_id(cdr_info)
                if Serializer._call_recording_exist(cdr_info, recorded_xdrs)
                else None
            ),
            status=Serializer.parse_call_status(cdr_info)
        )

    @staticmethod
    def compose_display_name(first_name: Optional[str], last_name: Optional[str]) -> str:
        """Forms display name based on the input first_name and last_name.

        Parameters:
            first_name :str: Account first name.
            last_name :str: Account last name.

        Returns:
            Response :str: The formed display name string.
        """
        return f"{first_name or ''} {last_name or ''}".strip()

    @staticmethod
    def parse_voicemail_message_sender_user_ref(sender: str) -> str:
        """
        Parse sender field from a voicemail message and extract the caller number.

        Expected formats (examples):
        1. "Caller #1001" -> "1001"
        2. "Caller #anonymous <anonymous@someserver-50.ops>" -> "anonymous"
        3. "123 (John Doe) <1001@pbx>" -> "1001"
        4. "123 <1001@pbx>" -> "1001"
        """
        match = re.search(r"<([^@\s]+)@|#(\S+)", sender)

        if match:
            return match.group(1) or match.group(2)

        return sender

    @staticmethod
    def parse_voicemail_message_sender_name(sender: str) -> Optional[str]:
        """
        Extract the caller name from the sender field of a voicemail message.

        PortaSwitch writes the name only with UseExtIdAsSender (VoiceMail section) on,
        as "<extension> (<name>) <account@host>" (WT-2225).

        Expected formats (examples):
        1. "123 (John Doe) <1001@pbx>" -> "John Doe"
        2. "Caller #1001 <1001@pbx>" -> None
        3. "123 <1001@pbx>" -> None
        """
        match = re.match(r'^[^(<]*\((.*)\)"?\s*<', sender)

        if match:
            return match.group(1).strip() or None

        return None

    @staticmethod
    def parse_voicemail_message_receiver_user_ref(receiver: str) -> str:
        return receiver.split(" ")[0]

    @staticmethod
    def parse_cdr_direction(cdr) -> Direction:
        bit_flags = cdr["bit_flags"]

        masked_value = bit_flags & 12

        if masked_value == 4:
            return Direction.outgoing
        elif masked_value == 8:
            return Direction.incoming
        elif masked_value == 12:
            return Direction.forwarded
        else:
            return Direction.unknown

    @staticmethod
    def _cld_number(cdr: dict) -> str:
        """The number of an xDR's CLD, without the "(name)" PortaBilling appends to an extension."""
        return str(cdr.get("CLD") or "").split(" (", 1)[0].strip()

    @staticmethod
    def drop_own_number_forwards(xdr_list: list[dict], window: Optional[list[dict]] = None) -> list[dict]:
        """Drops the voicemail leg of a call the user did not answer (WT-2281).

        A call voicemail picks up leaves two xDRs on the callee's account with one call_id:
        the incoming leg that rang (missed or declined) and a forwarded one (bit_flags 12,
        accepted) to the callee's own number - its voicemail or IVR application. Only the
        incoming one is what happened to the user. The forwarded leg is recognised by its
        CLD being the incoming leg's CLD: a real forward (follow-me, transfer, an Auto
        Attendant redirect) carries the target's number. Neither `destination` nor
        `description` can tell: both are the operator's tariff, and `destination` is not
        returned at all before MR128 (BA-41943).

        The incoming leg is looked for in `window` - the page and the rows around it - so a
        pair split by a page edge still matches; only rows of `xdr_list` are dropped. Rows
        without a CLD never match. A forwarded leg whose incoming one is not found is kept,
        since it may be the only record of the call.
        """
        incoming = {
            (cdr.get("i_account"), cdr.get("call_id"), Serializer._cld_number(cdr))
            for cdr in (xdr_list if window is None else window)
            if cdr.get("call_id") and Serializer._cld_number(cdr) and int(cdr.get("bit_flags") or 0) & 12 == 8
        }
        if not incoming:
            return xdr_list

        return [
            cdr
            for cdr in xdr_list
            if not (
                cdr.get("call_id")
                and int(cdr.get("bit_flags") or 0) & 12 == 12
                and (cdr.get("i_account"), cdr.get("call_id"), Serializer._cld_number(cdr)) in incoming
            )
        ]

    @staticmethod
    def parse_call_status(cdr) -> ConnectStatus:
        """
        Determines call status based on CDR data.
        
        Returns: 'accepted', 'declined', 'missed', 'failed', 'completed_elsewhere', or 'error'
        """
        disconnect_cause = cdr["disconnect_cause"]
        if isinstance(disconnect_cause, (int, float)):
            cause = disconnect_cause
        else:
            cause = int(disconnect_cause)

        failed = cdr["failed"] == 1
        direction = Serializer.parse_cdr_direction(cdr)

        return Serializer._xdr_to_call_status(failed, cause, direction)

    @staticmethod
    def _parse_sms_numbers(account_info: dict) -> list[str]:
        numbers = [number["did_number"] for number in account_info.get("alias_did_number_list", [])]

        if sms_number := account_info.get("did_number"):
            numbers.append(sms_number)

        return numbers

    @staticmethod
    def _xdr_to_call_status(failed: bool, disconnect_cause: int, direction: Direction) -> ConnectStatus:
        """
        Maps CDR parameters to call status using pattern matching logic.
        
        Args:
            failed: Whether the call failed
            disconnect_cause: Numeric disconnect cause code
            direction: Call direction (incoming, outgoing, forwarded, unknown)
        
        Returns: 'accepted', 'declined', 'missed', 'failed', 'completed_elsewhere', or 'error'

        PortaSwitch maps the callee's SIP response to a Q.850 cause (RFC 3398):
        486/600 Busy -> 17, 480 Temporarily unavailable -> 18, 603 Decline -> 21 (WT-1965).
        Cause 21 also stands for 401/402/403, which a network or billing answers the
        caller with, so it means "the callee declined" only on an incoming call.
        Cause 130 "Unreachable, completed elsewhere" (SIP-13984, MR133) marks a hunt-group
        leg another member answered; Q.850 cause 13 is reserved and never sent.

        An unanswered incoming call is missed unless the callee turned it down (17, 21) or
        another hunt-group member took it (26 "Non-selected user clearing", 130) (WT-2280).
        The causes it arrives with are not the callee's choice: 16 when the caller hangs up
        while it rings, 27 when the callee is not registered, and with parse_reason_headers
        anything a carrier puts in a Reason header - so they are not listed one by one.
        """
        if failed and direction == Direction.incoming:
            if disconnect_cause in (17, 21):
                return ConnectStatus.declined
            if disconnect_cause in (26, 130):
                return ConnectStatus.completed_elsewhere
            return ConnectStatus.missed
        if failed and direction == Direction.outgoing and disconnect_cause == 1:
            return ConnectStatus.failed
        if failed and disconnect_cause in (16, 17):
            return ConnectStatus.declined
        elif failed and disconnect_cause in (18, 19):
            return ConnectStatus.missed
        elif failed and disconnect_cause == 130:
            return ConnectStatus.completed_elsewhere
        elif not failed and disconnect_cause == 16:
            return ConnectStatus.accepted
        else:
            return ConnectStatus.error

    @staticmethod
    def _call_recording_exist(cdr, recorded_xdrs: Optional[Set[int]] = None) -> bool:
        """Tells whether a call recording exists.

        From MR129 on, by recorded_xdrs: the i_xdr of the calls that
        get_xdr_list(call_recording=1) returns, because the bit_flags bit 64 that used
        to carry this is not set anymore there (IUN-1014, WT-1939, WT-2283). Before
        MR129 recorded_xdrs is None and the bit is read (WT-2241).
        """
        if recorded_xdrs is not None:
            return cdr.get("i_xdr") is not None and int(cdr["i_xdr"]) in recorded_xdrs
        return (int(cdr.get("bit_flags") or 0) & 64) != 0

    @staticmethod
    def compose_recording_id(cdr_info: dict) -> str:
        """Mints the recording_id WebTrit hands out for a recorded call (WT-1963).

        PortaBilling keys the two halves of a recording differently: the audio by
        `i_xdr` (`CDR/get_call_recording`), the transcript by `call_recording_id` -
        the xDR's `h323_conf_id` - and no API method maps one to the other. Both are
        in the xDR row right here, and nowhere else, so the id carries both.

        Base64url, because `h323_conf_id` holds spaces and WebTrit Core interpolates
        this value into a URL path unescaped. A row without `h323_conf_id` falls back
        to the bare `i_xdr`, which is what every id looked like before this change and
        is still accepted for the download.
        """
        i_xdr = str(cdr_info["i_xdr"])
        conf_id = cdr_info.get("h323_conf_id")
        if not conf_id:
            # Every recorded call should have one. If the billing ever stops returning
            # it by default, transcription answers 404 for everything, and this line is
            # what says why - the fallback itself is silent.
            logging.warning(f"xDR {i_xdr} has a call recording but no h323_conf_id; its transcription is unreachable")
            return i_xdr

        token = f"{i_xdr}{RECORDING_ID_SEPARATOR}{conf_id}".encode()
        return base64.urlsafe_b64encode(token).decode().rstrip("=")

    @staticmethod
    def parse_recording_id(recording_id: str) -> tuple[str, Optional[str]]:
        """Splits a recording_id back into (i_xdr, call_recording_id).

        A bare number is an id minted before WT-1963 (or for an xDR with no
        `h323_conf_id`): the download still works, the transcript is not reachable,
        and the caller gets a 404 telling it to re-read the call history.

        Raises:
            ValueError: the id is neither a number nor a token this adapter minted.
        """
        if recording_id.isascii() and recording_id.isdigit():
            return recording_id, None

        padding = "=" * (-len(recording_id) % 4)
        try:
            decoded = base64.urlsafe_b64decode(recording_id + padding).decode()
        except Exception:
            raise ValueError(f"Malformed recording_id: {recording_id}")

        i_xdr, separator, conf_id = decoded.partition(RECORDING_ID_SEPARATOR)
        if not separator or not (i_xdr.isascii() and i_xdr.isdigit()) or not conf_id:
            raise ValueError(f"Malformed recording_id: {recording_id}")

        return i_xdr, conf_id
