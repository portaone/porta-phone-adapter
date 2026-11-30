"""The NetSapiens adapter on a system with API v1 only (NetSapiens 42.x), against a stub.

The v1 answers are shaped like the fixtures in tests/fixtures/netsapiens_v1: captured from
the NetSapiens developer sandbox (v45, which still answers API v1) and from a 42.2.4 system,
with names, numbers, hosts and secrets replaced.
"""
import copy
import json
import os
import sys
import threading
import time
import uuid

_app_path = os.path.join(os.path.dirname(__file__), '..', 'app')
sys.path.insert(0, _app_path)

import jwt
import pytest

from app_config import AppConfig
from bss.adapters import netsapiens, netsapiens_v1
from bss.types import UserInfo, ExtendedUserInfo, UserVoicemailMessagePatch, ConnectStatus, Direction
from report_error import WebTritErrorException

FIXTURES = os.path.join(os.path.dirname(__file__), "fixtures", "netsapiens_v1")
DOMAIN = "pbx.example.com"
SERVER = "https://ns.example"
SSO_SECRET = "sso-secret"
SECRET_KEY_BASE = "a" * 64


def fixture(name):
    with open(os.path.join(FIXTURES, name)) as f:
        return json.load(f)


class FakeResponse:
    def __init__(self, data=None, status_code=200, content=None, headers=None):
        self._data = data
        self.status_code = status_code
        self.headers = headers or {}
        self.content = content if content is not None else (b"" if data is None else json.dumps(data).encode())

    def json(self):
        if self._data is None:
            raise ValueError("no JSON")
        return self._data

    def iter_content(self, size):
        yield self.content


