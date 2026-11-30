"""The account a PortaSwitch request acts for, and the contacts it may read by id.

The access token's claims are not signed by anything the adapter can check, so the
account comes from PortaBilling (Session/ping), never from the token's i_account; and
the contact lookup by id reads with the admin token, which sees every customer on the
switch, so it gives out only accounts the user's own contact list shows.
"""
import os
import sys
import time
from types import SimpleNamespace

import pytest
from jose import jwt

_app_path = os.path.join(os.path.dirname(__file__), "..", "app")
sys.path.insert(0, _app_path)

os.environ.setdefault("PORTASWITCH_ADMIN_API_URL", "https://pbx.example.com")
os.environ.setdefault("PORTASWITCH_ACCOUNT_API_URL", "https://pbx.example.com")
os.environ.setdefault("PORTASWITCH_ADMIN_API_LOGIN", "admin")
os.environ.setdefault("PORTASWITCH_ADMIN_API_TOKEN", "token")
os.environ.setdefault("PORTASWITCH_SIP_SERVER_HOST", "1.2.3.4")

from bss.adapters.portaswitch.adapter import PortaSwitchAdapter  # noqa: E402
from bss.adapters.portaswitch.api.account import AccountAPI  # noqa: E402
from bss.adapters.portaswitch.config import PortaSwitchSettings  # noqa: E402
from bss.types import ContactInfo, Numbers, SessionInfo, UserInfo  # noqa: E402
from report_error import WebTritErrorException  # noqa: E402

pytestmark = pytest.mark.asyncio

BAD_TOKEN = "Client.Session.ping.failed_to_process_access_token"


def token(i_account=None, lifetime=3600, key="portabilling-key"):
    claims = {"exp": int(time.time()) + lifetime}
    if i_account is not None:
        claims["i_account"] = i_account
    return jwt.encode(claims, key, algorithm="HS256")


def fault(code):
    return WebTritErrorException(
        500, error_message="fault",
        bss_response_trace={"status_code": 500, "response_content": {"faultcode": code, "faultstring": "x"}},
    )


class FakeAccountAPI:
    decode_and_verify_access_token_expiration = staticmethod(AccountAPI.decode_and_verify_access_token_expiration)

    def __init__(self, sessions):
        self.sessions = sessions  # token -> i_account PortaBilling knows it for
        self.pings = 0

    async def ping(self, access_token):
        self.pings += 1
        if access_token not in self.sessions:
            raise fault(BAD_TOKEN)
        return {"user_id": self.sessions[access_token]}


class FakeAdminAPI:
    def __init__(self, accounts):
        self.accounts = accounts  # i_account -> account_info
        self.reads = []

    async def get_account_info(self, i_account=None, **_):
        self.reads.append(i_account)
        return {"account_info": self.accounts.get(int(i_account))}


def make_adapter(sessions=None, accounts=None, contacts=None, hierarchy=None):
    adapter = object.__new__(PortaSwitchAdapter)
    adapter._settings = SimpleNamespace(ENABLE_ON_DEMAND_SESSION_MIGRATION=False)
    adapter._portaswitch_settings = PortaSwitchSettings()
    adapter._account_api = FakeAccountAPI(sessions or {})
    adapter._admin_api = FakeAdminAPI(accounts or {})

    async def retrieve_contacts(session, user):
        return [ContactInfo(user_id=str(i), numbers=Numbers(main=str(i))) for i in (contacts or [])]

    async def office_ids(i_customer):
        ids = (hierarchy or {}).get(i_customer, [i_customer])
        return ids[0], ids

    adapter.retrieve_contacts = retrieve_contacts
    adapter._get_office_customer_ids = office_ids
    return adapter


