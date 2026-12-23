"""Call state events of a company's calls to hunt groups, streamed to Core (WT-2352).

A call to a hunt group rings several agents; Core keeps one CRM record for it and needs to
know who answered. PortaBilling pushes Call Control notifications only over its web socket,
so the adapter keeps one socket per company and passes on the calls that rang a group.
"""

import asyncio
import datetime
import json
import os
import sys
import types

import pytest

_app_path = os.path.join(os.path.dirname(__file__), "..", "app")
sys.path.insert(0, _app_path)

os.environ.setdefault("BSS_ADAPTER_MODULE", "bss.adapters.portaswitch.adapter")
os.environ.setdefault("BSS_ADAPTER_CLASS", "PortaSwitchAdapter")
os.environ.setdefault("PORTASWITCH_ADMIN_API_URL", "https://pbx.example.com")
os.environ.setdefault("PORTASWITCH_ACCOUNT_API_URL", "https://pbx.example.com")
os.environ.setdefault("PORTASWITCH_ADMIN_API_LOGIN", "admin")
os.environ.setdefault("PORTASWITCH_ADMIN_API_TOKEN", "token")
os.environ.setdefault("PORTASWITCH_SIP_SERVER_HOST", "1.2.3.4")

from fastapi.testclient import TestClient

import main
from bss.adapters.portaswitch import call_events
from bss.adapters.portaswitch.adapter import PortaSwitchAdapter
from bss.adapters.portaswitch.call_events import CallEventsHub, CallEventsUnavailable, GroupCallFilter, xdr_leg
from report_error import WebTritErrorException

_END = object()


def notification(tracking_id, call_id, state, huntgroup_id=None, queued=False, account_id="16042000001", **extra):
    call_info = {
        "tracking_id": tracking_id,
        "call": {"id": call_id, "tag": "t-" + account_id},
        "state": state,
        "start_time": "2026-12-21 10:12:40",
        "update_time": "2026-12-21 10:12:43",
        "caller": {"account_id": "16042000003", "extension_id": "1603"},
        "callee": {"account_id": account_id, "extension_id": account_id[-4:], "huntgroup_id": huntgroup_id},
        **extra,
    }
    if queued:
        call_info["queue_info"] = {"i_c_queue": 389}
    return {"action": "update", "event": "sip.call_control_notifications", "result": {"call_info": call_info}}


class FakeSocket:
    """PortaBilling's web socket: answers requests by cseq and plays pushed notifications."""

    def __init__(self, fail=None):
        self.sent = []
        self.incoming = asyncio.Queue()
        self.fail = fail
        self.closed = False

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        self.closed = True

    async def send(self, text):
        request = json.loads(text)
        self.sent.append(request)
        method = f"{request['service']}.{request['method']}"
        if method == self.fail:
            answer = {
                "cseq": request["cseq"],
                "error": {
                    "code": "Server.CallControl.bad_customer.i_customer",
                    "details": None,
                    "message": "The customer is part of the office hierarchy: i_customer",
                },
                "result": None,
                "success": 0,
            }
        elif request["method"] == "login":
            answer = {"cseq": request["cseq"], "result": {"access_token": "ws-token"}}
        else:
            answer = {"cseq": request["cseq"], "result": {"success": 1}}
        self.incoming.put_nowait(json.dumps(answer))

    def push(self, message):
        self.incoming.put_nowait(json.dumps(message))

    def end(self):
        self.incoming.put_nowait(_END)

    def __aiter__(self):
        return self

    async def __anext__(self):
        item = await self.incoming.get()
        if item is _END:
            raise StopAsyncIteration
        return item


def hub(*sockets, target=("https://pbx.example.com", True)):
    """A hub whose every new feed takes the next fake socket."""
    queue = list(sockets)
    opened = []

    def connect(url, context):
        opened.append(url)
        return queue.pop(0)

    subject = CallEventsHub(lambda: target, lambda: {"login": "admin", "token": "secret-token"}, connect)
    subject.opened = opened
    return subject


async def take(stream, count):
    return [await asyncio.wait_for(stream.__anext__(), 1) for _ in range(count)]


async def settle():
    for _ in range(5):
        await asyncio.sleep(0)