class FakeNetSapiensV1:
    """POST /ns-api/ (object/action in form fields) and /ns-api/oauth2/token/"""

    def __init__(self):
        self.tokens = {"domain-key"}
        self.users = {"1001": "pw1001"}
        self.service = ("svc@acme", "svc-pw")
        self.subscribers = fixture("sandbox_subscriber_read.json")
        device = fixture("sandbox_device_read.json")[0]
        self.devices = {}
        for user in ("1001", "1002", "1003"):
            d = dict(device, subscriber_name=user, aor_user=user, aor=f"sip:{user}a@{DOMAIN}",
                     sub_login=f"{user}@{DOMAIN}", mode="registered_endpoint" if user == "1002" else "",
                     authentication_key=f"sip-{user}")
            self.devices[user] = [d]
        self.cdrs = {"1003": fixture("sandbox_cdr2_read.json")}
        self.audio = {("1003", "vmail/save"): fixture("sandbox_audio_read_save.json"),
                      ("1003", "vmail/new"): {}, ("1003", "trash"): {}, ("1002", "vmail/new"): {},
                      ("1002", "vmail/save"): {}}
        new = copy.deepcopy(next(iter(fixture("sandbox_audio_read_save.json").values())))
        new.update(filename="vm-new-1.wav", index="vm-new-1")
        self.audio[("1003", "vmail/new")] = {"vm-new-1.wav": new}
        self.recordings = {r["call_id"]: [r] for r in fixture("sandbox_recording_read.json")}
        self.phonenumbers = fixture("sandbox_phonenumber_read.json")
        self.queues = fixture("sandbox_callqueue_read.json")
        agents = fixture("sandbox_agent_read.json")[:2]
        self.agents = {"2200": agents,
                       "2100": [dict(agents[0], huntgroup_name="2100", device_aor=f"{u}@{DOMAIN}")
                                for u in ("1001", "1003")]}
        self.full = set()
        self.territory = "1234"
        self.calls = []
        self.token_calls = []
        self.rate_limited = 0
        self.issued = 0

    def post(self, url, data=None, headers=None, timeout=None, **kw):
        data = dict(data or {})
        if url.endswith("/oauth2/token/"):
            self.token_calls.append(data)
            return self.oauth(data)
        assert url == f"{SERVER}/ns-api/"
        auth = (headers or {}).get("Authorization", "")
        self.calls.append(data)
        if self.rate_limited:
            self.rate_limited -= 1
            return FakeResponse({"code": 429}, 429, headers={"Retry-After": "0"})
        if auth[len("Bearer "):] not in self.tokens:
            return FakeResponse({"name": "Invalid Token [APP011]"}, 401)
        assert data.get("format") == "json"
        return self.api(data)

    def oauth(self, d):
        if d.get("client_id") != "cid" or d.get("client_secret") != "csecret":
            return FakeResponse(None, 401, content=b"<response><name>Invalid_client [OA051]</name></response>")
        if d["grant_type"] == "password":
            login, password = d["username"], d["password"]
            user = login.split("@")[0]
            if (login, password) == self.service or self.users.get(user) == password:
                self.issued += 1
                token = f"tok-{self.issued}"
                self.tokens.add(token)
                short = login.split("@")[1]
                full = DOMAIN if short in (DOMAIN, "pbx") else short
                return FakeResponse({"access_token": token, "refresh_token": f"ref-{self.issued}",
                                     "expires_in": 3600, "uid": f"{user}@{full}", "domain": full,
                                     "territory": self.territory if (login, password) != self.service else "1234",
                                     "scope": "Office Manager", "apiversion": "Version: 42.2.4"})
            return FakeResponse(None, 401, content=b"<response><name>Invalid User Login</name></response>")
        if d["grant_type"] == "refresh_token" and d.get("refresh_token", "").startswith("ref-"):
            self.issued += 1
            token = f"tok-{self.issued}"
            self.tokens.add(token)
            return FakeResponse({"access_token": token, "refresh_token": f"ref-{self.issued}", "expires_in": 3600})
        return FakeResponse(None, 400)

    def api(self, d):
        obj, act = d.get("object"), d.get("action")
        if obj == "device" and act == "read":
            if "owner" in d:
                return FakeResponse(self.devices.get(d["owner"], []))
            return FakeResponse([x for v in self.devices.values() for x in v])
        if obj == "device" and act == "create":
            user = d["uid"].split("@")[0]
            device = d["device"][4:].split("@")[0]
            self.devices.setdefault(user, []).append(dict(self.devices["1001"][0], subscriber_name=user,
                                                          aor=f"sip:{device}@{DOMAIN}",
                                                          authentication_key=d.get("authentication_key")))
            return FakeResponse(None, 202, content=b"")
        if obj == "subscriber" and act == "read":
            if "user" in d:
                return FakeResponse([x for x in self.subscribers if x["user"] == d["user"]])
            return FakeResponse(self.subscribers)
        if obj == "cdr2" and act == "read":
            if "start_date" in d and "end_date" not in d:
                # as 42.x does: no rows at all for a start date without an end date
                return FakeResponse([])
            return FakeResponse(self.cdrs.get(d["user"], []))
        if obj == "recording" and act == "read":
            rows = self.recordings.get(d.get("orig_callid"))
            return FakeResponse(rows) if rows else FakeResponse(None, 404, content=b"<response/>")
        if obj == "audio" and act == "read":
            folder = self.audio.get((d["owner"], d["type"]), {})
            return FakeResponse(folder if folder else [])
        if obj == "audio" and act == "update":
            src = self.audio.setdefault((d["owner"], d["type"]), {})
            if "new_type" in d:
                msg = src.pop(d["index"], None)
                if msg:
                    self.audio.setdefault((d["owner"], d["new_type"]), {})[d["index"]] = msg
                return FakeResponse(None, 202, content=b"")
            if "forward" in d:
                # NetSapiens answers 507 for a full mailbox and for a user it does not have
                if d["forward"] not in ("1001", "1002", "1003") or d["forward"] in self.full:
                    return FakeResponse(None, 507, content=b"")
                msg = dict(src[d["index"]])
                name = f"vm-fwd-{len(self.calls)}.wav"
                self.audio.setdefault((d["forward"], "vmail/new"), {})[name] = dict(msg, filename=name)
                return FakeResponse(None, 202, content=b"")
        if obj == "audio" and act == "delete":
            msg = self.audio.get((d["owner"], d["type"]), {}).pop(d["index"], None)
            if msg:
                self.audio.setdefault((d["owner"], "trash"), {})[d["index"]] = msg
            return FakeResponse(None, 202, content=b"")
        if obj == "phonenumber" and act == "read":
            assert d["dialplan"] == "DID Table"
            return FakeResponse(self.phonenumbers)
        if obj == "callqueue" and act == "read":
            return FakeResponse(self.queues)
        if obj == "agent" and act == "read":
            return FakeResponse(self.agents.get(d["queue_name"], []))
        if obj == "agent" and act == "update":
            for a in self.agents.get(d["queue"], []):
                if a["device_aor"] == d["device_aor"]:
                    a["entry_option"] = d["entry_option"]
            return FakeResponse(None, 202, content=b"")
        return FakeResponse(None, 400, content=b"<response/>")

    def get(self, url, **kw):
        return FakeResponse(None, content=b"RIFF....WAVE", headers={"Content-Type": "audio/wav"})


