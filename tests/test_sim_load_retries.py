"""Load retries at the Head's gears and feeding at the stock position (FINDINGS.md
F30, F31), each with a negative control."""
import unittest
from unittest import mock

import _support  # noqa: F401
from bmcu_core import device as D
from bmcu_core import endpoints as E
from bmcu_core import manager as M
from bmcu_core import protocol
from sim import checks, faults as F
from sim.runner import Sim

FRONT = (150.0, 5.0)


def make_sim(test, plan=None, spools=None, early_park=False, **kwargs):
    sim = Sim.reference_machine()
    test.addCleanup(sim.close)
    sim.boot(15.0)
    sim.setup_u1(early_park=early_park)
    sim.load_spools(spools or {0: 'PLA grey', 4: 'PLA red', 5: 'PLA blue',
                               3: 'PLA white'})
    sim.slice(plan or [[0], [4], [5], [3]], **kwargs)
    return sim


class LoadRetriesTest(unittest.TestCase):
    """The gears miss a good tip several times in a row (T5: bmcu0 Channel 2 into
    Head 3). BMCU gave up after one extra push; it now backs off and pushes again."""

    def sim(self, misses):
        sim = make_sim(self)
        sim.inject(F.GcodeLine('PRINT_START'), F.MissedGrabs('bmcu1', misses))
        return sim

    def pull_speed(self, sim):
        return sim.bmcu.firmware['bmcu0'].config[protocol.CONFIG_PULL_SPEED_MMS]

    def test_loads_on_a_later_push_without_a_pause(self):
        sim = self.sim(3)
        speed = self.pull_speed(sim)
        real = M.BMCUManager._u1_back_off_gears
        pulls = []
        def spy(manager, device, channel, endpoint):
            pulled = real(manager, device, channel, endpoint)
            pulls.append((channel, pulled, sim.world.sensor_physical(2)))
            return pulled
        with mock.patch.object(M.BMCUManager, '_u1_back_off_gears', spy):
            self.assertEqual(sim.run_print(), 'complete', sim.print_stats.message)
        self.assertEqual(len(pulls), 3)
        for channel, pulled, at_sensor in pulls:
            self.assertEqual(channel, 1)
            self.assertGreaterEqual(pulled, 12.0)
            self.assertLess(pulled, 16.0)
            self.assertTrue(at_sensor)          # never pulled out of the Head
        self.assertEqual(self.pull_speed(sim), speed)
        self.assertEqual(sim.tool_changes, sim.planned_tool_changes())
        self.assertEqual(checks.verify(sim), [])
        self.assertEqual(sim.world.consistent(), [])

    def test_one_push_only_pauses(self):
        sim = self.sim(3)
        sim.start()
        with mock.patch.object(M.BMCUManager, 'U1_LOAD_PUSH_TRIES', 1):
            self.assertEqual(sim.run_until_stopped(), 'paused')
        self.assertIn('U1_TOOLHEAD_NOT_LOADED', sim.print_stats.message)

    def test_without_backing_off_the_retries_do_not_help(self):
        sim = self.sim(3)
        sim.start()
        with mock.patch.object(M.BMCUManager, '_u1_back_off_gears',
                               lambda *args: 0.0):
            self.assertEqual(sim.run_until_stopped(), 'paused')
        self.assertIn('U1_TOOLHEAD_NOT_LOADED', sim.print_stats.message)

    def test_when_every_push_misses_it_pauses_and_resume_retries_too(self):
        sim = self.sim(7)               # 4 back-offs in the load, 3 on Resume
        speed = self.pull_speed(sim)
        sim.start()
        self.assertEqual(sim.run_until_stopped(), 'paused')
        self.assertIn('U1_TOOLHEAD_NOT_LOADED', sim.print_stats.message)
        self.assertIn('5 times, without success', sim.print_stats.message)
        self.assertEqual(self.pull_speed(sim), speed)
        self.assertEqual(sim.world.sources['bmcu1'].miss_grabs, 3)
        self.assertEqual(sim.user.resume(), 'complete', sim.print_stats.message)
        self.assertEqual(checks.verify(sim), [])


