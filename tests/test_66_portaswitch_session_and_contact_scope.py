"""The account a PortaSwitch request acts for, and the contacts it may read by id.

The access token's claims are not signed by anything the adapter can check, so the account
comes from PortaBilling (Account/get_account_info with the token, in the account realm),
never from the token's i_account; and the contact lookup by id reads with the admin token,
which sees every customer on the switch, so it gives out only an account the user's own
contact list would show - checked on the one account, not by building the list.
"""
import asyncio
import os
import sys
import time
from types import SimpleNamespace

import jwt
import pytest

_app_path = os.path.join(os.path.dirname(__file__), "..", "app")
sys.path.insert(0, _app_path)

os.environ.setdefault("PORTASWITCH_ADMIN_API_URL", "https://pbx.example.com")
os.environ.setdefault("PORTASWITCH_ACCOUNT_API_URL", "https://pbx.example.com")
os.environ.setdefault("PORTASWITCH_ADMIN_API_LOGIN", "admin")
os.environ.setdefault("PORTASWITCH_ADMIN_API_TOKEN", "token")
os.environ.setdefault("PORTASWITCH_SIP_SERVER_HOST", "1.2.3.4")

import bss.adapters.portaswitch.adapter as adapter_module  # noqa: E402
from bss.adapters.portaswitch.adapter import PortaSwitchAdapter  # noqa: E402
from bss.adapters.portaswitch.api.account import AccountAPI  # noqa: E402
from bss.adapters.portaswitch.config import PortaSwitchSettings  # noqa: E402
from bss.types import SessionInfo, UserInfo  # noqa: E402
from report_error import WebTritErrorException  # noqa: E402

pytestmark = pytest.mark.asyncio


def token(i_account=None, lifetime=3600, key="portabilling-key", **claims):
    claims = {"exp": int(time.time()) + lifetime, **claims}
    if i_account is not None:
        claims["i_account"] = i_account
    return jwt.encode(claims, key, algorithm="HS256")


def fault(code, status=500):
    return WebTritErrorException(
        status, error_message="fault",
        bss_response_trace={"status_code": status, "response_content": {"faultcode": code, "faultstring": "x"}},
    )


ACCOUNTS = {
    1001: {"i_account": 1001, "i_customer": 10, "id": "1001", "sip_status": 1, "extension_id": "101"},
    1002: {"i_account": 1002, "i_customer": 10, "id": "1002", "sip_status": 1, "extension_id": "102"},
    1003: {"i_account": 1003, "i_customer": 10, "id": "1003", "sip_status": 1, "status": "blocked"},
    1004: {"i_account": 1004, "i_customer": 10, "id": "1004", "sip_status": 1},
    1101: {"i_account": 1101, "i_customer": 11, "id": "1101", "sip_status": 1},
    3001: {"i_account": 3001, "i_customer": 30, "id": "3001", "sip_status": 1, "extension_id": "301"},
    4001: {"i_account": 4001, "i_customer": 40, "id": "4001", "sip_status": 1, "extension_id": "401"},
}


class FakeAccountAPI:
    decode_and_verify_access_token_expiration = staticmethod(AccountAPI.decode_and_verify_access_token_expiration)

    def __init__(self, sessions, phonebook=(), delay=0.0):
        self.sessions = sessions  # token -> i_account PortaBilling knows it for, or an exception
        self.phonebook = list(phonebook)
        self.delay = delay
        self.calls = []

    async def get_account_info(self, access_token):
        self.calls.append("get_account_info")
        if self.delay:
            await asyncio.sleep(self.delay)
        known = self.sessions.get(access_token)
        if isinstance(known, Exception):
            raise known
        if known is None:
            raise fault("Client.Session.check_auth.failed_to_process_access_token")
        return {"account_info": ACCOUNTS[known]}

    async def get_phonebook_list(self, access_token, page, limit):
        self.calls.append("get_phonebook_list")
        rows = [{"phone_number": n} for n in self.phonebook]
        return {"phonebook_rec_list": rows[(page - 1) * limit:page * limit]}

    async def logout(self, access_token):
        return {"success": 1}


