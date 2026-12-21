import base64
import hashlib
import hmac
import json
import logging
import math
import re
import shutil
import subprocess
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from json import JSONDecodeError, loads as load_json
from typing import List, Dict, Literal, Tuple, Optional
from urllib.parse import quote

import requests
import jwt
from cryptography.fernet import Fernet, InvalidToken
from pydantic import BaseModel, Field, ValidationError

from app_config import AppConfig
from bss.adapters import BSSAdapter
from bss.dbs.firestore import FirestoreKeyValue
from bss.http_api import HTTPAPIConnectorWithLogin, OAuthSessionData, APIUser
from bss.types import (Capabilities, UserInfo, EndUser, ContactInfo,
                       CDRInfo, ConnectStatus, SessionInfo,
                       SIPRegistrationStatus, Direction,
                       Numbers, SIPServer, SIPInfo,
                       OTPCreateResponse, OTPVerifyRequest,
                       UserVoicemailsResponse, VoicemailMessage, VoicemailMessageDetails,
                       VoicemailMessageAttachment, VoicemailMessageType, UserVoicemailMessagePatch,
                       CallQueue, UserCallQueuesResponse, CallRecordingId,
                       )
from report_error import WebTritErrorException, raise_webtrit_error
from request_trace import sanitize_data
from bss.adapters import netsapiens_v1
from bss.adapters.netsapiens_v1 import (Actor, NetsapiensV1Backend, UserTokenRefused, account_blocked,
                                        random_sip_password, with_rate_limit_retry)

VERSION = "0.6.0"

NS_API_TIMEOUT = 20
# The clients poll the queue list every few seconds while its screen is open: the queues and
# agents of a domain are read once for all its users within this window
CALL_QUEUES_CACHE_TTL = 5
# NetSapiens shows an agent log-in or log-out a second or two after it accepted it; until then,
# and for this long at most, the queue list gives the state asked for
CALL_QUEUE_APPLY_WINDOW = 10
# the call ids of a user's recent calls (which recordings it may get), kept this long
USER_CALLS_TTL = 600
# availability types of an agent that NetSapiens dispatches calls to; "manual" (logged out,
# though it may still take a single call) and "disabled" count as logged out
AGENT_LOGGED_IN = ("automatic", "offnet-automatic")
# an API v1 session ends this long before the user's NetSapiens token, so Core refreshes it
# (and the adapter gets a new NetSapiens token) before NetSapiens refuses the old one
NS_TOKEN_LEEWAY = 60


# Interface to Netsapiens cloud PBX https://docs.ns-api.com/reference/

# App types (Core's X-PortaPhone-App-Type) that register as the mobile device
MOBILE_APP_TYPES = frozenset({"android", "android_hms", "ios"})


class NetsapiensDeviceFilter:
    """Logic of finding the device entry for WebTrit in the list of devices.

    Mind the name: NetSapiens rings a user's devices (`<OwnDevices>` in the default answer
    rule) only when the device is named `<user>`, `<user>` plus one letter (`1001a`) or one
    of its own suffixes (`1001wp`). A device named `1001wt` registers but never gets an
    incoming call, so the filter is normally a single letter.

    The device is `<user><suffix>` exactly, not any name ending with the suffix: with the
    suffix `p` that would be NetSapiens' own web phone `1001wp`."""

    def __init__(self, pattern: str = "wt", user: Optional[str] = None):
        # Marker of the correct device entry in the list of devices
        self.pattern = pattern
        self.user = user

    def find_device_entry(self, devices: List[Dict]) -> Optional[Dict]:
        """Find the device entry that matches the pattern"""
        if self.user is not None:
            name = f"{self.user}{self.pattern}".lower()
            return next((device for device in devices if str(device.get("device", "")).lower() == name), None)
        return next((device for device in devices if device.get("device", "").endswith(self.pattern)), None)


class NetsapiensClient(BaseModel):
    client_id: str = Field(default=None,
                           description="OAuth client ID, needed only for the password sign-in")
    client_secret: str = Field(default=None, repr=False,
                               description="OAuth client secret, needed only for the password sign-in")
    api_server: str = Field(default=None,
                            description="API server URL")
    domain: str = Field(default=None,
                        description="SIP domain (returned after the login)")
    device_filter: str = Field(default="WebTrit",
                               description="Suffix of the user's device that the app registers as")
    mobile_device_filter: Optional[str] = Field(default=None,
                                                description="Suffix of the device the mobile app registers "
                                                            "as, when it is not device_filter")
    default_sip_outbound_proxy: Optional[str] = Field(default=None)
    default_sip_port: int = Field(default=5060)
    api_key: Optional[str] = Field(default=None, repr=False,
                                   description="Domain API key: SIP account, delegated user tokens, "
                                               "voicemail, recordings, DIDs")
    api_version: Literal["v1", "v2"] = Field(default="v2",
                                             description="NetSapiens API the adapter uses: v2, or v1 for "
                                                         "systems older than v44 that have no API v2")
    service_username: Optional[str] = Field(default=None,
                                            description="API v1, optional: a user of Office Manager or "
                                                        "Reseller scope for what a user's own token may "
                                                        "not read (a Basic User and its domain's users, "
                                                        "devices, call queues) and for SSO sessions")
    service_password: Optional[str] = Field(default=None, repr=False)
    domain_suffix: Optional[str] = Field(default=None,
                                         description="API v1 entry for any domain (\"*\"): the domains it "
                                                     "serves end with this, e.g. .1234.service")
    create_device: bool = Field(default=False,
                                description="Create the user's app device (<user><device_filter>) "
                                            "when it does not exist")

    @property
    def has_oauth_client(self) -> bool:
        return bool(self.client_id and self.client_secret)

    def device_suffix(self, app_type: Optional[str] = None) -> str:
        """Suffix of the device an app of this type registers as. NetSapiens keeps one
        registration per device and sends calls, CANCEL and BYE only to the latest, so the
        mobile app and the web dialer of one user need devices of their own."""
        if self.mobile_device_filter and app_type in MOBILE_APP_TYPES:
            return self.mobile_device_filter
        return self.device_filter

    @property
    def is_v1(self) -> bool:
        return self.api_version == "v1"

    def v1_problem(self) -> Optional[str]:
        """What keeps an API v1 entry from working, or None"""
        if not self.api_key and not self.has_oauth_client:
            return "neither api_key nor client_id / client_secret"
        if self.service_username and not (self.service_password and self.has_oauth_client):
            return "service_username without service_password or client_id / client_secret"
        if self.domain == "*" and not self.domain_suffix:
            return "domain \"*\" without domain_suffix"
        return None


def find_client(clients: Dict[str, "NetsapiensClient"], domain: Optional[str]) -> Optional["NetsapiensClient"]:
    """The client entry serving a domain: its own entry. API v1 entries also serve a short
    domain as users of some systems type it (101@ACME01 for ACME01.1234.service,
    the one entry it starts), and an API v1 entry "*" every domain ending with its
    domain_suffix (the subdomains of a reseller). API v2 entries match only exactly."""
    if not domain:
        return None
    if domain in clients:
        return clients[domain]
    if "." not in domain:
        matches = [c for d, c in clients.items() if c.is_v1 and d.startswith(f"{domain}.")]
        if len(matches) == 1:
            return matches[0]
        return None
    anyone = clients.get("*")
    if anyone and anyone.is_v1 and anyone.domain_suffix and domain.lower().endswith(anyone.domain_suffix.lower()):
        return anyone
    return None


class NetsapiensUser(APIUser):
    user_id: str
    password: str = Field(default=None)
    ns_client: NetsapiensClient = Field(default=None,
                                        description="Info about NS tenant")
    api_key: Optional[str] = Field(default=None)


class NetsapiensAPI(HTTPAPIConnectorWithLogin):
    def __init__(self, api_server: str, **kwargs):
        # api server is not used, since it is individual for each client (tenant)
        self.clients = {}
        if "netsapiens_clients" in kwargs:
            self.clients = kwargs.pop("netsapiens_clients")

        super().__init__(api_server, **kwargs)

    def init_token_storage(self):
        """The per-user NetSapiens tokens are only a cache in memory: the app sends its token with
        every request (validate_session puts it here), and a missing one is minted again from
        the domain API key."""
        if self.SHARED_TOKENS is None:
            self.SHARED_TOKENS = {}
        return self.SHARED_TOKENS

    def user_id(self, user: APIUser) -> str:
        # The base class keys tokens by str(user), which includes the password and the client:
        # a token stored at sign-in was never found again by calls that pass only user_id.
        return getattr(user, "user_id", None) or (str(user) if user else None)

    def split_uid(self, uid: str) -> Tuple[str, str]:
        """Split the user ID like abc@xyz.com into domain xyz.com and user name abc"""
        parts = uid.split('@')
        if len(parts) >= 2:
            return (parts[0], parts[1])
        return (None, None)

    def get_client(self, user_id: str) -> NetsapiensClient:
        """Obtain the NS client object for the given user"""
        uid, domain = self.split_uid(user_id)
        if domain:
            return find_client(self.clients, domain)

        raise KeyError(f"Could not find a client entry for {user_id}")

    def get_api_server(self, user_id: str, default: str = None) -> str:
        """Obtain server API URL for the given user"""
        client = self.get_client(user_id)
        return client.api_server

    def access_token_path(self) -> str:
        return "/ns-api/v2/tokens"

    def send_rest_request(self,
                          method: str,
                          path: str,
                          server=None,
                          data=None,
                          json=None,
                          query_params=None,
                          headers={'Content-Type': 'application/json'},
                          turn_off_login=False,
                          user: NetsapiensUser = None) -> dict:
        """Override the parent method to place there the correct API_URL"""
        if user:
            if user.ns_client is None:
                user.ns_client = self.get_client(user.user_id)
                self.api_server = user.ns_client.api_server
            else:
                # set the API server for this user
                if user.ns_client and user.ns_client.api_server:
                    self.api_server = user.ns_client.api_server
                else:
                    self.api_server = self.get_api_server(user_id=user.user_id)

            # No token of the user in the cache (the request did not come through validate_session):
            # mint a delegated one from the domain API key instead of failing with "re-login".
            if (not turn_off_login and user.password is None and user.ns_client
                    and user.ns_client.api_key and self.get_auth_session(user) is None):
                self.login_delegated(user)

        return super().send_rest_request(
            method, path, server, data, json, query_params, headers, turn_off_login, user
        )

    def login(self, user: NetsapiensUser) -> OAuthSessionData:
        """Password grant with the domain's OAuth client; without a password, a delegated token."""
        if user.password is None:
            return self.login_delegated(user)

        req_data = dict(
            client_id=user.ns_client.client_id,
            client_secret=user.ns_client.client_secret,
            username=user.user_id,
            password=user.password,
            grant_type="password",
        )
        self.api_server = self.get_api_server(user_id=user.user_id,
                                              default=user.ns_client.api_server)
        res = self.send_rest_request(
            "POST",
            self.access_token_path(),
            headers={"Content-Type": "application/json"},
            json=req_data,
            turn_off_login=True,
            user=user
        )
        if res and (session := self.extract_access_token(res)):
            # access token was extracted and stored - remember the session
            # for this user
            self.store_auth_session(session, user)
            return session

        logging.debug(f"Could not find an access token in the response {sanitize_data(res)}")
        raise ValueError("Could not find an access token in the response")

    def login_delegated(self, user: NetsapiensUser) -> OAuthSessionData:
        """A NetSapiens token that acts as the user, minted with the domain API key
        (POST /ns-api/v2/jwt {user, domain}). Needs neither the user's password nor an OAuth client."""
        uid, domain = self.split_uid(user.user_id)
        client = user.ns_client or self.get_client(user.user_id)
        if not client or not client.api_key:
            raise WebTritErrorException(status_code=401, error_message="User authentication error")
        r = requests.post(f"{client.api_server.rstrip('/')}/ns-api/v2/jwt",
                          json={"user": uid, "domain": domain},
                          headers={"Authorization": f"Bearer {client.api_key}", "Accept": "application/json"},
                          timeout=NS_API_TIMEOUT)
        token = None
        if r.status_code == 200:
            try:
                token = (r.json() or {}).get("token")
            except ValueError:
                token = None
        if not token:
            logging.warning(f"Delegated token for {user.user_id} refused: HTTP {r.status_code}")
            raise WebTritErrorException(status_code=401, error_message="User authentication error")
        # NetSapiens issues it for 4 hours; renew a little earlier
        session = OAuthSessionData(access_token=token, access_token_expires_at=datetime.now() + timedelta(hours=3))
        self.store_auth_session(session, user)
        return session

    def refresh(self, user: NetsapiensUser, auth_session: OAuthSessionData):
        """Refresh access token using refresh_token; a delegated token is simply minted again"""
        client = user.ns_client or self.get_client(user.user_id)
        if not auth_session.refresh_token or not client.has_oauth_client:
            return self.login_delegated(user)

        endpoint = self.access_token_path()

        req_data = dict(
            client_id=client.client_id,
            client_secret=client.client_secret,
            grant_type="refresh_token",
            refresh_token=auth_session.refresh_token
        )

        response = self.send_rest_request(
            "POST",
            endpoint,
            headers={"Content-Type": "application/json"},
            json=req_data,
            turn_off_login=True,
            user=user
        )

        if response and (session := self.extract_access_token(response)):
            # access token was extracted and stored - remember the session
            # for this user
            self.store_auth_session(session, user)
            return session

        raise WebTritErrorException(
            status_code=401,
            error_message="Unable to refresh API token, user has to re-login"
        )

    DEVICE_PATH = "/ns-api/v2/domains/<domain>/users/<user_id>/devices"

    def get_extension(self, user_id: str, api_key: Optional[str] = None,
                      suffix: Optional[str] = None) -> Optional[Dict]:
        """Get the extension info"""

        uid, domain = self.split_uid(user_id)
        path = self.DEVICE_PATH.replace("<domain>", domain).replace("<user_id>", uid)
        device_list = self.send_rest_request("GET", path, json={},
                                             user=NetsapiensUser(user_id=user_id, api_key=api_key))
        if not device_list:
            return None

        if suffix is None:
            ns_filter = NetsapiensDeviceFilter(pattern=self.get_client(user_id).device_filter)
        else:
            ns_filter = NetsapiensDeviceFilter(pattern=suffix, user=uid)
        if isinstance(device_list, list):
            # need to figure out which one is the right one
            correct_device = ns_filter.find_device_entry(device_list)
            if not correct_device:
                # TODO: ensure it is visible in the app
                raise WebTritErrorException(
                    status_code=422,
                    # the device names only: the entries carry the SIP passwords
                    error_message="Cannot find a proper device entry on Netsapiens side in "
                                  f"{[d.get('device') for d in device_list]}",
                )
            return correct_device

        return device_list

    CONTACTS_PATH = "/ns-api/v2/domains/<domain>/users/<user_id>/contacts"

    def get_all_extensions(self, user_id: str) -> List[Dict]:
        """Get all extensions defined in the PBX"""

        uid, domain = self.split_uid(user_id)
        path = self.CONTACTS_PATH.replace("<domain>", domain).replace("<user_id>", uid)

        reply = self.send_rest_request(
            "GET", path, json={},
            query_params={"includeDomain": "yes"},
            user=NetsapiensUser(user_id=user_id)
        )
        if reply:
            return reply

        return []

    CDR_PATH = "/ns-api/v2/domains/<domain>/users/<user_id>/cdrs"

    def get_cdrs(self, user_id: str,
                 start_time: datetime = None,
                 end_time: datetime = None) -> Dict:
        """Get user's CDRs"""

        uid, domain = self.split_uid(user_id)
        path = self.CDR_PATH.replace("<domain>", domain).replace("<user_id>", uid)

        q_params = {}
        # these seem to have no effect :-( - the adapter filters by time itself
        if start_time:
            q_params["datetime-start"] = start_time.isoformat()
        if end_time:
            q_params["datetime-end"] = end_time.isoformat()

        cdr_list = self.send_rest_request("GET", path, json={},
                                          query_params=q_params,
                                          user=NetsapiensUser(user_id=user_id))
        return cdr_list