@pytest.mark.asyncio
async def test_a_main_office_is_subscribed_through_the_web_socket():
    socket = FakeSocket()
    subject = hub(socket)

    stream = await subject.open("main_office:8045")

    assert (await take(stream, 1))[0]["type"] == "subscribed"
    assert subject.opened == ["wss://pbx.example.com/ws"]
    login, subscribe = socket.sent
    assert (login["service"], login["method"], login["params"]) == (
        "Session",
        "login",
        {"login": "admin", "token": "secret-token"},
    )
    assert (subscribe["service"], subscribe["method"]) == ("CallControl", "enable_api_notifications")
    assert subscribe["params"] == {"i_main_office": 8045}
    assert subscribe["auth_info"] == {"access_token": "ws-token"}
    await stream.aclose()


@pytest.mark.asyncio
async def test_a_customer_outside_a_hierarchy_is_subscribed_by_itself():
    socket = FakeSocket()
    stream = await hub(socket).open("customer:77")

    await take(stream, 1)

    assert socket.sent[1]["params"] == {"i_customer": 77}
    await stream.aclose()


@pytest.mark.asyncio
async def test_a_refused_subscription_fails_the_open_and_closes_the_socket():
    socket = FakeSocket(fail="CallControl.enable_api_notifications")

    with pytest.raises(CallEventsUnavailable, match="bad_customer"):
        await hub(socket).open("main_office:8045")

    await settle()
    assert socket.closed


@pytest.mark.asyncio
async def test_an_unknown_company_key_is_refused():
    with pytest.raises(ValueError):
        await hub().open("8045")


@pytest.mark.asyncio
async def test_only_calls_that_rang_a_group_pass_with_their_earlier_legs():
    socket = FakeSocket()
    stream = await hub(socket).open("main_office:8045")
    await take(stream, 1)

    socket.push(notification("direct", "d1", "ringing"))
    socket.push(notification("group", "g1", "ringing", account_id="0111"))
    socket.push(notification("group", "g1", "ringing", huntgroup_id="0111"))
    socket.push(notification("group", "g1", "connected", huntgroup_id="0111", reason_code=None))
    socket.push({"cseq": 99, "result": {}})
    socket.push(notification("direct", "d1", "terminated"))

    events = await take(stream, 3)
    assert [(e["tracking_id"], e["state"], e["callee"]["huntgroup_id"]) for e in events] == [
        ("group", "ringing", None),
        ("group", "ringing", "0111"),
        ("group", "connected", "0111"),
    ]
    assert events[1] == {
        "type": "event",
        "tracking_id": "group",
        "previous_tracking_id": None,
        "call_id": "g1",
        "call_tag": "t-16042000001",
        "state": "ringing",
        "start_time": "2026-12-21 10:12:40",
        "update_time": "2026-12-21 10:12:43",
        "caller": {"account_id": "16042000003", "extension_id": "1603"},
        "callee": {"account_id": "16042000001", "extension_id": "0001", "huntgroup_id": "0111", "ivr": False},
        "queued": False,
        "reason_code": None,
        "reason": None,
        "received_at": events[1]["received_at"],
    }
    assert events[1]["received_at"] > 1.7e9
    await stream.aclose()


@pytest.mark.asyncio
async def test_a_queued_call_passes_before_any_agent_rings():
    socket = FakeSocket()
    stream = await hub(socket).open("main_office:8045")
    await take(stream, 1)

    socket.push(notification("queue", "q1", "queued", queued=True, account_id="aa_account_test"))

    assert (await take(stream, 1))[0]["queued"] is True
    await stream.aclose()


def test_the_legs_of_calls_that_never_rang_a_group_are_forgotten():
    now = [0.0]
    group_calls = GroupCallFilter(clock=lambda: now[0])
    project = lambda message: call_events.project(message["result"]["call_info"], 0.0)

    assert group_calls.feed(project(notification("x", "c", "ringing"))) == []
    now[0] = call_events.HELD_TTL + 1
    released = group_calls.feed(project(notification("x", "c", "ringing", huntgroup_id="0111")))

    assert len(released) == 1


@pytest.mark.asyncio
async def test_streams_of_one_company_share_one_socket_until_the_last_leaves():
    socket = FakeSocket()
    subject = hub(socket)
    first = await subject.open("main_office:8045")
    second = await subject.open("main_office:8045")
    await take(first, 1)
    await take(second, 1)

    socket.push(notification("group", "g1", "ringing", huntgroup_id="0111"))
    assert (await take(first, 1))[0]["call_id"] == "g1"
    assert (await take(second, 1))[0]["call_id"] == "g1"
    assert subject.opened == ["wss://pbx.example.com/ws"]

    await first.aclose()
    await settle()
    assert not socket.closed

    await second.aclose()
    await settle()
    assert socket.closed