@pytest.fixture
def ns(monkeypatch):
    fake = FakeNetSapiensV1()
    monkeypatch.setattr(netsapiens_v1.requests, "post", fake.post)
    monkeypatch.setattr(netsapiens.requests, "get", fake.get)
    monkeypatch.setattr(netsapiens.requests, "post", fake.post)
    monkeypatch.setattr(netsapiens.shutil, "which", lambda name: None)
    monkeypatch.setattr(netsapiens_v1.time, "sleep", lambda s: None)
    return fake


def make_adapter(monkeypatch, **extra):
    client = {"domain": DOMAIN, "api_server": SERVER, "api_key": "domain-key", "api_version": "v1",
              "device_filter": "a", "default_sip_outbound_proxy": "core.ns.example",
              "client_id": "cid", "client_secret": "csecret"}
    client.update(extra)
    clients = [client] if "clients" not in extra else extra.pop("clients")
    monkeypatch.setenv("NETSAPIENS_CLIENTS", json.dumps([{k: v for k, v in c.items() if v is not None}
                                                         for c in clients]))
    monkeypatch.setenv("SECRET_KEY_BASE", SECRET_KEY_BASE)
    monkeypatch.setenv("NETSAPIENS_SSO_SECRET", SSO_SECRET)
    monkeypatch.setenv("NETSAPIENS_SSO_ISSUER", "your-saas")
    monkeypatch.setattr(netsapiens.NetsapiensAPI, "SHARED_TOKENS", None)
    subject = netsapiens.NetsapiensAdapter(AppConfig({}))
    subject.initialize()
    return subject


@pytest.fixture
def adapter(monkeypatch, ns):
    return make_adapter(monkeypatch)


def sso_token(sub=f"1003@{DOMAIN}"):
    now = int(time.time())
    return jwt.encode({"iss": "your-saas", "aud": "portadialer", "sub": sub, "jti": uuid.uuid4().hex,
                       "iat": now, "exp": now + 60}, SSO_SECRET, algorithm="HS256")


def session_of(adapter, user="1003"):
    return adapter.autoprovision_session(sso_token(f"{user}@{DOMAIN}")), UserInfo(user_id=f"{user}@{DOMAIN}")


def token_of(session):
    return getattr(session.access_token, "root", session.access_token)


class TestMapping:
    def test_v42_cdr_with_its_raw_cdr(self):
        cdr = netsapiens_v1.cdr_v2(fixture("v42_cdr2_read.json")[0])
        assert cdr["call-start-datetime"].endswith("+00:00")
        assert cdr["call-term-to-uri"] == "SpeakAccount"
        assert cdr["call-term-user"] == 101
        assert cdr["call-talking-duration-seconds"] == 8

    def test_v42_device_and_dids(self):
        device = netsapiens_v1.device_v2(fixture("v42_device_read_owner.json")[0])
        assert device["device"] == "101" and device["domain"] == "acme.1234.service"
        assert device["device-sip-registration-state"] == "unregistered"
        dids = [netsapiens_v1.phonenumber_v2(p) for p in fixture("v42_phonenumber_did_table.json")]
        assert {d["dial-rule-translation-destination-user"] for d in dids} == {"101", "102"}

    def test_v42_users_without_secrets(self):
        users = [netsapiens_v1.contact_v2(s) for s in fixture("v42_subscriber_read_domain.json")]
        assert all("pwd_hash" not in u and "subscriber_pin" not in u for u in users)
        assert users[0]["uid"].endswith("@acme.1234.service")

    def test_domain_device_list_without_passwords(self):
        device = netsapiens_v1.device_state_v2(fixture("sandbox_device_read.json")[0])
        assert "device-sip-registration-password" not in device

    def test_expired_cache_entries_go(self, monkeypatch):
        backend = netsapiens_v1.NetsapiensV1Backend(netsapiens.NetsapiensClient(api_key="k", api_version="v1"))
        now = [100.0]
        monkeypatch.setattr(netsapiens_v1.time, "monotonic", lambda: now[0])
        backend._store(("a",), 10, 1)
        now[0] = 200.0
        backend._store(("b",), 10, 2)
        assert list(backend._cache) == [("b",)]

    def test_rows_of_every_v1_shape(self):
        assert netsapiens_v1._rows("") == [] and netsapiens_v1._rows([]) == []
        assert len(netsapiens_v1._rows(fixture("sandbox_audio_read_save.json"))) == 2
        assert netsapiens_v1._rows({"user": "1001"}) == [{"user": "1001"}]


