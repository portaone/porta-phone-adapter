"""A phonebook or phone directory entry shows an account only of the user's scope (WT-2518).

The contact list of the phonebook and phone-directory modes matches each entry's number to an
account, to show its name, email, extension and SIP status. Without "Customer IDs for contact
details" every number was looked up with `get_account_info(id=...)`, which searches the whole
switch: an entry with the number of another customer's account showed that account, although
its lookup by id answers 404 (WT-2427). With the setting filled in, only the customers listed
were searched, so a colleague of the user's own customer stayed a bare entry.

An entry is now matched to an account of the user's customer, its office hierarchy or a
customer listed in the setting - the rule of the lookup by id - and otherwise stays a plain
entry with the name from the phonebook.
"""

import asyncio
import os
import sys

import pytest

_app_path = os.path.join(os.path.dirname(__file__), "..", "app")
sys.path.insert(0, _app_path)

os.environ.setdefault("PORTASWITCH_ADMIN_API_URL", "https://pbx.example.com")
os.environ.setdefault("PORTASWITCH_ACCOUNT_API_URL", "https://pbx.example.com")
os.environ.setdefault("PORTASWITCH_ADMIN_API_LOGIN", "admin")
os.environ.setdefault("PORTASWITCH_ADMIN_API_TOKEN", "token")
os.environ.setdefault("PORTASWITCH_SIP_SERVER_HOST", "1.2.3.4")

from bss.adapters.portaswitch.adapter import FANOUT_LIMIT, PortaSwitchAdapter  # noqa: E402
from bss.adapters.portaswitch.config import PortaSwitchSettings  # noqa: E402
from bss.adapters.portaswitch.types import PortaSwitchContactsSelectingMode  # noqa: E402
from bss.types import SessionInfo, UserInfo  # noqa: E402

pytestmark = pytest.mark.asyncio

OWN_CUSTOMER = 797  # a main office
BRANCH_CUSTOMER = 798
OTHER_CUSTOMER = 900

VIEWER = 1001
OWN = 1002
OWN_ALIAS = 1003
BRANCH = 1004
VIEWER_ALIAS = 1005
OWN_BENEFICIARY = 1006
OTHER = 2001
OTHER_ALIAS = 2002


def account(i_account, i_customer, id, **extra):
    row = {
        "i_account": i_account,
        "i_customer": i_customer,
        "id": id,
        "firstname": "First",
        "lastname": str(i_account),
        "email": f"{i_account}@example.com",
        "sip_status": 1,
        "status": "active",
        "billing_model": 1,
        "alias_list": [],
        "alias_did_number_list": [],
    }
    row.update(extra)
    return row


ACCOUNTS = [
    account(VIEWER, OWN_CUSTOMER, "380931015698", alias_list=[{"id": "380931015699"}]),
    account(VIEWER_ALIAS, OWN_CUSTOMER, "380931015699", billing_model=2, i_master_account=VIEWER),
    # The list row of a master carries its aliases (get_account_list with_aliases)
    account(OWN, OWN_CUSTOMER, "380931015500", extension_id="500", alias_list=[{"id": "380931015501"}]),
    account(OWN_ALIAS, OWN_CUSTOMER, "380931015501", billing_model=2, i_master_account=OWN),
    account(BRANCH, BRANCH_CUSTOMER, "380931015700"),
    # A beneficiary's i_master_account is its sponsor; it is a contact of its own (WT-2209)
    account(OWN_BENEFICIARY, OWN_CUSTOMER, "380931015510", billing_model=4, i_master_account=OWN),
    account(OTHER, OTHER_CUSTOMER, "380931015601", extension_id="601", alias_list=[{"id": "380931015602"}]),
    account(OTHER_ALIAS, OTHER_CUSTOMER, "380931015602", billing_model=2, i_master_account=OTHER),
]
NUMBER = {a["i_account"]: a["id"] for a in ACCOUNTS}
EXTERNAL = "380671234567"


class FakeAdminAPI:
    def __init__(self, failing=(), delay=0.0):
        self.failing = set(failing)  # customers whose account list cannot be read
        self.delay = delay
        self.in_flight = self.max_in_flight = 0

    async def get_account_list(self, i_customer, get_total=True, limit=None, offset=0, **search_params):
        if i_customer in self.failing:
            raise RuntimeError(f"cannot read customer {i_customer}")
        rows = [a for a in ACCOUNTS if a["i_customer"] == i_customer]
        for field, value in search_params.items():
            needle = str(value).strip("%").lower()
            rows = [a for a in rows if needle in str(a.get(field, "")).lower()]
        # get_only_real_accounts: PortaBilling leaves alias rows out of the list
        rows = [a for a in rows if a["billing_model"] != 2]
        window = rows[offset: offset + limit] if limit else rows[offset:]
        return {"account_list": window, **({"total": len(rows)} if get_total else {})}

    async def get_account_info(self, i_account=None, id=None, **kwargs):
        self.in_flight += 1
        self.max_in_flight = max(self.max_in_flight, self.in_flight)
        try:
            await asyncio.sleep(self.delay)
        finally:
            self.in_flight -= 1
        # No customer filter: get_account_info searches the whole switch.
        for a in ACCOUNTS:
            if (i_account is not None and a["i_account"] == i_account) or (id and a["id"] == id):
                return {"account_info": a}
        return {}

    async def get_customer_info(self, i_customer):
        return {"customer_info": {"i_office_type": 3 if i_customer == OWN_CUSTOMER else 1}}

    async def get_customer_list(self, i_main_customer):
        return {"customer_list": [{"i_customer": BRANCH_CUSTOMER}]}

    async def get_extensions_list(self, i_customer, **kwargs):
        return {"extensions_list": []}