class FeedAtTheStockPositionTest(unittest.TestCase):
    """The stock feeder feeds with the Head at the front (load_position_x/y); BMCU did
    it at the discard position. It now uses the front where that is safe."""

    def run_recording(self, sim, action):
        """{Head: XY when BMCU's filament reached its sensor}, in order, and XY as the
        gears start turning."""
        arrivals, bites = [], []
        real_wait = M.BMCUManager._wait_sensor_arrival
        real_bite = E.SnapmakerU1Endpoint.ensure_bite_ready
        def wait(manager, device, channel, endpoint, *args, **kwargs):
            result = real_wait(manager, device, channel, endpoint, *args, **kwargs)
            arrivals.append((endpoint._head(), sim.print_stats.info_current_layer,
                             tuple(sim.toolhead.position[:2])))
            return result
        def bite(endpoint, *args, **kwargs):
            bites.append(tuple(sim.toolhead.position[:2]))
            return real_bite(endpoint, *args, **kwargs)
        with mock.patch.object(M.BMCUManager, '_wait_sensor_arrival', wait), \
                mock.patch.object(E.SnapmakerU1Endpoint, 'ensure_bite_ready', bite):
            action()
        return arrivals, bites

    def test_a_load_with_no_print_running_feeds_at_the_front(self):
        sim = make_sim(self)
        sim.toolhead.position[2] = 200.0
        arrivals, bites = self.run_recording(
            sim, lambda: sim.run_gcode('BMCU_LOAD TOOL=5'))
        self.assertEqual([a[2] for a in arrivals], [FRONT])
        self.assertTrue(bites)
        self.assertNotIn(FRONT, bites)          # heats and grips at the back

    def test_never_over_the_part_in_a_print(self):
        sim = make_sim(self, plan=[[4], [5], [4], [5]])
        sim.toolhead.position[2] = 200.0
        out = []
        arrivals, bites = self.run_recording(sim, lambda: out.append(sim.run_print()))
        self.assertEqual(out, ['complete'], sim.print_stats.message)
        front = [a for a in arrivals if a[2] == FRONT]
        self.assertTrue(front)                  # the load before the first layer
        self.assertTrue(all(a[1] == 0 for a in front), arrivals)
        self.assertTrue(any(a[1] for a in arrivals), arrivals)   # later loads happened
        self.assertNotIn(FRONT, bites)
        self.assertEqual(checks.verify(sim), [])

    def test_position_rules(self):
        sim = make_sim(self)
        endpoint = [e for e in sim.manager.endpoints.values()
                    if e.driver == 'snapmaker_u1' and e._head() == 2][0]
        position = endpoint._stock_feed_position
        sim.toolhead.homed_axes = 'xy'
        self.assertEqual(position(), FRONT)
        sim.toolhead.homed_axes = 'xyz'
        sim.toolhead.position[2] = 0.4          # nozzle almost on the bed
        self.assertIsNone(position())
        sim.toolhead.position[2] = 50.0
        self.assertEqual(position(), FRONT)
        for state in ('printing', 'paused'):
            sim.print_stats.state = state
            for layer, allowed in ((None, False), (0, True), (1, False), (7, False)):
                sim.print_stats.info_current_layer = layer
                self.assertEqual(position(), FRONT if allowed else None, (state, layer))
        sim.print_stats.state = 'standby'
        feeder = endpoint._native_feeder_object()
        feeder._feed_load_position_x = None     # firmware without the setting
        self.assertIsNone(position())


class LinkFlapTest(unittest.TestCase):
    """F32: the BMCU's USB link comes back, and drops and returns once more while
    BMCU is still setting it up."""

    # The link is up again when the user replugs, and once more ``duration`` after the
    # first drop. The bug needed a window of about 0.2 s, hence the range.
    DURATIONS = (2.5, 2.6, 2.7, 2.8, 2.9, 3.0)

    def not_ready(self):
        stuck = []
        for duration in self.DURATIONS:
            sim = make_sim(self, plan=[[0], [4, 6], [3]],
                           spools={0: 'PLA grey', 4: 'PLA red', 6: 'PLA black',
                                   3: 'PLA white'})
            sim.inject(F.BeforeOnUse(2), F.BmcuDisconnect(duration))
            outcome = checks.recover(sim, ('replug',))
            if outcome.state != 'complete':
                self.assertFalse(sim.manager.devices[0].ready)
                stuck.append(duration)
        return stuck

    def test_bmcu_is_ready_again_and_resume_works(self):
        self.assertEqual(self.not_ready(), [])

    def test_negative_control_the_rate_limit_swallows_the_status(self):
        real = D.BMCUDevice._reset_link_handshake
        def old(device, now):
            last = device._last_progress_notification_at
            real(device, now)
            device._last_progress_notification_at = last
        with mock.patch.object(D.BMCUDevice, '_reset_link_handshake', old):
            self.assertNotEqual(self.not_ready(), [])


