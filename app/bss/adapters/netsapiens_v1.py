"""NetSapiens API v1 (`POST /ns-api/?object=...&action=...`, form fields) behind the API v2
paths the Netsapiens adapter uses.

NetSapiens systems older than v44 (e.g. 42.x) have no API v2. Instead of a second copy of
the adapter logic, this backend answers the v2 requests the adapter makes (the paths under
/ns-api/v2/domains/<domain>) with v2-shaped data read through API v1, so the logic above it
(call history, missed calls, voicemail rules, DIDs, call queues) is the same for both.

Field mapping notes, where v1 and v2 differ:
- times are Unix timestamps in v1 (CDR) or "YYYY-MM-DD HH:MM:SS" in UTC (voicemail,
  recordings); v2 gives ISO 8601 with +00:00
- a CDR's v2 call-* fields are the v1 CdrR (raw CDR) fields: orig_sub -> call-orig-user,
  term_sub -> call-term-user, by_sub -> call-through-user, orig_to_user -> call-orig-to-user ...
- voicemail of a folder is an object keyed by file name (a list when empty); the message is
  addressed by its file name ("index"); moving new -> save is an update with new_type, a
  forward an update with forward=<user>
- a call queue agent is "device_aor" (user@domain or device@domain); entry_option
  "immediate" is v2's availability "automatic" (logged in), "manual" is "manual"
- a DID is a "DID Table" dial rule: matchrule sip:<number>@*, to_user
"""
import json
import logging
import random
import re
import threading
import time
from datetime import datetime, timedelta, timezone
from typing import Callable, Dict, List, Optional, Tuple
from urllib.parse import unquote

import requests

NS_V1_TIMEOUT = 20
# a 429 is retried this many times, waiting what NetSapiens asks (capped)
RATE_LIMIT_RETRIES = 2
RATE_LIMIT_MAX_WAIT = 5.0
# reads shared by all users of a domain, kept this long (seconds): DIDs, the domain's devices
# and users change rarely, and every page of contacts or history needs them
DOMAIN_CACHE_TTL = 30
# recording lookups of a history page: a found one this long, a missing one shorter
RECORDING_CACHE_TTL = 120
RECORDING_MISS_CACHE_TTL = 30
# v1 finds a recording only by its call id, one request each: a history page asks for this
# many it does not know yet, the others show up on a later read
RECORDING_LOOKUPS_PER_PAGE = 10
# the call ids of a user's recent calls (which recordings it may get), kept this long
USER_CALLS_TTL = 600
# a service token NetSapiens refuses is replaced at most this often: a burst of 401s does
# not turn into a burst of sign-ins against the client's rate limit
TOKEN_RENEW_MIN_INTERVAL = 10
# a service account NetSapiens refused to sign in is not tried again for this long: its users
# act with their own tokens meanwhile, and the client's rate limit is not spent on it
SERVICE_SIGN_IN_RETRY = 60
# subscriber account_status values of a user that may not sign in or refresh (best effort:
# NetSapiens documents no list; 42.2.4 shows "standard", the v45 sandbox "pwd reset")
BLOCKED_ACCOUNT_STATUS = ("lock", "disab", "suspend", "inactive", "deleted")

# NetSapiens scopes whose own token reads the whole domain (its users, devices, call queues);
# a Basic or Simple User reads only what is its own
DOMAIN_SCOPES = ("office manager", "reseller", "super user")
# a user's own call queue agent rows, kept this long: one read serves every queue of a poll
OWN_AGENTS_TTL = 5
# contact presence of a colleague without a registered device
OFFLINE_PRESENCE = ("", "inactive", "offline", "unavailable")

V2_FOLDER = {"new": "vmail/new", "save": "vmail/save", "trash": "trash"}
# v1 entry_option -> v2 callqueue-agent-availability-type
AGENT_AVAILABILITY = {"immediate": "automatic", "manual": "manual", "offnet": "offnet-automatic"}


def rate_limit_wait(headers) -> float:
    """How long NetSapiens asks to wait after a 429: Retry-After, or the t= of RateLimit"""
    headers = headers or {}
    value = headers.get("Retry-After")
    if value is None:
        m = re.search(r"\bt=(\d+(?:\.\d+)?)", str(headers.get("RateLimit") or ""))
        value = m.group(1) if m else None
    try:
        wait = float(value) if value is not None else 1.0
    except ValueError:
        wait = 1.0
    return max(0.0, min(wait, RATE_LIMIT_MAX_WAIT))


def with_rate_limit_retry(send: Callable[[], requests.Response],
                          sleep: Optional[Callable[[float], None]] = None) -> requests.Response:
    """Send, and on 429 wait as asked and send again, a couple of times at most"""
    r = send()
    for _ in range(RATE_LIMIT_RETRIES):
        if r.status_code != 429:
            break
        (sleep or time.sleep)(rate_limit_wait(r.headers))
        r = send()
    return r


class UserTokenRefused(Exception):
    """NetSapiens refused a user's own token itself (expired, revoked), not just its scope"""