class TestUser:
    def test_colleagues_are_called_on_the_extension(self, adapter):
        assert netsapiens.Capabilities.dial_colleagues_on_extension in set(adapter.get_capabilities())

    def test_sip_account_dids_and_names(self, adapter):
        session, user = session_of(adapter, "1001")
        end_user = adapter.retrieve_user(session, user)
        assert end_user.sip.username == "1001a"
        assert end_user.sip.password == "sip-1001"
        assert end_user.numbers.main == "+14155550101" and end_user.numbers.ext == "1001"
        # the node a device last registered at is not where the app may register
        assert end_user.sip.registrar_server.host == "core.ns.example"
        assert end_user.sip.outbound_proxy_server.host == "core.ns.example"

    def test_contacts_without_system_users_and_self(self, adapter):
        session, user = session_of(adapter, "1001")
        contacts = adapter.retrieve_contacts(session, user)
        exts = {c.numbers.ext: c for c in contacts}
        assert set(exts) == {"1002", "1003"}
        assert exts["1002"].numbers.main == "+14155550102"
        assert exts["1002"].sip_status.value == "registered"

    def test_domain_reads_are_shared_for_a_while(self, adapter, ns):
        session, user = session_of(adapter, "1001")
        adapter.retrieve_contacts(session, user)
        reads = len(ns.calls)
        adapter.retrieve_contacts(session, user)
        assert len(ns.calls) == reads

    def test_app_device_is_created_when_asked(self, monkeypatch, ns):
        adapter = make_adapter(monkeypatch, device_filter="w", create_device=True)
        session, user = session_of(adapter, "1001")
        end_user = adapter.retrieve_user(session, user)
        assert end_user.sip.username == "1001w"
        create = [c for c in ns.calls if c.get("action") == "create"][0]
        assert create["device"] == f"sip:1001w@{DOMAIN}" and len(create["authentication_key"]) == 16

    def test_no_app_device_without_the_flag(self, monkeypatch, ns):
        adapter = make_adapter(monkeypatch, device_filter="w")
        session, user = session_of(adapter, "1001")
        with pytest.raises(WebTritErrorException) as e:
            adapter.retrieve_user(session, user)
        assert e.value.status_code == 422
        assert not [c for c in ns.calls if c.get("action") == "create"]


