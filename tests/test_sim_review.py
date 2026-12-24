"""Regression tests for the 2026-12-23 review (FINDINGS.md F27-F29), each with a
negative control that switches the fix off."""
import unittest
from unittest import mock

import _support  # noqa: F401
from bmcu_core import endpoints as E
from bmcu_core import manager as M
from sim import checks, faults as F
from sim.klipper import CommandError
from sim.runner import Sim


def make_sim(test, plan, spools):
    sim = Sim.reference_machine()
    test.addCleanup(sim.close)
    sim.boot(15.0)
    sim.setup_u1()
    sim.load_spools(spools)
    sim.slice(plan)
    return sim


class StockPrintAfterRestartTest(unittest.TestCase):
    """F27: a BMCU print is cut off with T4 in Head 3. The user starts a stock-sliced
    print on Head 3 instead: T4 must be unloaded first, as without a restart."""

    def stock_print_after(self, kind):
        sim = make_sim(self, [[0], [4, 6], [3]],
                       {0: 'PLA grey', 4: 'PLA red', 6: 'PLA black', 3: 'PLA white'})
        sim.restart(kind, at=F.Idle(330.0))
        sim.start()
        self.assertEqual(sim.run_until_stopped(), 'restarted')
        sim.settle(20.0)
        self.assertTrue(sim.manager.print_map_active)
        self.assertEqual(list(sim.manager.loaded_tools.values()), [4])
        sim.insert_stock(2)
        sim.settle(5.0)
        sim.slice_stock([[2]])
        return sim, sim.run_print()

    def test_bmcu_filament_is_unloaded_first(self):
        for kind in ('klipper', 'power'):
            with self.subTest(kind=kind):
                sim, state = self.stock_print_after(kind)
                self.assertEqual(state, 'complete', sim.print_stats.message)
                self.assertEqual(sim.manager.loaded_tools, {})
                self.assertEqual(sim.world.sources['bmcu0'].tip, 0.0)
                self.assertEqual(sim.feeders['right'].channel_state[0], 'load_finish')

    def test_without_the_fix_the_bmcu_filament_stays_in_the_head(self):
        with mock.patch.object(M.BMCUManager, '_drop_stale_u1_plan_for_stock_print',
                               lambda self: False):
            sim, state = self.stock_print_after('klipper')
        self.assertNotEqual(state, 'complete')
        self.assertEqual(list(sim.manager.loaded_tools.values()), [4])

    def test_a_power_loss_resume_keeps_its_plan(self):
        sim = make_sim(self, [[0], [4, 6], [3]],
                       {0: 'PLA grey', 4: 'PLA red', 6: 'PLA black', 3: 'PLA white'})
        sim.restart('power', at=F.Idle(330.0))
        sim.start()
        self.assertEqual(sim.run_until_stopped(), 'restarted')
        sim.settle(20.0)
        sim.power_loss_restore()
        sim.settle(2.0)                 # the file starts on a timer
        self.assertIs(sim.manager._first_print_from_top, False)
        self.assertFalse(sim.manager._drop_stale_u1_plan_for_stock_print())
        self.assertTrue(sim.manager.print_map_active)
        # it may pause once to have a route settled (as before this fix), then finishes
        state = sim.run_until_stopped()
        if state == 'paused':
            state = sim.user.resume()
        self.assertEqual(state, 'complete', sim.print_stats.message)
        self.assertEqual(checks.verify(sim), [])


class UnknownTipTest(unittest.TestCase):
    """F28: T4 is identified in Head 3 and swapped out; the later normal load of T4
    puts its tip at the nozzle, so reselecting it needs no 90 mm purge."""

    def purges(self):
        sim = make_sim(self, [[0], [5], [4], [0], [4]],
                       {0: 'PLA grey', 4: 'PLA red', 5: 'PLA blue'})
        sim.inject(F.GcodeLine('PRINT_START'), F.Unrecorded('bmcu0'))
        with mock.patch.object(E.SnapmakerU1Endpoint, 'prime_unknown_tip',
                               autospec=True) as purge:
            self.assertEqual(sim.run_print(), 'complete', sim.print_stats.message)
        self.assertTrue(any('checking which Channel it is' in line
                            for line in sim.gcode.output))
        self.assertEqual(checks.verify(sim), [])
        return purge.call_count

    def test_no_purge_after_a_normal_load(self):
        self.assertEqual(self.purges(), 0)

    def test_negative_control_a_flag_never_cleared_purges_again(self):
        flagged = set()

        def mark(self, device, channel, unverified):
            if unverified:
                flagged.add((device.name, channel))

        with mock.patch.object(M.BMCUManager, '_set_u1_tip_unverified', mark), \
                mock.patch.object(M.BMCUManager, '_u1_tip_unverified',
                                  lambda self, d, c: (d.name, c) in flagged):
            self.assertGreater(self.purges(), 0)

    def test_the_flag_survives_a_restart_and_ends_with_the_unload(self):
        sim = make_sim(self, [[4]], {4: 'PLA red'})
        sim.run_gcode('BMCU_LOAD TOOL=4')
        device = sim.manager.devices[0]
        self.assertFalse(sim.manager._u1_tip_unverified(device, 0))
        sim.manager._set_u1_tip_unverified(device, 0, True)
        sim.settle(5.0)
        sim.restart('klipper')
        sim.settle(20.0)
        device = sim.manager.devices[0]
        self.assertTrue(sim.manager._u1_tip_unverified(device, 0))
        sim.run_gcode('BMCU_UNLOAD TOOL=4')
        self.assertFalse(sim.manager._u1_tip_unverified(device, 0))


class ResumeWhilePrintingTest(unittest.TestCase):
    """F29: a RESUME sent while the print runs is refused by the printer; BMCU must
    not have touched the Head before that."""

    def test_nothing_is_prepared_unless_paused(self):
        sim = make_sim(self, [[0], [4], [0], [4]], {0: 'PLA grey', 4: 'PLA red'})
        states, refused = [], []
        original = M.BMCUManager._prepare_u1_resume_projection

        def spy(manager):
            states.append(manager._print_state())
            return original(manager)

        class StrayResume(F.Fault):
            name = 'stray_resume'

            def apply(self, sim):
                try:
                    sim.gcode.run_script_from_command('RESUME')
                except CommandError as exc:
                    refused.append(str(exc))

        sim.inject(F.GcodeLine('PRINT_START'), F.Snag('bmcu0', 300))
        sim.inject(F.ToolChange(4), StrayResume())
        with mock.patch.object(M.BMCUManager, '_prepare_u1_resume_projection', spy):
            sim.start()
            self.assertEqual(sim.run_until_stopped(), 'paused')
            sim.user.clear_fault()
            self.assertEqual(sim.user.resume(), 'complete', sim.print_stats.message)
        self.assertEqual(states, ['paused'])       # the real Resume only
        self.assertEqual(len(refused), 1)
        self.assertIn('not paused', refused[0])


if __name__ == '__main__':
    unittest.main()
