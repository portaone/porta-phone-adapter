"""The cache behind the adapter's lookups that must survive a switch in trouble.

A value per key is reused for a time; a failed read serves the last value, however old,
and is not repeated for a while; with nothing known the caller is told so and decides
what to answer.
"""

import asyncio
import os
import sys

import pytest

_app_path = os.path.join(os.path.dirname(__file__), "..", "app")
sys.path.insert(0, _app_path)

# The package of the cache imports the adapter, whose settings are instantiated at
# import time with mandatory URL/credential fields; supply throwaway values first.
os.environ.setdefault("PORTASWITCH_ADMIN_API_URL", "https://pbx.example.com")
os.environ.setdefault("PORTASWITCH_ACCOUNT_API_URL", "https://pbx.example.com")
os.environ.setdefault("PORTASWITCH_ADMIN_API_LOGIN", "admin")
os.environ.setdefault("PORTASWITCH_ADMIN_API_TOKEN", "token")
os.environ.setdefault("PORTASWITCH_SIP_SERVER_HOST", "1.2.3.4")

from bss.adapters.portaswitch import stale_ttl_cache as cache_module
from bss.adapters.portaswitch.stale_ttl_cache import StaleTtlCache, StaleTtlCacheReadError

TTL = 300
RETRY_AFTER = 30


class Switch:
    """What the cache reads from: a value per key, or a failure."""

    def __init__(self, **values):
        self.values = values
        self.fail = None
        self.reads = []

    def read(self, key):
        async def read():
            self.reads.append(key)
            if self.fail:
                raise self.fail
            return self.values[key]

        return read


def cache(max_size=100, retry_after=RETRY_AFTER, read_timeout=5, **more):
    return StaleTtlCache(max_size=max_size, retry_after=retry_after, read_timeout=read_timeout, **more)


async def get(subject, switch, key="a", ttl=TTL):
    return await subject.get(key, switch.read(key), ttl, f"the value of {key}")


@pytest.fixture
def clock(monkeypatch):
    now = [1000.0]
    monkeypatch.setattr(cache_module.time, "monotonic", lambda: now[0])
    return now


class TestFreshValue:
    @pytest.mark.asyncio
    async def test_one_read_serves_the_key_until_it_expires(self, clock):
        subject, switch = cache(), Switch(a="first")

        assert await get(subject, switch) == "first"
        clock[0] += TTL - 1
        switch.values["a"] = "second"
        assert await get(subject, switch) == "first"
        assert switch.reads == ["a"]

        clock[0] += 2
        assert await get(subject, switch) == "second"
        assert switch.reads == ["a", "a"]

    @pytest.mark.asyncio
    async def test_each_key_has_its_own_value(self):
        subject, switch = cache(), Switch(a=1, b=2)

        assert [await get(subject, switch, "a"), await get(subject, switch, "b")] == [1, 2]
        assert switch.reads == ["a", "b"]

    @pytest.mark.asyncio
    @pytest.mark.parametrize("value", [None, 0, "", []])
    async def test_an_empty_value_is_a_value(self, value):
        subject, switch = cache(), Switch(a=value)

        assert await get(subject, switch) == value
        assert await get(subject, switch) == value
        assert switch.reads == ["a"]

    @pytest.mark.asyncio
    async def test_with_a_ttl_of_zero_every_call_reads(self):
        subject, switch = cache(), Switch(a="first")

        await get(subject, switch, ttl=0)
        switch.values["a"] = "second"

        assert await get(subject, switch, ttl=0) == "second"
        assert switch.reads == ["a", "a"]


class TestSize:
    @pytest.mark.asyncio
    async def test_the_value_stored_longest_ago_is_dropped_first(self):
        subject, switch = cache(max_size=2), Switch(a=1, b=2, c=3)

        for key in "abc":
            await get(subject, switch, key)

        assert list(subject) == ["b", "c"]
        assert len(subject) == 2

    @pytest.mark.asyncio
    async def test_a_value_read_again_counts_as_stored_now(self, clock):
        subject, switch = cache(max_size=2), Switch(a=1, b=2, c=3)
        await get(subject, switch, "a")
        await get(subject, switch, "b")

        clock[0] += TTL + 1
        await get(subject, switch, "a")
        await get(subject, switch, "c")

        assert list(subject) == ["a", "c"]

    @pytest.mark.asyncio
    async def test_the_failure_marks_are_bounded_too(self):
        subject, switch = cache(max_size=2), Switch()
        switch.fail = RuntimeError("switch down")

        for key in "abc":
            with pytest.raises(StaleTtlCacheReadError):
                await get(subject, switch, key)

        assert list(subject._failed_at) == ["b", "c"]