class TestCallHistory:
    def test_calls_mailbox_took_are_missed_newest_first(self, adapter):
        session, user = session_of(adapter)
        items, total = adapter.retrieve_calls(session, user)
        assert total == 3
        assert [i.status for i in items] == [ConnectStatus.missed] * 3
        assert all(i.direction == Direction.incoming and i.caller == "1004" and i.callee == "1003" for i in items)
        assert items[0].connect_time > items[1].connect_time > items[2].connect_time

    def test_recordings_are_looked_up_once(self, adapter, ns):
        ns.cdrs["1003"][0]["CdrR"]["term_to_uri"] = "1003a"
        ns.cdrs["1003"][0]["CdrR"]["term_match"] = f"sip:1003a@{DOMAIN}"
        ns.recordings[ns.cdrs["1003"][0]["CdrR"]["orig_callid"]] = fixture("sandbox_recording_read.json")
        session, user = session_of(adapter)
        items, _ = adapter.retrieve_calls(session, user)
        assert items[0].status == ConnectStatus.accepted and items[0].recording_id is not None
        lookups = len([c for c in ns.calls if c.get("object") == "recording"])
        adapter.retrieve_calls(session, user)
        assert len([c for c in ns.calls if c.get("object") == "recording"]) == lookups
        content_type, body = adapter.retrieve_call_recording(session, items[0].recording_id)
        assert b"".join(body) == b"RIFF....WAVE"

    def test_no_recording_of_a_call_of_another_user(self, adapter, ns):
        ns.recordings["other-call"] = fixture("sandbox_recording_read.json")
        session, user = session_of(adapter)
        with pytest.raises(WebTritErrorException) as e:
            adapter.retrieve_call_recording(session, "other-call")
        assert e.value.status_code == 404
        assert not [c for c in ns.calls if c.get("object") == "recording"]

    def test_recording_lookups_per_page_are_capped(self, adapter, ns):
        row = ns.cdrs["1003"][0]
        rows = []
        for n in range(14):
            r = copy.deepcopy(row)
            r["CdrR"].update(term_to_uri="1003a", term_match=f"sip:1003a@{DOMAIN}", orig_callid=f"call-{n}")
            r["CdrR"]["time_start"] = r["time_start"] = str(int(row["time_start"]) - n * 60)
            rows.append(r)
        ns.cdrs["1003"] = rows
        session, user = session_of(adapter)
        adapter.retrieve_calls(session, user, items_per_page=20)
        assert len([c for c in ns.calls if c.get("object") == "recording"]) == 10
        adapter.retrieve_calls(session, user, items_per_page=20)
        assert len([c for c in ns.calls if c.get("object") == "recording"]) == 14

    def test_start_and_end_dates_are_sent(self, adapter, ns):
        session, user = session_of(adapter)
        items, _ = adapter.retrieve_calls(session, user)
        read = [c for c in ns.calls if c.get("object") == "cdr2"][0]
        assert read["start_date"] == "2000-01-01 00:00:00" and read["end_date"].endswith("23:59:59")
        assert items

    def test_v42_incoming_calls(self, adapter):
        """Real 42.2.4 rows: a call the greeting took and one that did not reach the user"""
        greeting, not_reached = [adapter.netsapiens_to_webtrit_cdr(netsapiens_v1.cdr_v2(c), me="101")
                                 for c in fixture("v42_cdr2_incoming.json")]
        for cdr in (greeting, not_reached):
            assert cdr.direction == Direction.incoming and cdr.status == ConnectStatus.missed
            assert (cdr.caller, cdr.callee) == ("15550100001", "15550109999")
            assert cdr.duration == 0
        assert greeting.connect_time.isoformat() == "2026-11-27T22:33:36+00:00"
        assert not_reached.connect_time.isoformat() == "2026-11-27T22:27:10+00:00"


class TestVoicemail:
    def test_list_new_and_saved(self, adapter):
        session, user = session_of(adapter)
        vm = adapter.retrieve_voicemails(session, user)
        assert [m.id for m in vm.messages if not m.seen] == ["vm-new-1.wav"]
        assert len(vm.messages) == 3 and vm.has_new_messages
        saved = [m for m in vm.messages if m.saved]
        assert {m.sender for m in saved} == {"1004"} and {m.size for m in saved} == {84, 88}

    def test_heard_moves_it_to_save_and_cannot_be_undone(self, adapter, ns):
        session, user = session_of(adapter)
        patch = adapter.patch_voicemail_message(session, "vm-new-1.wav", UserVoicemailMessagePatch(seen=True))
        assert patch.seen and patch.saved
        assert "vm-new-1.wav" in ns.audio[("1003", "vmail/save")]
        with pytest.raises(WebTritErrorException) as e:
            adapter.patch_voicemail_message(session, "vm-new-1.wav", UserVoicemailMessagePatch(seen=False))
        assert e.value.status_code == 422

    def test_delete_and_download(self, adapter, ns):
        session, user = session_of(adapter)
        content_type, body = adapter.retrieve_voicemail_message_attachment(session, "vm-new-1.wav", "wav")
        assert b"".join(body) == b"RIFF....WAVE"
        adapter.delete_voicemail_message(session, "vm-new-1.wav")
        assert "vm-new-1.wav" in ns.audio[("1003", "trash")]

    def test_forward_into_the_recipients_mailbox(self, adapter, ns):
        session, user = session_of(adapter)
        adapter.forward_voicemail_message(session, "vm-new-1.wav", f"1002@{DOMAIN}")
        assert len(ns.audio[("1002", "vmail/new")]) == 1
        with pytest.raises(WebTritErrorException) as e:
            adapter.forward_voicemail_message(session, "vm-new-1.wav", f"1099@{DOMAIN}")
        assert (e.value.status_code, e.value.code) == (404, "recipient_not_found")
        assert not [c for c in ns.calls if c.get("forward") == "1099"]

    def test_a_full_mailbox(self, adapter, ns):
        session, user = session_of(adapter)
        ns.full.add("1002")
        with pytest.raises(WebTritErrorException) as e:
            adapter.forward_voicemail_message(session, "vm-new-1.wav", f"1002@{DOMAIN}")
        assert (e.value.status_code, e.value.code) == (422, "recipient_mailbox_full")