@pytest.mark.asyncio
async def test_a_stream_joining_a_running_feed_is_live_since_it_joined():
    subject = hub(FakeSocket())
    first = await subject.open("main_office:8045")
    since = (await take(first, 1))[0]["since"]
    await asyncio.sleep(0.05)

    second = await subject.open("main_office:8045")
    joined = (await take(second, 1))[0]["since"]

    assert joined > since
    await first.aclose()
    await second.aclose()


@pytest.mark.asyncio
async def test_a_closed_socket_ends_every_stream_and_the_next_open_reconnects():
    first_socket, second_socket = FakeSocket(), FakeSocket()
    subject = hub(first_socket, second_socket)
    stream = await subject.open("main_office:8045")
    await take(stream, 1)

    first_socket.end()

    with pytest.raises(StopAsyncIteration):
        await take(stream, 1)
    again = await subject.open("main_office:8045")
    assert (await take(again, 1))[0]["type"] == "subscribed"
    assert len(subject.opened) == 2
    await again.aclose()


@pytest.mark.asyncio
async def test_a_stream_that_falls_behind_is_ended(monkeypatch):
    monkeypatch.setattr(call_events, "STREAM_QUEUE_MAX", 2)
    socket = FakeSocket()
    stream = await hub(socket).open("main_office:8045")

    for index in range(5):
        socket.push(notification("group", f"g{index}", "ringing", huntgroup_id="0111"))
    await settle()

    items = [item async for item in stream]
    assert items[0]["type"] == "subscribed"
    assert len(items) <= 3


@pytest.mark.asyncio
async def test_a_quiet_stream_pings(monkeypatch):
    monkeypatch.setattr(call_events, "PING_INTERVAL", 0.01)
    stream = await hub(FakeSocket()).open("main_office:8045")

    assert [item["type"] for item in await take(stream, 2)] == ["subscribed", "ping"]
    await stream.aclose()


@pytest.mark.asyncio
async def test_shutdown_ends_the_streams_closes_the_sockets_and_refuses_new_ones():
    socket = FakeSocket()
    subject = hub(socket)
    stream = await subject.open("main_office:8045")
    await take(stream, 1)

    await subject.shutdown()

    assert socket.closed
    with pytest.raises(StopAsyncIteration):
        await take(stream, 1)
    with pytest.raises(CallEventsUnavailable):
        await subject.open("main_office:8045")


@pytest.mark.asyncio
async def test_a_stream_nobody_reads_is_let_go_and_the_socket_closed(monkeypatch):
    monkeypatch.setattr(call_events, "WATCH_INTERVAL", 0.01)
    monkeypatch.setattr(call_events, "STALE_READER", 0.05)
    socket = FakeSocket()
    subject = hub(socket)

    await subject.open("main_office:8045")  # never iterated: its reader went away
    await asyncio.sleep(0.2)

    assert socket.closed
    assert subject._feeds == {}


@pytest.mark.asyncio
async def test_a_stream_that_falls_behind_leaves_the_feed_at_once(monkeypatch):
    monkeypatch.setattr(call_events, "STREAM_QUEUE_MAX", 2)
    socket = FakeSocket()
    subject = hub(socket)
    slow = await subject.open("main_office:8045")
    fast = await subject.open("main_office:8045")
    feed = subject._feeds["main_office:8045"]

    for index in range(3):
        socket.push(notification("group", f"g{index}", "ringing", huntgroup_id="0111"))
        assert (await take(fast, 2 if index == 0 else 1))[-1]["call_id"] == f"g{index}"
    await settle()

    assert len(feed.streams) == 1
    assert not socket.closed
    await fast.aclose()


@pytest.mark.asyncio
async def test_a_switch_to_the_other_site_ends_the_feed(monkeypatch):
    monkeypatch.setattr(call_events, "WATCH_INTERVAL", 0.01)
    site = ["https://main.example.com"]
    socket = FakeSocket()
    subject = CallEventsHub(lambda: (site[0], True), lambda: {}, lambda url, context: socket)
    stream = await subject.open("main_office:8045")
    await take(stream, 1)

    site[0] = "https://dr.example.com"

    with pytest.raises(StopAsyncIteration):
        await take(stream, 1)
    assert socket.closed


