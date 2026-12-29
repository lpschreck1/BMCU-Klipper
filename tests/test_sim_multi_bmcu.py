"""More than one BMCU on the U1: 1-7 units, T4-T31, any Channel to any Head."""
import os
import unittest
from unittest import mock

import _support  # noqa: F401
from sim import bmcu_host, checks
from sim import faults as F
from sim.runner import Sim

SPREAD = (2, 2, 3, 3, 0, 0, 1, 1)       # two Channels on every Head
SHARED = (2, 2, 3, 3, 2, 2, 3, 3)       # both BMCUs on Heads 3 and 4
PLAN = [[4, 8], [6, 10], [5, 9], [7, 11], [4, 8]]


def machine(heads, plan=PLAN):
    sim = Sim.reference_machine(channel_heads=heads)
    sim.boot(15.0)
    sim.setup_u1()
    sim.load_spools({t: 'PLA white' for t in sorted({t for l in plan for t in l})})
    sim.slice(plan)
    return sim


class MultiBmcuTest(unittest.TestCase):
    def make(self, heads, plan=PLAN):
        sim = machine(heads, plan)
        self.addCleanup(sim.close)
        return sim

    def finish(self, sim, *actions):
        return checks.assert_recoverable(self, sim, ('clear_fault',) + actions)


class SizeTest(MultiBmcuTest):
    def test_every_number_of_units_prints_from_its_last_channels(self):
        for units in range(1, Sim.MAX_BMCUS + 1):
            with self.subTest(units=units):
                last = 3 + 4 * units
                heads = [(channel + 2) % 4 for channel in range(4 * units)]
                sim = self.make(heads, [[4], [last], [last - 1], [4]])
                self.assertEqual([d.ready for d in sim.manager.devices], [True] * units)
                self.assertEqual(sim.run_print(), 'complete', sim.print_stats.message)
                self.assertEqual(checks.verify(sim), [])
                self.assertEqual(sim.tool_changes, sim.planned_tool_changes())

    def test_an_eighth_unit_is_refused(self):
        sim = Sim(bmcu=False)
        self.addCleanup(sim.close)
        lines = chr(10).join('bmcu%d,/dev/ttyBMCU%d' % (i, i) for i in range(8))
        with self.assertRaises(Exception) as ctx:
            bmcu_host.attach(sim, {'devices': lines}, with_device=False)
        self.assertIn('at most 7 BMCU', str(ctx.exception))
        # the failed start puts the real modules back for the tests after it
        self.assertIs(bmcu_host.manager_mod.os, os)


class TwoBmcuPrintTest(MultiBmcuTest):
    def test_eight_colours_in_both_layouts(self):
        for heads in (SPREAD, SHARED):
            with self.subTest(heads=heads):
                sim = self.make(heads)
                self.assertEqual(sim.run_print(), 'complete', sim.print_stats.message)
                self.assertEqual(checks.verify(sim), [])
                self.assertEqual(sim.tool_changes, sim.planned_tool_changes())