class PurgeCoolsBeforeItIsShakenOffTest(unittest.TestCase):
    """F33: the purge of an unload was cut and shaken off while soft, with no wait,
    and built up on the nozzle (real printer, 2026-12-24)."""

    def unload(self):
        sim = make_sim(self)
        sim.toolhead.position[2] = 200.0
        sim.run_gcode('BMCU_LOAD TOOL=5')
        start = len(sim.gcode.history)
        sim.run_gcode('BMCU_UNLOAD DEVICE=bmcu0 CHANNEL=1')
        return sim, [line.split(';')[0].strip() for line in sim.gcode.history[start:]]

    def test_fan_and_wait_come_after_the_retract_and_before_the_cut(self):
        _sim, lines = self.unload()
        cut = lines.index('INNER_CUTOFF_BASE_DISCARD')
        self.assertEqual(lines[cut - 2:cut], ['M106 S255', 'G4 P5000'])
        self.assertEqual(lines[cut + 1:cut + 5], [
            'INNER_ROUGHLY_CLEAN_NOZZLE_BASE_DISCARD ACTION=2',
            'INNER_DISCARD_FILAMENT_BASE_DISCARD',               # the shake comes last,
            'INNER_DISCARD_FILAMENT_BASE_DISCARD', 'G90'])       # twice (F42)
        self.assertIn('G1 E-30 F1500', lines[:cut - 2])         # filament is out
        self.assertIn('M106 S0', lines[cut:])                   # fan as it was

    def test_load_purge_cools_and_the_shake_comes_last(self):
        sim = make_sim(self)
        sim.toolhead.position[2] = 200.0
        start = len(sim.gcode.history)
        sim.run_gcode('BMCU_LOAD TOOL=5')
        lines = [line.split(';')[0].strip() for line in sim.gcode.history[start:]]
        cut = lines.index('INNER_CUTOFF_BASE_DISCARD')
        self.assertEqual(lines[cut - 2:cut + 6], [
            'M106 S255', 'G4 P5000', 'INNER_CUTOFF_BASE_DISCARD',
            'INNER_ROUGHLY_CLEAN_NOZZLE_BASE_DISCARD ACTION=4',
            'INNER_DISCARD_FILAMENT_BASE_DISCARD',
            'INNER_DISCARD_FILAMENT_BASE_DISCARD', 'M400', 'M107'])

    def test_no_wait_with_the_filament_still_in_the_nozzle(self):
        sim, _lines = self.unload()
        endpoint = [e for e in sim.manager.endpoints.values()
                    if e.driver == 'snapmaker_u1' and e._head() == 2][0]
        start = len(sim.gcode.history)
        endpoint._drop_tip_blob_after_tip_forming()             # the early-park call
        lines = sim.gcode.history[start:]
        self.assertIn('INNER_CUTOFF_BASE_DISCARD', lines)
        self.assertFalse([l for l in lines if l.startswith('G4')], lines)


class DefaultTipRecipeTest(unittest.TestCase):
    """F34: the package default is Snapmaker's recipe for PLA/PETG on a standard
    nozzle: one second melt, and the last pull ends as far out as before."""

    @staticmethod
    def moves(script):
        return [float(line.split()[1][1:]) for line in script.splitlines()
                if line.startswith('G1 E')]

    def test_rigid_default_is_snapmakers_and_has_no_early_park(self):
        """F41 tried the marker on the printer: one load in four missed."""
        default = E.u1_tip_profile_defaults()['movements']
        stock = E.u1_tip_snapmaker_movement_defaults()
        for key in ('rigid_standard', 'rigid_fine'):
            self.assertEqual(default[key], stock[key])
            self.assertNotIn('BMCU_PARK_HEAD', default[key])

    def test_the_tip_ends_70_mm_from_the_nozzle(self):
        for key, script in E.u1_tip_snapmaker_movement_defaults().items():
            tip = 0.0                       # 0 = at the nozzle; it cannot go past it
            for move in self.moves(script):
                tip = min(0.0, tip + move)
            self.assertEqual(tip, -70.0, key)