@pytest.mark.asyncio
async def test_an_open_cancelled_while_subscribing_leaves_nothing_behind():
    class SilentSocket(FakeSocket):
        async def send(self, text):
            self.sent.append(json.loads(text))

    socket = SilentSocket()
    subject = hub(socket)
    opening = asyncio.ensure_future(subject.open("main_office:8045"))
    await settle()

    opening.cancel()
    with pytest.raises(asyncio.CancelledError):
        await opening
    await settle()

    assert socket.closed


def test_a_long_answered_group_call_is_followed_to_its_end():
    now = [0.0]
    group_calls = GroupCallFilter(clock=lambda: now[0])
    project = lambda message: call_events.project(message["result"]["call_info"], 0.0)

    group_calls.feed(project(notification("q", "c", "connected", queued=True)))
    now[0] = 2 * 3600

    assert len(group_calls.feed(project(notification("q", "c", "terminated")))) == 1


def test_the_key_is_masked_in_the_request_log():
    from request_trace import RouteWithLogging

    assert "x-webtrit-call-events-key" in RouteWithLogging.SENSETIVE_HEADERS


def test_the_web_socket_address_follows_the_admin_api_url():
    assert call_events.ws_url("https://pbx.example.com") == "wss://pbx.example.com/ws"
    assert call_events.ws_url("https://pbx.example.com:8444/") == "wss://pbx.example.com:8444/ws"
    assert call_events.ws_url("http://10.0.0.1") == "ws://10.0.0.1/ws"


# --- the PortaSwitch adapter -------------------------------------------------------------


class FakeAdminAPI:
    def __init__(self, customers, accounts=None, broken=False, xdrs=None):
        self.customers = customers
        self.accounts = accounts or {"14021": 8045}
        self.broken = broken
        self.xdrs = xdrs or {}
        self.asked = []
        self.list_cap = 500

    async def get_account_info(self, i_account):
        i_customer = self.accounts.get(str(i_account))
        return {"account_info": {"i_account": i_account, "i_customer": i_customer}} if i_customer else {}

    async def get_customer_info(self, i_customer):
        if self.broken:
            raise WebTritErrorException(500, "PortaBilling is down")
        return {"customer_info": self.customers[i_customer]}

    async def get_customer_xdrs(self, i_customer, call_id, from_date, to_date):
        self.asked.append((i_customer, call_id, from_date, to_date))
        return {"xdr_list": self.xdrs.get(call_id, [])}

    async def get_huntgroup_list(self, i_customer, limit=None, offset=None):
        groups = [
            {
                "id": "0111",
                "assigned_callqueue": {"i_c_queue": 389},
                "assigned_extensions": [
                    {"account_id": "16042000001"},
                    {"account_id": "16042000002"},
                    {"id": "1101"},
                ],
            },
            {"id": "0222", "assigned_callqueue": {}},
            {"name": "no id"},
        ]
        # PortaBilling caps a list it is not asked to page.
        size = min(limit or self.list_cap, self.list_cap)
        start = offset or 0
        return {"huntgroup_list": groups[start : start + size], "total": len(groups)}


def adapter(admin=None, url="https://main.example.com", standby=None, site=None, verify=True, verify_standby=None):
    subject = object.__new__(PortaSwitchAdapter)
    subject._admin_api = admin
    subject._portaswitch_settings = types.SimpleNamespace(
        ADMIN_API_URL=url,
        ADMIN_API_URL_STANDBY=standby,
        VERIFY_HTTPS=verify,
        VERIFY_HTTPS_STANDBY=verify_standby,
        ADMIN_API_LOGIN="admin",
        ADMIN_API_TOKEN="token",
        CRM_EVENTS_SECRET=" key ",
        OFFICE_HIERARCHY_CACHE_TTL=0,
        CONTACTS_CACHE_TTL=0,
    )
    subject._site_state = site
    return subject


@pytest.mark.asyncio
async def test_the_company_of_an_account_is_its_main_office():
    branch = adapter(FakeAdminAPI({8045: {"i_office_type": 2, "i_main_office": 9000}}))
    main_office = adapter(FakeAdminAPI({8045: {"i_office_type": 3}}))
    alone = adapter(FakeAdminAPI({8045: {"i_office_type": 1}}))

    assert await branch.call_events_company("14021") == "main_office:9000"
    assert await main_office.call_events_company("14021") == "main_office:8045"
    assert await alone.call_events_company("14021") == "customer:8045"


