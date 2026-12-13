"""Exercise measurement reconciliation with the actual property router."""
import time
import unittest
from unittest.mock import Mock

import pytest

import test_property_routing as routing

# pylint: disable=protected-access
KEY = ('lock', 2, 1)
NOW = int(time.time())


def row(value=21.1, stamp=NOW):
    return dict(did=KEY[0], siid=2, piid=1, code=0, value=value,
                updateTime=stamp)


@pytest.mark.github
class FreshnessTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        from miot.freshness import Freshness  # pylint: disable=import-outside-toplevel
        fixture = routing.XiaomiHomePropertyRoutingTest()
        fixture.setUpClass()
        c = self.client = fixture.client(model='example.sensor')
        c._entry_data = {'integration_language': 'zh-Hans'}
        c._entry_id = 'test'
        c._persistence_notify = Mock()
        self.read = c._http.get_props_async
        self.read.return_value = [row()]
        self.guard = c.freshness = Freshness(
            self.read, c._MIoTClient__measurement_active,
            c._MIoTClient__measurement_route,
            lambda r: c._MIoTClient__on_prop_msg(r, None),
            c._MIoTClient__measurement_notify)
        self.addAsyncCleanup(self.guard.close)
        self.values = fixture.subscribe(c, 2, 1)
        self.values.append(22.8)
        self.other = fixture.subscribe(c, 2, 2)
        fixture.route(c)
        self.local = c._mips_local['hub']
        self.cloud = c._mips_cloud
        c.watch_measurement(KEY, 'temperature', 'room',
                            lambda: self.values[-1], lambda v: round(v, 1))

    async def switch(self):
        await self.guard.check(NOW)
        self.assertEqual([22.8], self.values)
        await self.guard.check(NOW + 300)
        self.assertEqual([22.8, 21.1], self.values)
        self.assertIn(KEY, self.cloud.properties)

    async def test_fallback_isolated_and_two_local_reports_restore(self):
        await self.switch()
        self.local.property(*KEY, 22.8)
        self.local.property('lock', 2, 2, 31)
        self.assertEqual([31], self.other)
        self.assertEqual([22.8, 21.1], self.values)
        self.cloud.property(*KEY, 0)
        self.assertEqual(0, self.values[-1])
        self.read.return_value = [row(0, NOW + 500)]
        self.local.property(*KEY, 0)
        await self.guard.check(NOW + 600)
        await self.guard.check(NOW + 900)
        self.assertIn(KEY, self.cloud.properties)
        self.local.property(*KEY, 0)
        await self.guard.check(NOW + 1200)
        self.assertNotIn(KEY, self.cloud.properties)
        self.local.property(*KEY, 23)
        self.assertEqual(23, self.values[-1])
        self.client._persistence_notify.assert_called_with(
            'xiaomi_home_measurements_test', None, None)

    async def test_reconnect_and_unsubscribe(self):
        await self.switch()
        self.cloud.properties.clear()
        await self.client._MIoTClient__on_mips_cloud_state_changed('test', True)
        self.assertIn(KEY, self.cloud.properties)
        self.client.unsub_prop(*KEY)
        self.assertNotIn(KEY, self.cloud.properties)
        self.assertFalse(self.guard.items)

    async def test_live_push_wins_during_http(self):
        async def race(params):
            self.assertEqual(1, len(params))
            self.local.property(*KEY, 20)
            return [row()]
        await self.guard.check(NOW)
        self.read.side_effect = race
        await self.guard.check(NOW + 300)
        self.assertEqual([22.8, 20], self.values)
        self.assertNotIn(KEY, self.cloud.properties)

    async def test_bad_and_duplicate_replies_never_switch(self):
        for result in ([], [row(None)], [row(False)], [row(float('nan'))],
                       [row(stamp=None)], [row(stamp=NOW + 7200)],
                       [dict(row(), code=1)], [dict(row(), piid=3)]):
            self.read.return_value = result
            await self.guard.check(NOW)
        self.read.return_value = [row(), row()]
        await self.guard.check(NOW)
        self.assertNotIn(KEY, self.cloud.properties)
        self.read.return_value = [row(stamp=NOW - 86400)]
        await self.guard.check(NOW + 300)
        self.assertEqual([22.8], self.values)

    async def test_both_sources_stale_warn_once_and_do_not_replay(self):
        self.read.return_value = [row(stamp=NOW - 86400)]
        await self.guard.check(NOW)
        await self.guard.check(NOW + 1800)
        self.client._persistence_notify.assert_called_once()
        self.assertEqual([22.8], self.values)
        self.local.property(*KEY, 19)
        self.assertEqual(2, self.client._persistence_notify.call_count)

    async def test_skip_controls_fixed_routes_and_offline(self):
        c = self.client
        for name in ('on', 'contact-state', 'motion-state', 'button'):
            c.watch_measurement(('lock', 2, 2), name, name, int, int)
        c._device_list_cache['lock']['model'] = 'xiaomi.lock.s20pro'
        c.watch_measurement(('lock', 9, 1), 'battery-level', 'AA', int, int)
        self.assertEqual([KEY], list(self.guard.items))
        c._network.network_status = False
        await self.guard.check(NOW)
        self.read.assert_not_awaited()

    async def test_cached_refresh_and_old_cloud_read_cannot_undo_fallback(self):
        await self.switch()
        self.client._refresh_props_list = {
            'lock|2|1': dict(did='lock', siid=2, piid=1)}
        self.read.return_value = [row(22.8, NOW - 30)]
        await self.client._MIoTClient__refresh_props_from_cloud()
        await self.guard.check(NOW + 600)
        self.assertEqual([22.8, 21.1], self.values)

    async def test_cloud_primary_handover_avoids_duplicate_delivery(self):
        await self.switch()
        self.client._device_list_gateway.clear()
        self.client._MIoTClient__update_device_msg_sub('lock')
        self.assertNotIn(KEY, self.cloud.properties)
        self.cloud.property(*KEY, 20)
        self.assertEqual([22.8, 21.1, 20], self.values)

    async def test_batch_limit_and_unregistered_reply(self):
        for i in range(1, 204):
            self.guard.watch(('lock', 3, i), 'battery-level', 'cell', int, int)

        async def delayed(params):
            if params[0]['siid'] == 2:
                self.client.unsub_prop(*KEY)
            return [row()]
        self.read.side_effect = delayed
        await self.guard.check(NOW)
        self.assertEqual([100, 100, 4], [
            len(call.kwargs['params']) for call in self.read.await_args_list])
        self.assertNotIn(KEY, self.guard.items)
        self.assertEqual([22.8], self.values)
