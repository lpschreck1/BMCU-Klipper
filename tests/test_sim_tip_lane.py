"""The last part of the tip runs while its Head is already cleaned and parked: what a
profile with ``BMCU_PARK_HEAD`` does (soft filament by default; for rigid it was tried and
taken out again, FINDINGS.md F41). BMCU's own lane code runs here; only Klipper's C functions below it
are stand-ins (sim/klipper.py ``FakeFfiLib``)."""
import copy
import unittest
from unittest import mock

import _support  # noqa: F401
from bmcu_core import endpoints as E
from bmcu_core import protocol as P
from sim import checks, faults as F, feeder
from sim.klipper import CommandError
from sim.runner import Sim

FOUR = {4: 'PLA grey', 5: 'PLA black', 6: 'PLA green', 7: 'PLA lime'}
PLAN = [[4], [6], [5], [7], [4], [6]]
# jarczakpawel/BMCU-Klipper a121552, u1_tip_movement_defaults
ORIGINAL_RIGID = (
    'BMCU_TEMP OFFSET=-10\nG1 E30 F600\nBMCU_PARK_HEAD\nG1 E-15 F1800\nG1 E-22 F2400\n'
    'G1 E-6.2 F1200\nG1 E-3.2 F720\nG1 E20 F600\nG1 E-20 F470\nG1 E46.4 F1740\n'
    'G1 E-46.4 F2400\nG1 E20 F340\nG1 E-20 F210\nG1 E-21.1 F2700')


def make_sim(test, plan=PLAN, spools=FOUR, early_park=True, **kwargs):
    sim = Sim.reference_machine()
    test.addCleanup(sim.close)
    sim.boot(15.0)
    sim.setup_u1(early_park=early_park)
    sim.load_spools(spools)
    sim.slice(plan, **kwargs)
    return sim


def lane(sim, head):
    return sim.extruders[head].extruder_stepper.stepper


class TipTail(F.PhaseTrigger):
    """``head`` is parked and its last tip moves are still running."""

    def __init__(self, head):
        self.head = head
        self.fired = False

    def poll(self, sim):
        extruder = sim.extruders[self.head]
        return extruder.park_state == 'parked' and lane(sim, self.head).running


class RecipeTest(unittest.TestCase):
    KEYS = ('rigid_standard', 'rigid_fine', 'soft_standard', 'soft_fine')

    def test_only_the_marker_differs_from_snapmakers_moves(self):
        default = Sim.early_park_profile()['movements']
        stock = E.u1_tip_snapmaker_movement_defaults()
        for key in self.KEYS:
            self.assertEqual(default[key].count('BMCU_PARK_HEAD'), 1, key)
            self.assertEqual(default[key].replace('BMCU_PARK_HEAD\n', ''), stock[key])

    def plan(self, soft, nozzle=0.4, profile=None):
        return E.parse_u1_background_tip_program(
            profile or Sim.early_park_profile(),
            {'soft': soft, 'nozzle_diameter': nozzle, 'tip_temp': 220})[:2]

    def test_the_rigid_marker_is_after_the_pull_out_of_the_melt(self):
        clear = E.SnapmakerU1Endpoint._tip_clear_at_marker
        for nozzle in (0.4, 0.2):
            moves, marker = self.plan(0, nozzle)
            self.assertEqual([m['distance'] for m in moves[marker:]], [-5.0, -30.0])
            self.assertTrue(clear(moves, marker))
            # the soft one still has the filament in the nozzle there
            self.assertFalse(clear(*self.plan(1, nozzle)))

    def test_a_marker_in_the_melt_is_not_clear(self):
        """E.g. a saved profile with the marker before the pull."""
        profile = copy.deepcopy(E.u1_tip_profile_defaults())
        text = E.u1_tip_snapmaker_movement_defaults()['rigid_standard']
        for before, clear in (('G1 E-35 F3000', False), ('G1 E-5 F50', True),
                              ('G1 E-35 F3300', False), ('G1 E-5 F25', True)):
            profile['movements']['rigid_standard'] = text.replace(
                before, 'BMCU_PARK_HEAD\n' + before)
            self.assertEqual(E.SnapmakerU1Endpoint._tip_clear_at_marker(
                *self.plan(0, profile=profile)), clear, before)


