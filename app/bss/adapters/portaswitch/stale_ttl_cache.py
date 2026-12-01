"""A cache of values read from the switch that keeps serving them when the switch fails.

Several lookups of the adapter follow one pattern: a value per key is read from
PortaSwitch, reused for a while, and a failed read must not cost the request when an
earlier answer is known. This is that pattern in one place.
"""

import asyncio
import logging
import time
from typing import Any, Awaitable, Callable, Dict, Hashable, Iterator


class StaleTtlCacheReadError(Exception):
    """A value could not be read and no earlier one is known for the key.

    The caller decides what that means: answer "cannot tell", or fail the request.
    The failed read itself has already been logged; it is the __cause__ when the read
    was made by this call, and absent when the key is inside its retry-after period.
    """


class StaleTtlCache:
    """Values per key, each reused for a time and served stale when a read fails.

    - A value is fresh for `ttl` seconds, given per call because a caller may take it
      from a setting. With a `ttl` of 0 nothing counts as fresh and every call reads.
    - A read may take `read_timeout` seconds.
    - A failed read is logged as a warning and serves the last value of the key,
      however old; with no earlier value StaleTtlCacheReadError is raised.
    - After a failed read the key is not read again for `retry_after` seconds, so a
      switch in trouble is not asked, and waited for, on every request. During that
      time the last value is served, or StaleTtlCacheReadError raised, without a read.
    - At most `max_size` values, and as many failure marks, are kept; the one stored
      longest ago is dropped first.

    Concurrent calls for one key are not joined: each of them reads.
    """

    def __init__(self, max_size: int, retry_after: float, read_timeout: float) -> None:
        self._max_size = max_size
        self._retry_after = retry_after
        self._read_timeout = read_timeout
        # key -> (monotonic ts, value).
        self._values: Dict[Hashable, tuple] = {}
        # key -> monotonic ts of the last failed read.
        self._failed_at: Dict[Hashable, float] = {}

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
            what (str): What is being read, for the warning: "Cannot read {what}: ...".

        Raises:
            StaleTtlCacheReadError: The read failed, or the key is inside its
                retry-after period, and no earlier value is known.
        """
        cached = self._values.get(key)
        if ttl and cached and time.monotonic() - cached[0] < ttl:
            return cached[1]

        failed_at = self._failed_at.get(key)
        if failed_at is not None and time.monotonic() - failed_at < self._retry_after:
            if cached:
                return cached[1]
            raise StaleTtlCacheReadError(what)

        try:
            value = await asyncio.wait_for(read(), self._read_timeout)
        except Exception as e:
            logging.warning(f"Cannot read {what}: {e!r}")
            self._store(self._failed_at, key, time.monotonic())
            if cached:
                return cached[1]
            raise StaleTtlCacheReadError(what) from e

        self._failed_at.pop(key, None)
        self._store(self._values, key, (time.monotonic(), value))
        return value

    def _store(self, entries: dict, key: Hashable, entry: Any) -> None:
        # Re-inserting keeps the dict in store order, so the first key is the stalest.
        entries.pop(key, None)
        entries[key] = entry
        while len(entries) > self._max_size:
            entries.pop(next(iter(entries)))