class FakeAdminAPI:
    def __init__(self, extensions=()):
        self.extensions = list(extensions)
        self.calls = []

    async def get_account_info(self, i_account=None, **_):
        self.calls.append("get_account_info")
        return {"account_info": ACCOUNTS.get(int(i_account))}

    async def get_extensions_list(self, i_customer, **_):
        self.calls.append("get_extensions_list")
        return {"extensions_list": self.extensions}

    async def get_account_list(self, i_customer, id=None, **_):
        # as PortaBilling: get_account_info leaves the aliases out, the list row has them
        self.calls.append("get_account_list")
        aliases = {"3001": [{"id": "3999"}]}
        return {"account_list": [{**a, "alias_list": aliases.get(a["id"], [])}
                                 for a in ACCOUNTS.values() if a["id"] == id]}


def make_adapter(sessions=None, hierarchy=None, phonebook=(), extensions=(), delay=0.0, **settings):
    adapter = object.__new__(PortaSwitchAdapter)
    adapter._settings = SimpleNamespace(ENABLE_ON_DEMAND_SESSION_MIGRATION=False)
    adapter._portaswitch_settings = PortaSwitchSettings(**settings)
    adapter._account_api = FakeAccountAPI(sessions or {}, phonebook, delay)
    adapter._admin_api = FakeAdminAPI(extensions)
    adapter._init_verified_tokens_state()
    adapter.office_reads = 0

    async def office_ids(i_customer):
        adapter.office_reads += 1
        ids = (hierarchy or {}).get(i_customer, [i_customer])
        return ids[0], ids

    adapter._get_office_customer_ids = office_ids
    return adapter


class TestSession:
    async def test_the_account_comes_from_portabilling(self):
        good = token(i_account=1001)
        adapter = make_adapter(sessions={good: 1001})
        assert (await adapter.validate_session(good)).user_id.root == "1001"
        assert adapter._account_api.calls == ["get_account_info"]

    async def test_a_forged_token_is_refused_before_any_admin_read(self):
        forged = token(i_account=2002, key="anything")
        adapter = make_adapter()
        with pytest.raises(WebTritErrorException) as error:
            await adapter.validate_session(forged)
        # PortaBilling does not know it: reported as a session it no longer has
        assert error.value.code == "access_token_expired"
        assert adapter._admin_api.calls == []

    async def test_a_token_claiming_another_account_is_refused(self):
        lying = token(i_account=2002)
        adapter = make_adapter(sessions={lying: 1001})
        with pytest.raises(WebTritErrorException) as error:
            await adapter.validate_session(lying)
        assert error.value.code == "access_token_invalid"

    @pytest.mark.parametrize("claim", [0, -5, "abc", "1001.5", True])
    async def test_a_claim_that_is_no_account_id_is_refused(self, claim):
        odd = token(i_account=claim)
        adapter = make_adapter(sessions={odd: 1001})
        with pytest.raises(WebTritErrorException) as error:
            await adapter.validate_session(odd)
        assert error.value.code == "access_token_invalid"
        assert adapter._account_api.calls == []

    async def test_a_token_without_i_account_gets_the_account_of_its_session(self):
        realm = token()
        adapter = make_adapter(sessions={realm: 1001})
        assert (await adapter.validate_session(realm)).user_id.root == "1001"

    @pytest.mark.parametrize("code", [
        "Client.Session.check_auth.failed_to_process_access_token",
        "Server.Session.check_auth.auth_failed",
        "Server.Session.ping.session_id_does_not_exists",
        "Server.Session.get_session_data.session_id_does_not_exists",
    ])
    async def test_a_session_portabilling_no_longer_has_is_expired(self, code):
        gone = token(i_account=1001)
        adapter = make_adapter(sessions={gone: fault(code)})
        with pytest.raises(WebTritErrorException) as error:
            await adapter.validate_session(gone)
        assert error.value.code == "access_token_expired"

    async def test_a_token_of_another_realm_is_invalid(self):
        customer = token()
        adapter = make_adapter(sessions={customer: fault("Client.Account.get_account_info.access_denied")})
        with pytest.raises(WebTritErrorException) as error:
            await adapter.validate_session(customer)
        assert error.value.code == "access_token_invalid"

    async def test_an_outage_is_not_turned_into_a_sign_out(self):
        any_token = token(i_account=1001)
        adapter = make_adapter(sessions={any_token: fault("Server.Generic.internal_error")})
        with pytest.raises(WebTritErrorException) as error:
            await adapter.validate_session(any_token)
        assert error.value.status_code == 500

    async def test_an_expired_token_is_expired_without_asking(self):
        old = token(i_account=1001, lifetime=-10)
        adapter = make_adapter(sessions={old: 1001})
        with pytest.raises(WebTritErrorException) as error:
            await adapter.validate_session(old)
        assert error.value.code == "access_token_expired"
        assert adapter._account_api.calls == []

    async def test_garbage_is_invalid(self):
        adapter = make_adapter()
        with pytest.raises(WebTritErrorException) as error:
            await adapter.validate_session("not-a-jwt")
        assert error.value.code == "access_token_invalid"