class BackgroundTipTest(unittest.TestCase):
    def run_print(self, **kwargs):
        """The finished print, how long it took and what each tip did."""
        sim = make_sim(self, **kwargs)
        tips, cooled, problems = [], [], []
        real_start = sim.manager._start_delegated_u1_pullback_locked
        real_drop = E.SnapmakerU1Endpoint._drop_tip_blob_after_tip_forming

        def start(device, endpoint, channel, context, **kw):
            head = endpoint._head()
            number = channel + 4 * int(device.name[4:])
            source = sim.world.sources['bmcu%d' % number]
            if lane(sim, head).running or lane(sim, head).detached:
                problems.append('pull-back of channel %d before its tip was done' % number)
            tips.append((number, round(source.nozzle_p - source.tip, 3)))
            return real_start(device, endpoint, channel, context, **kw)

        def drop(endpoint, cool=False):
            before = sim.world.now
            real_drop(endpoint, cool=cool)
            cooled.append(round(sim.world.now - before, 1))
        with mock.patch.object(sim.manager, '_start_delegated_u1_pullback_locked', start), \
                mock.patch.object(E.SnapmakerU1Endpoint, '_drop_tip_blob_after_tip_forming',
                                  drop):
            begin = sim.world.now
            self.assertEqual(sim.run_print(), 'complete', sim.print_stats.message)
            took = sim.world.now - begin
        self.assertEqual(checks.verify(sim), [])
        self.assertEqual(sim.world.consistent(), [])
        self.assertEqual(sim.tool_changes, sim.planned_tool_changes())
        self.assertEqual(problems, [])
        return took, tips, cooled

    def check_tips(self, tips):
        """70 mm from the nozzle when BMCU starts to pull. Formed attached, the extruder
        goes on in 5 mm steps until the Head sensor clears, which takes one step here."""
        self.assertTrue({mm for _channel, mm in tips} <= {70.0, 75.0}, tips)

    def test_same_tips_same_cooling_less_waiting(self):
        attached, tips0, cooled0 = self.run_print(early_park=False)
        early, tips, cooled = self.run_print()
        self.assertEqual([c for c, _mm in tips], [c for c, _mm in tips0])
        self.check_tips(tips)
        self.check_tips(tips0)
        self.assertEqual(cooled, cooled0)
        self.assertGreaterEqual(min(cooled), 5.0)       # the purge still cools
        self.assertLess(early, attached - 30.0)

    def test_the_head_is_free_thirteen_seconds_sooner(self):
        """The two moves after the marker take 13.2 s."""
        took = {}
        real = E.SnapmakerU1Endpoint.cut_or_form_tip
        for early_park in (False, True):
            def tip(endpoint, *args, **kwargs):
                before = sim.world.now
                result = real(endpoint, *args, **kwargs)
                if kwargs.get('park_at_marker'):
                    took.setdefault(early_park, []).append(sim.world.now - before)
                return result
            sim = make_sim(self, early_park=early_park)
            with mock.patch.object(E.SnapmakerU1Endpoint, 'cut_or_form_tip', tip):
                self.assertEqual(sim.run_print(), 'complete', sim.print_stats.message)
        self.assertEqual(len(took[True]), 3)
        for attached, early in zip(took[False], took[True]):
            self.assertAlmostEqual(attached - early, 13.2, delta=0.5)

    def test_soft_filament_is_not_kept_waiting_in_the_heat(self):
        spools = {tool: text.replace('PLA', 'TPU') for tool, text in FOUR.items()}
        _took, tips, cooled = self.run_print(
            spools=spools, materials={tool: 'TPU' for tool in FOUR})
        self.check_tips(tips)
        self.assertLess(min(cooled), 1.0)

    def test_a_rigid_purge_cools_with_the_marker_in_the_melt_too(self):
        """F44: the original project's recipe parks right after the purge. Shaken off
        at once, that left scraps on the plate (real printer, 2026-12-30)."""
        profile = copy.deepcopy(E.u1_tip_profile_defaults())
        profile['movements']['rigid_standard'] = ORIGINAL_RIGID
        self.assertFalse(E.SnapmakerU1Endpoint._tip_clear_at_marker(
            *RecipeTest.plan(self, 0, profile=profile)))
        with mock.patch.object(Sim, 'early_park_profile', staticmethod(lambda: profile)):
            _took, tips, cooled = self.run_print()
        self.assertGreaterEqual(min(cooled), 5.0)
        self.assertGreaterEqual(min(mm for _channel, mm in tips), 65.0)

    def test_back_to_the_same_head_at_once(self):
        """Head 4 has a few mm to print, so Head 3 is wanted again while its old
        filament may still be on the way out."""
        for plan in ([[4, 6, 5, 6, 4]], [[4, 0, 5, 0, 4]]):
            with self.subTest(plan=plan):
                self.run_print(plan=plan, spools={0: 'PLA white', **FOUR},
                               extrude_per_segment=1)