class ReleasedTipIsNotPulledForLongTest(unittest.TestCase):
    """F43: with the tip already out of the gears but still at the Head sensor, the
    gears slipped on it for 120 mm (21 s) before BMCU pulled the filament back."""

    def unload(self):
        sim = make_sim(self)
        sim.toolhead.position[2] = 200.0
        real = E.SnapmakerU1Endpoint.assist_unload
        results = []
        def assist(endpoint, *args, **kwargs):
            results.append(real(endpoint, *args, **kwargs))
            return results[-1]
        with mock.patch.object(E.SnapmakerU1Endpoint, 'assist_unload', assist):
            sim.run_gcode('BMCU_LOAD TOOL=5')
            sim.run_gcode('BMCU_UNLOAD DEVICE=bmcu0 CHANNEL=1')
        self.assertEqual(len(results), 1)
        return sim, results[0]

    def assert_unloaded(self, sim):
        self.assertEqual(sim.world.consistent(), [])
        self.assertFalse(sim.world.heads[2].sources and any(
            s.past(s.sensor_p) for s in sim.world.heads[2].sources))

    def test_a_short_pull_then_bmcu(self):
        sim, result = self.unload()
        self.assertTrue(result['sensor_before'])                # tip still at the sensor
        self.assertLessEqual(result['moved_mm'], 20.0)
        self.assert_unloaded(sim)

    def test_negative_control_the_old_limit(self):
        with mock.patch.object(E.SnapmakerU1Endpoint, 'U1_RELEASED_ASSIST_MM', 120.0):
            sim, result = self.unload()
        self.assertEqual(result['moved_mm'], 120.0)
        self.assert_unloaded(sim)

    def test_a_recipe_that_ends_in_the_gears_keeps_the_long_pull(self):
        end = E.SnapmakerU1Endpoint._tip_end_after
        self.assertEqual(end('M83\nG1 E20 F400\nG1 E-35 F3000\nG1 F900 E-5.5'), -40.5)
        endpoint = [e for e in make_sim(self).manager.endpoints.values()
                    if e.driver == 'snapmaker_u1' and e._head() == 2][0]
        for tip_end, most in ((None, 120.0), (-40.5, 120.0), (-70.0, 20.0)):
            pulled = []
            endpoint._formed_tip_end_mm = tip_end
            with mock.patch.multiple(endpoint, settled_entry_sensor=lambda: True,
                                     extrude=lambda mm, feed: pulled.append(-mm)):
                endpoint.assist_unload('PLA')
            self.assertEqual(sum(pulled), most, tip_end)
            self.assertIsNone(endpoint._formed_tip_end_mm)      # used once


class SensorSettlesTest(unittest.TestCase):
    """The Head sensor has no clear reading for a moment while filament passes it
    (FINDINGS.md F39). An unload read it once and paused the print."""

    def run_with(self, unclear_s, nth=2):
        sim = make_sim(self, plan=[[4], [6], [5], [7], [4]],
                       spools={4: 'PLA grey', 5: 'PLA black', 6: 'PLA green',
                               7: 'PLA lime'})
        real_assist = E.SnapmakerU1Endpoint.assist_unload
        real_snapshot = E.SnapmakerU1Endpoint.entry_sensor_snapshot
        state = {'calls': 0, 'until': None, 'endpoint': None, 'unclear': 0}
        def assist(endpoint, *args, **kwargs):
            state['calls'] += 1
            if state['calls'] == nth:
                state['endpoint'] = endpoint
                state['until'] = sim.reactor.monotonic() + unclear_s
            return real_assist(endpoint, *args, **kwargs)
        def snapshot(endpoint):
            result = real_snapshot(endpoint)
            if (endpoint is state['endpoint'] and
                    sim.reactor.monotonic() < state['until']):
                state['unclear'] += 1
                result = dict(result, available=False, physical_detected=None,
                              coherent=False, fresh=False, source='adc_debouncing')
            return result
        with mock.patch.multiple(E.SnapmakerU1Endpoint, assist_unload=assist,
                                 entry_sensor_snapshot=snapshot):
            sim.start()
            result = sim.run_until_stopped()
        self.assertGreater(state['unclear'], 0)
        return sim, result

    def test_a_moment_without_a_reading_does_not_pause(self):
        for nth in (1, 2, 3):
            with self.subTest(unload=nth):
                sim, result = self.run_with(0.2, nth)
                self.assertEqual(result, 'complete', sim.print_stats.message)
                self.assertEqual(checks.verify(sim), [])
                self.assertEqual(sim.world.consistent(), [])

    def test_reading_it_once_pauses(self):
        with mock.patch.object(E.SnapmakerU1Endpoint, 'SENSOR_SETTLE_S', 0.0):
            sim, result = self.run_with(0.2)
        self.assertEqual(result, 'paused')
        self.assertIn('sensor is unavailable during unload', sim.print_stats.message)
        # F40: the tip is above the gears but still at the sensor; Resume pulls it back
        outcome = checks.recover(sim, ('clear_fault',), start=False)
        self.assertEqual((outcome.state, outcome.resumes, outcome.problems),
                         ('complete', 1, []))
        self.assertEqual(checks.verify(sim), [])

    def test_a_sensor_that_never_settles_still_pauses(self):
        sim, result = self.run_with(60.0)
        self.assertEqual(result, 'paused')
        self.assertIn('sensor is unavailable during unload', sim.print_stats.message)