class TestCallQueues:
    def test_queues_of_the_user(self, adapter):
        session, user = session_of(adapter)
        items = adapter.retrieve_call_queues(session, user).items
        assert [(q.id, q.logged_in, q.agents_total) for q in items] == [("2100", True, 2)]

    def test_log_out_shows_at_once_and_sends_v1_update(self, adapter, ns):
        session, user = session_of(adapter)
        queue = adapter.set_call_queue_login(session, user, "2100", False)
        assert not queue.logged_in and queue.agents_logged_in == 1
        update = [c for c in ns.calls if c.get("object") == "agent" and c.get("action") == "update"][0]
        assert update["entry_option"] == "manual" and update["entry_action"] == "make_ma"
        assert update["device"] == update["device_aor"] == f"1003@{DOMAIN}"

    def test_log_in_to_all_queues_finds_them(self, adapter, ns):
        session, user = session_of(adapter)
        adapter.set_call_queue_login(session, user, "2100", False)
        items = adapter.set_all_call_queues_login(session, user, True).items
        assert items[0].logged_in
        assert ns.agents["2100"][1]["entry_option"] == "immediate"


class TestSessions:
    def test_password_sign_in_with_the_short_domain(self, monkeypatch, ns):
        adapter = make_adapter(monkeypatch)
        ns.users = {"1001": "pw1001"}
        session = adapter.authenticate(ExtendedUserInfo(user_id="N/A", login="1001@pbx", tenant_id="default"), "pw1001")
        assert str(getattr(session.user_id, "root", session.user_id)) == f"1001@{DOMAIN}"
        checked = adapter.validate_session(token_of(session))
        assert str(getattr(checked.user_id, "root", checked.user_id)) == f"1001@{DOMAIN}"

    def test_wrong_password(self, adapter, ns):
        with pytest.raises(WebTritErrorException) as e:
            adapter.authenticate(ExtendedUserInfo(user_id="N/A", login=f"1001@{DOMAIN}", tenant_id="default"), "nope")
        assert e.value.status_code == 401

    def test_own_access_token_expires_and_refreshes(self, adapter):
        session, _ = session_of(adapter)
        refreshed = adapter.refresh_session(getattr(session.refresh_token, "root", session.refresh_token))
        assert adapter.validate_session(token_of(refreshed))
        expired = jwt.encode({"iss": "webtrit-netsapiens-adapter", "aud": "access", "sub": f"1003@{DOMAIN}",
                              "iat": 0, "exp": 1}, adapter.access_key, algorithm="HS256")
        with pytest.raises(WebTritErrorException) as e:
            adapter.validate_session(expired)
        assert e.value.code == "access_token_expired"

    def test_a_token_of_another_key_or_kind_is_refused(self, adapter, ns):
        session, _ = session_of(adapter)
        now = int(time.time())
        forged = jwt.encode({"iss": "webtrit-netsapiens-adapter", "aud": "access", "sub": f"1003@{DOMAIN}",
                             "iat": now, "exp": now + 60}, "another-key", algorithm="HS256")
        refresh = getattr(session.refresh_token, "root", session.refresh_token)
        for token in (forged, refresh):
            with pytest.raises(WebTritErrorException) as e:
                adapter.validate_session(token)
            assert e.value.code == "access_token_invalid"
        assert not ns.calls

    def test_no_refresh_for_a_user_netsapiens_dropped_or_locked(self, adapter, ns):
        session, _ = session_of(adapter)
        refresh = getattr(session.refresh_token, "root", session.refresh_token)
        next(s for s in ns.subscribers if s["user"] == "1003")["account_status"] = "locked"
        with pytest.raises(WebTritErrorException) as e:
            adapter.refresh_session(refresh)
        assert e.value.code == "refresh_token_invalid"
        ns.subscribers = [s for s in ns.subscribers if s["user"] != "1003"]
        with pytest.raises(WebTritErrorException) as e:
            adapter.refresh_session(refresh)
        assert e.value.code == "refresh_token_invalid"

    def test_sso_with_the_short_domain(self, adapter):
        session = adapter.autoprovision_session(sso_token("1003@pbx"))
        assert str(getattr(session.user_id, "root", session.user_id)) == f"1003@{DOMAIN}"

    def test_service_account_instead_of_an_api_key(self, monkeypatch, ns):
        adapter = make_adapter(monkeypatch, api_key=None, service_username="svc@acme", service_password="svc-pw")
        session, user = session_of(adapter, "1001")
        assert adapter.retrieve_user(session, user).sip.username == "1001a"
        assert [t["grant_type"] for t in ns.token_calls] == ["password"]
        # NetSapiens drops the token: the adapter gets a new one and goes on
        ns.tokens.discard("tok-1")
        later = time.time() + 30
        monkeypatch.setattr(netsapiens_v1.time, "time", lambda: later)
        assert adapter.retrieve_voicemails(session, user) is not None
        assert len(ns.token_calls) == 2

    def test_service_token_is_refreshed_before_its_end(self, monkeypatch, ns):
        adapter = make_adapter(monkeypatch, api_key=None, service_username="svc@acme", service_password="svc-pw")
        session, user = session_of(adapter, "1001")
        adapter.retrieve_voicemails(session, user)
        clock = [time.time() + 3600]
        monkeypatch.setattr(netsapiens_v1.time, "time", lambda: clock[0])
        adapter.retrieve_voicemails(session, user)
        assert [t["grant_type"] for t in ns.token_calls] == ["password", "refresh_token"]