class FakeAccountAPI:
    def __init__(self, numbers):
        self.numbers = list(numbers)

    async def get_account_info(self, access_token):
        return {"account_info": {"i_account": VIEWER, "i_customer": OWN_CUSTOMER}}

    async def get_phonebook_list(self, access_token, page, limit, offset=None, **kwargs):
        rows = [{"phone_number": f"+{n}", "name": f"Entry {n}"} for n in self.numbers]
        start = offset if offset is not None else (page - 1) * limit
        return {"phonebook_rec_list": rows[start: start + limit], "total": len(rows)}

    async def get_phone_directory_list(self, access_token, page, limit):
        return {"phone_directory_list": [{"i_ua_config_directory": 1}]}

    async def get_phone_directory_info(self, access_token, i_directory, page, limit):
        records = [{"office_number": n, "first_name": "Dir", "last_name": n} for n in self.numbers]
        return {"phone_directory_info": {"name": "Company", "directory_records": records}}


def make_adapter(numbers, mode=PortaSwitchContactsSelectingMode.PHONEBOOK, customer_ids=(), cache_ttl=0,
                 admin=None):
    adapter = object.__new__(PortaSwitchAdapter)
    adapter._portaswitch_settings = PortaSwitchSettings(
        ADMIN_API_URL="https://pbx.example.com",
        ACCOUNT_API_URL="https://pbx.example.com",
        ADMIN_API_LOGIN="admin",
        ADMIN_API_TOKEN="token",
        SIP_SERVER_HOST="1.2.3.4",
        CONTACTS_SELECTING=mode,
        CONTACTS_SELECTING_CUSTOMER_IDS=list(customer_ids),
        CONTACTS_CACHE_TTL=cache_ttl,
    )
    adapter._init_contacts_cache_state()
    adapter._admin_api = admin or FakeAdminAPI()
    adapter._account_api = FakeAccountAPI(numbers)
    return adapter


SESSION = SessionInfo(user_id=str(VIEWER), access_token="tok", refresh_token="ref")
USER = UserInfo(user_id=str(VIEWER))


async def list_v1(numbers, **kwargs):
    return await make_adapter(numbers, **kwargs).retrieve_contacts(SESSION, USER)


async def list_v2(numbers, **kwargs):
    contacts, _ = await make_adapter(numbers, **kwargs).retrieve_contacts_v2(
        SESSION, USER, page=1, items_per_page=50
    )
    return contacts


def user_id(contact):
    uid = contact.user_id
    return getattr(uid, "root", uid)


def by_number(contacts):
    return {c.numbers.main: c for c in contacts}


def assert_plain(contact):
    """Nothing of an account in it: only what the entry itself holds."""
    assert user_id(contact) is None
    assert contact.email is None
    assert contact.sip_status is None
    assert not contact.numbers.ext


def assert_account(contact, i_account):
    assert user_id(contact) == str(i_account)
    assert contact.email == f"{i_account}@example.com"


LISTS = pytest.mark.parametrize("fetch", [list_v1, list_v2], ids=["v1", "v2"])


class TestWithoutListedCustomers:
    @LISTS
    @pytest.mark.parametrize("other", [OTHER, OTHER_ALIAS])
    async def test_a_number_of_another_customer_stays_a_plain_entry(self, fetch, other):
        # QA's case: the user adds the number of another customer's account to the phonebook
        contacts = by_number(await fetch([NUMBER[other]]))
        assert_plain(contacts[NUMBER[other]])
        assert contacts[NUMBER[other]].alias_name == f"Entry {NUMBER[other]}"

    @LISTS
    async def test_an_account_of_the_own_customer_is_shown(self, fetch):
        assert_account(by_number(await fetch([NUMBER[OWN]]))[NUMBER[OWN]], OWN)

    @LISTS
    async def test_an_account_of_a_branch_office_is_shown(self, fetch):
        assert_account(by_number(await fetch([NUMBER[BRANCH]]))[NUMBER[BRANCH]], BRANCH)

    @LISTS
    async def test_an_external_number_stays_a_plain_entry(self, fetch):
        assert_plain(by_number(await fetch([EXTERNAL]))[EXTERNAL])

    # get_account_info(id=<alias>) answers with the alias row: it is followed to its master,
    # as with the setting and as the lookup by number does
    @LISTS
    async def test_an_alias_of_the_own_customer_shows_its_master(self, fetch):
        assert_account(by_number(await fetch([NUMBER[OWN_ALIAS]]))[NUMBER[OWN_ALIAS]], OWN)

    @LISTS
    async def test_a_beneficiary_shows_itself_not_its_sponsor(self, fetch):
        contacts = by_number(await fetch([NUMBER[OWN_BENEFICIARY]]))
        assert_account(contacts[NUMBER[OWN_BENEFICIARY]], OWN_BENEFICIARY)

    async def test_the_numbers_are_looked_up_in_parallel_within_the_limit(self):
        admin = FakeAdminAPI(delay=0.01)
        numbers = [f"38067000{i:04d}" for i in range(3 * FANOUT_LIMIT)]
        contacts = await list_v1(numbers, admin=admin)
        assert len(contacts) == len(numbers)
        assert 1 < admin.max_in_flight <= FANOUT_LIMIT