if __name__ == '__main__':
    unittest.main()


class StuckFeedTest(unittest.TestCase):
    """2026-12-25: filament caught in a loose tube. The buffer never filled, so the
    feed ran for 90 s before the load failed (F37)."""

    def sim(self, fault):
        sim = make_sim(self)
        sim.inject(F.GcodeLine('PRINT_START'), fault)
        return sim

    def feed(self, sim):
        """Run to the pause; the seconds the failed feed took and the result."""
        times = []
        real = M.BMCUManager._wait_feed_operation
        def spy(manager, *args, **kwargs):
            start = manager.reactor.monotonic()
            result = None
            try:
                result = real(manager, *args, **kwargs)
                return result
            finally:
                times.append((manager.reactor.monotonic() - start,
                              bool(result and result.get('ok'))))
        with mock.patch.object(M.BMCUManager, '_wait_feed_operation', spy):
            sim.start()
            result = sim.run_until_pause()
        return [t for t, ok in times if not ok], result

    def test_stops_early_says_so_and_resume_finishes(self):
        sim = self.sim(F.StuckInTube('bmcu0', 58.0))
        failed, result = self.feed(sim)
        self.assertEqual(result.state, 'paused')
        self.assertIn('stuck (no movement for 20 s) after 58.0 mm', result.message)
        self.assertGreaterEqual(failed[0], 20.0)
        self.assertLess(failed[0], 26.0)
        self.assertIsNone(sim.bmcu.firmware['bmcu0'].op)
        sim.user.clear_fault()
        self.assertEqual(sim.user.resume(), 'complete')
        self.assertEqual(sim.world.consistent(), [])

    def test_without_the_check_it_runs_into_the_timeout(self):
        sim = self.sim(F.StuckInTube('bmcu0', 58.0))
        with mock.patch.object(M.BMCUManager, 'FEED_STUCK_S', 1e9):
            failed, result = self.feed(sim)
        self.assertIn('timeout after 58.0 mm', result.message)
        self.assertGreater(failed[0], 40.0)

    def test_a_creeping_feed_is_not_stuck(self):
        """1 mm/s, as seen on 2026-11-26: slow, but it moves."""
        sim = make_sim(self)
        firmware = sim.bmcu.firmware['bmcu0']
        real = firmware._step_op
        def slow(op, dt):
            if op.type == protocol.OP_FEED_DISTANCE:
                op.speed = 1.0
            return real(op, dt)
        firmware._step_op = slow
        failed, result = self.feed(sim)
        self.assertEqual(result.state, 'paused')
        self.assertIn('timeout after', result.message)
        self.assertGreater(failed[0], 40.0)

    def test_a_status_that_is_not_new_does_not_count(self):
        """The status only arrives on request; without one nothing may be judged."""
        sim = make_sim(self)
        real = D.BMCUDevice.send
        def no_status(device, msg_type, *args, **kwargs):
            if msg_type == protocol.MSG_GET_STATUS and not args and not kwargs:
                raise RuntimeError('not sent')
            return real(device, msg_type, *args, **kwargs)
        with mock.patch.object(D.BMCUDevice, 'send', no_status):
            self.assertEqual(sim.run_print(), 'complete', sim.print_stats.message)


