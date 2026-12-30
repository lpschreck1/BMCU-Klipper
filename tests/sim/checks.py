"""The shared end-of-scenario definition of "recoverable" (plan 2, "Every scenario ends with
the same checks").

After any fault, restart or disconnect, plus whatever the user does:

1. the print **completes**, or it pauses with a message that names what to do; "stuck" means
   no sequence of the given user actions finishes it;
2. every source BMCU reports as loaded is physically in the head, and none that it reports
   empty is physically in the head (``UNCERTAIN`` is allowed: BMCU knows it does not know);
3. no channel or endpoint lock is left once the print ends;
4. no head printed dry (extruder asked for plastic while the world shows the nozzle empty).

``recover(sim, actions)`` drives the user; ``verify(sim)`` runs checks 2-4;
``assert_recoverable(test, sim, actions)`` does both and fails the test with the reasons.
"""
import re

from bmcu_core import protocol as P

from .runner import channel_number

MAX_RESUMES = 3
DRY_TOLERANCE_MM = 1.0
NAMES_WHAT_TO_DO = re.compile(
    r'(head \d|extruder\[?\d|\bT\d+\b|channel \d|u1_head\d|bmcu\d?|filament|resume|clear)',
    re.I)


class Outcome(object):
    def __init__(self):
        self.kind = 'stuck'          # 'no_effect', 'resumed' or 'stuck'
        self.state = ''
        self.first_message = ''      # the message of the first pause
        self.messages = []
        self.resumes = 0
        self.problems = []           # why the scenario is not recoverable

    @property
    def ok(self):
        return not self.problems

    def __repr__(self):
        return 'Outcome(%s, resumes=%d, problems=%r, first=%r)' % (
            self.kind, self.resumes, self.problems, self.first_message[:80])


def _apply_actions(sim, actions):
    for action in actions:
        if action == 'clear_fault':
            sim.user.clear_fault()
        elif action == 'replug':
            sim.user.clear_fault()            # BmcuDisconnect.clear reconnects the cable
        elif action == 'confirm_routes':
            try:
                sim.user.confirm_routes()
            except Exception as exc:          # the printer refused: the user is stuck there
                sim.user_refusals.append(str(exc))
        elif callable(action):
            action(sim)
        else:
            raise ValueError('unknown user action %r' % (action,))
    sim.settle(8.0)                           # the human takes a few seconds


def recover(sim, actions=('clear_fault',), start=True, max_resumes=MAX_RESUMES,
            settle=True):
    """Run (or continue) the print and play the user until it completes or gives up."""
    outcome = Outcome()
    if start:
        sim.start()
    state = sim.run_until_stopped()
    outcome.state = state
    if state == 'complete':
        outcome.kind = 'no_effect'
        return outcome
    for attempt in range(max_resumes):
        message = sim.print_stats.message or ''
        if state not in ('paused', 'refused'):
            outcome.problems.append('the print failed outright (%s): %s' % (state, message))
            return outcome
        outcome.messages.append(message)
        if not outcome.first_message:
            outcome.first_message = message
        if state == 'paused' and not NAMES_WHAT_TO_DO.search(message):
            outcome.problems.append('pause message does not say what to do: %r' % message)
        _apply_actions(sim, actions)
        try:
            state = sim.user.resume()
        except Exception as exc:              # Snapmaker refused the Resume itself
            state = 'refused'
            outcome.messages.append('resume refused: %s' % exc)
        outcome.resumes += 1
        outcome.state = state
        if state == 'complete':
            outcome.kind = 'resumed'
            return outcome
    outcome.problems.append('stuck: %s after %d resumes (%s)' % (
        outcome.state, outcome.resumes, (outcome.messages or [''])[-1][:160]))
    return outcome


def view_problems(sim):
    """BMCU's view of every channel against the world. ``UNCERTAIN`` is allowed (BMCU
    knows it does not know); a confident wrong answer is not."""
    problems = []
    status = sim.manager.get_status()
    for device in status['devices']:
        for channel in device['channels']:
            number = channel_number(sim, device, channel)
            source = sim.world.sources.get('bmcu%d' % number)
            if source is None:
                continue
            route = channel['route_state']
            if route == P.ROUTE_LOADED and not source.past(source.gears_p):
                problems.append('BMCU says channel %d is loaded, but its tip is at %r' %
                                (number, source.tip))
            if route == P.ROUTE_EMPTY and source.past(source.sensor_p):
                problems.append('BMCU says channel %d is empty, but its tip is in the head '
                                '(%r)' % (number, source.tip))
    return problems


def tool_change_problems(sim, planned, restart_index=None, kind='power'):
    """No BMCU tool change skipped or repeated across a restart. ``planned`` is the file's
    ``BMCU_TOOL_CHANGE`` sequence; ``restart_index`` is how many ran before the restart."""
    done = list(sim.tool_changes)
    if restart_index is None:
        return [] if done == planned else ['tool changes %r, file plans %r' % (done, planned)]
    before, after = done[:restart_index], done[restart_index:]
    if kind == 'klipper':
        return [] if after == planned else [
            'after the restart the print ran tool changes %r, the file plans %r' %
            (after, planned)]
    problems = []
    if after != planned[len(planned) - len(after):]:
        problems.append('after the power loss the print ran tool changes %r, which is not '
                        'the tail of the plan %r' % (after, planned))
    if len(before) + len(after) < len(planned):
        problems.append('tool changes skipped: ran %r then %r, plan %r' %
                        (before, after, planned))
    return problems


def verify(sim, settle=20.0):
    """Checks 2-4 on a finished print. Returns a list of problems."""
    problems = []
    sim.settle(settle)                        # let background jobs finish
    # 2. BMCU's view against the world
    problems.extend(view_problems(sim))
    problems.extend(sim.world.consistent())
    # 3. locks (the web page's "locked"); no public status carries them, so read the sets
    manager = sim.manager
    for name in ('endpoint_locks', 'path_locks', '_u1_background_channel_locks',
                 'active_operations'):
        value = getattr(manager, name, None)
        if value:
            problems.append('lock left behind: %s=%r' % (name, value))
    # the background tip lane gave every extruder its own motion queue back
    problems.extend(sim.lane_problems)
    for extruder in sim.extruders:
        if extruder.extruder_stepper.stepper.detached:
            problems.append('%s is still in the background tip lane' % extruder.name)
    # every Head is watched for a runout again (F45), unless the user turned that off
    for head, sensor in sim.sensors.items():
        helper = sensor.runout_helper
        if helper.sensor_enabled != helper.config['enable']:
            problems.append('the runout sensor of head %d was left %s' % (
                head, 'on' if helper.sensor_enabled else 'off'))
    # 4. nothing printed dry
    for index, dry in sim.dry_mm().items():
        if dry > DRY_TOLERANCE_MM:
            problems.append('head %d printed %.1f mm of plastic it did not have' %
                            (index, dry))
    return problems


def assert_recoverable(test, sim, actions=('clear_fault',), start=True, **kwargs):
    outcome = recover(sim, actions, start=start, **kwargs)
    if outcome.state == 'complete':
        outcome.problems.extend(verify(sim))
    if outcome.problems:
        test.fail('not recoverable: %s' % '; '.join(outcome.problems))
    return outcome