class Actor:
    """A signed-in user acting with its own NetSapiens token"""

    def __init__(self, user_id: str, token: str, scope: Optional[str] = ""):
        self.user_id = user_id
        self.token = token
        self.scope = scope or ""

    @property
    def reads_domain(self) -> bool:
        return self.scope.strip().lower() in DOMAIN_SCOPES

    def is_user(self, user, domain) -> bool:
        return f"{user}@{domain}".lower() == self.user_id.lower()


def scope_refused(status: int, data=None) -> bool:
    """Whether NetSapiens refused a request for the scope of its token: 403, or 401 with
    "Invalid Scope" (42.x); a 401 without it refuses the token itself"""
    return status == 403 or (status == 401 and "scope" in json.dumps(data).lower())


class V1Response:
    """The part of requests.Response the adapter reads, for data mapped from API v1.
    `per_user`: the data is the user's own view, not the domain's (it may not read that)"""

    def __init__(self, status_code: int, data=None, headers: Optional[dict] = None, per_user: bool = False):
        self.status_code = status_code
        self.per_user = per_user
        self._data = data
        self.headers = headers or {}
        self.content = b"" if data is None else json.dumps(data).encode()
        self.text = self.content.decode()

    def json(self):
        if self._data is None:
            raise ValueError("No JSON body")
        return self._data


def iso_from_epoch(value) -> Optional[str]:
    try:
        ts = int(float(value))
    except (TypeError, ValueError):
        return None
    if ts <= 0:
        return None
    return datetime.fromtimestamp(ts, timezone.utc).isoformat()


def iso_from_utc_text(value) -> Optional[str]:
    """v1 "2026-11-30 08:15:43" (UTC) -> "2026-11-30T08:15:43+00:00" """
    if not value:
        return None
    try:
        return datetime.strptime(str(value), "%Y-%m-%d %H:%M:%S").replace(tzinfo=timezone.utc).isoformat()
    except ValueError:
        return None


def _int(value, default=None):
    try:
        return int(float(value))
    except (TypeError, ValueError):
        return default


def _num_or_text(value):
    """v2 gives the user columns of a CDR as numbers when they are digits"""
    if value is None or value == "":
        return None
    text = str(value)
    return int(text) if text.isdigit() and not text.startswith("0") else text


# ---------------------------------------------------------------- v1 -> v2 shapes
def device_v2(d: dict) -> dict:
    aor = str(d.get("aor") or "")
    m = re.match(r"(?:sips?:)?([^@]+)@(.+)", aor)
    device, domain = (m.group(1), m.group(2)) if m else ("", d.get("subscriber_domain") or "")
    mode = str(d.get("mode") or "")
    return {
        "device": device,
        "user": str(d.get("subscriber_name") or d.get("aor_user") or ""),
        "domain": d.get("subscriber_domain") or domain,
        "device-sip-registration-uri": f"sip:{device}@{domain}" if device else "",
        # v1 mode "registered_endpoint" / "unregistered_endpoint" (empty when never registered)
        "device-sip-registration-state": "registered" if mode.startswith("registered") else "unregistered",
        "device-sip-registration-password": d.get("authentication_key") or "",
        # v1 "hostname" is the node the device last registered at, not a server for clients:
        # registering there directly fails, so the configured outbound proxy is used
        "core-server": None,
        "login-username": d.get("sub_login") or "",
        "name-full-name": d.get("sub_fullname") or "",
    }


def device_state_v2(d: dict) -> dict:
    """A device of the domain's list: only who it is and whether it is registered, no password"""
    device = device_v2(d)
    device.pop("device-sip-registration-password", None)
    return device


def account_blocked(subscriber: dict) -> bool:
    status = str(subscriber.get("account_status") or "").lower()
    return any(word in status for word in BLOCKED_ACCOUNT_STATUS)


def contact_v2(s: dict) -> dict:
    user, domain = str(s.get("user") or ""), s.get("domain") or ""
    return {
        "user": user,
        "domain": domain,
        "name-last-name": s.get("last_name") or "",
        "name-first-name": s.get("first_name") or "",
        "email": s.get("email") or "",
        "department": s.get("group") or "",
        "site": s.get("site") or "",
        "uid": f"{user}@{domain}",
        "user-presence-status": s.get("presence") or "",
    }


