"""Reconcile silent, read-only measurements without replaying device events."""
import asyncio
from dataclasses import dataclass
import logging
import math
import time
from typing import Callable, Optional

_LOGGER = logging.getLogger(__name__)

# Seconds without a push before verifying an otherwise healthy local route.
QUIET = {
    'temperature': 2700, 'relative-humidity': 2700, 'humidity': 2700,
    'illumination': 7200, 'illuminance': 7200, 'electric-power': 3600,
    'battery-level': 86400,
}
INTERVAL = 300
BATCH = 100


@dataclass
class Measurement:
    """Per-subscription evidence. A cached read is never a live local push."""
    name: str
    label: str
    current: Callable
    normalize: Callable
    next_check: float = 0
    last_push: float = 0
    cloud_time: float = 0
    suspect: float = 0
    fallback: bool = False
    local_sample: Optional[float] = None
    matches: int = 0
    generation: int = 0
    alert: str = ''


def numeric(value):
    return type(value) in (float, int) and math.isfinite(value)


class Freshness:
    """One bounded, non-overlapping cloud reconciliation loop per entry."""

    def __init__(self, read, active, route, deliver, notify):
        self.read = read
        self.active = active
        self.route = route
        self.deliver = deliver
        self.notify = notify
        self.items = {}
        self.task = None
        self.alerts = None

    def watch(self, key, name, label, current, normalize):
        if name not in QUIET or key in self.items:
            return
        self.items[key] = Measurement(name, label, current, normalize)
        if self.task is None:
            self.task = asyncio.create_task(self._run())

    def forget(self, key):
        item = self.items.pop(key, None)
        if item and item.fallback:
            self.route(key, False)
        if item and item.alert:
            self._notify()

    async def close(self):
        if self.task:
            self.task.cancel()
            await asyncio.gather(self.task, return_exceptions=True)
            self.task = None
        self.items.clear()
        if self.alerts:
            self._notify()

    def overrides(self, did):
        return tuple((s, p) for (device, s, p), item in self.items.items()
                     if did == device and item.fallback)

    def cloud_primary(self, did):
        """The device wildcard now supplies cloud data without an override."""
        for key, item in self.items.items():
            if key[0] != did:
                continue
            item.generation += 1
            if item.fallback:
                self.route(key, False)
            self.items[key] = Measurement(
                item.name, item.label, item.current, item.normalize)
        if self.alerts:
            self._notify()

    def push(self, key, value):
        """Keep observing local pushes while the precise cloud route owns HA."""
        item = self.items.get(key)
        if not item or not numeric(value):
            return
        item.generation += 1
        item.last_push = time.time()
        if item.fallback:
            item.local_sample = value
            return
        item.suspect = 0
        item.next_check = item.last_push + QUIET[item.name]
        if item.alert:
            item.alert = ''
            self._notify()

    def accept_cloud(self, row):
        """Discard late precise callbacks after recovery and stale responses."""
        key = row.get('did'), row.get('siid'), row.get('piid')
        item = self.items.get(key)
        if not item:
            return True
        value = row.get('value')
        if not item.fallback or not numeric(value) or not numeric(
                item.normalize(value)):
            return False
        stamp = row.get('updateTime')
        if numeric(stamp):
            if stamp < item.cloud_time or stamp > time.time() + 60:
                return False
            item.cloud_time = stamp
        else:
            # An untimestamped live push beats any older HTTP cache entry.
            item.cloud_time = max(item.cloud_time, int(time.time()))
        item.generation += 1
        return True

    def _notify(self):
        alerts = tuple(sorted(f'{item.label} ({item.alert})'
                              for item in self.items.values() if item.alert))
        if alerts != self.alerts:
            self.notify(alerts)
            self.alerts = alerts

    async def _run(self):
        await asyncio.sleep(90)
        while True:
            try:
                await self.check(time.time())
            except Exception as err:  # pylint: disable=broad-exception-caught
                _LOGGER.warning('Measurement verification failed: %s',
                                type(err).__name__)
            await asyncio.sleep(INTERVAL)

    async def check(self, now):
        pending = {key: (item, item.generation)
                   for key, item in self.items.items()
                   if now >= item.next_check and self.active(key)}
        for offset in range(0, len(pending), BATCH):
            keys = list(pending)[offset:offset+BATCH]
            rows = await self.read(params=[
                {'did': d, 'siid': s, 'piid': p} for d, s, p in keys])
            seen = set()
            for row in rows or ():
                if not isinstance(row, dict) or row.get('code') != 0:
                    continue
                key = (row.get('did'), row.get('siid'), row.get('piid'))
                if key not in keys or key in seen:
                    continue
                seen.add(key)
                item, generation = pending[key]
                if (self.items.get(key) is not item
                        or generation != item.generation
                        or not self.active(key)):
                    continue
                self._compare(key, item, row, now)
        self._notify()

    def _compare(self, key, item, row, now):
        stamp, value = row.get('updateTime'), row.get('value')
        if (not numeric(stamp) or not numeric(value) or stamp <= 0
                or stamp > now + 60 or stamp < item.cloud_time):
            return
        quiet = QUIET[item.name]
        sample, item.local_sample = item.local_sample, None
        if now - stamp > quiet:
            item.suspect = 0
            item.matches = 0
            if now - max(stamp, item.last_push) > 3 * quiet:
                item.alert = 'no recent data'
            item.next_check = now + min(quiet / 2, 3600)
            return
        cloud = item.normalize(value)
        if not numeric(cloud):
            return
        item.cloud_time = stamp
        if item.fallback:
            item.alert = 'cloud fallback'
            # Require fresh local traffic in two separate verification cycles.
            if now - item.last_push > quiet:
                item.matches = 0
            elif sample is not None:
                matched = item.normalize(sample) == cloud
                item.matches = item.matches + 1 if matched else 0
            if item.matches >= 2:
                self.route(key, False)
                item.fallback = False
                item.matches = 0
                item.alert = ''
                item.next_check = now + quiet
            if item.current() != cloud:
                self.deliver(row)
            return
        item.alert = ''
        if stamp <= item.last_push or item.current() == cloud:
            item.suspect = 0
            item.next_check = now + min(quiet / 2, 3600)
            return
        if not item.suspect or now - item.suspect > INTERVAL * 1.5:
            item.suspect = now
            return
        if now - item.suspect < INTERVAL:
            return
        item.suspect = 0
        item.fallback = True
        self.route(key, True)
        item.alert = 'cloud fallback'
        self.deliver(row)