class TestFailedRead:
    @pytest.mark.asyncio
    async def test_with_nothing_known_the_caller_is_told(self, caplog):
        subject, switch = cache(), Switch()
        switch.fail = RuntimeError("switch down")

        with caplog.at_level("WARNING"), pytest.raises(StaleTtlCacheReadError) as error:
            await get(subject, switch)

        assert error.value.__cause__ is switch.fail
        assert "Cannot read the value of a: RuntimeError('switch down')" in caplog.text

    @pytest.mark.asyncio
    async def test_it_serves_the_last_value_however_old(self, clock):
        subject, switch = cache(), Switch(a="known")
        await get(subject, switch)

        clock[0] += TTL * 10
        switch.fail = RuntimeError("switch down")

        assert await get(subject, switch) == "known"

    @pytest.mark.asyncio
    async def test_it_serves_the_last_value_with_a_ttl_of_zero_too(self):
        subject, switch = cache(), Switch(a="known")
        await get(subject, switch, ttl=0)

        switch.fail = RuntimeError("switch down")

        assert await get(subject, switch, ttl=0) == "known"

    @pytest.mark.asyncio
    async def test_a_read_that_takes_too_long_is_a_failed_read(self):
        subject = cache(read_timeout=0.05)

        async def hang():
            await asyncio.sleep(10)

        with pytest.raises(StaleTtlCacheReadError):
            await subject.get("a", hang, TTL, "the value of a")

    @pytest.mark.asyncio
    async def test_it_is_not_tried_again_for_a_while(self, clock):
        subject, switch = cache(), Switch(a="value")
        switch.fail = RuntimeError("switch down")

        with pytest.raises(StaleTtlCacheReadError):
            await get(subject, switch)
        clock[0] += RETRY_AFTER - 1
        with pytest.raises(StaleTtlCacheReadError) as error:
            await get(subject, switch)
        assert error.value.__cause__ is None
        assert switch.reads == ["a"]

        clock[0] += 2
        switch.fail = None
        assert await get(subject, switch) == "value"
        assert switch.reads == ["a", "a"]

    @pytest.mark.asyncio
    async def test_the_last_value_is_served_without_a_read_during_that_time(self, clock):
        subject, switch = cache(), Switch(a="known")
        await get(subject, switch)

        clock[0] += TTL + 1
        switch.fail = RuntimeError("switch down")
        await get(subject, switch)
        clock[0] += RETRY_AFTER - 1
        switch.fail = None

        assert await get(subject, switch) == "known"
        assert switch.reads == ["a", "a"]

    @pytest.mark.asyncio
    async def test_a_failure_of_one_key_does_not_hold_back_another(self):
        subject, switch = cache(), Switch(b="value")
        switch.fail = RuntimeError("switch down")
        with pytest.raises(StaleTtlCacheReadError):
            await get(subject, switch, "a")

        switch.fail = None

        assert await get(subject, switch, "b") == "value"

    @pytest.mark.asyncio
    async def test_a_read_that_succeeds_ends_the_wait(self, clock):
        subject, switch = cache(), Switch(a="value")
        switch.fail = RuntimeError("switch down")
        with pytest.raises(StaleTtlCacheReadError):
            await get(subject, switch)

        clock[0] += RETRY_AFTER + 1
        switch.fail = None
        await get(subject, switch, ttl=0)
        switch.fail = RuntimeError("switch down again")

        # Read at once: the earlier failure no longer counts.
        assert await get(subject, switch, ttl=0) == "value"
        assert len(switch.reads) == 3


MAX_STALE = 3600


class TestStaleAgeLimit:
    @pytest.mark.asyncio
    async def test_a_value_within_the_limit_is_still_served(self, clock):
        subject, switch = cache(max_stale=MAX_STALE), Switch(a="known")
        await get(subject, switch)

        clock[0] += MAX_STALE - 1
        switch.fail = RuntimeError("switch down")

        assert await get(subject, switch) == "known"

    @pytest.mark.asyncio
    async def test_a_value_past_the_limit_is_not_served(self, clock):
        subject, switch = cache(max_stale=MAX_STALE), Switch(a="known")
        await get(subject, switch)

        clock[0] += MAX_STALE + 1
        switch.fail = RuntimeError("switch down")

        with pytest.raises(StaleTtlCacheReadError):
            await get(subject, switch)

    @pytest.mark.asyncio
    async def test_it_is_not_served_inside_the_retry_after_period_either(self, clock):
        subject, switch = cache(max_stale=MAX_STALE), Switch(a="known")
        await get(subject, switch)

        clock[0] += MAX_STALE + 1
        switch.fail = RuntimeError("switch down")
        with pytest.raises(StaleTtlCacheReadError):
            await get(subject, switch)

        # No read this time, and still nothing young enough to answer with.
        clock[0] += RETRY_AFTER - 1
        with pytest.raises(StaleTtlCacheReadError):
            await get(subject, switch)
        assert len(switch.reads) == 2