class TestTokenCache:
    async def test_a_confirmed_token_is_not_asked_about_again_at_once(self):
        good = token(i_account=1001)
        adapter = make_adapter(sessions={good: 1001})
        await adapter.validate_session(good)
        await adapter.validate_session(good)
        assert adapter._account_api.calls == ["get_account_info"]

    async def test_it_is_asked_again_after_the_ttl(self, monkeypatch):
        good = token(i_account=1001)
        adapter = make_adapter(sessions={good: 1001})
        now = [1000.0]
        monkeypatch.setattr(adapter_module.time, "monotonic", lambda: now[0])
        await adapter.validate_session(good)
        now[0] += adapter_module.VERIFIED_TOKEN_TTL + 1
        await adapter.validate_session(good)
        assert len(adapter._account_api.calls) == 2

    async def test_the_ttl_never_runs_past_the_tokens_expiry(self):
        ending = token(i_account=1001, lifetime=5)
        adapter = make_adapter(sessions={ending: 1001})
        await adapter.validate_session(ending)
        (_, _, until), = adapter._verified_tokens.values()
        assert until - time.monotonic() <= 5

    async def test_requests_together_ask_once(self):
        good = token(i_account=1001)
        adapter = make_adapter(sessions={good: 1001}, delay=0.05)
        results = await asyncio.gather(*(adapter.validate_session(good) for _ in range(10)))
        assert {r.user_id.root for r in results} == {"1001"}
        assert adapter._account_api.calls == ["get_account_info"]

    async def test_the_cache_stays_bounded(self, monkeypatch):
        monkeypatch.setattr(adapter_module, "VERIFIED_TOKEN_CACHE_MAX", 3)
        adapter = make_adapter()
        for i in range(5):
            adapter._remember_verified_token(f"k{i}", (1, 1, time.monotonic() + 60))
        assert list(adapter._verified_tokens) == ["k2", "k3", "k4"]

    async def test_expired_entries_are_purged(self, monkeypatch):
        monkeypatch.setattr(adapter_module, "VERIFIED_TOKEN_PURGE_EVERY", 2)
        adapter = make_adapter()
        adapter._remember_verified_token("old", (1, 1, time.monotonic() - 1))
        adapter._remember_verified_token("new", (1, 1, time.monotonic() + 60))
        assert list(adapter._verified_tokens) == ["new"]

    async def test_a_signed_out_token_is_forgotten(self):
        good = token(i_account=1001)
        adapter = make_adapter(sessions={good: 1001})
        await adapter.validate_session(good)
        await adapter.close_session(good)
        assert adapter._verified_tokens == {}


SESSION = SessionInfo(user_id="1001", access_token="t")
CALLER = UserInfo(user_id="1001")
SELF = {"t": 1001}
EXT = [{"i_account": 1002, "type": "Account"}, {"i_account": 1101, "type": "Account"},
       {"i_account": 1004, "type": "Group"}]