@pytest.mark.asyncio
async def test_the_company_is_not_guessed_when_the_switch_does_not_answer():
    subject = adapter(FakeAdminAPI({}, broken=True))

    with pytest.raises(WebTritErrorException) as error:
        await subject.call_events_company("14021")
    assert error.value.status_code == 500


@pytest.mark.asyncio
async def test_an_unknown_account_has_no_company():
    with pytest.raises(WebTritErrorException) as error:
        await adapter(FakeAdminAPI({})).call_events_company("1")
    assert error.value.status_code == 404


def test_the_socket_goes_to_the_active_site_with_its_own_certificate_check():
    standby_active = types.SimpleNamespace(next_targets=lambda main, standby: [standby])

    assert adapter(verify=False)._call_events_target() == ("https://main.example.com", False)
    assert adapter(
        standby="https://dr.example.com", site=standby_active, verify=True, verify_standby=False
    )._call_events_target() == ("https://dr.example.com", False)
    assert adapter(standby="https://dr.example.com", site=standby_active, verify=False)._call_events_target() == (
        "https://dr.example.com",
        False,
    )
    assert adapter().call_events_secret() == "key"


@pytest.mark.asyncio
async def test_a_refused_subscription_is_a_503_and_a_bad_key_a_422():
    subject = adapter()
    subject._call_events = hub(FakeSocket(fail="CallControl.enable_api_notifications"))

    with pytest.raises(WebTritErrorException) as refused:
        await subject.open_call_events("main_office:8045")
    with pytest.raises(WebTritErrorException) as malformed:
        await subject.open_call_events("nonsense")

    assert (refused.value.status_code, malformed.value.status_code) == (503, 422)


# Shapes from a live queue call on a PortaSwitch demo: 1603 -> auto attendant 1000 -> queue 0111,
# answered by 1602; the member's voicemail and the auto attendant are forwarded legs (12).
ANSWERED = {"account_id": "16042000002", "CLD": "1602 (Alice W)", "bit_flags": 8, "failed": 0, "connect_time": "t1"}
QUEUE = {"account_id": "aa_account_test", "CLD": "0111 (0111)", "bit_flags": 12, "failed": 0, "connect_time": "t0"}
CALLER = {"account_id": "16042000003", "CLD": "1000", "bit_flags": 4, "failed": 0, "connect_time": "t0"}
VOICEMAIL = {"account_id": "111000111", "CLD": "1101 (Cliff)", "bit_flags": 12, "failed": 0, "connect_time": "t2"}


def test_only_an_incoming_leg_is_a_person_taking_the_call():
    assert xdr_leg("c~1o", ANSWERED) == {
        "call_id": "c~1o",
        "account_id": "16042000002",
        "callee": "1602",
        "answered": True,
        "connected_at": "t1",
    }
    assert [xdr_leg("c", x)["answered"] for x in (QUEUE, CALLER, VOICEMAIL)] == [False, False, False]
    assert xdr_leg("c", {**ANSWERED, "failed": 1})["answered"] is False


@pytest.mark.asyncio
async def test_the_xdrs_of_a_call_and_the_company_hunt_groups():
    admin = FakeAdminAPI({}, xdrs={"c": [CALLER], "c~1o": [QUEUE, ANSWERED]})
    since = datetime.datetime(2026, 12, 22, 12, 21, tzinfo=datetime.timezone.utc)

    result = await adapter(admin).call_events_xdrs("main_office:8045", ["c", "c~1o"], since)

    assert [(leg["call_id"], leg["callee"], leg["answered"]) for leg in result["legs"]] == [
        ("c", "1000", False),
        ("c~1o", "0111", False),
        ("c~1o", "1602", True),
    ]
    assert result["groups"] == ["0111", "0222"]
    assert result["members"] == {
        "0111": {"queue": True, "accounts": ["16042000001", "16042000002"]},
        "0222": {"queue": False, "accounts": []},
    }
    assert {asked[0] for asked in admin.asked} == {8045}
    assert admin.asked[0][2] == "2026-12-21 12:21:00"