@pytest.mark.parametrize("customer_ids", [(), (str(OTHER_CUSTOMER),)], ids=["empty", "listed"])
@LISTS
async def test_the_users_own_alias_is_not_listed(fetch, customer_ids):
    contacts = by_number(await fetch([NUMBER[VIEWER_ALIAS], NUMBER[OWN]], customer_ids=customer_ids))
    assert NUMBER[VIEWER_ALIAS] not in contacts
    assert NUMBER[OWN] in contacts


class TestWithListedCustomers:
    @LISTS
    async def test_an_account_of_a_listed_customer_is_shown(self, fetch):
        contacts = by_number(await fetch([NUMBER[OTHER]], customer_ids=[str(OTHER_CUSTOMER)]))
        assert_account(contacts[NUMBER[OTHER]], OTHER)

    @LISTS
    async def test_an_account_of_the_own_customer_is_shown_too(self, fetch):
        contacts = by_number(await fetch([NUMBER[OWN]], customer_ids=[str(OTHER_CUSTOMER)]))
        assert_account(contacts[NUMBER[OWN]], OWN)

    @LISTS
    async def test_an_account_of_a_branch_office_is_shown_too(self, fetch):
        contacts = by_number(await fetch([NUMBER[BRANCH]], customer_ids=[str(OTHER_CUSTOMER)]))
        assert_account(contacts[NUMBER[BRANCH]], BRANCH)

    @LISTS
    @pytest.mark.parametrize("other", [OTHER, OTHER_ALIAS])
    async def test_a_customer_not_listed_stays_out(self, fetch, other):
        contacts = by_number(await fetch([NUMBER[other]], customer_ids=["555"]))
        assert_plain(contacts[NUMBER[other]])

    # An alias row is not in the list (get_only_real_accounts): its number is found in the
    # alias_list of its master, as get_account_info(id=...) finds it without the setting.
    @LISTS
    async def test_an_alias_of_a_listed_customer_shows_its_master(self, fetch):
        contacts = by_number(await fetch([NUMBER[OTHER_ALIAS]], customer_ids=[str(OTHER_CUSTOMER)]))
        assert_account(contacts[NUMBER[OTHER_ALIAS]], OTHER)

    @LISTS
    async def test_an_alias_of_the_own_customer_shows_its_master(self, fetch):
        contacts = by_number(await fetch([NUMBER[OWN_ALIAS]], customer_ids=[str(OTHER_CUSTOMER)]))
        assert_account(contacts[NUMBER[OWN_ALIAS]], OWN)

    @LISTS
    async def test_the_own_customer_listed_is_read_when_an_office_fails(self, fetch):
        # Operators listed their own customer to get colleagues matched before WT-2518. A
        # branch office that cannot be read fails the read of the whole group; the own
        # customer must then still be read as a listed one.
        admin = FakeAdminAPI(failing={BRANCH_CUSTOMER})
        contacts = by_number(await fetch([NUMBER[OWN]], customer_ids=[str(OWN_CUSTOMER)], admin=admin))
        assert_account(contacts[NUMBER[OWN]], OWN)

    @LISTS
    async def test_the_offices_come_from_the_contacts_cache(self, fetch):
        contacts = by_number(await fetch([NUMBER[OWN], NUMBER[OTHER]], customer_ids=[str(OTHER_CUSTOMER)],
                                         cache_ttl=60))
        assert_account(contacts[NUMBER[OWN]], OWN)
        assert_account(contacts[NUMBER[OTHER]], OTHER)


class TestPhoneDirectory:
    @LISTS
    async def test_a_number_of_another_customer_stays_a_plain_entry(self, fetch):
        contacts = by_number(await fetch([NUMBER[OTHER]], mode=PortaSwitchContactsSelectingMode.PHONE_DIRECTORY))
        assert_plain(contacts[NUMBER[OTHER]])
        assert contacts[NUMBER[OTHER]].company_name == "Company"

    @LISTS
    async def test_an_account_of_the_own_customer_is_shown(self, fetch):
        contacts = by_number(await fetch([NUMBER[OWN]], mode=PortaSwitchContactsSelectingMode.PHONE_DIRECTORY))
        assert user_id(contacts[NUMBER[OWN]]) == str(OWN)