def cdr_v2(c: dict) -> dict:
    """A v1 cdr2 row (with its raw CdrR) as the v2 CDR fields the adapter reads"""
    r = c.get("CdrR") if isinstance(c.get("CdrR"), dict) else {}

    def g(key):
        return r.get(key) if r.get(key) not in (None, "") else c.get(key)

    return {
        "id": c.get("cdr_id") or r.get("id"),
        "domain": c.get("domain"),
        "uid": c.get("uid"),
        "call-direction": _int(c.get("type")),
        "call-start-datetime": iso_from_epoch(g("time_start")),
        "call-answer-datetime": iso_from_epoch(g("time_answer")),
        "call-batch-start-datetime": iso_from_epoch(r.get("batch_tim_beg")),
        "call-disconnect-datetime": iso_from_epoch(g("time_release")),
        "call-talking-duration-seconds": _int(r.get("time_talking"), _int(c.get("duration"), 0)),
        "call-total-duration-seconds": _int(g("duration"), 0),
        "call-disconnect-reason-text": r.get("release_text") or "",
        "call-orig-call-id": r.get("orig_callid"),
        "call-term-call-id": r.get("term_callid"),
        "call-orig-user": _num_or_text(r.get("orig_sub")),
        "call-orig-from-user": r.get("orig_from_user"),
        "call-orig-from-name": r.get("orig_from_name"),
        "call-orig-caller-id": r.get("orig_id"),
        "call-orig-to-user": r.get("orig_to_user"),
        "call-orig-request-user": _num_or_text(r.get("orig_req_user")),
        "call-term-user": _num_or_text(r.get("term_sub")),
        "call-term-to-uri": r.get("term_to_uri"),
        "call-term-match-uri": r.get("term_match"),
        "call-through-user": _num_or_text(r.get("by_sub")),
        "call-through-action": r.get("by_action"),
        "name": c.get("name"),
        "number": c.get("number"),
    }


def voicemail_v2(m: dict) -> dict:
    return {
        "filename": m.get("filename"),
        # what v2 reports is the recorder's duration; "length" is rounded down
        "file-duration-seconds": _int(m.get("NmsRecDuration"), _int(m.get("length"), 0)),
        "file-size-kilobytes": m.get("filesize"),
        "created-datetime": iso_from_utc_text(m.get("filedate")),
        "file-access-url": m.get("remotepath"),
        "voicemail-from-name": m.get("FromName"),
        "voicemail-from-user": m.get("FromUser"),
        "voicemail-from-host": m.get("FromHost"),
        "voicemail-from-caller-id-number": m.get("NmsAni"),
    }


def recording_v2(r: dict) -> dict:
    return {
        "call-recording-status": r.get("status"),
        "call-id": r.get("call_id"),
        "call-recording-started-datetime": iso_from_utc_text(r.get("time_open")),
        "call-recording-ended-datetime": iso_from_utc_text(r.get("time_close")),
        "file-duration-seconds": _int(r.get("duration"), 0),
        "file-access-url": r.get("url"),
    }


def phonenumber_v2(p: dict) -> Optional[dict]:
    m = re.match(r"(?:sips?:)?\+?(\d+)@", str(p.get("matchrule") or ""))
    if not m:
        return None
    responder = str(p.get("responder") or "")
    return {
        "domain": p.get("dialrule_domain") or p.get("domain_owner") or "",
        "phonenumber": m.group(1),
        # sip:start@to-user -> to-user
        "dial-rule-application": responder.split("@", 1)[1] if "@" in responder else responder,
        "dial-rule-description": p.get("plan_description") or "",
        "dial-rule-translation-destination-host": p.get("to_host") or "",
        "dial-rule-translation-destination-user": p.get("to_user") or "",
        "enabled": p.get("enable") or "",
    }


def callqueue_v2(q: dict) -> dict:
    return {
        "callqueue": str(q.get("queue_name") or ""),
        "description": q.get("description") or "",
        "active-queued-calls-total-current": _int(q.get("queuedcall_count")),
        "agent_loggedin_count": _int(q.get("agent_loggedin_count")),
    }


def agent_v2(a: dict) -> dict:
    agent = str(a.get("device_aor") or "")
    device_entry = str(a.get("agent_type") or "") == "device"
    return {
        "callqueue": str(a.get("huntgroup_name") or ""),
        "callqueue-agent-id": f"sip:{agent}" if device_entry and not agent.startswith("sip:") else agent,
        "callqueue-agent-availability-type": AGENT_AVAILABILITY.get(str(a.get("entry_option") or ""),
                                                                    "disabled"),
        "callqueue-agent-entry-type": "device" if device_entry else "user",
    }


def _rows(data) -> list:
    """v1 answers a list, a single object, an object keyed by name, or nothing at all"""
    if data is None or data == "":
        return []
    if isinstance(data, list):
        return data
    if isinstance(data, dict):
        values = list(data.values())
        if values and all(isinstance(v, dict) for v in values) and not any(
                k in data for k in ("user", "aor", "filename", "queue_name")):
            return values
        return [data]
    return []