class Gate:
    """A read that waits until it is let through, so that calls can pile up on it."""

    def __init__(self, value=None, fail=None):
        self.value = value
        self.fail = fail
        self.reads = 0
        self.open = asyncio.Event()

    async def read(self):
        self.reads += 1
        await self.open.wait()
        if self.fail:
            raise self.fail
        return self.value


async def pile_up(subject, gate, calls=5, key="a"):
    """Starts the calls, lets each reach the read, then lets the read through."""
    tasks = [asyncio.ensure_future(subject.get(key, gate.read, TTL, "the value of a")) for _ in range(calls)]
    for _ in range(5):
        await asyncio.sleep(0)
    gate.open.set()
    return await asyncio.gather(*tasks, return_exceptions=True)


class TestConcurrentCalls:
    @pytest.mark.asyncio
    async def test_calls_that_miss_together_share_one_read(self):
        subject, gate = cache(), Gate(value="value")

        assert await pile_up(subject, gate) == ["value"] * 5
        assert gate.reads == 1

    @pytest.mark.asyncio
    async def test_calls_after_the_retry_after_period_share_one_failed_read(self, clock):
        subject, switch = cache(), Switch()
        switch.fail = RuntimeError("switch down")
        with pytest.raises(StaleTtlCacheReadError):
            await get(subject, switch)
        clock[0] += RETRY_AFTER + 1

        gate = Gate(fail=RuntimeError("still down"))
        answers = await pile_up(subject, gate)

        assert all(isinstance(answer, StaleTtlCacheReadError) for answer in answers)
        assert gate.reads == 1

    @pytest.mark.asyncio
    async def test_a_call_that_gives_up_does_not_cancel_the_read_of_the_others(self):
        subject, gate = cache(), Gate(value="value")
        first = asyncio.ensure_future(subject.get("a", gate.read, TTL, "the value of a"))
        second = asyncio.ensure_future(subject.get("a", gate.read, TTL, "the value of a"))
        await asyncio.sleep(0)

        first.cancel()
        await asyncio.sleep(0)
        gate.open.set()

        assert await second == "value"
        assert first.cancelled()
        assert gate.reads == 1
        # The value was stored, so the next call reads nothing.
        assert await subject.get("a", gate.read, TTL, "the value of a") == "value"
        assert gate.reads == 1

    @pytest.mark.asyncio
    async def test_a_read_given_up_by_every_call_still_ends_and_is_not_left_open(self):
        subject, gate = cache(), Gate(value="value")
        only = asyncio.ensure_future(subject.get("a", gate.read, TTL, "the value of a"))
        await asyncio.sleep(0)

        only.cancel()
        await asyncio.sleep(0)
        gate.open.set()
        for _ in range(5):
            await asyncio.sleep(0)

        assert subject._reading == {}
        assert await subject.get("a", gate.read, TTL, "the value of a") == "value"
        assert gate.reads == 1

    @pytest.mark.asyncio
    async def test_keys_do_not_wait_for_each_other(self):
        subject, gate = cache(), Gate(value="held")
        held = asyncio.ensure_future(subject.get("a", gate.read, TTL, "the value of a"))
        await asyncio.sleep(0)

        assert await get(subject, Switch(b="free"), key="b") == "free"

        gate.open.set()
        assert await held == "held"


class TestUnexpectedError:
    """A mistake inside `read` is not a switch in trouble and must be findable in the log."""

    @pytest.mark.asyncio
    async def test_it_is_logged_with_its_traceback(self, caplog):
        subject, switch = cache(), Switch()  # no value for the key: read() raises KeyError

        with caplog.at_level("WARNING"), pytest.raises(StaleTtlCacheReadError):
            await get(subject, switch)

        assert [record for record in caplog.records if record.exc_info], caplog.text

    @pytest.mark.asyncio
    async def test_a_read_that_takes_too_long_is_logged_without_one(self, caplog):
        subject, gate = cache(read_timeout=0.01), Gate()

        with caplog.at_level("WARNING"), pytest.raises(StaleTtlCacheReadError):
            await subject.get("a", gate.read, TTL, "the value of a")

        assert "Cannot read the value of a" in caplog.text
        assert not [record for record in caplog.records if record.exc_info]