class TestDomainsAndLimits:
    def test_any_domain_entry(self, monkeypatch, ns):
        adapter = make_adapter(monkeypatch, domain="*", domain_suffix=".example.com")
        session = adapter.autoprovision_session(sso_token(f"1001@{DOMAIN}"))
        user = UserInfo(user_id=f"1001@{DOMAIN}")
        assert adapter.retrieve_user(session, user).sip.username == "1001a"
        assert [c for c in ns.calls if c.get("object") == "device"][0]["owner_domain"] == DOMAIN

    def test_exact_entry_before_the_any_domain_one(self):
        exact = netsapiens.NetsapiensClient(domain=DOMAIN, api_version="v1")
        anyone = netsapiens.NetsapiensClient(domain="*", api_version="v1", domain_suffix=".reseller.example")
        clients = {DOMAIN: exact, "*": anyone}
        assert netsapiens.find_client(clients, DOMAIN) is exact
        assert netsapiens.find_client(clients, "pbx") is exact
        assert netsapiens.find_client(clients, "acme.reseller.example") is anyone
        assert netsapiens.find_client(clients, "other.example") is None
        assert netsapiens.find_client(clients, "acme") is None
        assert netsapiens.find_client({DOMAIN: exact}, "other.example") is None

    def test_v2_entries_match_only_exactly(self):
        v2 = netsapiens.NetsapiensClient(domain=DOMAIN)
        anyone = netsapiens.NetsapiensClient(domain="*", domain_suffix=".example.com")
        assert netsapiens.find_client({DOMAIN: v2}, "pbx") is None
        assert netsapiens.find_client({"*": anyone}, DOMAIN) is None

    def test_any_domain_entry_refuses_a_foreign_domain(self, monkeypatch, ns):
        adapter = make_adapter(monkeypatch, domain="*", domain_suffix=".reseller.example")
        with pytest.raises(WebTritErrorException):
            adapter.autoprovision_session(sso_token(f"1001@{DOMAIN}"))
        with pytest.raises(WebTritErrorException) as e:
            adapter.authenticate(ExtendedUserInfo(user_id="N/A", login=f"1001@{DOMAIN}", tenant_id="default"),
                                 "pw1001")
        assert e.value.status_code == 422
        assert not ns.token_calls

    def test_short_domain_sign_in_on_the_any_domain_entry(self, monkeypatch, ns):
        adapter = make_adapter(monkeypatch, domain="*", domain_suffix=".example.com")
        session = adapter.authenticate(ExtendedUserInfo(user_id="N/A", login="1001@pbx", tenant_id="default"),
                                       "pw1001")
        assert str(getattr(session.user_id, "root", session.user_id)) == f"1001@{DOMAIN}"
        with pytest.raises(WebTritErrorException) as e:
            adapter.authenticate(ExtendedUserInfo(user_id="N/A", login="1001@pbx", tenant_id="default"), "nope")
        assert e.value.status_code == 401

    def test_short_domain_sign_in_whose_token_domain_is_not_served(self, monkeypatch, ns):
        adapter = make_adapter(monkeypatch, domain="*", domain_suffix=".reseller.example")
        with pytest.raises(WebTritErrorException) as e:
            adapter.authenticate(ExtendedUserInfo(user_id="N/A", login="1001@pbx", tenant_id="default"), "pw1001")
        assert e.value.status_code == 401
        # NetSapiens checked the password, but its token is not kept for anything
        assert len(ns.token_calls) == 1

    def test_short_domain_on_sso_stays_refused_on_the_any_domain_entry(self, monkeypatch, ns):
        adapter = make_adapter(monkeypatch, domain="*", domain_suffix=".example.com")
        with pytest.raises(WebTritErrorException):
            adapter.autoprovision_session(sso_token("1001@pbx"))

    def test_a_user_of_another_reseller_is_refused(self, monkeypatch, ns):
        adapter = make_adapter(monkeypatch, api_key=None, service_username="svc@acme", service_password="svc-pw")
        session, user = session_of(adapter, "1001")
        adapter.retrieve_voicemails(session, user)
        ns.territory = "9999"
        with pytest.raises(WebTritErrorException) as e:
            adapter.authenticate(ExtendedUserInfo(user_id="N/A", login=f"1001@{DOMAIN}", tenant_id="default"),
                                 "pw1001")
        assert e.value.status_code == 401

    def test_a_storm_of_401s_signs_in_once(self, monkeypatch, ns):
        adapter = make_adapter(monkeypatch, api_key=None, service_username="svc@acme", service_password="svc-pw")
        session, user = session_of(adapter, "1001")
        adapter.retrieve_voicemails(session, user)
        ns.tokens.discard("tok-1")
        later = time.time() + 30
        monkeypatch.setattr(netsapiens_v1.time, "time", lambda: later)
        backend = next(iter(adapter._v1_backends.values()))
        results = []
        threads = [threading.Thread(target=lambda: results.append(
            backend.call({"object": "subscriber", "action": "read", "domain": DOMAIN})[0])) for _ in range(8)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        assert len(ns.token_calls) == 2 and results.count(200) == 8
        # and NetSapiens refusing the new one too gives no sign-in per request
        ns.tokens.clear()
        for _ in range(5):
            backend.call({"object": "subscriber", "action": "read", "domain": DOMAIN})
        assert len(ns.token_calls) == 2

    def test_rate_limit_is_waited_out(self, adapter, ns, monkeypatch):
        waits = []
        monkeypatch.setattr(netsapiens_v1.time, "sleep", waits.append)
        session, user = session_of(adapter)
        ns.rate_limited = 2
        assert adapter.retrieve_voicemails(session, user).messages
        assert waits == [0.0, 0.0]

    def test_rate_limit_wait_is_capped(self):
        assert netsapiens_v1.rate_limit_wait({"Retry-After": "120"}) == netsapiens_v1.RATE_LIMIT_MAX_WAIT
        assert netsapiens_v1.rate_limit_wait({"RateLimit": '"client_minute";r=0;t=3'}) == 3.0