# ---------------------------------------------------------------- the backend
class NetsapiensV1Backend:
    """One NetSapiens system reached through API v1. A signed-in user's requests go with its
    own token (the `actor`, from the password grant at sign-in) and only with it, so a user
    of any domain of the client's reseller works and sees what NetSapiens lets it see: a
    Basic or Simple User, which may not read its domain's users, devices and call queues,
    gets its own view - colleagues from its contacts, only its own call queues. The entry's
    admin credential - the domain or reseller API key, or a service account (OAuth password
    grant with the client's client_id/client_secret and a user of Office Manager or Reseller
    scope) - serves only requests without a signed-in user (sign-in with an SSO token)."""

    def __init__(self, client, session: Optional[requests.Session] = None,
                 sleep: Optional[Callable[[float], None]] = None):
        self.client = client
        # resolved at each request, so a test can stub requests.post
        self.http = session
        self.sleep = sleep
        self._token: Optional[str] = None
        self._token_until = 0.0
        self._token_at = 0.0
        self._refresh_token: Optional[str] = None
        self._sign_in_failed_at = 0.0
        self.territory: Optional[str] = None
        self._token_lock = threading.Lock()
        self._cache: Dict[tuple, Tuple[float, object]] = {}
        self._cache_lock = threading.Lock()

    # ------------------------------------------------------------ transport and credentials
    @property
    def base(self) -> str:
        return f"{self.client.api_server.rstrip('/')}/ns-api/"

    @property
    def _http(self):
        return self.http or requests

    def token_request(self, fields: dict) -> requests.Response:
        return with_rate_limit_retry(lambda: self._http.post(
            f"{self.base}oauth2/token/", data=fields, timeout=NS_V1_TIMEOUT), self.sleep)

    def password_grant(self, username: str, password: str) -> Optional[dict]:
        """A token for a user by its password; None when NetSapiens refuses the login"""
        r = self.token_request(dict(grant_type="password", client_id=self.client.client_id,
                                    client_secret=self.client.client_secret,
                                    username=username, password=password))
        if r.status_code != 200:
            logging.info(f"NetSapiens refused the password sign-in of {username}: HTTP {r.status_code}")
            return None
        try:
            data = r.json()
        except ValueError:
            return None
        return data if isinstance(data, dict) and data.get("access_token") else None

    def _admin_token(self, refused: Optional[str] = None) -> str:
        """The admin credential; `refused` is a service token NetSapiens just refused: it is
        replaced unless another request did that already, or one was got a moment ago"""
        if self.client.api_key:
            return self.client.api_key
        if not (self.client.service_username and self.client.service_password and self.client.has_oauth_client):
            raise PermissionError("No API key and no service account for NetSapiens API v1")
        with self._token_lock:
            fresh = self._token and time.time() < self._token_until
            if refused is None and fresh:
                return self._token
            if refused is not None and self._token and self._token != refused:
                return self._token
            if refused is not None and time.time() - self._token_at < TOKEN_RENEW_MIN_INTERVAL:
                raise PermissionError("NetSapiens refused a service token got a moment ago")
            if time.time() - self._sign_in_failed_at < SERVICE_SIGN_IN_RETRY:
                raise PermissionError("NetSapiens refused the service account a moment ago")
            data = None
            if self._refresh_token:
                r = self.token_request(dict(grant_type="refresh_token", client_id=self.client.client_id,
                                            client_secret=self.client.client_secret,
                                            refresh_token=self._refresh_token))
                if r.status_code == 200:
                    try:
                        data = r.json()
                    except ValueError:
                        data = None
            if not (isinstance(data, dict) and data.get("access_token")):
                data = self.password_grant(self.client.service_username, self.client.service_password)
            if not data:
                self._token = None
                self._sign_in_failed_at = time.time()
                raise PermissionError("NetSapiens refused the service account")
            self._token = data["access_token"]
            self._token_at = time.time()
            self._refresh_token = data.get("refresh_token") or self._refresh_token
            self.territory = str(data.get("territory") or "") or self.territory
            # renew a minute before NetSapiens ends it
            self._token_until = time.time() + max(_int(data.get("expires_in"), 3600) - 60, 30)
            return self._token

    @property
    def has_admin(self) -> bool:
        """Whether the entry has a credential of its own: an API key or a service account"""
        c = self.client
        return bool(c.api_key or (c.service_username and c.service_password and c.has_oauth_client))

    def refresh_grant(self, refresh_token: str) -> Tuple[int, Optional[dict]]:
        """A new token of a user by its refresh token: (HTTP status, token data or None)"""
        r = self.token_request(dict(grant_type="refresh_token", client_id=self.client.client_id,
                                    client_secret=self.client.client_secret, refresh_token=refresh_token))
        data = None
        if r.status_code == 200:
            try:
                data = r.json()
            except ValueError:
                data = None
        return r.status_code, data if isinstance(data, dict) and data.get("access_token") else None

    def _send(self, form: dict, token: str) -> requests.Response:
        return with_rate_limit_retry(lambda: self._http.post(
            self.base, data=form, headers={"Authorization": f"Bearer {token}"},
            timeout=NS_V1_TIMEOUT), self.sleep)

    @staticmethod
    def _parsed(r: requests.Response):
        if not r.content:
            return None
        try:
            return r.json()
        except ValueError:
            return None

    def call(self, fields: dict, token: Optional[str] = None) -> Tuple[int, object, dict]:
        """One API v1 request: (status, parsed JSON or None, headers). With `token`, a user's
        own, as that user (UserTokenRefused when NetSapiens refuses the token itself); else
        with the admin credential"""
        form = dict(fields, format="json")
        if token is not None:
            r = self._send(form, token)
            data = self._parsed(r)
            if r.status_code == 401 and not scope_refused(r.status_code, data):
                raise UserTokenRefused(f"NetSapiens refused the user's token: HTTP {r.status_code}")
            return r.status_code, data, dict(r.headers or {})
        try:
            admin = self._admin_token()
        except PermissionError as e:
            logging.warning(str(e))
            return 401, None, {}
        r = self._send(form, admin)
        if r.status_code == 401 and not self.client.api_key and not scope_refused(401, self._parsed(r)):
            # the service token ended early (revoked, NetSapiens restarted): once more with a new one
            try:
                r = self._send(form, self._admin_token(refused=admin))
            except PermissionError as e:
                logging.warning(str(e))
                return 401, None, {}
        return r.status_code, self._parsed(r), dict(r.headers or {})

    def _as_user(self, fields: dict, actor: Optional[Actor], user=None, domain=None) -> Tuple[int, object, dict]:
        """A request for the signed-in user: with its own token only, NetSapiens decides what
        its scope allows; with the admin credential only when there is no signed-in user"""
        if actor is not None:
            return self.call(fields, actor.token)
        return self.call(fields)

    @staticmethod
    def reads_domain(domain: str, actor: Optional[Actor]) -> bool:
        """Whether the whole domain is read for this user (its own token covers it, or there is
        no signed-in user), rather than only the user's own view"""
        return actor is None or actor.reads_domain

    def _domain_call(self, domain: str, fields: dict, actor: Optional[Actor]) -> Tuple[int, object, dict]:
        """A read of the whole domain, with the user's own token (the admin credential when
        there is no signed-in user); a scope that does not cover the domain gets 401/403, and
        the caller gives the user's own view"""
        return self._as_user(fields, actor)

    def _cached(self, key: tuple, ttl: float, read: Callable[[], object]):
        now = time.monotonic()
        with self._cache_lock:
            hit = self._cache.get(key)
            if hit and hit[0] > now:
                return hit[1]
        value = read()
        self._store(key, ttl, value)
        return value

    def _store(self, key: tuple, ttl: float, value):
        now = time.monotonic()
        with self._cache_lock:
            # entries run out by time; drop those on each write, so the cache stays small
            for old in [k for k, (until, _) in self._cache.items() if until <= now]:
                del self._cache[old]
            self._cache[key] = (now + ttl, value)

    def cached(self, key: tuple):
        """A cached value still valid, or None"""
        with self._cache_lock:
            hit = self._cache.get(key)
            return hit[1] if hit and hit[0] > time.monotonic() else None

    def forget(self, *prefix):
        with self._cache_lock:
            for key in [k for k in self._cache if k[:len(prefix)] == prefix]:
                del self._cache[key]



    # ------------------------------------------------------------ v2 requests answered through v1
    def request(self, method: str, domain: str, path: str, json_body: Optional[dict] = None,
                params: Optional[dict] = None, actor: Optional[Actor] = None) -> V1Response:
        """The v2 request `method /ns-api/v2/domains/<domain><path>` answered through API v1,
        for the signed-in user `actor` (None: with the admin credential only)"""
        path = path.split("?", 1)[0]
        parts = [unquote(p) for p in path.strip("/").split("/")]
        try:
            return self._route(method.upper(), domain, parts, json_body or {}, params or {}, actor)
        except (requests.RequestException, UserTokenRefused):
            raise
        except Exception as e:  # a v1 answer of an unexpected shape
            logging.warning(f"NetSapiens API v1: could not answer {method} {path}: {e}")
            return V1Response(500)

    def _route(self, method, domain, parts, body, params, actor) -> V1Response:
        if parts[:1] == ["users"] and len(parts) == 2 and method == "GET":
            return self._user(domain, parts[1], actor)
        if parts[:1] == ["users"] and len(parts) >= 3:
            user, what, rest = parts[1], parts[2], parts[3:]
            if what == "devices" and method == "GET" and not rest:
                return self._list(dict(object="device", action="read", owner_domain=domain, owner=user),
                                  device_v2, lambda f: self._as_user(f, actor, user, domain))
            if what == "devices" and method == "POST" and not rest:
                return self._create_device(domain, user, body, actor)
            if what == "contacts" and method == "GET":
                return self._contacts(domain, actor)
            if what == "cdrs" and method == "GET":
                return self._cdrs(domain, user, params, actor)
            if what == "recordings" and method == "GET" and len(rest) == 1:
                return self._recording(domain, user, rest[0], actor)
            if what == "voicemails":
                return self._voicemail(method, domain, user, rest, body, actor)
        if parts == ["devices"] and method == "GET":
            return self._domain_devices(domain, actor)
        if parts == ["phonenumbers"] and method == "GET":
            # any user of the domain may read its DID table, so one read serves them all
            return self._cached_response(("phonenumbers", domain), DOMAIN_CACHE_TTL, lambda: self._list(
                {"object": "phonenumber", "action": "read", "dialplan": "DID Table", "dest_domain": domain},
                phonenumber_v2, lambda f: self._as_user(f, actor)))
        if parts[:1] == ["callqueues"]:
            return self._callqueues(method, domain, parts[1:], actor)
        return V1Response(404, {"code": 404, "message": "No Route Found"})

    def _cached_response(self, key, ttl, read: Callable[[], V1Response]) -> V1Response:
        response = self._cached(key, ttl, read)
        if response.status_code != 200:
            # only an answer is kept, not a failure
            self.forget(*key)
        return response

    def _domain_or_own(self, key: tuple, domain: str, actor: Optional[Actor],
                       read_domain: Callable[[], V1Response], read_own: Callable[[], V1Response]) -> V1Response:
        """Data of the whole domain when the user's token or the admin credential reads it,
        kept for every user of the domain; else, or when that read is refused, the user's own
        view, kept for that user only"""
        if self.reads_domain(domain, actor):
            response = self._cached_response(key, DOMAIN_CACHE_TTL, read_domain)
            if actor is None or response.status_code not in (401, 403):
                return response
        return self._cached_response(key + (actor.user_id.lower(),), DOMAIN_CACHE_TTL, read_own)

    def _list(self, fields: dict, mapper, send: Optional[Callable[[dict], Tuple[int, object, dict]]] = None,
              per_user: bool = False) -> V1Response:
        status, data, headers = (send or self.call)(fields)
        if status != 200:
            return V1Response(status, data if isinstance(data, (dict, list)) else None, headers)
        rows = [mapper(x) for x in _rows(data) if isinstance(x, dict)]
        return V1Response(200, [x for x in rows if x is not None], headers, per_user=per_user)

    def _user(self, domain, user, actor) -> V1Response:
        """A user of the domain: the signed-in one itself, or a colleague (only from the
        user's contacts when it may not read other users)"""
        status, subscriber = self.subscriber(domain, user, actor)
        if status in (401, 403) and actor is not None and not actor.is_user(user, domain):
            contacts = self._contacts(domain, actor)
            if contacts.status_code != 200:
                return V1Response(contacts.status_code)
            found = [c for c in contacts.json() if str(c.get("user")) == str(user)]
            if not found:
                return V1Response(404, {"code": 404, "message": "Resource not found."})
            return V1Response(200, found[0])
        if status != 200:
            return V1Response(status)
        if not subscriber:
            return V1Response(404, {"code": 404, "message": "Resource not found."})
        return V1Response(200, contact_v2(subscriber))

    def subscriber(self, domain, user, actor: Optional[Actor] = None) -> Tuple[int, Optional[dict]]:
        """(HTTP status, the user's subscriber row or None when NetSapiens has no such user):
        the signed-in user reads itself, a colleague is a read of the domain"""
        fields = dict(object="subscriber", action="read", domain=domain, user=user)
        if actor is not None and actor.is_user(user, domain):
            status, data, _ = self._as_user(fields, actor, user, domain)
        else:
            status, data, _ = self._domain_call(domain, fields, actor)
        if status != 200:
            return status, None
        rows = [r for r in _rows(data) if isinstance(r, dict) and str(r.get("user")) == str(user)]
        return 200, rows[0] if rows else None

    def _contacts(self, domain, actor) -> V1Response:
        def read_domain():
            status, data, headers = self._domain_call(domain, dict(object="subscriber", action="read",
                                                                   domain=domain), actor)
            if status != 200:
                return V1Response(status, None, headers)
            # the users of the domain, without its system users (call queues, auto attendants...)
            users = [contact_v2(s) for s in _rows(data)
                     if isinstance(s, dict) and not str(s.get("srv_code") or "").startswith("system-")]
            return V1Response(200, users, headers)

        def read_own():
            # what NetSapiens' own apps show any user: its contacts with the domain's users,
            # who are the rows with a user of the domain (its personal contacts have none)
            status, data, headers = self.call(dict(object="contact", action="read", domain=domain,
                                                   user=actor.user_id.split("@", 1)[0], includeDomain="yes"),
                                              actor.token)
            if status != 200:
                return V1Response(status, None, headers)
            users = [contact_v2(dict(c, domain=domain)) for c in _rows(data)
                     if isinstance(c, dict) and c.get("user")
                     and str(c.get("domain") or "").lower() == domain.lower()]
            return V1Response(200, users, headers, per_user=True)

        return self._domain_or_own(("contacts", domain), domain, actor, read_domain, read_own)

    def _domain_devices(self, domain, actor) -> V1Response:
        """The domain's devices, for the registration state of the contacts; for a user that
        may not read them, one row per colleague from the presence of its contacts"""
        def read_domain():
            return self._list(dict(object="device", action="read", domain=domain), device_state_v2,
                              lambda f: self._domain_call(domain, f, actor))

        def read_own():
            contacts = self._contacts(domain, actor)
            if contacts.status_code != 200:
                return contacts
            rows = [{"user": c["user"], "domain": domain,
                     "device-sip-registration-state":
                         "unregistered" if str(c.get("user-presence-status") or "").lower() in OFFLINE_PRESENCE
                         else "registered"}
                    for c in contacts.json()]
            return V1Response(200, rows, per_user=True)

        return self._domain_or_own(("devices", domain), domain, actor, read_domain, read_own)

    def _cdrs(self, domain, user, params, actor) -> V1Response:
        fields = dict(object="cdr2", action="read", domain=domain, user=user, limit="100")
        start = params.get("datetime-start")
        end = params.get("datetime-end")
        # without a start date NetSapiens gives the last 7 days only; v2 gives the last 100 calls.
        # 42.x answers no rows at all for a start date without an end date, so both always go
        fields["start_date"] = _v1_date(start) if start else "2000-01-01 00:00:00"
        fields["end_date"] = _v1_date(end) if end else (
            datetime.now(timezone.utc) + timedelta(days=1)).strftime("%Y-%m-%d 23:59:59")
        response = self._list(fields, cdr_v2, lambda f: self._as_user(f, actor, user, domain))
        if response.status_code == 200:
            self._remember_calls(domain, user, response.json())
        return response

    def _remember_calls(self, domain, user, cdrs):
        ids = {str(c.get(k)) for c in cdrs for k in ("call-orig-call-id", "call-term-call-id") if c.get(k)}
        known = self.cached(("calls", domain, user)) or set()
        self._store(("calls", domain, user), USER_CALLS_TTL, known | ids)

    def _user_has_call(self, domain, user, call_id, actor=None) -> bool:
        """Whether the call is one of the user's: v1 finds a recording by its call id alone,
        while v2 reads it under the user, so the user's own calls are the check"""
        if call_id in (self.cached(("calls", domain, user)) or set()):
            return True
        self._cdrs(domain, user, {}, actor)
        return call_id in (self.cached(("calls", domain, user)) or set())

    def _recording(self, domain, user, call_id, actor=None) -> V1Response:
        if not self._user_has_call(domain, user, call_id, actor):
            return V1Response(404, {"code": 404, "message": "Recording not found"})

        def read():
            # with the user named: a Basic User's token is refused a recording read without it
            status, data, headers = self._as_user(dict(object="recording", action="read", orig_callid=call_id,
                                                       domain=domain, user=user), actor, user, domain)
            rows = [r for r in _rows(data) if isinstance(r, dict)] if status == 200 else []
            if not rows:
                return V1Response(404 if status in (200, 404) else status,
                                  {"code": 404, "message": "Recording not found"}, headers)
            return V1Response(200, recording_v2(rows[0]), headers)

        key = ("recording", domain, user, call_id)
        response = self._cached(key, RECORDING_CACHE_TTL, read)
        if response.status_code == 404:
            # a call may still be converting: ask again sooner
            self._store(key, RECORDING_MISS_CACHE_TTL, response)
        elif response.status_code != 200:
            self.forget(*key)
        return response

    def recording_known(self, domain, user, call_id) -> bool:
        """Whether the recording lookup of the call is cached (found or not)"""
        return self.cached(("recording", domain, user, call_id)) is not None

    def _voicemail(self, method, domain, user, rest, body, actor=None) -> V1Response:
        def send(fields):
            return self._as_user(fields, actor, user, domain)

        if method == "GET" and len(rest) == 1 and rest[0] in V2_FOLDER:
            status, data, headers = send(dict(object="audio", action="read", owner_domain=domain,
                                              owner=user, type=V2_FOLDER[rest[0]]))
            if status != 200:
                return V1Response(status, None, headers)
            return V1Response(200, [voicemail_v2(m) for m in _rows(data) if isinstance(m, dict)], headers)
        if method == "PATCH" and len(rest) == 3 and rest[0] in V2_FOLDER and rest[2] == "save":
            status, data, headers = send(dict(object="audio", action="update", owner_domain=domain,
                                              owner=user, type=V2_FOLDER[rest[0]], index=rest[1],
                                              new_type="vmail/save"))
            return V1Response(status, data, headers)
        if method == "PATCH" and len(rest) == 3 and rest[0] in V2_FOLDER and rest[2] == "forward":
            status, data, headers = send(dict(object="audio", action="update", owner_domain=domain,
                                              owner=user, type=V2_FOLDER[rest[0]], index=rest[1],
                                              forward=body.get("voicemail-forward-new-destination", "")))
            return V1Response(status, data, headers)
        if method == "DELETE" and len(rest) == 2 and rest[0] in V2_FOLDER:
            status, data, headers = send(dict(object="audio", action="delete", owner_domain=domain,
                                              owner=user, type=V2_FOLDER[rest[0]], index=rest[1]))
            return V1Response(status, data, headers)
        return V1Response(404, {"code": 404, "message": "No Route Found"})

    def _own_agent_rows(self, domain, actor) -> Tuple[int, list]:
        """The call queue agent rows of the user itself (agent = user@domain): what a user
        that may not read the domain's queues sees; its device agents are not among them"""
        def read():
            status, data, _ = self.call(dict(object="agent", action="read", domain=domain,
                                             device=actor.user_id), actor.token)
            return status, [a for a in _rows(data) if isinstance(a, dict)] if status == 200 else []

        key = ("own-agents", domain, actor.user_id.lower())
        status, rows = self._cached(key, OWN_AGENTS_TTL, read)
        if status != 200:
            self.forget(*key)
        return status, rows

    def _callqueues(self, method, domain, rest, actor) -> V1Response:
        if method == "GET" and not rest:
            if self.reads_domain(domain, actor):
                response = self._list(dict(object="callqueue", action="read", domain=domain), callqueue_v2,
                                      lambda f: self._domain_call(domain, f, actor))
                if actor is None or response.status_code not in (401, 403):
                    return response
            status, rows = self._own_agent_rows(domain, actor)
            if status != 200:
                return V1Response(status)
            names = sorted({str(a.get("huntgroup_name") or "") for a in rows} - {""})
            return V1Response(200, [{"callqueue": n, "description": ""} for n in names], per_user=True)
        if method == "GET" and len(rest) == 2 and rest[1] == "agents":
            if self.reads_domain(domain, actor):
                response = self._list(dict(object="agent", action="read", domain=domain, queue_name=rest[0]),
                                      agent_v2, lambda f: self._domain_call(domain, f, actor))
                if actor is None or response.status_code not in (401, 403):
                    return response
            status, rows = self._own_agent_rows(domain, actor)
            if status != 200:
                return V1Response(status)
            return V1Response(200, [agent_v2(a) for a in rows if str(a.get("huntgroup_name")) == rest[0]],
                              per_user=True)
        if method == "PATCH" and len(rest) == 4 and rest[1] == "agents" and rest[3] in ("login", "logout"):
            return self._agent_login(domain, rest[0], rest[2], rest[3] == "login", actor)
        return V1Response(404, {"code": 404, "message": "No Route Found"})

    def _queues_of_agent(self, domain, agent, actor) -> Tuple[int, List[str]]:
        """The queues an agent is in: from the domain's queues, or, for a user that may not
        read them, from its own agent rows"""
        if self.reads_domain(domain, actor):
            status, data, _ = self._domain_call(domain, dict(object="callqueue", action="read", domain=domain), actor)
            if status == 200:
                queues = []
                for q in _rows(data):
                    name = str(q.get("queue_name") or "") if isinstance(q, dict) else ""
                    if not name:
                        continue
                    s, agents, _ = self._domain_call(domain, dict(object="agent", action="read", domain=domain,
                                                                  queue_name=name), actor)
                    if s == 200 and any(str(a.get("device_aor") or "").lower() == agent.lower()
                                        for a in _rows(agents) if isinstance(a, dict)):
                        queues.append(name)
                return 200, queues
            if actor is None or status not in (401, 403):
                return status, []
        status, rows = self._own_agent_rows(domain, actor)
        return status, sorted({str(a.get("huntgroup_name")) for a in rows
                               if str(a.get("device_aor") or "").lower() == agent.lower()})

    def _agent_login(self, domain, queue, agent_id, logged_in, actor=None) -> V1Response:
        """Make an agent available ("immediate") or unavailable ("manual") in a queue, or in
        all of its queues; v1 has no "all", so the queues it is an agent of are found first.
        A user changes its own agent rows with its own token"""
        agent = agent_id[4:] if agent_id.lower().startswith("sip:") else agent_id
        if queue == "all":
            status, queues = self._queues_of_agent(domain, agent, actor)
            if status != 200:
                return V1Response(status)
            if not queues:
                return V1Response(404, {"code": 404, "message": "Agent not found"})
        else:
            queues = [queue]
        last = V1Response(202, {"code": 202, "message": "Accepted"})
        for name in queues:
            status, data, headers = self._as_user(dict(
                object="agent", action="update", domain=domain, queue=name, device=agent, device_aor=agent,
                entry_option="immediate" if logged_in else "manual",
                entry_action="make_im" if logged_in else "make_ma"), actor)
            if status >= 400:
                return V1Response(status, data if isinstance(data, (dict, list)) else None, headers)
            last = V1Response(202, {"code": 202, "message": "Accepted"}, headers)
        if actor is not None:
            self.forget("own-agents", domain, actor.user_id.lower())
        return last

    def _create_device(self, domain, user, body, actor=None) -> V1Response:
        device = str(body.get("device") or "")
        password = body.get("device-sip-registration-password") or ""
        if not device:
            return V1Response(400, {"code": 400, "message": "device is missing"})
        status, data, headers = self._as_user(dict(object="device", action="create", uid=f"{user}@{domain}",
                                                   device=f"sip:{device}@{domain}", aor=f"sip:{device}@{domain}",
                                                   authentication_key=password), actor, user, domain)
        self.forget("devices", domain)
        return V1Response(status, data if isinstance(data, (dict, list)) else None, headers)


def _v1_date(value) -> str:
    """An ISO date or datetime (as the adapter passes them) in v1's "YYYY-MM-DD HH:MM:SS" (UTC)"""
    try:
        d = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return str(value)
    if d.tzinfo:
        d = d.astimezone(timezone.utc)
    return d.strftime("%Y-%m-%d %H:%M:%S")


def random_sip_password(length: int = 16) -> str:
    """Letters and digits: some phones and NetSapiens' portal mangle other characters"""
    rng = random.SystemRandom()
    alphabet = "abcdefghijkmnpqrstuvwxyzABCDEFGHJKLMNPQRSTUVWXYZ23456789"
    return "".join(rng.choice(alphabet) for _ in range(length))