class NetsapiensAdapter(BSSAdapter):
    """Connect WebTrit and Netsapiens. Authenticate a user using the API,
    retrieve user's SIP credentials to be used by
    WebTrit and return a list of other configured extensions (to
    be provided as 'Cloud PBX' contacts).
    Currently does not support OTP login.

    Config variables:

    NETSAPIENS_CLIENTS = JSON string with a list of dicts, each containing:
        - api_server
        - domain
            Domain visible to the end-user; users are expected to login as
            username@domain
        - api_key
            Domain API key (Office Manager scope limited to the domain is enough)
        - client_id, client_secret
            OAuth client, only for the password sign-in
        - device_filter
            suffix of the user's device the app registers as. Default: "WebTrit"
        - mobile_device_filter
            suffix of the device the mobile app registers as; device_filter when empty
        - api_version
            "v2" (default) or "v1", for NetSapiens systems older than v44
        - service_username, service_password
            API v1, optional: a user (Office Manager or Reseller scope) the adapter acts as
            through the OAuth client where a user's own token may not (a Basic or Simple User
            and its domain's users, devices and call queues; SSO sessions, which have no
            NetSapiens token of the user)
        - create_device
            create the user's app devices when they are missing. Default: false
        A domain of "*" serves every domain the credential of the entry reaches.
    NETSAPIENS_CLIENTS_FIRESTORE = "<name of the collection in Firestore>"
        Alternative method for storing the list of client, more suitable for
        production systems. The clients are stored in the Firestore
        collection.

    Either NETSAPIENS_CLIENTS or NETSAPIENS_CLIENTS_FIRESTORE env var should be defined.
    The other options (SSO, web tab tokens, token storage) are described in README.md.
    """

    def get_client_list(self, config: AppConfig) -> List[NetsapiensClient]:
        """Get the list of Netsapiens clients"""

        if collection := config.get_conf_val("Netsapiens", "Clients", "Firestore",
                                             default=""):
            cfg = FirestoreKeyValue(collection_name=collection)
            clients = {
                v.get("domain"): NetsapiensClient(**v)
                for k, v in cfg.items()
            }
            return clients
        elif client_list := config.get_conf_val(
                "Netsapiens", "Clients", default=""
        ):
            logging.debug("Loading the client list from NETSAPIENS_CLIENTS")
            clients = {}
            try:
                clients = {
                    c.get("domain"): NetsapiensClient(**c)
                    for c in load_json(client_list)
                }
            except JSONDecodeError as e:
                logging.error(f"Could not parse the client list: {e}")
            return clients

        raise ValueError("Netsapiens client list is not defined in the config " +
                         "specify either NETSAPIENS_CLIENTS or NETSAPIENS_CLIENTS_FIRESTORE")

    def __init__(self, config: AppConfig):
        super().__init__(config)

        self.clients = self.get_client_list(config)
        logging.debug(f"NS Clients: {list(self.clients)}")

        self.api_client = NetsapiensAPI(
            api_server="http://localhost",  # does not really matter
            netsapiens_clients=self.clients,
        )

        # Sessions keep no state on our side, like the PortaSwitch ones: the app's access token
        # is the NetSapiens token itself, and its refresh token is signed by the adapter, so a
        # restart or another replica takes them over.
        secret = config.get_conf_val("Secret", "Key", "Base", default="")
        self.refresh_key = hmac.new(secret.encode(), b"netsapiens-refresh-token",
                                    hashlib.sha256).digest() if secret else None
        if not self.refresh_key:
            logging.warning("SECRET_KEY_BASE is not set: sessions cannot be refreshed, "
                            "users will sign in again when their NetSapiens token expires")
        # API v1 tokens are opaque: there the app's access token is signed by the adapter too, and
        # carries the user's own NetSapiens token (its refresh token, the refresh token), sealed
        # with a key of its own; any replica, also after a restart, acts as the user with it
        self.access_key = hmac.new(secret.encode(), b"netsapiens-access-token",
                                   hashlib.sha256).digest() if secret else None
        self.ns_box = Fernet(base64.urlsafe_b64encode(hmac.new(
            secret.encode(), b"netsapiens-user-token", hashlib.sha256).digest())) if secret else None
        # user_id -> {NetSapiens token: (scope, valid until)}: the tokens of the sessions a
        # request came with, for the requests the adapter makes on the user's behalf
        self._user_tokens: Dict[str, Dict[str, Tuple[str, float]]] = {}
        self._user_tokens_lock = threading.Lock()
        self.access_ttl = int(config.get_conf_val("Netsapiens", "Access", "Token", "TTL", default=3600))
        self._v1_backends: Dict[int, NetsapiensV1Backend] = {}
        if any(c.is_v1 for c in self.clients.values()) and not self.access_key:
            logging.error("SECRET_KEY_BASE is not set: users of NetSapiens API v1 cannot sign in")
        for domain, c in self.clients.items():
            if c.is_v1 and (problem := c.v1_problem()):
                logging.error(f"NetSapiens API v1 entry {domain} cannot work: {problem}")
            elif c.is_v1 and not self._v1(c).has_admin:
                logging.info(f"NetSapiens API v1 entry {domain} has no service account: sign-in with an "
                             f"SSO token works only when the token carries the user's NetSapiens tokens")
        self.refresh_ttl = int(config.get_conf_val("Sessions", "Refresh", "Expiration",
                                                   default=24 * 365)) * 3600
        # token -> (user_id, cached until): NetSapiens already confirmed whose token it is
        self._checked_tokens = {}
        self._checked_lock = threading.Lock()

        # sign-in with a token signed by the customer's SaaS (deeplink, QR, web widget, embedded page)
        self.sso_secret = config.get_conf_val("Netsapiens", "SSO", "Secret", default="")
        self.sso_issuer = config.get_conf_val("Netsapiens", "SSO", "Issuer", default="")
        self.sso_audience = config.get_conf_val("Netsapiens", "SSO", "Audience", default="portadialer")
        self.sso_signup = str(config.get_conf_val("Netsapiens", "SSO", "Signup", default="false")).lower() == "true"
        # token for the customer's pages shown as app tabs
        self.tab_secret = config.get_conf_val("Netsapiens", "Tab", "Token", "Secret", default="") or self.sso_secret
        self.tab_issuer = config.get_conf_val("Netsapiens", "Tab", "Token", "Issuer", default="portadialer")
        self.tab_audience = config.get_conf_val("Netsapiens", "Tab", "Token", "Audience", default="") or self.sso_issuer
        self.tab_ttl = int(config.get_conf_val("Netsapiens", "Tab", "Token", "TTL", default=600))
        self._used_jti = {}
        # domain, or (domain, user_id) for a user's own view -> (read at, queues by id, agent rows)
        self._call_queues_cache: Dict[object, tuple] = {}
        self._call_queues_lock = threading.Lock()
        # domain -> the lock of its one read at a time
        self._call_queue_read_locks: Dict[object, threading.Lock] = {}
        # user id -> (read at, its agent ids)
        self._agent_ids_cache: Dict[str, tuple] = {}
        # (domain, queue, agent) -> (state asked for, until): changes NetSapiens has yet to show
        self._pending_logins: Dict[tuple, tuple] = {}
        # user id -> (read at, the call ids of its history)
        self._user_calls: Dict[str, tuple] = {}
        self._user_calls_lock = threading.Lock()
        # (user id, device suffix) -> the lock of its one device creation at a time
        self._app_device_locks: Dict[tuple, threading.Lock] = {}
        self._app_device_locks_guard = threading.Lock()

    @classmethod
    def name(cls) -> str:
        return "Netsapiens adapter"

    @classmethod
    def version(cls) -> str:
        global VERSION
        return VERSION

    # What the adapter can do. The deployment switches each one off with the usual
    # CAPABILITIES_<NAME> setting; the sign-in ones also need their settings below.
    CAPABILITIES = [
        Capabilities.signup,
        Capabilities.passwordSignin,
        Capabilities.autoProvision,
        Capabilities.customMethods,
        Capabilities.callHistory,
        Capabilities.extensions,
        Capabilities.voicemail,
        Capabilities.recordings,
        # Core-side features: Core stores and enforces them, the PBX takes no part
        Capabilities.internal_messaging,
        Capabilities.notifications,
        # without this entry Core does not send a push for a notification posted by a
        # third party (e.g. a CRM announcing a call)
        Capabilities.notifications_push,
        Capabilities.direct_presence,
        Capabilities.conference,
        Capabilities.conversation_mute,
        Capabilities.session_auto_terminate,
        Capabilities.voicemail_save,
        # trash and forward are Core-side features on top of voicemail
        Capabilities.voicemail_trash,
        Capabilities.voicemail_forward,
        # the forward itself is NetSapiens': into the recipient's mailbox, not a copy in Core
        Capabilities.voicemail_forward_adaptee,
        # Core subscribes to the PBX over SIP: NetSapiens answers dialog and
        # message-summary subscriptions (it needs Expires above 120, Core sends 3600).
        # It refuses a presence PUBLISH, so sipPresence is left out.
        Capabilities.sip_dialogs,
        Capabilities.sip_mwi,
        # NetSapiens call queues: the agent logs in to and out of them
        Capabilities.call_center,
        # A colleague's main number is a DID, and NetSapiens routes a call to a DID like an
        # external one, dropping the video of a call that starts with it: Core is asked to
        # call a colleague on the extension instead
        Capabilities.dial_colleagues_on_extension,
    ]
    # on unless switched off: the base defaults keep most of them off
    CONFIG_CAPABILITIES_OPTIONS = {
        **BSSAdapter.CONFIG_CAPABILITIES_OPTIONS,
        **{name: dict(BSSAdapter.CONFIG_CAPABILITIES_OPTIONS[name], default=True)
           for name in ("AUTO_PROVISION", "CUSTOM_METHODS", "CDRS", "RECORDINGS", "VOICEMAIL",
                        "NOTIFICATIONS", "NOTIFICATIONS_PUSH", "CONFERENCE", "CALL_CENTER",
                        "DIAL_COLLEAGUES_ON_EXTENSION")},
    }

    def get_capabilities(self) -> list:
        """Capabilities of your hosted PBX / BSS / your API adapter"""
        unavailable = set()
        if not any(c.has_oauth_client for c in self.clients.values()):
            # the password grant needs the domain's OAuth client
            unavailable.add(Capabilities.passwordSignin)
        if not self.sso_secret:
            unavailable |= {Capabilities.autoProvision, Capabilities.signup}
        if not self.sso_signup:
            # the mobile app's embedded sign-in page goes through signup; the web dialer
            # shows a sign-up tab for it, so it is opt-in
            unavailable.add(Capabilities.signup)
        if not self.tab_secret:
            unavailable.add(Capabilities.customMethods)
        return [c for c in self.calculate_capabilities() if c not in unavailable]

    def generate_otp(self, user: UserInfo) -> OTPCreateResponse:
        """Not supported"""
        pass

    def validate_otp(self, otp: OTPVerifyRequest) -> SessionInfo:
        """Not supported"""
        pass

    def split_uid(self, uid: str) -> Tuple[str, str]:
        """Split the user ID like abc@xyz.com into domain xyz.com and user name abc"""
        parts = uid.split('@')
        if len(parts) >= 2:
            return (parts[0], parts[1])
        return (None, None)

    def extract_user_id(self, user_data: object) -> str:
        """Extract user_id (unique and unmutable identifier of the user)
        from the data in the DB. Please override it in your sub-class"""
        # for production systems it is more appropriate to use 'id'
        # which is a permanent identifier of the user; but for testing
        # extension number is more convenient
        return user_data.get("uid", None)

    @staticmethod
    def _id(value) -> str:
        """Session user ids and recording ids arrive as pydantic RootModels"""
        return str(getattr(value, "root", value))

    def _client_for(self, domain: Optional[str]) -> Optional[NetsapiensClient]:
        return find_client(self.clients, domain)

    def _v1(self, client: NetsapiensClient) -> NetsapiensV1Backend:
        backend = self._v1_backends.get(id(client))
        if backend is None:
            backend = self._v1_backends.setdefault(id(client), NetsapiensV1Backend(client))
        return backend

    # ------------------------------------------------------------------ NetSapiens REST with the domain API key
    def _ns(self, method: str, user_id: str, path: str, **kw):
        """A v2 request of the user's domain with the entry's credential; for an API v1 system
        answered through v1 with the same shapes"""
        _, domain = self.split_uid(user_id)
        client = self._client_for(domain)
        if client and client.is_v1:
            actor = self._actor(user_id)
            try:
                return self._v1(client).request(method, domain, path, json_body=kw.get("json"),
                                                params=kw.get("params"), actor=actor)
            except UserTokenRefused as e:
                # revoked, or NetSapiens restarted: Core refreshes the session, which gets a new one
                logging.info(f"{e} ({user_id})")
                self._forget_user_token(user_id, actor.token)
                raise_webtrit_error(401, error_message="Access token expired", extra_error_code="access_token_expired")
        if not client or not client.api_key:
            raise_webtrit_error(500, error_message=f"No API key configured for the NetSapiens domain {domain}")
        url = f"{client.api_server.rstrip('/')}/ns-api/v2/domains/{domain}{path}"
        return with_rate_limit_retry(lambda: requests.request(
            method, url, headers={"Authorization": f"Bearer {client.api_key}", "Accept": "application/json"},
            timeout=NS_API_TIMEOUT, **kw))

    # ------------------------------------------------------------------ sign-in
    def authenticate(self, user: UserInfo, password: str = None) -> SessionInfo:
        """Authenticate user with username and password and obtain an API token for
        further requests."""

        username, domain = self.split_uid(user.login)

        if not username or not domain:
            raise WebTritErrorException(
                status_code=422,
                error_message=f"Invalid login {user.login}, it should contain both username and client id, e.g. 100@abc",
            )
        client = self._client_for(domain)
        if client is None and "." not in domain:
            # users of some systems always sign in with a short domain (101@ACME01), which
            # only NetSapiens can complete: an API v1 entry "*" lets it check the password, and
            # the full domain of its token must then be one of the entry's (checked below)
            anyone = self.clients.get("*")
            if anyone and anyone.is_v1 and anyone.domain_suffix:
                client = anyone
        if client is None:
            raise WebTritErrorException(
                status_code=422,
                error_message=f"Unknown Netsapiens domain {domain}",
            )
        if not client.has_oauth_client or not password:
            # without an OAuth client NetSapiens cannot check the password at all
            raise WebTritErrorException(status_code=401, error_message="User authentication error")
        if client.is_v1:
            # NetSapiens checks the password; the user is who its token names (101@ACME01
            # signs in as 101@ACME01.1234.service)
            backend = self._v1(client)
            data = backend.password_grant(user.login, password)
            if not data:
                raise WebTritErrorException(status_code=401, error_message="User authentication error")
            user_id = data.get("uid") or f"{username}@{data.get('domain') or domain}"
            # the OAuth client may sign in users of other domains and resellers: only those of
            # the entry's domains, and of the service account's reseller when it is known
            if self._client_for(self.split_uid(user_id)[1]) is not client or (
                    backend.territory and data.get("territory") and str(data["territory"]) != backend.territory):
                logging.warning(f"Sign-in of {user_id} refused: not a user of the domains this adapter serves")
                raise WebTritErrorException(status_code=401, error_message="User authentication error")
            user.user_id = user_id
            return self._v1_session(user_id, data)
        token_data = self.api_client.login(NetsapiensUser(
            user_id=user.login,
            password=password,
            ns_client=client
        ))
        if token_data:
            user.user_id = user.login
            return self._make_session(user.login, token_data)

        # something is wrong. your code should return a more descriptive
        # error message to simplify the process of fixing the problem
        raise WebTritErrorException(
            status_code=401,
            error_message="User authentication error",
        )

    def _sso_user(self, token: str) -> Tuple[str, dict]:
        """The NetSapiens user a sign-in token vouches for, and the token's claims. The token
        is signed by a system trusted with NETSAPIENS_SSO_SECRET (the token issuer). Checks the signature (HS256, NETSAPIENS_SSO_SECRET), issuer, audience,
        expiry and that the token (its jti) was not used before."""
        if not self.sso_secret:
            raise_webtrit_error(501, error_message="Sign-in with a token is not configured")
        try:
            claims = jwt.decode(token, self.sso_secret, algorithms=["HS256"],
                                audience=self.sso_audience, issuer=self.sso_issuer or None)
        except jwt.PyJWTError as e:
            raise_webtrit_error(401, error_message=f"Sign-in token rejected: {e}", extra_error_code="invalid_token")
        now = datetime.now(timezone.utc).timestamp()
        self._used_jti = {k: v for k, v in self._used_jti.items() if v > now}
        jti = claims.get("jti")
        if not jti or jti in self._used_jti:
            raise_webtrit_error(401, error_message="Sign-in token already used", extra_error_code="invalid_token")
        self._used_jti[jti] = claims.get("exp", now + 300)
        user_id = claims.get("sub", "")
        uid, domain = self.split_uid(user_id)
        client = self._client_for(domain) if domain else None
        if not client:
            raise_webtrit_error(401, error_message=f"Unknown NetSapiens user {user_id}",
                                extra_error_code="invalid_token")
        if domain not in self.clients and "." not in domain:
            # a short domain (101@ACME01): the user is known by the full one, which only an
            # entry of one domain tells (find_client gives no "*" entry for a short domain)
            user_id = f"{uid}@{client.domain}"
        return user_id, claims

    def _session_for(self, user_id: str, claims: Optional[dict] = None) -> SessionInfo:
        """A session for a user a sign-in token vouched for: no password. On API v1 with the
        user's own NetSapiens refresh token in the claims, the user acts with its own token;
        otherwise with a delegated token (API v2) or the entry's admin credential (API v1)"""
        client = self._client_for(self.split_uid(user_id)[1])
        if client.is_v1:
            ns_refresh = str((claims or {}).get("ns_refresh_token") or "")
            if ns_refresh:
                return self._v1_sso_with_user_token(user_id, client, ns_refresh)
            return self._v1_session(user_id)
        token_data = self.api_client.login_delegated(NetsapiensUser(user_id=user_id, ns_client=client))
        return self._make_session(user_id, token_data)

    def _v1_sso_with_user_token(self, user_id: str, client: NetsapiensClient, ns_refresh: str) -> SessionInfo:
        """API v1 sign-in with the user's own NetSapiens refresh token, taken from the
        ns_refresh_token claim of the sign-in token. It replaces the admin credential, which
        a v1 system may not offer (no API key before NetSapiens 44). The refresh token is
        exchanged at once: the answer names the user and the scope and says when the token
        ends, which an opaque v1 access token does not, and the session then goes on exactly
        as after a password sign-in. The token issuer gives a pair of its own for each
        sign-in, since NetSapiens may replace a refresh token it has used."""
        if not client.has_oauth_client:
            raise_webtrit_error(401, error_message="NetSapiens tokens in a sign-in token need the OAuth client "
                                                   "of the domain", extra_error_code="invalid_token")
        backend = self._v1(client)
        try:
            status, data = backend.refresh_grant(ns_refresh)
        except requests.RequestException as e:
            logging.warning(f"Could not check the NetSapiens token of {user_id}: {e}")
            raise_webtrit_error(500, error_message="NetSapiens is not available", extra_error_code="external_api_issue")
        if not data:
            if status in (400, 401, 403):
                raise_webtrit_error(401, error_message=f"NetSapiens refused the refresh token of {user_id}",
                                    extra_error_code="invalid_token")
            raise_webtrit_error(500, error_message=f"NetSapiens did not refresh the token of {user_id}: "
                                                   f"HTTP {status}", extra_error_code="external_api_issue")
        owner = str(data.get("uid") or "")
        if owner and owner.lower() != user_id.lower():
            # the issuer vouched for one user and passed the tokens of another
            logging.warning(f"Sign-in of {user_id} refused: the NetSapiens tokens are of {owner}")
            raise_webtrit_error(401, error_message="The NetSapiens tokens are not of the signed-in user",
                                extra_error_code="invalid_token")
        data = dict(data, refresh_token=data.get("refresh_token") or ns_refresh, scope=str(data.get("scope") or ""))
        uid, domain = self.split_uid(user_id)
        try:
            status, subscriber = backend.subscriber(domain, uid, Actor(user_id, data["access_token"], data["scope"]))
        except UserTokenRefused:
            raise_webtrit_error(401, error_message=f"NetSapiens refused the token of {user_id}",
                                extra_error_code="invalid_token")
        if status != 200:
            raise_webtrit_error(500, error_message=f"NetSapiens did not confirm {user_id}: HTTP {status}",
                                extra_error_code="external_api_issue")
        if not subscriber or account_blocked(subscriber):
            raise_webtrit_error(401, error_message=f"NetSapiens has no active user {user_id}",
                                extra_error_code="invalid_token")
        return self._v1_session(user_id, data)

    def _v1_session(self, user_id: str, ns: Optional[dict] = None) -> SessionInfo:
        """A session of an API v1 user: an access token signed by the adapter (v1 tokens are
        opaque), refreshed like the others. With `ns`, the user's own NetSapiens token data
        (password or refresh grant), the access token carries the NetSapiens token and ends
        before it, and the refresh token carries the NetSapiens refresh token. Without it (SSO
        without the user's NetSapiens tokens) the entry's admin credential acts for the user"""
        if not self.access_key:
            raise_webtrit_error(500, error_message="SECRET_KEY_BASE is not set: cannot start a session")
        now = int(time.time())
        ttl = self.access_ttl
        claims = {"iss": "webtrit-netsapiens-adapter", "aud": "access", "sub": user_id}
        refresh_extra = None
        if ns and ns.get("access_token"):
            scope = str(ns.get("scope") or "")
            ns_ttl = int(ns.get("expires_in") or 3600) if str(ns.get("expires_in") or "").isdigit() else 3600
            ttl = max(min(ttl, ns_ttl - NS_TOKEN_LEEWAY), 30)
            claims["nst"] = self._seal({"t": ns["access_token"], "s": scope})
            self._remember_user_token(user_id, ns["access_token"], scope, now + ttl)
            if ns.get("refresh_token"):
                refresh_extra = {"nsr": self._seal({"r": ns["refresh_token"], "s": scope})}
        claims.update(iat=now, exp=now + ttl)
        token = jwt.encode(claims, self.access_key, algorithm="HS256")
        return SessionInfo(user_id=user_id, access_token=token,
                           refresh_token=self._refresh_token(user_id, refresh_extra),
                           expires_at=datetime.fromtimestamp(now + ttl), expires_in=ttl)

    def _seal(self, value: dict) -> str:
        return self.ns_box.encrypt(json.dumps(value).encode()).decode()

    def _unseal(self, text) -> Optional[dict]:
        if not text or not self.ns_box:
            return None
        try:
            value = json.loads(self.ns_box.decrypt(str(text).encode()))
        except (InvalidToken, ValueError, TypeError):
            return None
        return value if isinstance(value, dict) else None

    def _remember_user_token(self, user_id: str, token: str, scope: str, until: float):
        key = user_id.lower()
        with self._user_tokens_lock:
            now = time.time()
            for uid in [u for u, tokens in self._user_tokens.items()
                        if not any(t[1] > now for t in tokens.values())]:
                del self._user_tokens[uid]
            tokens = {t: v for t, v in self._user_tokens.get(key, {}).items() if v[1] > now}
            tokens[token] = (scope, until)
            self._user_tokens[key] = tokens

    def _forget_user_token(self, user_id: str, token: str):
        with self._user_tokens_lock:
            self._user_tokens.get(user_id.lower(), {}).pop(token, None)

    def _actor(self, user_id: str) -> Optional[Actor]:
        """The user acting with its own NetSapiens token: the one of its sessions valid longest"""
        with self._user_tokens_lock:
            now = time.time()
            valid = [(v[1], t, v[0]) for t, v in self._user_tokens.get(user_id.lower(), {}).items() if v[1] > now]
        if not valid:
            return None
        _, token, scope = max(valid)
        return Actor(user_id, token, scope)

    def _v1_access(self, token: str) -> Optional[SessionInfo]:
        """The session of an access token the adapter signed, or None when it is not one"""
        if not self.access_key:
            return None
        try:
            claims = jwt.decode(token, self.access_key, algorithms=["HS256"],
                                audience="access", issuer="webtrit-netsapiens-adapter",
                                options={"require": ["exp", "iat", "sub"]})
        except jwt.ExpiredSignatureError:
            raise_webtrit_error(401, error_message="Access token expired", extra_error_code="access_token_expired")
        except jwt.PyJWTError:
            return None
        user_id = claims.get("sub", "")
        client = self._client_for(self.split_uid(user_id)[1])
        if not client or not client.is_v1:
            raise_webtrit_error(401, error_message="Invalid access token", extra_error_code="access_token_invalid")
        if (ns := self._unseal(claims.get("nst"))) and ns.get("t"):
            self._remember_user_token(user_id, ns["t"], str(ns.get("s") or ""), int(claims["exp"]))
        return SessionInfo(user_id=user_id, access_token=token,
                           expires_at=datetime.fromtimestamp(int(claims["exp"])))

    # ------------------------------------------------------------------ sessions without state
    # How long the adapter trusts a token NetSapiens has confirmed before asking it again
    TOKEN_CHECK_CACHE_SECONDS = 120
    # NetSapiens is asked a little before the token runs out; Core refreshes ahead of expires_in
    TOKEN_EXPIRY_LEEWAY = 30
    WHOAMI_PATH = "/ns-api/v2/domains/~/users/~"

    @staticmethod
    def _claims(token: str) -> dict:
        """Claims of a NetSapiens token, not verified: NetSapiens checks the signature itself
        (validate_session asks it), they only say which server to ask and when the token ends"""
        try:
            claims = jwt.decode(token, options={"verify_signature": False})
        except jwt.PyJWTError:
            return {}
        return claims if isinstance(claims, dict) else {}

    def _make_session(self, user_id: str, token_data: OAuthSessionData) -> SessionInfo:
        """The session handed to Core: the NetSapiens token as the access token, and a refresh
        token signed by the adapter (NetSapiens refreshes only with an OAuth client, and not
        a delegated token at all)"""
        token = token_data.access_token
        exp = self._claims(token).get("exp")
        if exp:
            expires_at = datetime.fromtimestamp(int(exp))
        else:
            expires_at = token_data.access_token_expires_at or datetime.now() + timedelta(hours=1)
        expires_in = max(int((expires_at - datetime.now()).total_seconds()), 0)
        self._remember_token(user_id, token, expires_at)
        return SessionInfo(user_id=user_id, access_token=token,
                           refresh_token=self._refresh_token(user_id),
                           expires_at=expires_at, expires_in=expires_in)

    def _refresh_token(self, user_id: str, extra: Optional[dict] = None) -> Optional[str]:
        if not self.refresh_key:
            return None
        now = int(time.time())
        claims = {"iss": "webtrit-netsapiens-adapter", "aud": "refresh", "sub": user_id,
                  "iat": now, "exp": now + self.refresh_ttl, **(extra or {})}
        return jwt.encode(claims, self.refresh_key, algorithm="HS256")

    def _remember_token(self, user_id: str, token: str, expires_at: datetime):
        """Cache that NetSapiens confirmed the token, and let the API client act with it"""
        until = min(time.time() + self.TOKEN_CHECK_CACHE_SECONDS, expires_at.timestamp())
        with self._checked_lock:
            now = time.time()
            self._checked_tokens = {k: v for k, v in self._checked_tokens.items() if v[1] > now}
            self._checked_tokens[token] = (user_id, until)
        self.api_client.store_auth_session(
            OAuthSessionData(access_token=token, access_token_expires_at=expires_at),
            NetsapiensUser(user_id=user_id))

    def _api_server_for(self, claims: dict) -> Optional[str]:
        """The API server to check a token with: its domain's, or the only one configured"""
        client = self._client_for(claims.get("domain") or self.split_uid(claims.get("sub", ""))[1] or "")
        if client:
            return client.api_server
        servers = {c.api_server for c in self.clients.values() if c.api_server}
        return servers.pop() if len(servers) == 1 else None

    def validate_session(self, access_token: str) -> SessionInfo:
        """The access token is the user's NetSapiens token: NetSapiens says whose it is"""
        token = str(access_token)
        if (own := self._v1_access(token)) is not None:
            return own
        claims = self._claims(token)
        if claims.get("iss") == "webtrit-netsapiens-adapter":
            # the adapter's own token that does not verify (another key, a refresh token):
            # never NetSapiens' to judge
            raise_webtrit_error(401, error_message="Invalid access token", extra_error_code="access_token_invalid")
        exp = claims.get("exp")
        if exp and int(exp) <= time.time() + self.TOKEN_EXPIRY_LEEWAY:
            raise_webtrit_error(401, error_message="Access token expired", extra_error_code="access_token_expired")
        if claims.get("token_type") not in (None, "access"):
            raise_webtrit_error(401, error_message="Invalid access token", extra_error_code="access_token_invalid")

        expires_at = datetime.fromtimestamp(int(exp)) if exp else datetime.now() + timedelta(hours=1)
        cached = self._checked_tokens.get(token)
        if cached and cached[1] > time.time():
            return SessionInfo(user_id=cached[0], access_token=token, expires_at=expires_at)

        api_server = self._api_server_for(claims)
        if not api_server:
            raise_webtrit_error(401, error_message="Invalid access token", extra_error_code="access_token_invalid")
        try:
            r = requests.get(f"{api_server.rstrip('/')}{self.WHOAMI_PATH}",
                             headers={"Authorization": f"Bearer {token}", "Accept": "application/json"},
                             timeout=NS_API_TIMEOUT)
        except requests.RequestException as e:
            logging.warning(f"Could not check a token with NetSapiens: {e}")
            raise_webtrit_error(500, error_message="NetSapiens is not available")
        if r.status_code in (401, 403):
            raise_webtrit_error(401, error_message="Invalid access token", extra_error_code="access_token_invalid")
        if r.status_code != 200:
            logging.warning(f"NetSapiens answered HTTP {r.status_code} on a token check")
            raise_webtrit_error(500, error_message="NetSapiens is not available")
        me = r.json() or {}
        user_id = f"{me.get('user')}@{me.get('domain')}"
        if not me.get("user") or self._client_for(me.get("domain")) is None:
            # a token of a domain this adapter does not serve
            raise_webtrit_error(401, error_message="Invalid access token", extra_error_code="access_token_invalid")
        self._remember_token(user_id, token, expires_at)
        return SessionInfo(user_id=user_id, access_token=token, expires_at=expires_at)

    def refresh_session(self, refresh_token: str) -> SessionInfo:
        """A new NetSapiens token for the user the adapter's refresh token names. NetSapiens
        refuses it for a user who no longer exists."""
        if not self.refresh_key:
            raise_webtrit_error(401, error_message="Sessions cannot be refreshed",
                                extra_error_code="refresh_token_invalid")
        try:
            claims = jwt.decode(str(refresh_token), self.refresh_key, algorithms=["HS256"],
                                audience="refresh", issuer="webtrit-netsapiens-adapter")
        except jwt.ExpiredSignatureError:
            raise_webtrit_error(401, error_message="Refresh token expired", extra_error_code="refresh_token_expired")
        except jwt.PyJWTError:
            raise_webtrit_error(401, error_message="Invalid refresh token", extra_error_code="refresh_token_invalid")
        user_id = claims.get("sub", "")
        client = self._client_for(self.split_uid(user_id)[1] or "")
        if not client:
            raise_webtrit_error(401, error_message="Invalid refresh token", extra_error_code="refresh_token_invalid")
        if client.is_v1:
            return self._refresh_v1(user_id, client, self._unseal(claims.get("nsr")))
        try:
            token_data = self.api_client.login_delegated(NetsapiensUser(user_id=user_id, ns_client=client))
        except WebTritErrorException:
            raise_webtrit_error(401, error_message=f"NetSapiens refused a token for {user_id}",
                                extra_error_code="refresh_token_invalid")
        return self._make_session(user_id, token_data)

    def _refresh_v1(self, user_id: str, client: NetsapiensClient, ns_refresh: Optional[dict]) -> SessionInfo:
        """A new session of an API v1 user. With the user's NetSapiens refresh token, a new
        NetSapiens token (a refused refresh token ends the session); without one (SSO, a
        session from before) the service account confirms the user still exists"""
        uid, domain = self.split_uid(user_id)
        backend = self._v1(client)
        actor, data = None, None
        if ns_refresh and ns_refresh.get("r") and client.has_oauth_client:
            try:
                status, data = backend.refresh_grant(ns_refresh["r"])
            except requests.RequestException as e:
                logging.warning(f"Could not refresh the NetSapiens token of {user_id}: {e}")
                raise_webtrit_error(500, error_message="NetSapiens is not available",
                                    extra_error_code="external_api_issue")
            if not data:
                if status in (400, 401, 403):
                    raise_webtrit_error(401, error_message=f"NetSapiens refused to refresh the token of {user_id}",
                                        extra_error_code="refresh_token_invalid")
                raise_webtrit_error(500, error_message=f"NetSapiens did not refresh the token of {user_id}: "
                                                       f"HTTP {status}", extra_error_code="external_api_issue")
            # a refresh grant may name neither a new refresh token nor the scope: keep the old ones
            data = dict(data, refresh_token=data.get("refresh_token") or ns_refresh["r"],
                        scope=data.get("scope") or ns_refresh.get("s") or "")
            actor = Actor(user_id, data["access_token"], data["scope"])
        try:
            status, subscriber = backend.subscriber(domain, uid, actor)
        except UserTokenRefused:
            raise_webtrit_error(401, error_message=f"NetSapiens refused the new token of {user_id}",
                                extra_error_code="refresh_token_invalid")
        if status != 200:
            raise_webtrit_error(500, error_message=f"NetSapiens did not confirm {user_id}: HTTP {status}",
                                extra_error_code="external_api_issue")
        if not subscriber or account_blocked(subscriber):
            raise_webtrit_error(401, error_message=f"NetSapiens has no active user {user_id}",
                                extra_error_code="refresh_token_invalid")
        return self._v1_session(user_id, data)

    def close_session(self, access_token: str) -> bool:
        """Nothing is stored to remove: forget the token here, NetSapiens ends it at its expiry"""
        token = str(access_token)
        if self.access_key:
            try:
                claims = jwt.decode(token, self.access_key, algorithms=["HS256"], audience="access",
                                    issuer="webtrit-netsapiens-adapter")
            except jwt.PyJWTError:
                claims = {}
            if (ns := self._unseal(claims.get("nst"))) and ns.get("t"):
                self._forget_user_token(claims.get("sub", ""), ns["t"])
        with self._checked_lock:
            cached = self._checked_tokens.pop(token, None)
        if cached:
            user = NetsapiensUser(user_id=cached[0])
            stored = self.api_client.get_auth_session(user)
            if stored and stored.access_token == token:
                self.api_client.delete_auth_session(user)
        return True

    def autoprovision_session(self, config_token: str, tenant_id: str = None) -> SessionInfo:
        """Deeplink, QR code and the web dialer widget: config_token is the SaaS-signed token"""
        return self._session_for(*self._sso_user(config_token))

    def signup(self, user_data, tenant_id: str = None):
        """The mobile app's embedded sign-in page posts the SaaS-signed token as sso_token"""
        extra = getattr(user_data, "model_extra", None) or (user_data if isinstance(user_data, dict) else {})
        token = extra.get("sso_token") or extra.get("config_token")
        if not token:
            raise_webtrit_error(422, error_message="sso_token is missing", extra_error_code="validation_error")
        return self._session_for(*self._sso_user(token))

    # ------------------------------------------------------------------ token for the customer's web tabs
    def custom_method_private(self, session, user_id, method_name, data, headers={}, tenant_id=None, lang=None,
                              **kw):
        if method_name != "external-page-access-token" or not self.tab_secret:
            raise_webtrit_error(404, error_message=f"Unknown method {method_name}")
        uid = self._id(user_id) if user_id else self._id(session.user_id)
        exp = datetime.now(timezone.utc) + timedelta(seconds=self.tab_ttl)
        claims = {"iss": self.tab_issuer, "sub": uid, "exp": int(exp.timestamp())}
        if self.tab_audience:
            claims["aud"] = self.tab_audience
        token = jwt.encode(claims, self.tab_secret, algorithm="HS256")
        # the app asks for a new token when this one expires, so there is no separate refresh flow
        return {"access_token": token, "refresh_token": token, "expires_at": exp.isoformat()}

    # ------------------------------------------------------------------ user and contacts
    def retrieve_user(self, session: SessionInfo, user: UserInfo) -> EndUser:
        """Obtain user's information - most importantly, his/her SIP credentials: those of
        the device of the app asking (`app_type`)."""

        _username, domain = self.split_uid(user.user_id)
        client = self._client_for(domain)
        suffix = client.device_suffix(getattr(user, "app_type", None))
        device = self._app_device(user.user_id, client, suffix)
        if not device:
            raise WebTritErrorException(status_code=404, error_message=f"User with ID {user.user_id} not found")

        # need to append the info like email address from contacts; without it the user still signs in
        try:
            ext_list = self._domain_users(user.user_id)
        except WebTritErrorException as e:
            logging.warning(f"Could not read the users of the domain of {user.user_id}: {e}")
            ext_list = []
        if ext_list:
            # we need to find the correct "device" entry in the list
            for ext in ext_list:
                if ext.get("uid") == user.user_id:
                    device.update(ext)
                    break
        end_user = self.netsapiens_to_webtrit_obj(device, produce_user_info=True, client=client)
        self._apply_dids(end_user, user.user_id)
        return end_user

    def _app_device(self, user_id: str, client: NetsapiensClient, suffix: str) -> Optional[Dict]:
        """The user's device the app registers as; created first when the entry asks for it"""
        device = self._find_app_device_or_none(user_id, client, suffix)
        if device or not client.create_device:
            return device
        # Core and the app ask for the user at the same moment at sign-in: a second create of the
        # same device leaves NetSapiens's SIP authentication with a password other than its API's
        with self._app_device_locks_guard:
            lock = self._app_device_locks.setdefault((user_id, suffix), threading.Lock())
        with lock:
            device = self._find_app_device_or_none(user_id, client, suffix)
            if device:
                return device
            self._create_app_device(user_id, client, suffix)
            device = self._find_app_device(user_id, client, suffix)
            if device and not client.is_v1:
                self._save_app_device_password(user_id, device)
            return device

    def _find_app_device_or_none(self, user_id: str, client: NetsapiensClient, suffix: str) -> Optional[Dict]:
        try:
            return self._find_app_device(user_id, client, suffix)
        except WebTritErrorException as e:
            if e.status_code != 422 or not client.create_device:
                raise
            return None

    def _find_app_device(self, user_id: str, client: NetsapiensClient, suffix: str) -> Optional[Dict]:
        if not client.is_v1:
            return self.api_client.get_extension(user_id, client.api_key, suffix)
        uid, _ = self.split_uid(user_id)
        r = self._ns("GET", user_id, f"/users/{uid}/devices")
        if r.status_code != 200:
            raise_webtrit_error(500, error_message=f"NetSapiens did not list the devices of {user_id}: "
                                                   f"HTTP {r.status_code}", extra_error_code="external_api_issue")
        devices = r.json() or []
        if not devices:
            return None
        device = NetsapiensDeviceFilter(pattern=suffix, user=uid).find_device_entry(devices)
        if not device:
            raise WebTritErrorException(status_code=422,
                                        error_message=f"Cannot find a proper device entry on Netsapiens side in "
                                                      f"{[d.get('device') for d in devices]}")
        return device

    def _create_app_device(self, user_id: str, client: NetsapiensClient, suffix: str):
        uid, _ = self.split_uid(user_id)
        name = f"{uid}{suffix}"
        r = self._ns("POST", user_id, f"/users/{uid}/devices",
                     json={"device": name, "device-sip-registration-password": random_sip_password(),
                           "synchronous": "yes"})
        if r.status_code == 409:
            # created a moment ago by another instance of the adapter
            logging.info(f"The app device {name} of {user_id} exists already")
            return
        if r.status_code >= 400:
            raise_webtrit_error(500, error_message=f"NetSapiens did not create the device {name}: HTTP {r.status_code}",
                                extra_error_code="external_api_issue")
        logging.info(f"Created the app device {name} of {user_id}")

    def _save_app_device_password(self, user_id: str, device: Dict):
        """Save the password of a new device once more: after two creates close together (from two
        instances of the adapter) NetSapiens's SIP authentication may keep another password than
        the one its API answers with, and every REGISTER gets 401 until the password is saved again"""
        uid, _ = self.split_uid(user_id)
        name = device.get("device") or ""
        password = device.get("device-sip-registration-password")
        if not name or not password:
            return
        r = self._ns("PUT", user_id, f"/users/{uid}/devices/{quote(name, safe='')}",
                     json={"device-sip-registration-password": password, "synchronous": "yes"})
        if r.status_code >= 400:
            # the device works unless a second create came close together; the app signs in anyway
            logging.warning(f"NetSapiens did not save the password of the device {name} again: HTTP {r.status_code}")

    def _domain_users(self, user_id: str) -> List[Dict]:
        """The extensions of the user's domain (v2 contacts of the user, with the domain's users)"""
        client = self._client_for(self.split_uid(user_id)[1])
        if not client or not client.is_v1:
            return self.api_client.get_all_extensions(user_id)
        uid, _ = self.split_uid(user_id)
        r = self._ns("GET", user_id, f"/users/{uid}/contacts", params={"includeDomain": "yes"})
        if r.status_code != 200:
            raise_webtrit_error(500, error_message=f"NetSapiens did not list the users of the domain of {user_id}: "
                                                   f"HTTP {r.status_code}", extra_error_code="external_api_issue")
        return r.json() or []

    def _cdr_rows(self, user_id: str, start_time: Optional[datetime], end_time: Optional[datetime]) -> List[Dict]:
        client = self._client_for(self.split_uid(user_id)[1])
        if not client or not client.is_v1:
            return self.api_client.get_cdrs(user_id, start_time=start_time, end_time=end_time) or []
        uid, _ = self.split_uid(user_id)
        params = {}
        if start_time:
            params["datetime-start"] = start_time.isoformat()
        if end_time:
            params["datetime-end"] = end_time.isoformat()
        r = self._ns("GET", user_id, f"/users/{uid}/cdrs", params=params)
        if r.status_code != 200:
            raise_webtrit_error(500, error_message=f"NetSapiens did not list the calls of {user_id}: "
                                                   f"HTTP {r.status_code}", extra_error_code="external_api_issue")
        return r.json() or []

    def _dids_by_user(self, user_id: str) -> Dict[str, List[str]]:
        """DIDs are not on the users: the domain's /phonenumbers routes each one to a user.
        Read once per request and shared out, E.164 with a "+" """
        try:
            r = self._ns("GET", user_id, "/phonenumbers")
            if r.status_code != 200:
                # e.g. a domain key without access to the phone numbers: every DID would go unnoticed
                logging.warning(f"Could not read the DIDs of the domain of {user_id}: HTTP {r.status_code}")
                return {}
            numbers = r.json()
        except Exception as e:
            logging.warning(f"Could not read the DIDs of the domain of {user_id}: {e}")
            return {}
        dids: Dict[str, List[str]] = {}
        for p in numbers if isinstance(numbers, list) else []:
            if p.get("phonenumber") and p.get("dial-rule-translation-destination-user"):
                dids.setdefault(str(p["dial-rule-translation-destination-user"]), []).append(f"+{p['phonenumber']}")
        return dids

    @staticmethod
    def _set_dids(numbers: Optional[Numbers], dids: List[str]):
        """The first DID is the main number - the one the user calls out with and is found by;
        an extension without one keeps the extension as its main number"""
        if numbers and dids:
            numbers.main = dids[0]
            numbers.additional = dids[1:]

    def _apply_dids(self, end_user: EndUser, user_id: str):
        """So Core can find the user by phone number (a third-party push addresses users by number)"""
        if not end_user.numbers:
            return
        uid, _ = self.split_uid(user_id)
        self._set_dids(end_user.numbers, self._dids_by_user(user_id).get(str(uid), []))

    def retrieve_contacts(self, session: SessionInfo, user: UserInfo) -> List[ContactInfo]:
        """List of other extensions in the PBX"""

        ext_list = self._domain_users(user.user_id)

        contacts = [
            self.netsapiens_to_webtrit_obj(x, produce_user_info=False)
            for x in ext_list
            if x.get("uid") != user.user_id
        ]
        # the caller ID of a call from a colleague is often their DID: without it the app
        # cannot tell whose number it is
        dids = self._dids_by_user(user.user_id)
        for c in contacts:
            if c.numbers:
                self._set_dids(c.numbers, dids.get(str(c.numbers.ext), []))
        self._apply_registration_state(contacts, user.user_id)
        return contacts

    def _apply_registration_state(self, contacts: List[ContactInfo], user_id: str):
        """The contacts endpoint carries no registration state: read it from the domain's devices"""
        try:
            r = self._ns("GET", user_id, "/devices")
            devices = r.json() if r.status_code == 200 else None
        except Exception as e:
            logging.warning(f"Could not read device registration states: {e}")
            return
        if not isinstance(devices, list):
            return
        online = {str(d.get("user")) for d in devices if d.get("device-sip-registration-state") == "registered"}
        for c in contacts:
            ext = c.numbers.ext if c.numbers else None
            c.sip_status = SIPRegistrationStatus.registered if ext in online else SIPRegistrationStatus.notregistered

    def retrieve_contact_by_user_id(self, session: SessionInfo, user: UserInfo, user_id: str) -> ContactInfo:
        """A single extension of the domain; user_id is its user@domain"""
        for contact in self.retrieve_contacts(session, user):
            if self._id(contact.user_id) == user_id:
                return contact
        raise_webtrit_error(404, error_message=f"There is no extension with such id: {user_id}",
                            extra_error_code="contact_not_found")

    def retrieve_contacts_v2(
            self,
            session: SessionInfo,
            user: UserInfo,
            search: Optional[str] = None,
            phone_numbers: List[str] = [],
            page: Optional[int] = 1,
            items_per_page: Optional[int] = 100,
            sms_capable: bool = False,
    ) -> tuple[List[ContactInfo], int]:
        """
        Retrieve contacts with pagination, search and the lookup by phone numbers.

        Returns:
            (paginated_contacts, total_count)
        """

        page = page or 1
        items_per_page = items_per_page or 100
        contacts = self.retrieve_contacts(session, user)
        if sms_capable:
            contacts = [c for c in contacts if c.numbers and c.numbers.sms]
        if phone_numbers:
            wanted = {str(p).lstrip("+") for p in phone_numbers}
            contacts = [c for c in contacts if c.numbers and wanted & {
                str(n).lstrip("+") for n in [c.numbers.main, c.numbers.ext, *(c.numbers.additional or [])] if n}]
        if search:
            s = search.lower()
            contacts = [c for c in contacts
                        if s in f"{c.first_name or ''} {c.last_name or ''}".lower()
                        or (c.numbers and any(s in str(n) for n in [c.numbers.main, c.numbers.ext] if n))]

        start_index = (page - 1) * items_per_page
        end_index = start_index + items_per_page

        return contacts[start_index:end_index], len(contacts)

    # ------------------------------------------------------------------ call history and recordings
    def retrieve_calls(self,
                       session: SessionInfo,
                       user: UserInfo,
                       page: Optional[int] = 1,
                       items_per_page: Optional[int] = 100,
                       time_from: Optional[datetime] = None,
                       time_to: Optional[datetime] = None,
                       time_floor: Optional[datetime] = None,
                       ) -> Tuple[List[CDRInfo], int]:
        if time_floor is not None and (time_from is None or time_from < time_floor):
            time_from = time_floor
        page = page or 1
        items_per_page = items_per_page or 100
        me, _ = self.split_uid(user.user_id)

        cdrs = self._cdr_rows(user.user_id, time_from, time_to)
        self._remember_calls(user.user_id, cdrs)
        items = [self.netsapiens_to_webtrit_cdr(c, me=me) for c in cdrs]

        def aware(t):
            return t if t is None or t.tzinfo else t.replace(tzinfo=timezone.utc)

        # NetSapiens ignores the date parameters
        if time_from:
            items = [i for i in items if i.connect_time and aware(i.connect_time) >= aware(time_from)]
        if time_to:
            items = [i for i in items if i.connect_time and aware(i.connect_time) <= aware(time_to)]
        items.sort(key=lambda i: aware(i.connect_time) or datetime.min.replace(tzinfo=timezone.utc), reverse=True)

        start = (page - 1) * items_per_page
        page_items = items[start:start + items_per_page]

        # the CDR does not say whether the call was recorded: ask for this page's answered calls
        answered = [i for i in page_items if i.status == ConnectStatus.accepted and i.call_id]
        client = self._client_for(self.split_uid(user.user_id)[1])
        if answered and client and client.is_v1:
            # v1 looks each one up by call id, against a per-client rate limit: the cached ones
            # and a few more per page; the rest show up on a later read
            backend, (uid, domain) = self._v1(client), self.split_uid(user.user_id)
            known = [i for i in answered if backend.recording_known(domain, uid, i.call_id)]
            fresh = [i for i in answered if i not in known][:netsapiens_v1.RECORDING_LOOKUPS_PER_PAGE]
            answered = known + fresh
        if answered:
            with ThreadPoolExecutor(max_workers=8) as pool:
                found = list(pool.map(lambda i: self._recording(user.user_id, i.call_id), answered))
            for item, rec in zip(answered, found):
                if rec:
                    # set after the item is built, so not validated: give it the field's type, or
                    # every serialized page logs a Pydantic warning per recorded call
                    item.recording_id = CallRecordingId(item.call_id)

        return page_items, len(items)

    def _recording(self, user_id: str, call_id: str) -> Optional[dict]:
        uid, _ = self.split_uid(user_id)
        try:
            r = self._ns("GET", user_id, f"/users/{uid}/recordings/{call_id}")
        except requests.RequestException as e:
            logging.warning(f"Could not read the recording of {call_id}: {e}")
            return None
        if r.status_code != 200:
            return None
        d = r.json()
        d = d[0] if isinstance(d, list) and d else d
        return d if isinstance(d, dict) and d.get("call-id") else None

    def _remember_calls(self, user_id: str, cdrs) -> None:
        ids = {str(c.get(k)) for c in cdrs if isinstance(c, dict)
               for k in ("call-orig-call-id", "call-term-call-id") if c.get(k)}
        with self._user_calls_lock:
            read_at, known = self._user_calls.get(user_id, (0.0, set()))
            if time.monotonic() - read_at >= USER_CALLS_TTL:
                known = set()
            self._user_calls[user_id] = (time.monotonic(), known | ids)
            for uid in [u for u, (t, _) in self._user_calls.items() if time.monotonic() - t >= USER_CALLS_TTL]:
                del self._user_calls[uid]

    def _user_has_call(self, user_id: str, call_id: str) -> bool:
        """Whether the call is one of the user's. The domain API key reads the recording of any
        call of the domain, under any user, so the user's own calls are the check"""
        def known():
            with self._user_calls_lock:
                read_at, ids = self._user_calls.get(user_id, (0.0, set()))
                return time.monotonic() - read_at < USER_CALLS_TTL and call_id in ids

        if known():
            return True
        try:
            self._remember_calls(user_id, self._cdr_rows(user_id, None, None))
        except Exception as e:
            logging.warning(f"Could not read the call history of {user_id}: {e}")
            return False
        return known()

    def retrieve_call_recording(self, session: SessionInfo, recording_id) -> tuple:
        """The recording of a call, as WAV. NetSapiens keeps it as GSM 6.10, which browsers cannot
        play, so it is re-encoded to PCM with sox."""
        recording_id = self._id(recording_id)
        if not self._user_has_call(self._id(session.user_id), recording_id):
            raise_webtrit_error(404, error_message="Recording not found", extra_error_code="recording_not_found")
        rec = self._recording(self._id(session.user_id), recording_id)
        if not rec:
            raise_webtrit_error(404, error_message="Recording not found", extra_error_code="recording_not_found")
        r = requests.get(rec["file-access-url"], timeout=60)
        if r.status_code != 200 or not r.content:
            # NetSapiens keeps a recording "unconverted" for a minute or two after the call
            raise_webtrit_error(404, error_message=f"Recording is not ready yet ({rec.get('call-recording-status')})",
                                extra_error_code="recording_not_found")
        return "audio/wav", iter([self._transcode(r.content, "wav") or r.content])

    # sox output options per format the adapter can deliver: 8 kHz mono, as a phone call is
    TRANSCODE = {
        "wav": ["-t", "wav", "-e", "signed-integer", "-b", "16", "-r", "8000", "-c", "1"],
        "mp3": ["-t", "mp3", "-r", "8000", "-c", "1", "-C", "16"],
    }

    @classmethod
    def _transcode(cls, data: bytes, file_format: str) -> Optional[bytes]:
        """Re-encode a WAV (PCM or GSM 6.10) with sox; None when sox is missing or fails"""
        if not shutil.which("sox"):
            return None
        try:
            out = subprocess.run(["sox", "-q", "-t", "wav", "-", *cls.TRANSCODE[file_format], "-"],
                                 input=data, capture_output=True, timeout=30, check=True).stdout
            return out or None
        except (subprocess.SubprocessError, OSError) as e:
            logging.warning(f"Re-encoding audio to {file_format} failed: {e}")
            return None

    # ------------------------------------------------------------------ voicemail
    # NetSapiens keeps voicemail in folders: "new" (not heard) and "save" (heard and kept);
    # deleting moves a message to its "trash" folder.
    VM_FOLDERS = ("new", "save")

    @staticmethod
    def _size_kb(text) -> int:
        """NetSapiens reports "57.86 KB"; the API's voicemail sizes are whole KB (Core
        compares them with its forwarding limit, VOICEMAIL_FORWARD_MAX_SIZE_KB)"""
        try:
            num, unit = str(text).split()
            kb = float(num) * {"B": 1 / 1024, "KB": 1, "MB": 1024}[unit.upper()]
        except (ValueError, TypeError, KeyError):
            return 0
        return math.ceil(kb)

    def _vm_all(self, user_id: str) -> List[dict]:
        uid, _ = self.split_uid(user_id)
        out = []
        for folder in self.VM_FOLDERS:
            r = self._ns("GET", user_id, f"/users/{uid}/voicemails/{folder}")
            if r.status_code == 200:
                out += [dict(m, _folder=folder) for m in (r.json() or [])]
        return out

    def _vm_find(self, user_id: str, message_id: str) -> dict:
        for m in self._vm_all(user_id):
            if m.get("filename") == message_id:
                return m
        raise_webtrit_error(404, error_message="Voicemail message not found", extra_error_code="message_not_found")

    def _vm_model(self, m: dict, user_id: str) -> dict:
        created = m.get("created-datetime")
        return dict(
            id=m["filename"],
            type=VoicemailMessageType.VOICE,
            duration=float(m.get("file-duration-seconds") or 0),
            size=self._size_kb(m.get("file-size-kilobytes")),
            date=datetime.fromisoformat(created) if created else datetime.now(timezone.utc),
            seen=m["_folder"] != "new",
            saved=m["_folder"] == "save",
            # the live API answers voicemail-from-*, the API reference still shows FromUser / FromName
            sender=str(m.get("voicemail-from-user") or m.get("FromUser") or m.get("voicemail-from-name") or ""),
            receiver=self.split_uid(user_id)[0],
        )

    def retrieve_voicemails(self, session, user, from_date=None, to_date=None) -> UserVoicemailsResponse:
        msgs = [self._vm_model(m, user.user_id) for m in self._vm_all(user.user_id)]

        def as_dt(x):
            if x is None:
                return None
            d = x if isinstance(x, datetime) else datetime.fromisoformat(str(x).replace("Z", "+00:00"))
            # clients send plain dates (2026-11-14), which parse as naive
            return d if d.tzinfo else d.replace(tzinfo=timezone.utc)

        f, t = as_dt(from_date), as_dt(to_date)
        if f:
            msgs = [m for m in msgs if m["date"] >= f]
        if t:
            msgs = [m for m in msgs if m["date"] <= t]
        msgs.sort(key=lambda m: m["date"], reverse=True)
        return UserVoicemailsResponse(messages=[VoicemailMessage(**m) for m in msgs],
                                      has_new_messages=any(not m["seen"] for m in msgs))

    def retrieve_voicemail_message_details(self, session, user, message_id) -> VoicemailMessageDetails:
        m = self._vm_find(user.user_id, message_id)
        data = self._vm_model(m, user.user_id)
        data["sender"] = data["sender"] or "unknown"
        return VoicemailMessageDetails(**data, attachments=[VoicemailMessageAttachment(
            type="audio", subtype="wav", size=data["size"], filename=m["filename"])])

    def retrieve_voicemail_message_attachment(self, session, message_id, file_format) -> tuple:
        """NetSapiens serves wav. mp3 is what Core asks for when it keeps a copy of a forwarded
        message, so it is re-encoded with sox; without sox only wav is offered."""
        file_format = (file_format or "wav").lower()
        if file_format not in self.TRANSCODE or (file_format != "wav" and not shutil.which("sox")):
            raise_webtrit_error(422, error_message=f"{file_format} is not available from NetSapiens",
                                extra_error_code="unsupported_file_format")
        m = self._vm_find(self._id(session.user_id), message_id)
        if file_format == "wav":
            r = requests.get(m["file-access-url"], stream=True, timeout=30)
            if r.status_code != 200:
                raise_webtrit_error(404, error_message="Voicemail audio not available", extra_error_code="message_not_found")
            return r.headers.get("Content-Type", "audio/wav"), r.iter_content(8192)
        r = requests.get(m["file-access-url"], timeout=30)
        if r.status_code != 200 or not r.content:
            raise_webtrit_error(404, error_message="Voicemail audio not available", extra_error_code="message_not_found")
        data = self._transcode(r.content, file_format)
        if data is None:
            raise_webtrit_error(500, error_message=f"Could not convert the voicemail to {file_format}")
        return "audio/mpeg", iter([data])

    def patch_voicemail_message(self, session, message_id, body) -> UserVoicemailMessagePatch:
        user_id = self._id(session.user_id)
        m = self._vm_find(user_id, message_id)
        uid, _ = self.split_uid(user_id)
        # NetSapiens has one transition: new -> save (heard and kept); it cannot be undone, so
        # a request to take a heard message back to unheard is refused rather than reported done
        if m["_folder"] == "save" and body.seen is False:
            raise_webtrit_error(422, error_message="NetSapiens cannot mark a heard voicemail unheard again",
                                extra_error_code="unsupported_operation")
        if m["_folder"] == "save" and body.saved is False:
            raise_webtrit_error(422, error_message="NetSapiens cannot move a voicemail out of its saved folder",
                                extra_error_code="unsupported_operation")
        if m["_folder"] == "new" and body.seen and body.saved is False:
            raise_webtrit_error(422, error_message="NetSapiens keeps a heard voicemail in its saved folder",
                                extra_error_code="unsupported_operation")
        if m["_folder"] == "new" and body.saved and body.seen is False:
            raise_webtrit_error(422, error_message="NetSapiens marks a saved voicemail heard",
                                extra_error_code="unsupported_operation")
        if (body.seen or body.saved) and m["_folder"] == "new":
            r = self._ns("PATCH", user_id, f"/users/{uid}/voicemails/new/{message_id}/save")
            if r.status_code == 404:
                raise_webtrit_error(404, error_message=f"NetSapiens could not save the message: HTTP {r.status_code}")
            if r.status_code >= 400:
                # a refusal by NetSapiens, not by this user's request
                raise_webtrit_error(500, error_message=f"NetSapiens could not save the message: HTTP {r.status_code}",
                                    extra_error_code="external_api_issue")
            m["_folder"] = "save"
        return UserVoicemailMessagePatch(seen=m["_folder"] != "new", saved=m["_folder"] == "save")

    def delete_voicemail_message(self, session, message_id) -> None:
        user_id = self._id(session.user_id)
        m = self._vm_find(user_id, message_id)
        uid, _ = self.split_uid(user_id)
        r = self._ns("DELETE", user_id, f"/users/{uid}/voicemails/{m['_folder']}/{message_id}")
        if r.status_code >= 400:
            raise_webtrit_error(r.status_code, error_message=f"NetSapiens refused the delete: HTTP {r.status_code}")

    def forward_voicemail_message(self, session, message_id, to_user_id) -> None:
        """NetSapiens' own forward: the recipient gets the message as a new one in their mailbox.
        NetSapiens forwards only a saved message ("Source file not valid" from new), so an
        unheard one is saved first: forwarding marks it heard, also when the forward then fails.
        A 404 from the forward is reported as recipient_not_found, though a message deleted in
        between would answer the same. NetSapiens answers 507 ("Insufficient storage") both for
        a full mailbox and for a user it does not have, so the recipient is looked up first."""
        user_id = self._id(session.user_id)
        uid, domain = self.split_uid(user_id)
        to_uid, to_domain = self.split_uid(str(to_user_id))
        if not to_uid or to_domain != domain:
            raise_webtrit_error(404, error_message=f"No user {to_user_id} in the domain {domain}",
                                extra_error_code="recipient_not_found")
        if not self._user_exists(user_id, to_uid):
            raise_webtrit_error(404, error_message=f"NetSapiens has no user {to_user_id}",
                                extra_error_code="recipient_not_found")
        m = self._vm_find(user_id, message_id)
        if m["_folder"] == "new":
            s = self._ns("PATCH", user_id, f"/users/{uid}/voicemails/new/{message_id}/save")
            if s.status_code >= 400:
                # the forward would only fail with "Source file not valid", hiding this cause
                save_refused = f"NetSapiens could not save the message before forwarding it: HTTP {s.status_code}"
                if s.status_code == 404:
                    raise_webtrit_error(404, error_message=save_refused)
                raise_webtrit_error(500, error_message=save_refused, extra_error_code="external_api_issue")
        r = self._ns("PATCH", user_id, f"/users/{uid}/voicemails/save/{message_id}/forward",
                     json={"voicemail-forward-new-destination": to_uid})
        if r.status_code == 507:
            # what NetSapiens answers for a mailbox that cannot take it (and for no mailbox at all)
            raise_webtrit_error(422, error_message=f"The mailbox of {to_user_id} cannot take the message",
                                extra_error_code="recipient_mailbox_full")
        if r.status_code == 404:
            # the message was found above, so what NetSapiens does not know is the recipient
            raise_webtrit_error(404, error_message=f"NetSapiens has no user {to_user_id}",
                                extra_error_code="recipient_not_found")
        if r.status_code >= 400:
            # a refusal by NetSapiens (its domain key, an outage), not by this user's request
            raise_webtrit_error(500, error_message=f"NetSapiens refused the forward: HTTP {r.status_code}",
                                extra_error_code="external_api_issue")

    def _user_exists(self, user_id: str, other: str) -> bool:
        """Whether NetSapiens has the user `other` in the domain of `user_id`; when it cannot
        say (no access, an outage), taken as yes, and the forward itself answers"""
        try:
            r = self._ns("GET", user_id, f"/users/{quote(other, safe='')}")
        except requests.RequestException as e:
            logging.warning(f"Could not look up the user {other}: {e}")
            return True
        if r.status_code not in (200, 404):
            logging.warning(f"NetSapiens answered HTTP {r.status_code} on the user {other}")
        return r.status_code != 404

    # ------------------------------------------------------------------ call queues
    def _call_queue_read(self, user_id: str, path: str) -> Tuple[list, bool]:
        """A list of the user's domain, or [] when the domain key may not read it; and whether
        it is only the user's own view (API v1, a user that may not read the domain's queues)"""
        try:
            r = self._ns("GET", user_id, path)
            if r.status_code in (403, 404):
                # a key without the call center scope: no queues, so the screen is hidden
                logging.warning(f"NetSapiens answered HTTP {r.status_code} on {path}: no call queues shown")
                return [], False
            if r.status_code != 200:
                raise_webtrit_error(500, error_message=f"NetSapiens did not list {path[1:]}: HTTP {r.status_code}",
                                    extra_error_code="external_api_issue")
            body = r.json()
        except (requests.RequestException, ValueError) as e:
            logging.warning(f"Could not read {path} from NetSapiens: {e}")
            raise_webtrit_error(500, error_message=f"NetSapiens did not list {path[1:]}",
                                extra_error_code="external_api_issue")
        return (body if isinstance(body, list) else []), bool(getattr(r, "per_user", False))

    def _call_queue_key(self, user_id: str):
        """Whose call queue rows a user gets: its domain's, shared by its users, or (API v1, a
        user that may not read the domain's queues) its own, never shown to another user"""
        _, domain = self.split_uid(user_id)
        client = self._client_for(domain)
        if client and client.is_v1 and not self._v1(client).reads_domain(domain, self._actor(user_id)):
            return domain, user_id.lower()
        return domain

    def _call_queue_rows(self, user_id: str, fresh: bool = False) -> Tuple[Dict[str, dict], List[dict]]:
        """The queues of the user's domain by id, and every agent row of it (one per agent and queue).
        One read at a time per domain: the polls that miss the cache together wait for it."""
        key = self._call_queue_key(user_id)
        with self._call_queues_lock:
            cached = self._call_queues_cache.get(key)
            if cached and not fresh and time.monotonic() - cached[0] < CALL_QUEUES_CACHE_TTL:
                return cached[1], cached[2]
            read_lock = self._call_queue_read_locks.setdefault(key, threading.Lock())
        with read_lock:
            with self._call_queues_lock:
                cached = self._call_queues_cache.get(key)
                if cached and not fresh and time.monotonic() - cached[0] < CALL_QUEUES_CACHE_TTL:
                    return cached[1], cached[2]
            read_at = time.monotonic()
            queue_list, per_user = self._call_queue_read(user_id, "/callqueues")
            queues = {str(q.get("callqueue")): q for q in queue_list if q.get("callqueue") is not None}
            # per queue: the domain's /agents lists the agents of one queue only
            agents = []
            for queue in queues:
                rows, own = self._call_queue_read(user_id, f"/callqueues/{quote(queue, safe='')}/agents")
                agents.extend(rows)
                per_user = per_user or own
            if per_user and key == self.split_uid(user_id)[1]:
                # the domain's read was refused on the way: the user's own view is not the domain's
                key = (key, user_id.lower())
            with self._call_queues_lock:
                self._call_queues_cache[key] = (read_at, queues, agents)
        return queues, agents

    def _agent_ids(self, user_id: str, strict: bool = False) -> set:
        """What the user's agent rows can be: the user itself (1001@domain) or one of its
        devices (sip:1001a@domain), compared without "sip:" and case. When the devices cannot
        be read, only the user itself; `strict` (before a change) refuses instead, as a queue
        the user is in only through a device would otherwise look like one of others"""
        uid, domain = self.split_uid(user_id)
        with self._call_queues_lock:
            cached = self._agent_ids_cache.get(user_id)
            if cached and time.monotonic() - cached[0] < CALL_QUEUES_CACHE_TTL:
                return cached[1]
        ids = {f"{uid}@{domain}".lower()}
        read_at = time.monotonic()
        try:
            r = self._ns("GET", user_id, f"/users/{uid}/devices")
            problem = None if r.status_code == 200 else f"HTTP {r.status_code}"
            devices = r.json() if r.status_code == 200 else []
        except (requests.RequestException, ValueError) as e:
            problem, devices = str(e), []
        if problem:
            logging.warning(f"Could not read the devices of {user_id}: {problem}")
            if strict:
                raise_webtrit_error(500, error_message=f"NetSapiens did not list the devices of {user_id}",
                                    extra_error_code="external_api_issue")
            return ids
        for d in devices if isinstance(devices, list) else []:
            if d.get("device"):
                ids.add(f"{d['device']}@{domain}".lower())
        with self._call_queues_lock:
            self._agent_ids_cache[user_id] = (read_at, ids)
        return ids

    @staticmethod
    def _agent_key(row: dict) -> str:
        agent_id = str(row.get("callqueue-agent-id") or "").lower()
        return agent_id[4:] if agent_id.startswith("sip:") else agent_id

    @staticmethod
    def _logged_in(row: dict) -> bool:
        return row.get("callqueue-agent-availability-type") in AGENT_LOGGED_IN

    def _expect_login(self, domain: str, queue_id: str, row: dict, logged_in: bool):
        """NetSapiens accepted a change (202) it shows only a second or two later: until it
        does, or for CALL_QUEUE_APPLY_WINDOW at most, every read gives the state asked for"""
        with self._call_queues_lock:
            self._pending_logins[(domain, queue_id, self._agent_key(row))] = \
                (logged_in, time.monotonic() + CALL_QUEUE_APPLY_WINDOW)

    def _row_logged_in(self, domain: str, queue_id: str, row: dict) -> bool:
        key = (domain, queue_id, self._agent_key(row))
        shown = self._logged_in(row)
        with self._call_queues_lock:
            pending = self._pending_logins.get(key)
            if pending is None:
                return shown
            asked, until = pending
            if shown == asked or time.monotonic() >= until:
                # applied, or not within the window: what NetSapiens shows is the state
                del self._pending_logins[key]
                return shown
            return asked

    def _build_call_queues(self, domain: str, queues: Dict[str, dict], agents: List[dict],
                           mine: set) -> List[CallQueue]:
        """The queues the user is an agent of, with the changes NetSapiens has yet to show"""
        by_queue: Dict[str, List[dict]] = {}
        for row in agents:
            by_queue.setdefault(str(row.get("callqueue")), []).append(row)
        items = []
        for queue_id, rows in by_queue.items():
            if not any(self._agent_key(row) in mine for row in rows):
                continue
            states = [(self._agent_key(row) in mine, self._row_logged_in(domain, queue_id, row)) for row in rows]
            queue = queues.get(queue_id, {})
            waiting = queue.get("active-queued-calls-total-current")
            items.append(CallQueue(
                id=queue_id,
                name=queue.get("description") or queue_id,
                logged_in=any(state for own, state in states if own),
                agents_total=len(rows),
                agents_logged_in=sum(state for _, state in states),
                callers_waiting=int(waiting) if isinstance(waiting, (int, float)) or str(waiting).isdigit() else None,
            ))
        return sorted(items, key=lambda q: q.id)

    def _set_agent_login(self, user_id: str, queue_id: str, agent_id: str, logged_in: bool):
        action = "login" if logged_in else "logout"
        try:
            r = self._ns("PATCH", user_id, f"/callqueues/{queue_id}/agents/{quote(agent_id, safe='')}/{action}")
        except requests.RequestException as e:
            logging.warning(f"Could not send the agent {action} to NetSapiens: {e}")
            raise_webtrit_error(500, error_message=f"NetSapiens did not take the agent {action}",
                                extra_error_code="external_api_issue")
        if r.status_code == 404:
            raise_webtrit_error(404, error_message=f"The user is not an agent of a call queue with such id: {queue_id}",
                                extra_error_code="call_queue_not_found")
        if r.status_code >= 400:
            raise_webtrit_error(500, error_message=f"NetSapiens refused the agent {action}: HTTP {r.status_code}",
                                extra_error_code="external_api_issue")

    def retrieve_call_queues(self, session: SessionInfo, user: UserInfo) -> UserCallQueuesResponse:
        """The call queues the user (or one of its devices) is an agent of. Empty when the user
        is not an agent of any queue, which hides the feature in the app"""
        user_id = self._id(session.user_id)
        _, domain = self.split_uid(user_id)
        queues, agents = self._call_queue_rows(user_id)
        return UserCallQueuesResponse(items=self._build_call_queues(domain, queues, agents, self._agent_ids(user_id)))

    def set_call_queue_login(self, session: SessionInfo, user: UserInfo,
                             queue_id: str, logged_in: bool) -> CallQueue:
        """Logs every agent row of the user in the queue in or out"""
        user_id = self._id(session.user_id)
        _, domain = self.split_uid(user_id)
        queues, agents = self._call_queue_rows(user_id, fresh=True)
        mine = self._agent_ids(user_id, strict=True)
        own = [row for row in agents if str(row.get("callqueue")) == str(queue_id) and self._agent_key(row) in mine]
        if not own:
            raise_webtrit_error(404, error_message=f"The user is not an agent of a call queue with such id: {queue_id}",
                                extra_error_code="call_queue_not_found")
        for row in own:
            self._set_agent_login(user_id, str(queue_id), row["callqueue-agent-id"], logged_in)
            self._expect_login(domain, str(queue_id), row, logged_in)
        items = self._build_call_queues(domain, queues, agents, mine)
        return next(q for q in items if q.id == str(queue_id))

    def set_all_call_queues_login(self, session: SessionInfo, user: UserInfo,
                                  logged_in: bool) -> UserCallQueuesResponse:
        """One request per agent id of the user ("all" queues), not one per queue"""
        user_id = self._id(session.user_id)
        _, domain = self.split_uid(user_id)
        queues, agents = self._call_queue_rows(user_id, fresh=True)
        mine = self._agent_ids(user_id, strict=True)
        own = [row for row in agents if self._agent_key(row) in mine]
        for agent_id in sorted({row["callqueue-agent-id"] for row in own}):
            self._set_agent_login(user_id, "all", agent_id, logged_in)
            for row in own:
                if row["callqueue-agent-id"] == agent_id:
                    self._expect_login(domain, str(row.get("callqueue")), row, logged_in)
        return UserCallQueuesResponse(items=self._build_call_queues(domain, queues, agents, mine))

    # ------------------------------------------------------------------ mapping
    def netsapiens_to_webtrit_obj(self, ext: dict, produce_user_info=True,
                                  client: Optional[NetsapiensClient] = None):
        """Convert an extension (device + user) returned by the NetSapiens API into
        an EndUser (with SIP credentials) or a ContactInfo."""

        def parse_sip_uri(sip_uri: str):
            """
            Parses a SIP URI into protocol, username, hostname, and optional port
                (default port = 5060).

            Args:
                sip_uri (str): The SIP URI to parse (e.g., "sip:100@engagep2p:5061").

            Returns:
                dict: A dictionary containing protocol, username, hostname, and port.
            """
            pattern = r'(?P<protocol>\w+):(?P<username>[\w]+)@(?P<hostname>[\w.]+)(?::(?P<port>\d+))?'
            match = re.match(pattern, sip_uri)

            if not match:
                raise ValueError(f"Invalid SIP URI format: {sip_uri}")

            components = match.groupdict()
            return {
                "protocol": components["protocol"],
                "username": components["username"],
                "hostname": components["hostname"],
                "port": int(components["port"]) if components["port"] else client.default_sip_port,
            }

        firstname = ext.get("name-first-name", ext.get("name-full-name", ""))
        lastname = ext.get("name-last-name", "")

        data = {
            "company_name": ext.get("domain", ""),
            "first_name": firstname,
            "last_name": lastname,
            # Core maps over sms / additional: null there fails the sign-in
            "numbers": Numbers(
                ext=str(ext.get("user", "")),
                main=str(ext.get("user", "")),
                additional=[],
                sms=[],
            ),
            # NetSapiens has no billing: without a balance the clients show none
        }
        display_name = ext.get("name-full-name", f"{lastname}, {firstname}")

        if email := ext.get("email", None):
            data["email"] = email

        if produce_user_info:
            sip_info = parse_sip_uri(ext.get("device-sip-registration-uri", ""))
            core_server = ext.get("core-server")
            outbound_proxy = SIPServer(
                host=core_server if core_server else client.default_sip_outbound_proxy,
                port=client.default_sip_port,
            )
            data["sip"] = SIPInfo(
                username=ext.get("device"),
                display_name=display_name,
                password=ext.get("device-sip-registration-password", ""),
                sip_server=SIPServer(
                    host=sip_info.get("hostname"),
                    port=sip_info.get("port")),
                outbound_proxy_server=outbound_proxy,
                registrar_server=outbound_proxy,
            )
            return EndUser(**data)
        else:
            # without an id every contact looks the same to a client (favorites, name lookup)
            data["user_id"] = ext.get("uid")
            data["sip_status"] = SIPRegistrationStatus.registered \
                if ext.get("device-sip-registration-state", "") == "registered" else SIPRegistrationStatus.notregistered
            try:
                return ContactInfo(**data)
            except ValidationError:
                data.pop("email", None)
                return ContactInfo(**data)

    def map_disconnect_status(self, duration: int, status: str) -> ConnectStatus:
        """Map Netsapiens disconnect status to WebTrit CDR status"""
        if "Bye" in status:
            # disconnect by user
            return ConnectStatus.accepted if duration > 0 else ConnectStatus.missed

        if "Cancel" in status:
            return ConnectStatus.declined

        return ConnectStatus.error

    # Where NetSapiens ends a call its mailbox took: the greeting (SpeakAccount, played by the
    # media server sip:nms@<core>) and the recording (VMail, sip:record-vmail@<domain>)
    VOICEMAIL_TERM_TO = {"vmail", "speakaccount"}
    VOICEMAIL_TERM_MATCH = ("sip:record-vmail@", "sip:nms@")

    @classmethod
    def _answered_by_voicemail(cls, cdr: dict, me: Optional[str] = None) -> bool:
        """The mailbox took the call - and when `me` is known, `me`'s own mailbox"""
        term_user = cdr.get("call-term-user")
        if me is not None and term_user is not None and str(term_user) != str(me):
            return False
        return (str(cdr.get("call-term-to-uri") or "").lower() in cls.VOICEMAIL_TERM_TO
                or str(cdr.get("call-term-match-uri") or "").startswith(cls.VOICEMAIL_TERM_MATCH))

    def netsapiens_to_webtrit_cdr(self, cdr: dict, me: Optional[str] = None) -> CDRInfo:
        """Convert a NetSapiens CDR into a WebTrit one, as seen by the user `me` (extension number).

        - caller / callee are user numbers (call-orig-user, call-orig-to-user), not device names;
        - the direction is relative to `me`: call-direction is not "incoming for this user";
        - the duration is the talk time; an unanswered incoming call is missed."""
        try:
            x = cdr.get("call-start-datetime")
            start = datetime.fromisoformat(x) if x else None
        except (ValueError, TypeError) as e:
            logging.error(f"Invalid datetime format for call-start-datetime: {cdr.get('call-start-datetime')} {e}")
            start = None
        talk = int(cdr.get("call-talking-duration-seconds") or 0)
        total = int(cdr.get("call-total-duration-seconds") or 0)
        end = start + timedelta(seconds=total) if start else None

        caller = str(cdr.get("call-orig-user") or cdr.get("call-orig-from-user") or cdr.get("call-orig-caller-id") or "")
        callee = str(cdr.get("call-orig-to-user") or cdr.get("call-orig-request-user") or "")
        # NetSapiens marks the leg a call was transferred to with an "X" in front of the user
        reached = {str(cdr.get(k)) for k in ("call-term-user", "call-through-user") if cdr.get(k)}
        if callee[:1] == "X" and (callee[1:] in reached or callee[1:].isdigit()):
            callee = callee[1:]
        if me is not None:
            incoming = caller != str(me)
        else:
            incoming = cdr.get("call-direction") == 1
        answered = bool(cdr.get("call-answer-datetime")) and talk > 0
        if incoming and answered and self._answered_by_voicemail(cdr, me):
            # the user's own mailbox took it: for the user it is a missed call, which rang
            # from the start of the call, not from when the mailbox picked up
            answered, talk = False, 0
            try:
                x = cdr.get("call-batch-start-datetime")
                start = datetime.fromisoformat(x) if x else start
            except (ValueError, TypeError):
                pass
        reason = cdr.get("call-disconnect-reason-text") or ""
        if answered:
            status = ConnectStatus.accepted
        elif incoming:
            status = ConnectStatus.missed
        elif "Cancel" in reason:
            status = ConnectStatus.declined
        else:
            status = ConnectStatus.failed

        call_id = cdr.get("call-orig-call-id")
        return CDRInfo(call_id=str(call_id) if call_id is not None else None,
                       direction=Direction.incoming if incoming else Direction.outgoing,
                       caller=caller,
                       callee=callee,
                       connect_time=start,
                       disconnect_time=end,
                       duration=talk,
                       status=status,
                       recording_id=None)
