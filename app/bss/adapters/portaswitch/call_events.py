"""Call state events of a company's calls to hunt groups, for Core's CRM call logging (WT-2352).

PortaBilling pushes Call Control notifications only over its web socket (`wss://<admin host>/ws`,
the transport of its own web UI): `Session.login`, then `CallControl.enable_api_notifications`
for the company. The subscription belongs to the socket, not to the token - it outlives a
refreshed or expired access token - so a feed logs in once and lives as long as its socket.

One feed per company per process, shared by every stream Core opens for that company (Core
opens a second one before dropping the first when it reconnects). A feed that loses its socket
ends every stream on it; Core reconnects, and a call that spanned the gap is one Core cannot
decide from events.

Only calls that rang a hunt group are passed on: a call is held back until one of its legs
carries a hunt group or a queue, then everything it had so far is sent in order. The legs of
any other call are dropped after HELD_TTL.
"""

from __future__ import annotations

import asyncio
import itertools
import json
import logging
import ssl
import time
from typing import Any, AsyncIterator, Awaitable, Callable, Dict, List, Optional
from urllib.parse import urlsplit

#: How long the legs of a call that has not (yet) rung a hunt group are kept.
HELD_TTL = 600
#: At most this many such calls are kept; the oldest go first.
HELD_MAX = 5000
#: How long a call that rang a hunt group is followed after its last change: a call answered
#: from a queue may be talked for hours before it ends, and its end may carry no hunt group.
GROUP_CALL_TTL = 4 * 3600
GROUP_CALLS_MAX = 5000
#: Old entries are looked for at most this often.
EXPIRE_EVERY = 1.0
#: Events a stream may lag behind before it is closed (Core reconnects).
STREAM_QUEUE_MAX = 2000
#: How long a new stream waits for the feed's subscription.
SUBSCRIBE_TIMEOUT = 20
#: A keep-alive line this often, so a silent company is not taken for a dead stream.
PING_INTERVAL = 15
#: A stream nobody read for this long is let go: its reader is gone, or never started.
STALE_READER = 4 * PING_INTERVAL
#: How often a feed looks for such streams and for a switch to the other PortaBilling site.
WATCH_INTERVAL = 5

_CLOSED = object()


class CallEventsUnavailable(Exception):
    """The company's feed could not log in or subscribe."""


def company_key(i_customer: int, main_office: Optional[int]) -> str:
    """The feed key of a customer: its hierarchy's main office, or itself outside a hierarchy."""
    return f"main_office:{main_office}" if main_office is not None else f"customer:{i_customer}"


def xdr_leg(call_id: str, xdr: dict) -> dict:
    """What Core needs of a connected leg's xDR: whose account took it, the number it was to, and
    whether a person took it there - an incoming leg (bit_flags & 12 == 8), not one forwarded to
    a voicemail, an auto attendant or a queue (12), nor the caller's own (4)."""
    flags = int(xdr.get("bit_flags") or 0)
    return {
        "call_id": call_id,
        "account_id": str(xdr.get("account_id") or ""),
        "callee": str(xdr.get("CLD") or "").split(" (", 1)[0].strip(),
        "answered": flags & 12 == 8 and not xdr.get("failed"),
        "connected_at": xdr.get("connect_time"),
    }


def company_customer(company: str) -> int:
    """The i_customer (or i_main_office) a feed key names; ValueError for a malformed key."""
    return next(iter(subscription_params(company).values()))


def subscription_params(company: str) -> dict:
    """`enable_api_notifications` parameters for a feed key; ValueError for a malformed key.

    A customer inside an office hierarchy is refused by its own i_customer (bad_customer) and
    has to be subscribed through its main office."""
    kind, _, value = company.partition(":")
    if kind not in ("main_office", "customer") or not value.isdigit():
        raise ValueError(f"Unknown company {company!r}")
    return {"i_main_office" if kind == "main_office" else "i_customer": int(value)}


def ws_url(api_url: str) -> str:
    """The web socket address of a PortaBilling admin API base URL."""
    parts = urlsplit(api_url)
    scheme = "ws" if parts.scheme == "http" else "wss"
    return f"{scheme}://{parts.netloc}/ws"


def ssl_context(url: str, verify: bool) -> Optional[ssl.SSLContext]:
    if url.startswith("ws://"):
        return None
    context = ssl.create_default_context()
    if not verify:
        context.check_hostname = False
        context.verify_mode = ssl.CERT_NONE
    return context