class TipLeavesTheSensorEarlyTest(unittest.TestCase):
    """F45 (issue 46 of the original project): the tip is past the Head's switch while its
    recipe still pushes forward. Snapmaker took that for a runout and paused the print."""

    def make(self, recipe, plan=PLAN):
        sim = make_sim(self, plan=plan, early_park=False)
        profile = copy.deepcopy(E.u1_tip_profile_defaults())
        profile['movements']['rigid_standard'] = recipe
        sim.manager.state.data['u1_tip_profiles'] = {'default': profile}
        for head in sim.world.heads.values():
            head.sensor_lag_mm = 0.5            # detection_length in the U1's printer.cfg
        since = {}
        real_tip = E.SnapmakerU1Endpoint.cut_or_form_tip
        real_switch = feeder.MotionSensor.physical
        real_pull = sim.manager._start_delegated_u1_pullback_locked

        def tip(endpoint, *args, **kwargs):
            since[endpoint._head()] = sim.world.now + 8.0
            return real_tip(endpoint, *args, **kwargs)

        def switch(sensor):
            return real_switch(sensor) and sim.world.now < since.get(sensor.head, 1e9)

        def pull(device, endpoint, *args, **kwargs):
            result = real_pull(device, endpoint, *args, **kwargs)
            since.pop(endpoint._head(), None)
            return result
        for patch in (mock.patch.object(E.SnapmakerU1Endpoint, 'cut_or_form_tip', tip),
                      mock.patch.object(feeder.MotionSensor, 'physical', switch),
                      mock.patch.object(sim.manager,
                                        '_start_delegated_u1_pullback_locked', pull)):
            patch.start()
            self.addCleanup(patch.stop)
        return sim

    RECIPES = (ORIGINAL_RIGID,                                          # Head parked
               E.u1_tip_snapmaker_movement_defaults()['rigid_standard'])    # attached

    def test_no_runout_pause(self):
        for recipe in self.RECIPES:
            with self.subTest(recipe=recipe[:20]):
                sim = self.make(recipe)
                self.assertEqual(sim.run_print(), 'complete', sim.print_stats.message)
                self.assertEqual([s.runout_helper.runout_events
                                  for s in sim.sensors.values()], [0] * 4)
                self.assertEqual(checks.verify(sim), [])
            self.doCleanups()

    def test_without_the_fix_it_pauses(self):
        for recipe in self.RECIPES:
            with self.subTest(recipe=recipe[:20]), mock.patch.object(
                    E.SnapmakerU1Endpoint, '_mute_runout_for_tip', lambda endpoint: None):
                sim = self.make(recipe)
                self.assertEqual(sim.run_print(), 'paused')
                self.assertIn('runout', sim.print_stats.message)
            self.doCleanups()

    def test_a_runout_on_the_other_head_still_pauses(self):
        # Head 4 is loaded already, so it prints while Head 3 finishes its tip
        sim = make_sim(self, plan=[[4, 6], [4, 6], [6], [6], [5]])

        class SwitchOpens(F.Fault):
            name = 'the printing Head runs out'
            muted = None

            def apply(self, sim):
                self.muted = [h for h, s in sim.sensors.items()
                              if not s.runout_helper.sensor_enabled]
                sim.world.heads[3].sensor_lag_mm = 0.5
                sim.world.heads[3].sensor_stuck = False
        fault = SwitchOpens()
        sim.inject(TipTail(2), fault)
        self.assertEqual(sim.run_print(), 'paused')
        self.assertEqual(fault.muted, [2])
        self.assertIn('e3_filament runout', sim.print_stats.message)

    def test_off_stays_off(self):
        """Turned off by the user before the swap, or while the tip is being formed."""
        for early in (True, False):
            with self.subTest(before=early):
                sim = make_sim(self)

                class TurnOff(F.Fault):
                    name = 'SET_FILAMENT_SENSOR ENABLE=0'

                    def apply(self, sim):
                        helper = sim.sensors[2].runout_helper
                        helper.sensor_enabled = helper.config['enable'] = False
                if early:
                    TurnOff().apply(sim)
                else:
                    sim.inject(TipTail(2), TurnOff())
                self.assertEqual(sim.run_print(), 'complete', sim.print_stats.message)
                self.assertFalse(sim.sensors[2].runout_helper.sensor_enabled)
                self.assertEqual(checks.verify(sim), [])

    def test_on_again_after_an_error_in_the_recipe_and_after_the_limit(self):
        sim = make_sim(self)
        endpoint = [e for e in sim.manager.endpoints.values()
                    if e.driver == 'snapmaker_u1' and e._head() == 2][0]
        helper = sim.sensors[2].runout_helper

        def fails(*_args, **_kwargs):
            self.assertFalse(helper.sensor_enabled)
            raise E.EndpointError('tip')
        with mock.patch.object(E.SnapmakerU1Endpoint, '_cut_or_form_tip', fails):
            with self.assertRaises(E.EndpointError):
                endpoint.cut_or_form_tip('PLA')
        self.assertTrue(helper.sensor_enabled)
        endpoint._mute_runout_for_tip()
        sim.settle(endpoint.U1_RUNOUT_MUTE_LIMIT_S - 5.0)
        self.assertFalse(helper.sensor_enabled)
        sim.settle(10.0)
        self.assertTrue(helper.sensor_enabled)


