"""A cache of values read from the switch that keeps serving them when the switch fails.

Several lookups of the adapter follow one pattern: a value per key is read from
PortaSwitch, reused for a while, and a failed read must not cost the request when an
earlier answer is known. This is that pattern in one place.
"""

import asyncio
import logging
import time
from typing import Any, Awaitable, Callable, Dict, Hashable, Iterator, Optional

import httpx

from report_error import WebTritErrorException

#: tuple: What a read raises when the switch is in trouble: no answer in time, a transport
#: failure, or an error answer of the API. Anything else raised inside a read is a mistake
#: in the adapter and is logged with its traceback, so it is not taken for an outage.
SWITCH_ERRORS: tuple = (asyncio.TimeoutError, httpx.HTTPError, WebTritErrorException)


class StaleTtlCacheReadError(Exception):
    """A value could not be read and no earlier one is known for the key.

    The caller decides what that means: answer "cannot tell", or fail the request.
    The failed read itself has already been logged; it is the __cause__ when the read
    was made for this call, and absent when the key is inside its retry-after period.
    """


class StaleTtlCache:
    """Values per key, each reused for a time and served stale when a read fails.

    - A value is fresh for `ttl` seconds, given per call because a caller may take it
      from a setting. With a `ttl` of 0 nothing counts as fresh and every call reads.
    - A read may take `read_timeout` seconds.
    - A failed read is logged and serves the last value of the key while that value is
      at most `max_stale` seconds old; None, the default, sets no limit. With no value
      young enough StaleTtlCacheReadError is raised. Give a limit wherever an answer
      that is hours old is worse than "cannot tell".
    - After a failed read the key is not read again for `retry_after` seconds, so a
      switch in trouble is not asked, and waited for, on every request. During that
      time the last value is served, or StaleTtlCacheReadError raised, without a read.
    - Calls for one key that arrive while it is being read wait for that one read and
      share its outcome; keys do not wait for each other.
    - At most `max_size` values, and as many failure marks, are kept; the one stored
      longest ago is dropped first.

    The cache lives in the memory of one process and is not kept in step with the other
    workers or replicas of the adapter. While the switch fails, two of them may serve
    different last values of a key, and one that has none raises where another answers.
    Cache through it only what may differ like that for up to `max_stale`.
    """

    def __init__(
        self, max_size: int, retry_after: float, read_timeout: float, max_stale: Optional[float] = None
    ) -> None:
        self._max_size = max_size
        self._retry_after = retry_after
        self._read_timeout = read_timeout
        self._max_stale = max_stale
        # key -> (monotonic ts, value).
        self._values: Dict[Hashable, tuple] = {}
        # key -> monotonic ts of the last failed read.
        self._failed_at: Dict[Hashable, float] = {}
        # key -> the read in flight, resolved with (error or None, value).
        self._reading: Dict[Hashable, asyncio.Future] = {}

    def __len__(self) -> int:
        return len(self._values)

    def __iter__(self) -> Iterator[Hashable]:
        """The keys that have a value, the one stored longest ago first."""
        return iter(self._values)

    async def get(self, key: Hashable, read: Callable[[], Awaitable[Any]], ttl: float, what: str) -> Any:
        """The value of the key: the fresh one, a newly read one, or the last known one.

        Parameters:
            key (Hashable): What the value belongs to.
            read (Callable): Reads the value from the switch; awaited with no arguments.
            ttl (float): Seconds a stored value is fresh. 0 reads on every call.
            what (str): What is being read, for the log: "Cannot read {what}: ...".

        Raises:
            StaleTtlCacheReadError: The read failed, or the key is inside its
                retry-after period, and no value young enough is known.
        """
        cached = self._values.get(key)
        if ttl and cached and time.monotonic() - cached[0] < ttl:
            return cached[1]

        failed_at = self._failed_at.get(key)
        if failed_at is not None and time.monotonic() - failed_at < self._retry_after:
            return self._last_value(key, what)

        reading = self._reading.get(key)
        if reading is None:
            reading = asyncio.ensure_future(self._read(key, read, what))
            self._reading[key] = reading
        # Shielded: a caller that gives up must not cancel the read the others wait for.
        error, value = await asyncio.shield(reading)
        if error is None:
            return value
        return self._last_value(key, what, error)

    async def _read(self, key: Hashable, read: Callable[[], Awaitable[Any]], what: str) -> tuple:
        """Reads the key once and stores the value or the failure mark.

        Returns (error, value) and never raises, so every call waiting for the read gets
        the same outcome.
        """
        try:
            value = await asyncio.wait_for(read(), self._read_timeout)
        except SWITCH_ERRORS as e:
            logging.warning(f"Cannot read {what}: {e!r}")
            self._store(self._failed_at, key, time.monotonic())
            return e, None
        except Exception as e:
            logging.exception(f"Cannot read {what}: {e!r}")
            self._store(self._failed_at, key, time.monotonic())
            return e, None
        finally:
            self._reading.pop(key, None)

        self._failed_at.pop(key, None)
        self._store(self._values, key, (time.monotonic(), value))
        return None, value

    def _last_value(self, key: Hashable, what: str, error: Optional[Exception] = None) -> Any:
        """The last value of the key if it is young enough to serve, or the error for the caller."""
        cached = self._values.get(key)
        if cached and (self._max_stale is None or time.monotonic() - cached[0] <= self._max_stale):
            return cached[1]
        raise StaleTtlCacheReadError(what) from error

    def _store(self, entries: dict, key: Hashable, entry: Any) -> None:
        # Re-inserting keeps the dict in store order, so the first key is the stalest.
        entries.pop(key, None)
        entries[key] = entry
        while len(entries) > self._max_size:
            entries.pop(next(iter(entries)))