class OverfeedTest(unittest.TestCase):
    """F38: the tube came off at the Head while it printed (real printer, 2026-12-27).
    BMCU fed about 4 m into the printer and nothing noticed."""

    def sim(self, fault=True):
        sim = make_sim(self, plan=[[4]] * 3, spools={4: 'PLA red', 5: 'PLA blue'},
                       extrude_per_segment=600)
        if fault:
            sim.inject(F.GcodeLine('SET_PRINT_STATS_INFO TOTAL_LAYER=3 CURRENT_LAYER=2'),
                       F.TubeOff('bmcu0'))
        return sim

    def run_to_stop(self, sim):
        sim.start()
        return sim.run_until_pause()

    def test_stops_within_40_cm_says_so_and_resume_finishes(self):
        sim = self.sim()
        result = self.run_to_stop(sim)
        self.assertEqual(result.state, 'paused')
        source = sim.world.sources['bmcu0']
        self.assertGreater(source.leaked_mm, 100.0)
        self.assertLess(source.leaked_mm, 400.0)
        self.assertGreater(sim.manager.last_error['evidence']['used_mm'], 50.0)
        self.assertEqual(sim.manager.last_error['code'], 'U1_OVERFEED')
        self.assertIn('Channel 1 but Head 3 used only', sim.manager.last_error['details'])
        firmware = sim.bmcu.firmware['bmcu0']
        self.assertEqual(firmware.motion[0], protocol.MOTION_IDLE)
        leaked = source.leaked_mm
        sim.settle(60.0)
        self.assertEqual(source.leaked_mm, leaked)          # it really stopped
        sim.user.clear_fault()
        seen = []
        real = firmware._set_motion
        def spy(ch, motion):
            seen.append((ch, motion))
            return real(ch, motion)
        firmware._set_motion = spy
        self.assertEqual(sim.user.resume(), 'complete', sim.print_stats.message)
        self.assertIn((0, protocol.MOTION_ON_USE), seen)    # it follows the Head again
        self.assertEqual(sim.world.consistent(), [])

    def test_resume_loads_again_after_the_user_took_the_filament_out(self):
        sim = self.sim()
        self.assertEqual(self.run_to_stop(sim).state, 'paused')
        source = sim.world.sources['bmcu0']
        sim.user.clear_fault()
        sim.world.pull(source, source.tip - source.splitter_p + 50.0)
        sim.settle(5.0)
        self.assertEqual(sim.user.resume(), 'complete', sim.print_stats.message)
        self.assertEqual(sim.world.consistent(), [])

    def test_without_the_check_it_keeps_feeding(self):
        sim = self.sim()
        with mock.patch.object(M.BMCUManager, 'OVERFEED_MM', 1e9):
            self.assertEqual(self.run_to_stop(sim).state, 'complete')
        self.assertGreater(sim.world.sources['bmcu0'].leaked_mm, 300.0)

    def watch(self, samples, session=7):
        """Feed ``(stamp, fed_mm, used_mm)`` samples to the check; the stops it asks for."""
        sim = self.sim(fault=False)
        manager, device = sim.manager, sim.manager.devices[0]
        stops = []
        with mock.patch.object(M.BMCUManager, '_stop_overfeed',
                               lambda manager, *args: stops.append(args)):
            for index, (stamp, fed, used) in enumerate(samples):
                live = {'stamp': stamp, 'motion': [protocol.MOTION_ON_USE, 0, 0, 0],
                        'route': [protocol.ROUTE_LOADED, 0, 0, 0],
                        'session': session if isinstance(session, int) else session[index],
                        'meters': [fed / 1000.0, 0.0, 0.0, 0.0]}
                sim.extruders[2].last_position = float(used)
                with mock.patch.object(manager, '_read_live_device_status',
                                       lambda device, live=live: live):
                    manager._check_device_overfeed(device)
                sim.reactor.pause(sim.reactor.monotonic() + 0.01)
        return stops

    def test_scale_difference_over_a_long_print_is_not_an_overfeed(self):
        self.assertEqual(self.watch([(t, t * 10.5, t * 10.0) for t in range(4000)]), [])

    def test_tip_forming_is_not_an_overfeed(self):
        self.assertEqual(self.watch([(0, 0, 0), (1, 20, 30), (2, 20, -10), (3, 10, -75),
                                     (4, 0, -110)]), [])

    def test_an_old_status_does_not_count(self):
        self.assertEqual(self.watch([(0, 0, 0), (1, 400, 0), (1, 400, 0), (1, 400, 0)]), [])
        self.assertEqual(len(self.watch([(0, 0, 0), (1, 400, 0), (2, 400, 0)])), 1)

    def test_a_bmcu_restart_starts_over(self):
        self.assertEqual(self.watch([(0, 0, 0), (1, 900, 5), (2, 900, 9), (3, 900, 12)],
                                    session=[1, 2, 2, 2]), [])