class FaultsDuringTheTailTest(unittest.TestCase):
    def check(self, fault, actions=('clear_fault',), head=2):
        sim = make_sim(self)
        sim.inject(TipTail(head), fault)
        outcome = checks.recover(sim, actions)
        self.assertEqual(len(sim.fired), 1, 'the fault never fired')
        self.assertEqual(outcome.problems, [])
        self.assertEqual(outcome.state, 'complete')
        self.assertEqual(checks.verify(sim), [])
        return outcome

    def test_the_bmcu_drops_out(self):
        for duration in (3.0, 30.0, None):
            for head in (2, 3):
                with self.subTest(duration=duration, head=head):
                    self.check(F.BmcuDisconnect(duration), ('replug',), head)

    def test_the_helper_dies(self):
        for after in (5.0, None):
            with self.subTest(restart_after=after):
                self.check(F.HelperExit(after))

    def test_the_next_filament_is_stuck(self):
        self.check(F.Snag('bmcu1', 58.0))
        self.check(F.DeformedTip('bmcu1'))

    def press_in_the_tail(self, command):
        """The user presses a button in the middle of the tail. As on the printer, it
        waits until the command that is running (the tool change) is done."""
        sim = make_sim(self)
        wanted, pressed = [], []

        class Press(F.Fault):
            name = command

            def apply(self, sim):
                wanted.append(sim.world.now)

        def next_line(sim, line):
            if wanted and not pressed and sim.gcode.depth == 0:
                pressed.append(sim.world.now)
                sim.run_gcode(command)
        sim.watch('', next_line)
        sim.inject(TipTail(2), Press())
        sim.start()
        state = sim.run_until_stopped()
        sim.settle(60.0)
        self.assertEqual(len(pressed), 1)
        self.assertFalse(lane(sim, 2).detached)
        self.assertEqual((sim.lane_problems, sim.lane_lost_moves), ([], []))
        return sim, state

    def test_pause_and_resume(self):
        sim, state = self.press_in_the_tail('PAUSE')
        self.assertEqual(state, 'paused')
        self.assertEqual(sim.user.resume(), 'complete', sim.print_stats.message)
        self.assertEqual(checks.verify(sim), [])

    def test_cancel(self):
        sim, _state = self.press_in_the_tail('CANCEL_PRINT')
        self.assertEqual(checks.view_problems(sim), [])
        self.assertEqual(sim.world.consistent(), [])

    def head_change_fails(self, retract=False):
        """Picking Head 4 fails while Head 3's tail runs, so Head 3 is still the active
        one when its extruder gets its own motion queue back. ``retract``: something moves
        E before that."""
        sim = make_sim(self)
        failed = []

        def pick(sim, line):
            if not failed and lane(sim, 2).running:
                failed.append(sim.world.now)
                if retract:
                    sim.run_gcode('M83\nG1 E-5 F2100')
                raise CommandError('Head 4 pick failed (test)')
        sim.watch('T3', pick)
        sim.start()
        self.assertEqual(sim.run_until_stopped(), 'paused')
        self.assertEqual(len(failed), 1)
        sim.settle(30.0)
        self.assertFalse(lane(sim, 2).detached)
        self.assertEqual(sim.toolhead.active, 2)
        return sim

    def test_a_failed_head_change_does_not_make_the_extruder_jump(self):
        for retract in (False, True):
            with self.subTest(retract=retract):
                sim = self.head_change_fails(retract)
                self.assertEqual(sim.lane_lost_moves,
                                 [('extruder2', -5.0)] if retract else [])
                outcome = checks.recover(sim, start=False)
                self.assertEqual((outcome.state, outcome.problems), ('complete', []))
                self.assertEqual(checks.verify(sim), [])

    def test_without_the_position_the_next_move_jumps(self):
        with mock.patch.object(E.SnapmakerU1Endpoint, '_sync_active_extruder_position',
                               lambda *args: None):
            sim = self.head_change_fails()
            sim.run_gcode('M109 S220\nM83\nG1 E-1 F600')
        self.assertEqual(len(sim.lane_problems), 1)
        self.assertIn('Klipper would shut down', sim.lane_problems[0])

    def test_restarts(self):
        """The printer stops in the middle of the tail."""
        from sim import sweep
        for kind in ('klipper', 'power'):
            with self.subTest(kind=kind):
                row = sweep.run_restart_case(kind, TipTail(2), early_park=True)
                self.assertIn(row[0], ('resumed', 'no_effect'), row)
                self.assertNotIn('never fired', row[1])

    def test_a_failure_before_the_worker_starts_gives_the_extruder_back(self):
        """Once the Head is parked the background worker waits for the tail and hands the
        extruder its own motion queue back. If the unload fails before there is a worker,
        nobody did, and the Head could not extrude until Klipper restarted."""
        sim = make_sim(self)
        real = E.SnapmakerU1Endpoint.restore_heater_target
        failed = []

        def restore(endpoint, target):
            if not failed and lane(sim, endpoint._head()).running:
                failed.append(endpoint._head())
                raise E.EndpointError('Head 3 heater restore failed (test)')
            return real(endpoint, target)
        with mock.patch.object(E.SnapmakerU1Endpoint, 'restore_heater_target', restore):
            sim.start()
            self.assertEqual(sim.run_until_stopped(), 'paused')
            self.assertEqual(len(failed), 1)
            self.assertFalse(lane(sim, failed[0]).detached)
            self.assertFalse(lane(sim, failed[0]).running)
            outcome = checks.recover(sim, start=False)
        self.assertEqual((outcome.state, outcome.problems), ('complete', []))
        self.assertEqual(checks.verify(sim), [])


if __name__ == '__main__':
    unittest.main()