class TwoBmcuFaultTest(MultiBmcuTest):
    def test_a_short_dropout_of_the_unit_that_is_not_moving_goes_unnoticed(self):
        sim = self.make(SPREAD)
        sim.inject(F.BmcuMoving('bmcu4', 'load', 300), F.BmcuDisconnect(5.0, 'bmcu0'))
        self.assertEqual(self.finish(sim).resumes, 0)

    def test_the_helper_of_the_second_unit_dies(self):
        sim = self.make(SPREAD)
        sim.inject(F.ToolChange(9), F.HelperExit(10.0, 'bmcu1'))
        self.finish(sim)

    def test_a_snag_on_the_second_unit_pauses_and_resumes(self):
        sim = self.make(SPREAD)
        sim.inject(F.BmcuMoving('bmcu4', 'load', 100), F.Snag('bmcu4', 300.0))
        self.assertEqual(self.finish(sim).resumes, 1)

    def test_a_head_held_by_an_offline_unit_is_not_loaded_from_the_other(self):
        sim = self.make(SHARED)
        sim.run_gcode('BMCU_LOAD TOOL=4')
        sim.bmcu.helpers['bmcu0'].set_link(False)
        sim.settle(20.0)
        with self.assertRaises(Exception) as ctx:
            sim.run_gcode('BMCU_LOAD TOOL=8')
        self.assertIn('bmcu0 is offline', str(ctx.exception))
        self.assertEqual(sim.world.sources['bmcu4'].tip, 0.0)
        sim.bmcu.helpers['bmcu0'].set_link(True)
        sim.settle(20.0)
        sim.run_gcode('BMCU_LOAD TOOL=8')
        self.assertEqual(sim.world.consistent({'bmcu4': 'loaded', 'bmcu0': 'empty'}), [])

    def test_swapped_usb_plugs_do_not_swap_the_channels(self):
        sim = self.make(SPREAD)
        sim.run_gcode('BMCU_LOAD TOOL=4')
        sim.run_gcode('BMCU_LOAD TOOL=8')
        sim.port_units = [1, 0]
        sim.restart('power')
        self.assertEqual(checks.view_problems(sim), [])
        for tool in (5, 9):
            sim.run_gcode('BMCU_LOAD TOOL=%d' % tool)
        self.assertEqual(sim.world.consistent(
            {'bmcu1': 'loaded', 'bmcu5': 'loaded', 'bmcu0': 'empty', 'bmcu4': 'empty'}), [])

    def test_a_unit_unplugged_during_its_own_load_can_be_resumed(self):
        # F40: the staging job died with the unit and left its "staged" record behind, so
        # the Channel at the Head sensor was never settled, however often Resume was used
        for heads, tool, device in ((SPREAD, 9, 'bmcu1'), (SPREAD, 7, 'bmcu0'),
                                    (SHARED, 5, 'bmcu0'), (SHARED, 7, 'bmcu0')):
            with self.subTest(heads=heads, tool=tool):
                sim = self.make(heads)
                sim.inject(F.ToolChange(tool), F.BmcuDisconnect(None, device))
                self.assertEqual(self.finish(sim).resumes, 1)

    def test_the_user_may_push_the_interrupted_filament_down(self):
        def push_down(sim):
            for source in sim.world.sources.values():
                if source.past(source.sensor_p) and not source.past(source.gears_p + 2.0):
                    sim.world._apply(source, source.gears_p + 3.0 - source.tip)
        sim = self.make(SPREAD)
        sim.inject(F.ToolChange(9), F.BmcuDisconnect(None, 'bmcu1'))
        self.finish(sim, push_down)

    def interrupted_at_the_sensor(self, heads=SHARED):
        """Paused with Channel 2 of bmcu0 past the Head 3 sensor and short of the gears."""
        sim = self.make(heads)
        sim.inject(F.BmcuMoving('bmcu1', 'load', 1810), F.BmcuDisconnect(None, 'bmcu0'))
        sim.start()
        self.assertEqual(sim.run_until_stopped(), 'paused')
        source = sim.world.sources['bmcu1']
        sim.world._apply(source, source.gears_p - 8.0 - source.tip)
        self.assertTrue(source.past(source.sensor_p))
        sim.user.clear_fault()
        sim.settle(10.0)
        return sim, source

    def test_nothing_is_pulled_back_while_another_unit_of_the_head_is_offline(self):
        sim, source = self.interrupted_at_the_sensor()
        sim.bmcu.helpers['bmcu1'].set_link(False)
        sim.settle(20.0)
        tip = source.tip
        endpoint = sim.manager.endpoints['u1_head2']
        with self.assertRaises(Exception) as ctx:
            sim.manager._settle_u1_routes_after_reconnect(endpoint)
        self.assertIn('bmcu1 is offline', str(ctx.exception))
        self.assertIn('Reconnect it, then Resume', str(ctx.exception))
        self.assertAlmostEqual(source.tip, tip, delta=1.0)
        sim.bmcu.helpers['bmcu1'].set_link(True)
        sim.settle(20.0)
        outcome = checks.recover(sim, ('clear_fault',), start=False)
        self.assertEqual((outcome.state, outcome.problems), ('complete', []))
        self.assertEqual(checks.verify(sim), [])

    def test_filament_that_stays_at_the_sensor_is_reported(self):
        sim, _source = self.interrupted_at_the_sensor()
        endpoint = sim.manager.endpoints['u1_head2']
        real = endpoint.require_entry_sensor_snapshot

        def stuck_on(timeout=1.25, expected=None):
            if expected is False:
                raise RuntimeError('sensor still on')
            return real(timeout, expected)
        with mock.patch.object(endpoint, 'require_entry_sensor_snapshot', stuck_on):
            with self.assertRaises(Exception) as ctx:
                sim.manager._settle_u1_routes_after_reconnect(endpoint)
        self.assertIn('Pull the filament out of the Head by hand', str(ctx.exception))


class OneBmcuFaultTest(MultiBmcuTest):
    def test_a_dropout_with_the_tip_between_sensor_and_gears(self):
        for source in ('bmcu1', 'bmcu3'):
            with self.subTest(source=source):
                sim = self.make((2, 2, 3, 3), [[4, 6], [5, 7], [4, 6]])
                sim.inject(F.BmcuMoving(source, 'load', 1810), F.BmcuDisconnect(None, 'bmcu0'))
                self.assertEqual(self.finish(sim).resumes, 1)


if __name__ == '__main__':
    unittest.main()