def project(call_info: dict, received_at: float) -> dict:
    """The fields of a Call Control `call_info` that Core reads.

    `start_time`/`update_time` are PortaSIP's wall clock, in its time zone and to the second:
    good for ordering one call's changes, not for comparing with another host's clock.
    `received_at` is this process's epoch time, which Core sets against its own."""
    call = call_info.get("call") or {}
    caller = call_info.get("caller") or {}
    callee = call_info.get("callee") or {}
    return {
        "type": "event",
        "tracking_id": call_info.get("tracking_id"),
        "previous_tracking_id": call_info.get("previous_tracking_id"),
        "call_id": call.get("id"),
        "call_tag": call.get("tag"),
        "state": call_info.get("state"),
        "start_time": call_info.get("start_time"),
        "update_time": call_info.get("update_time"),
        "caller": {"account_id": caller.get("account_id"), "extension_id": caller.get("extension_id")},
        "callee": {
            "account_id": callee.get("account_id"),
            "extension_id": callee.get("extension_id"),
            "huntgroup_id": callee.get("huntgroup_id"),
            "ivr": bool(callee.get("ivr")),
        },
        "queued": bool(call_info.get("queue_info")),
        "reason_code": call_info.get("reason_code"),
        "reason": call_info.get("reason"),
        "received_at": received_at,
    }


def rang_a_group(event: dict) -> bool:
    return bool(event["callee"]["huntgroup_id"]) or event["queued"]


class GroupCallFilter:
    """Lets through the calls that rang a hunt group, with their legs from before that."""

    def __init__(self, clock: Callable[[], float] = time.monotonic) -> None:
        self._clock = clock
        self._group_calls: Dict[str, float] = {}
        self._held: Dict[str, tuple[float, List[dict]]] = {}
        self._expired_at = float("-inf")

    def feed(self, event: dict) -> List[dict]:
        tracking_id = event.get("tracking_id")
        if not tracking_id:
            return []
        now = self._clock()
        self._expire(now)

        if tracking_id in self._group_calls or rang_a_group(event):
            _, held = self._held.pop(tracking_id, (now, []))
            self._group_calls.pop(tracking_id, None)
            self._group_calls[tracking_id] = now
            if len(self._group_calls) > GROUP_CALLS_MAX:
                self._group_calls.pop(next(iter(self._group_calls)))
            return [*held, event]

        seen, held = self._held.get(tracking_id, (now, []))
        held.append(event)
        self._held[tracking_id] = (seen, held)
        if len(self._held) > HELD_MAX:
            self._held.pop(next(iter(self._held)))
        return []

    def _expire(self, now: float) -> None:
        if now - self._expired_at < EXPIRE_EVERY:
            return
        self._expired_at = now
        for key in [key for key, (seen, _) in self._held.items() if now - seen > HELD_TTL]:
            del self._held[key]
        for key in [key for key, seen in self._group_calls.items() if now - seen > GROUP_CALL_TTL]:
            del self._group_calls[key]


class _Stream:
    def __init__(self) -> None:
        self.queue: asyncio.Queue = asyncio.Queue(maxsize=STREAM_QUEUE_MAX)
        self.closed = False
        self.read_at = time.monotonic()

    def put(self, item: Any) -> bool:
        """False once the stream is closed, now or before."""
        if self.closed:
            return False
        try:
            self.queue.put_nowait(item)
            return True
        except asyncio.QueueFull:
            # Too slow a reader: end its stream rather than buffer without a bound.
            self.close()
            return False

    def close(self) -> None:
        if self.closed:
            return
        self.closed = True
        while True:
            try:
                self.queue.put_nowait(_CLOSED)
                return
            except asyncio.QueueFull:
                self.queue.get_nowait()


class _Feed:
    """One company's subscription, shared by the streams open on it."""

    def __init__(self, hub: "CallEventsHub", company: str) -> None:
        self.hub = hub
        self.company = company
        self.streams: List[_Stream] = []
        self.subscribed = asyncio.Event()
        self.since: Optional[float] = None
        self.failed: Optional[str] = None
        self.done = False
        # Cancelled, not finished yet: a new stream must not take it.
        self.closing = False
        self.api_url, self.verify = hub.target()
        self.task = asyncio.create_task(self._run(), name=f"call-events {company}")

    async def _run(self) -> None:
        try:
            listening = asyncio.ensure_future(self._listen())
            watching = asyncio.ensure_future(self._watch())
            try:
                finished, _ = await asyncio.wait({listening, watching}, return_when=asyncio.FIRST_COMPLETED)
            finally:
                listening.cancel()
                watching.cancel()
                await asyncio.gather(listening, watching, return_exceptions=True)
            for task in finished:
                task.result()
        except asyncio.CancelledError:
            raise
        except Exception as error:
            self.failed = str(error) or type(error).__name__
            logging.warning(f"Call events of {self.company} stopped: {self.failed}")
        finally:
            self.done = True
            self.subscribed.set()
            self.hub._forget(self)
            for stream in self.streams:
                stream.close()

    async def _listen(self) -> None:
        url = ws_url(self.api_url)
        params = subscription_params(self.company)
        cseq = itertools.count(1)
        async with self.hub.connect(url, ssl_context(url, self.verify)) as socket:
            token = await self._call(socket, next(cseq), "Session", "login", self.hub.credentials())
            token = (token or {}).get("access_token")
            if not token:
                raise CallEventsUnavailable("the admin login over the web socket returned no token")
            await self._call(socket, next(cseq), "CallControl", "enable_api_notifications", params, token)
            self.since = time.time()
            self.subscribed.set()
            logging.info(f"Call events of {self.company} subscribed")

            group_calls = GroupCallFilter()
            async for message in socket:
                call_info = _call_info(message)
                if call_info is None:
                    continue
                for event in group_calls.feed(project(call_info, time.time())):
                    for stream in list(self.streams):
                        if not stream.put(event):
                            self.hub._detach(self, stream)

    async def _watch(self) -> None:
        """Lets go of streams nobody reads, and ends the feed when the other site takes over.

        A failed socket is not reported to the site tracker: the REST requests decide the site."""
        while True:
            await asyncio.sleep(WATCH_INTERVAL)
            if self.hub.target()[0] != self.api_url:
                raise CallEventsUnavailable("the active PortaBilling site changed")
            now = time.monotonic()
            for stream in [s for s in self.streams if now - s.read_at > STALE_READER]:
                self.hub._detach(self, stream)

    @staticmethod
    async def _call(socket, cseq: int, service: str, method: str, params: dict, token: Optional[str] = None) -> dict:
        request = {"cseq": cseq, "service": service, "method": method, "params": params}
        if token:
            request["auth_info"] = {"access_token": token}
        await socket.send(json.dumps(request))
        async for message in socket:
            try:
                answer = json.loads(message)
            except (TypeError, ValueError):
                continue
            if answer.get("cseq") != cseq:
                continue
            fault = answer.get("error")
            if fault:
                if isinstance(fault, dict):
                    fault = f"{fault.get('code')} ({fault.get('message')})"
                raise CallEventsUnavailable(f"{service}.{method} failed: {fault}")
            return answer.get("result") or {}
        raise CallEventsUnavailable(f"the web socket closed during {service}.{method}")