class TestSession:
    async def test_the_account_comes_from_portabilling(self):
        good = token(i_account=1001)
        adapter = make_adapter(sessions={good: 1001})
        session = await adapter.validate_session(good)
        assert session.user_id.root == "1001"
        assert adapter._account_api.pings == 1

    async def test_a_forged_token_is_refused(self):
        forged = token(i_account=2002, key="anything")
        adapter = make_adapter(sessions={})
        with pytest.raises(WebTritErrorException) as error:
            await adapter.validate_session(forged)
        assert error.value.code == "access_token_invalid"
        assert adapter._admin_api.reads == []

    async def test_a_token_claiming_another_account_is_refused(self):
        lying = token(i_account=2002)
        adapter = make_adapter(sessions={lying: 1001})
        with pytest.raises(WebTritErrorException) as error:
            await adapter.validate_session(lying)
        assert error.value.code == "access_token_invalid"

    async def test_a_token_without_i_account_is_resolved_by_ping(self):
        realm = token()
        adapter = make_adapter(sessions={realm: 1001})
        assert (await adapter.validate_session(realm)).user_id.root == "1001"

    async def test_a_confirmed_token_is_not_asked_about_again_at_once(self):
        good = token(i_account=1001)
        adapter = make_adapter(sessions={good: 1001})
        await adapter.validate_session(good)
        await adapter.validate_session(good)
        assert adapter._account_api.pings == 1

    async def test_an_expired_token_is_reported_expired(self):
        old = token(i_account=1001, lifetime=-10)
        adapter = make_adapter(sessions={old: 1001})
        with pytest.raises(WebTritErrorException) as error:
            await adapter.validate_session(old)
        assert error.value.code == "access_token_expired"
        assert adapter._account_api.pings == 0

    async def test_a_token_refused_just_before_its_expiry_is_reported_expired(self):
        # PortaBilling's clock may be ahead: Core must refresh, not sign the user out
        ending = token(i_account=1001, lifetime=30)
        adapter = make_adapter(sessions={})
        with pytest.raises(WebTritErrorException) as error:
            await adapter.validate_session(ending)
        assert error.value.code == "access_token_expired"

    async def test_garbage_is_invalid(self):
        adapter = make_adapter()
        with pytest.raises(WebTritErrorException) as error:
            await adapter.validate_session("not-a-jwt")
        assert error.value.code == "access_token_invalid"


SESSION = SessionInfo(user_id="1001", access_token="t")
CALLER = UserInfo(user_id="1001")
ACCOUNTS = {
    1001: {"i_account": 1001, "i_customer": 10, "id": "1001", "sip_status": 1},
    1002: {"i_account": 1002, "i_customer": 10, "id": "1002", "sip_status": 1},
    3001: {"i_account": 3001, "i_customer": 30, "id": "3001", "sip_status": 1},
    1101: {"i_account": 1101, "i_customer": 11, "id": "1101", "sip_status": 1},
}


class TestContactById:
    async def test_a_contact_of_the_list_is_given(self):
        adapter = make_adapter(accounts=ACCOUNTS, contacts=[1002])
        contact = await adapter.retrieve_contact_by_user_id(SESSION, CALLER, "1002")
        assert contact.user_id.root == "1002"

    async def test_an_account_of_another_customer_is_not_found(self):
        adapter = make_adapter(accounts=ACCOUNTS, contacts=[1002])
        with pytest.raises(WebTritErrorException) as error:
            await adapter.retrieve_contact_by_user_id(SESSION, CALLER, "3001")
        assert error.value.status_code == 404
        assert 3001 not in adapter._admin_api.reads

    async def test_an_account_the_list_leaves_out_is_not_found(self):
        # same customer, but the selection rules (e.g. no extension, blocked) drop it
        adapter = make_adapter(accounts=ACCOUNTS, contacts=[])
        with pytest.raises(WebTritErrorException) as error:
            await adapter.retrieve_contact_by_user_id(SESSION, CALLER, "1002")
        assert error.value.status_code == 404

    async def test_a_phonebook_entry_of_another_customer_is_not_given_by_id(self):
        adapter = make_adapter(accounts=ACCOUNTS, contacts=[3001])
        with pytest.raises(WebTritErrorException) as error:
            await adapter.retrieve_contact_by_user_id(SESSION, CALLER, "3001")
        assert error.value.status_code == 404

    async def test_an_office_of_the_same_hierarchy_is_given(self):
        adapter = make_adapter(accounts=ACCOUNTS, contacts=[1101], hierarchy={10: [10, 11]})
        contact = await adapter.retrieve_contact_by_user_id(SESSION, CALLER, "1101")
        assert contact.user_id.root == "1101"

    async def test_the_user_itself_is_given(self):
        adapter = make_adapter(accounts=ACCOUNTS, contacts=[])
        contact = await adapter.retrieve_contact_by_user_id(SESSION, CALLER, "1001")
        assert contact.user_id.root == "1001"

    async def test_a_malformed_id_is_not_found(self):
        adapter = make_adapter(accounts=ACCOUNTS, contacts=[])
        with pytest.raises(WebTritErrorException) as error:
            await adapter.retrieve_contact_by_user_id(SESSION, CALLER, "1 OR 1")
        assert error.value.status_code == 404