async def lookup(adapter, user_id):
    return await adapter.retrieve_contact_by_user_id(SESSION, CALLER, user_id)


async def assert_not_found(adapter, user_id):
    with pytest.raises(WebTritErrorException) as error:
        await lookup(adapter, user_id)
    assert error.value.status_code == 404


class TestContactById:
    async def test_an_account_of_the_same_customer_is_given(self):
        adapter = make_adapter(sessions=SELF)
        assert (await lookup(adapter, "1002")).user_id.root == "1002"

    async def test_an_account_of_another_customer_is_not_found(self):
        await assert_not_found(make_adapter(sessions=SELF), "3001")

    async def test_an_office_of_the_same_hierarchy_is_given(self):
        adapter = make_adapter(sessions=SELF, hierarchy={10: [10, 11]})
        assert (await lookup(adapter, "1101")).user_id.root == "1101"

    async def test_a_customer_the_operator_added_is_given_through_the_phonebook(self):
        adapter = make_adapter(sessions=SELF, phonebook=["4001"], CONTACTS_SELECTING="phonebook",
                               CONTACTS_SELECTING_CUSTOMER_IDS=["40"])
        assert (await lookup(adapter, "4001")).user_id.root == "4001"

    async def test_a_customer_the_operator_added_counts_only_in_the_phonebook_modes(self):
        # The setting is for the phonebook and phone directory; the accounts list never
        # shows such an account, so the lookup must not either (WT-2518)
        await assert_not_found(make_adapter(sessions=SELF, CONTACTS_SELECTING_CUSTOMER_IDS=["40"]), "4001")

    async def test_a_blocked_account_is_not_found(self):
        await assert_not_found(make_adapter(sessions=SELF), "1003")

    async def test_an_account_without_extension_is_not_found_when_those_are_skipped(self):
        adapter = make_adapter(sessions=SELF, CONTACTS_SKIP_WITHOUT_EXTENSION=True)
        await assert_not_found(adapter, "1004")
        assert (await lookup(adapter, "1002")).user_id.root == "1002"

    async def test_extensions_mode_follows_the_allowed_types(self):
        adapter = make_adapter(sessions=SELF, extensions=EXT, CONTACTS_SELECTING="extensions",
                               CONTACTS_SELECTING_EXTENSION_TYPES="Account")
        assert (await lookup(adapter, "1002")).user_id.root == "1002"
        await assert_not_found(adapter, "1004")

    async def test_phonebook_mode_gives_only_entries_of_the_phonebook(self):
        adapter = make_adapter(sessions=SELF, phonebook=["+1002", "3999"], CONTACTS_SELECTING="phonebook",
                               CONTACTS_SELECTING_CUSTOMER_IDS=["30"])
        assert (await lookup(adapter, "1002")).user_id.root == "1002"
        assert (await lookup(adapter, "3001")).user_id.root == "3001"  # through its alias
        await assert_not_found(adapter, "1004")

    async def test_the_user_itself_is_given_from_its_own_record(self):
        adapter = make_adapter(sessions=SELF)
        assert (await lookup(adapter, "1001")).user_id.root == "1001"
        assert adapter._admin_api.calls == []

    @pytest.mark.parametrize("bad", ["1 OR 1", "0", "-3", ""])
    async def test_a_malformed_id_is_not_found(self, bad):
        await assert_not_found(make_adapter(sessions=SELF), bad)

    async def test_a_lookup_costs_a_few_requests_whatever_the_customer_size(self):
        # WT-2117: a hierarchy of 416 offices made the contact list cost ~419 requests
        offices = list(range(10, 426))
        adapter = make_adapter(sessions=SELF, hierarchy={10: offices}, extensions=EXT,
                               CONTACTS_SKIP_WITHOUT_EXTENSION=True)
        assert (await lookup(adapter, "1101")).user_id.root == "1101"
        requests = len(adapter._account_api.calls) + len(adapter._admin_api.calls) + adapter.office_reads
        assert requests <= 4