def _call_info(message) -> Optional[dict]:
    try:
        data = json.loads(message)
    except (TypeError, ValueError):
        return None
    if not isinstance(data, dict) or data.get("event") != "sip.call_control_notifications":
        return None
    call_info = (data.get("result") or {}).get("call_info")
    return call_info if isinstance(call_info, dict) else None


Connect = Callable[[str, Optional[ssl.SSLContext]], Any]


def _websockets_connect(url: str, context: Optional[ssl.SSLContext]):
    from websockets.asyncio.client import connect

    return connect(url, ssl=context, open_timeout=SUBSCRIBE_TIMEOUT, max_size=2**22)


class CallEventsHub:
    """The company feeds of this process."""

    def __init__(
        self,
        target: Callable[[], tuple[str, bool]],
        credentials: Callable[[], dict],
        connect: Connect = _websockets_connect,
    ) -> None:
        self.target = target
        self.credentials = credentials
        self.connect = connect
        self._feeds: Dict[str, _Feed] = {}
        self._stopped = False

    async def open(self, company: str) -> AsyncIterator[dict]:
        """Subscribe to a company; the iterator yields `subscribed`, then events and pings.

        Raises CallEventsUnavailable before yielding anything when the feed cannot subscribe,
        ValueError for an unknown company key."""
        subscription_params(company)
        if self._stopped:
            raise CallEventsUnavailable("the adapter is shutting down")
        feed = self._feeds.get(company)
        if feed is None or feed.done or feed.closing:
            feed = self._feeds[company] = _Feed(self, company)
        stream = _Stream()
        feed.streams.append(stream)
        # Events reach a stream only from here on: one joining a running feed missed the earlier ones.
        attached = time.time()
        try:
            await asyncio.wait_for(feed.subscribed.wait(), SUBSCRIBE_TIMEOUT)
        except asyncio.TimeoutError:
            self._detach(feed, stream)
            raise CallEventsUnavailable("no subscription within the time limit")
        except BaseException:
            self._detach(feed, stream)
            raise
        if feed.done:
            self._detach(feed, stream)
            raise CallEventsUnavailable(feed.failed or "the feed ended")
        return self._iterate(feed, stream, attached)

    async def _iterate(self, feed: _Feed, stream: _Stream, attached: float) -> AsyncIterator[dict]:
        try:
            stream.read_at = time.monotonic()
            yield {"type": "subscribed", "since": max(feed.since or attached, attached)}
            while True:
                stream.read_at = time.monotonic()
                try:
                    item = await asyncio.wait_for(stream.queue.get(), PING_INTERVAL)
                except asyncio.TimeoutError:
                    yield {"type": "ping"}
                    continue
                if item is _CLOSED:
                    return
                yield item
        finally:
            self._detach(feed, stream)

    def _detach(self, feed: _Feed, stream: _Stream) -> None:
        stream.close()
        if stream in feed.streams:
            feed.streams.remove(stream)
        if not feed.streams and not feed.done:
            feed.closing = True
            feed.task.cancel()

    def _forget(self, feed: _Feed) -> None:
        if self._feeds.get(feed.company) is feed:
            del self._feeds[feed.company]

    async def shutdown(self) -> None:
        """End every stream and close every socket."""
        self._stopped = True
        feeds = list(self._feeds.values())
        for feed in feeds:
            for stream in feed.streams:
                stream.close()
            feed.task.cancel()
        await asyncio.gather(*(feed.task for feed in feeds), return_exceptions=True)