@pytest.mark.asyncio
async def test_the_hunt_groups_of_the_xdrs_are_read_past_the_first_page(monkeypatch):
    monkeypatch.setattr("bss.adapters.portaswitch.adapter.HUNTGROUP_PAGE_LIMIT", 1)
    admin = FakeAdminAPI({})
    admin.list_cap = 1
    since = datetime.datetime(2026, 12, 22, 12, 21, tzinfo=datetime.timezone.utc)

    result = await adapter(admin).call_events_xdrs("main_office:8045", ["c"], since)

    assert result["groups"] == ["0111", "0222"]


@pytest.mark.asyncio
async def test_xdrs_of_a_malformed_company_are_refused():
    with pytest.raises(WebTritErrorException) as error:
        await adapter(FakeAdminAPI({})).call_events_xdrs("nonsense", ["c"], datetime.datetime.now())
    assert error.value.status_code == 422


# --- the routes ----------------------------------------------------------------------------


class _StubAdapter:
    def __init__(self, secret="right"):
        self.secret = secret

    def call_events_secret(self):
        return self.secret

    async def call_events_company(self, user_id):
        return f"main_office:{user_id}"

    async def call_events_xdrs(self, company, call_ids, since):
        return {"company": company, "call_ids": call_ids, "since": since.isoformat()}

    async def open_call_events(self, company):
        async def events():
            yield {"type": "subscribed", "since": 1.5}
            yield {"type": "event", "call_id": "g1"}

        return events()


def test_without_a_secret_the_routes_do_not_exist(monkeypatch):
    monkeypatch.setattr(main, "bss", _StubAdapter(secret=None))
    client = TestClient(main.app)

    assert client.get("/api/v1/crm/call-events/scope", params={"user_id": "1"}).status_code == 404
    assert client.get("/api/v1/crm/call-events/stream", params={"company": "customer:1"}).status_code == 404


def test_a_wrong_key_is_refused(monkeypatch):
    monkeypatch.setattr(main, "bss", _StubAdapter())
    client = TestClient(main.app)

    for headers in ({}, {"X-WebTrit-Call-Events-Key": "wrong"}):
        assert client.get("/api/v1/crm/call-events/scope", params={"user_id": "1"}, headers=headers).status_code == 401
        assert (
            client.get("/api/v1/crm/call-events/stream", params={"company": "customer:1"}, headers=headers).status_code
            == 401
        )


def test_the_scope_and_the_stream(monkeypatch):
    monkeypatch.setattr(main, "bss", _StubAdapter())
    client = TestClient(main.app)
    headers = {"X-WebTrit-Call-Events-Key": "right"}

    scope = client.get("/api/v1/crm/call-events/scope", params={"user_id": "14021"}, headers=headers)
    stream = client.get("/api/v1/crm/call-events/stream", params={"company": "customer:1"}, headers=headers)

    assert scope.json() == {"company": "main_office:14021"}
    assert stream.headers["content-type"].startswith("application/x-ndjson")
    assert [json.loads(line) for line in stream.text.splitlines()] == [
        {"type": "subscribed", "since": 1.5},
        {"type": "event", "call_id": "g1"},
    ]


def test_the_xdrs_route(monkeypatch):
    monkeypatch.setattr(main, "bss", _StubAdapter())
    client = TestClient(main.app)
    since = datetime.datetime.now(datetime.timezone.utc).replace(microsecond=0)
    params = [("company", "customer:1"), ("call_id", "c"), ("call_id", "c~1o"), ("since", since.isoformat())]

    refused = client.get("/api/v1/crm/call-events/xdrs", params=params)
    answer = client.get("/api/v1/crm/call-events/xdrs", params=params, headers={"X-WebTrit-Call-Events-Key": "right"})

    assert refused.status_code == 401
    assert answer.json() == {"company": "customer:1", "call_ids": ["c", "c~1o"], "since": since.isoformat()}


def test_the_xdrs_route_takes_a_few_call_ids_of_a_recent_call(monkeypatch):
    monkeypatch.setattr(main, "bss", _StubAdapter())
    client = TestClient(main.app)
    headers = {"X-WebTrit-Call-Events-Key": "right"}
    recent = datetime.datetime.now(datetime.timezone.utc).isoformat()
    many = [("company", "customer:1"), ("since", recent)] + [("call_id", f"c{n}") for n in range(5)]
    old = [("company", "customer:1"), ("call_id", "c"), ("since", "2026-01-01T00:00:00Z")]

    assert client.get("/api/v1/crm/call-events/xdrs", params=many, headers=headers).status_code == 422
    assert client.get("/api/v1/crm/call-events/xdrs", params=old, headers=headers).status_code == 422
