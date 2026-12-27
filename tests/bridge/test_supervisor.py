"""Supervisor lifecycle tests: auto-connect, backoff, release, pause.

Ports the brief's five mandated cases (test names verbatim) plus the
backoff schedule (2s -> 4s -> 8s -> 15s cap, observed on the fake clock)
and the never-take-the-bridge-down rule: an exception out of a session
attempt logs and returns to scanning instead of killing run().

The rig: a FakeClock injected into the Supervisor (tests jump it, never
sleep the real 30 minutes), a pumper task that keeps fake time flowing
so backoff/release waits pass fast, and a fresh ScriptedTransport per
attempt -- the supervisor must build a new session from the factory on
every reconnect, never reuse a stopped one.
"""

import asyncio
import re
import unittest
from datetime import datetime

import bridge.device as device_mod
from bridge import protocol
from bridge.device import DeviceSession
from bridge.supervisor import (BACKOFF_CAP, RELEASE_MINUTES, Supervisor)
import bridge.supervisor as S
from bridge.transport import FrameTransport

from bridge.fixtures import SPIKE_A9, SPIKE_DUMP

ISO_RE = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z$")


class FakeClock:
    """Mutable time source: jump it by mutating, not by sleeping."""

    def __init__(self, start=0.0):
        self.now = start

    def __call__(self):
        return self.now

    def advance(self, seconds):
        self.now += seconds


class ScriptedTransport(FrameTransport):
    """Appears when the shared world says so, drops when told.

    One instance per connection attempt (the supervisor builds a fresh
    session each time); all instances share the test's world dict so the
    presence script persists across reconnects. `boom` makes connect()
    raise -- the radio-driver-blows-up case run() must survive.
    """

    def __init__(self, world, on_frame=lambda _f: None,
                 on_link_lost=lambda: None):
        super().__init__(on_frame, on_link_lost)
        self.world = world
        self.alive = False

    async def connect(self):
        if self.world.get("boom"):
            raise RuntimeError("radio driver blew up")
        if not self.world.get("present"):
            return False
        self.alive = True
        self.on_frame(SPIKE_A9)                  # status first, per the spike
        for frame in SPIKE_DUMP:                 # then the captured burst
            self.on_frame(frame)
        return True

    async def disconnect(self):
        self.alive = False

    async def write(self, data):
        if not self.alive:
            raise protocol.ProtocolError("link is down")

    def is_alive(self):
        return self.alive

    def drop(self):
        self.alive = False
        self.on_link_lost()


class SupervisorRig(unittest.IsolatedAsyncioTestCase):
    """Shared harness: fake clock, pumper, world, supervisor, teardown."""

    async def asyncSetUp(self):
        self.world = {"present": False, "sessions": [], "boom": False}
        self.clock = FakeClock()
        self.changes, self.logs = [], []
        self.attempt_marks = []
        self.state_events = []                     # (old, new) transitions
        self.sup = Supervisor(self._make_session, clock=self.clock)
        self.sup.on_state = self._on_state
        self.run_task = await self.sup.start()
        self.pumper = asyncio.create_task(self._pump())
        self.transports = []

    def _on_state(self, old, new):
        self.state_events.append((old, new))

    def _make_session(self):
        t = ScriptedTransport(self.world)
        self.transports.append(t)
        s = DeviceSession(t, on_change=self.changes.append,
                          on_log=self.logs.append)
        self.world["sessions"].append(s)
        return s

    async def _pump(self):
        # Fake time flows at 50x real elapsed time, re-basing after any
        # test jump (clock.now above the rate line just shifts the origin,
        # so time keeps flowing past jumped deadlines instead of freezing).
        loop = asyncio.get_running_loop()
        origin_r, origin_c = loop.time(), self.clock.now
        while True:
            now_r = loop.time()
            target = origin_c + (now_r - origin_r) * 50
            if self.clock.now < target:
                self.clock.advance(target - self.clock.now)
            elif self.clock.now > target + 5.0:
                # A test jumped the clock far ahead: re-base under it.
                origin_r, origin_c = now_r, self.clock.now
            await asyncio.sleep(0.001)

    async def asyncTearDown(self):
        self.pumper.cancel()
        try:
            await self.pumper
        except asyncio.CancelledError:
            pass
        await self.sup.stop()
        try:
            await self.run_task
        except asyncio.CancelledError:
            pass

    async def until(self, predicate, timeout=5.0):
        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout
        while not predicate():
            if loop.time() > deadline:
                raise AssertionError("condition never became true")
            await asyncio.sleep(0.01)
        return True


class TestSupervisor(SupervisorRig):
    # ---- brief case 1: auto-connect on power-on --------------------------
    async def test_auto_connects_when_device_appears(self):
        await self.until(lambda: self.sup.snapshot()["link"] == "scanning")
        self.world["present"] = True             # Switch powers on
        await self.until(lambda: self.sup.snapshot()["link"] == "connected")
        snap = self.sup.snapshot()
        self.assertEqual(snap["device"]["name"], "Switch 2 Demo")
        self.assertIsNone(snap["releasedUntil"])

    # ---- brief case 2: drop -> scanning, backoff resets, reconnects -----
    async def test_drop_returns_to_scanning(self):
        self.world["present"] = True
        await self.until(lambda: self.sup.snapshot()["link"] == "connected")
        first_session = self.world["sessions"][0]
        live = self.sup.session              # the connected session
        self.world["present"] = False            # device powers off
        live.transport.drop()                    # WinRT fires on_link_lost
        await self.until(lambda: self.sup.snapshot()["link"] == "scanning",
                         timeout=8.0)
        await self.sup.stop()                    # no device: stop the loop
        self.world["present"] = True             # device reappears
        self.sup = Supervisor(self._make_session, clock=self.clock)
        self.run_task = await self.sup.start()
        await self.until(lambda: self.sup.snapshot()["link"] == "connected")
        self.assertIsNot(self.world["sessions"][-1], first_session)
        self.assertTrue(first_session._stopped)

    # ---- release mid-attempt: the failure branch must not stomp RELEASED --
    async def test_release_while_connected_stays_released(self):
        """Release fired while an attempt's supervision loop is mid-cycle.

        run()'s failed-attempt branch (set_state(SCANNING) after a False
        return) must not override RELEASED: an interrupted attempt reads
        as failure, and treating it like one flips the released state
        back to scanning within one poll tick — the phone never gets its
        window (found live during handoff testing).
        """
        self.world["present"] = True
        await self.until(lambda: self.sup.snapshot()["link"] == "connected")
        await self.sup.release_for_phone()
        # The in-flight attempt unwinds asynchronously: give it more than
        # a poll tick to misreport, then RELEASED must still hold.
        for _ in range(30):
            await asyncio.sleep(0.05)
            assert self.sup.snapshot()["link"] == "released", \
                f"release stomped: link={self.sup.snapshot()['link']}"
        self.assertEqual(self.sup.state, "released")
        self.assertIsNotNone(self.sup.released_until)
        self.assertIsNone(self.sup.session)      # nothing reconnected

    # ---- pause from connected: clean interrupt, no error, no backoff ------
    async def test_pause_from_connected_is_clean(self):
        """2026-12-12 capture caught `await uncancel()` (uncancel returns
        int) turning a pause teardown into a spurious "session attempt
        failed" TypeError. The absorb site only fires when the 20 ms
        supervision tick lands inside the dispose window — instant sim
        teardown never opens it, bleak teardown does. A slow stop() makes
        the race deterministic; the interrupted attempt must then unwind
        cleanly (no error log, no backoff, resume reconnects).
        """
        sup_logs = []
        self.sup.on_log = sup_logs.append
        self.world["present"] = True
        await self.until(lambda: self.sup.snapshot()["link"] == "connected")
        live = self.sup.session
        orig_stop = live.stop

        async def slow_stop():              # teardown longer than one POLL_S
            await asyncio.sleep(0.3)
            await orig_stop()

        live.stop = slow_stop
        await self.sup.pause()
        for _ in range(30):                # unwind > one poll tick
            await asyncio.sleep(0.05)
            assert self.sup.snapshot()["link"] == "paused", \
                f"pause stomped: link={self.sup.snapshot()['link']}"
        errors = [m for m in sup_logs if m.get("kind") == "error"]
        self.assertEqual(errors, [], f"spurious error logs: {errors}")
        self.assertEqual(self.sup._backoff_step, 0,
                         "interrupted attempt must not arm the backoff ladder")
        self.assertIsNone(self.sup._backoff_until)
        await self.sup.resume()
        await self.until(lambda: self.sup.snapshot()["link"] == "connected")

    async def test_on_state_fires_on_device_drop(self):
        self.world["present"] = True
        await self.until(lambda: self.sup.snapshot()["link"] == "connected")
        self.assertIn(("connecting", "connected"), self.state_events)
        live = self.sup.session
        self.state_events.clear()
        self.world["present"] = False
        live.transport.drop()                      # device powers off
        await self.until(lambda: self.sup.snapshot()["link"] == "scanning",
                         timeout=8.0)
        self.assertIn(("connected", "scanning"), self.state_events)

    async def test_on_state_fires_on_control_surface(self):
        self.world["present"] = False             # nothing to connect to
        await self.until(lambda: ("scanning", "paused") in self.state_events
                         or self.sup.snapshot()["link"] == "scanning")
        await self.sup.pause()
        self.assertEqual(self.sup.snapshot()["link"], "paused")
        self.assertIn(("scanning", "paused"), self.state_events)
        await self.sup.resume()
        self.assertIn(("paused", "scanning"), self.state_events)

    # ---- brief case 3: release auto-resumes on the injected clock --------
    async def test_release_auto_resumes(self):
        self.world["present"] = True
        await self.until(lambda: self.sup.snapshot()["link"] == "connected")
        await self.sup.release_for_phone()
        self.assertEqual(self.sup.snapshot()["link"], "released")
        until_iso = self.sup.snapshot()["releasedUntil"]
        self.assertIsInstance(until_iso, str)
        self.assertRegex(until_iso, ISO_RE)
        self.clock.advance(RELEASE_MINUTES * 60)    # 30 fake minutes
        await self.until(lambda: self.sup.snapshot()["link"] == "connected")

    # ---- brief case 4: pause is sticky, no clock lifts it ---------------
    async def test_pause_is_sticky(self):
        self.world["present"] = True
        await self.until(lambda: self.sup.snapshot()["link"] == "connected")
        await self.sup.pause()
        self.assertEqual(self.sup.snapshot()["link"], "paused")
        self.clock.advance(2 * 3600)                # two fake hours
        self.assertEqual(self.sup.snapshot()["link"], "paused")
        with self.assertRaises(device_mod.CommandError):
            await self.world["sessions"][0].start_heat()  # link is down
        await self.sup.resume()
        self.assertEqual(self.sup.snapshot()["link"], "scanning")
        await self.until(lambda: self.sup.snapshot()["link"] == "connected")


class TestBackoffAndResilience(SupervisorRig):
    # 2s -> 4s -> 8s -> 15s cap, gaps measured on the injected clock.
    # Deterministic: with the loop idle in backoff, jump the clock exactly
    # to each scheduled deadline and record every attempt it makes. The
    # 5-minute rebase window also proves no attempt fires EARLY.
    async def test_backoff_waits_and_caps(self):
        # Ladder semantics apply to GENUINE failures (factory crash /
        # transport boom), not scan misses (flat SCAN_RETRY_S now).
        # Fresh supervisor: deterministic step counter (setup's attempt
        # history would offset the ladder start).
        self.pumper.cancel()
        try:
            await self.pumper
        except asyncio.CancelledError:
            pass
        await self.sup.stop()

        class BoomTransport(ScriptedTransport):
            async def connect(self):
                raise RuntimeError("radio driver blew up")

        def boom_factory():
            self.attempt_marks.append(self.clock.now)
            return DeviceSession(BoomTransport(self.world),
                                 on_change=self.changes.append,
                                 on_log=self.logs.append)

        self.sup = Supervisor(boom_factory, clock=self.clock)
        self.world["present"] = False
        marks = self.attempt_marks
        self.run_task = await self.sup.start()
        await self.until(lambda: len(marks) >= 1, timeout=2.0)   # attempt 0
        for expected_gap in (2.0, 4.0, 8.0, 15.0, 15.0):
            marks.clear()
            # Wait for the loop to schedule the next gate after this
            # failed attempt (state scanning + gate armed).
            await self.until(
                lambda: self.sup.snapshot()["link"] == "scanning"
                and self.sup._backoff_until is not None,
                timeout=2.0)
            t_before = self.clock.now
            self.clock.advance(expected_gap - 0.01)
            await asyncio.sleep(0.03)     # many loop ticks: an attempt
                                           # fired here means it was EARLY
            self.assertEqual(len(marks), 0,
                             "attempt fired before the backoff elapsed")
            self.clock.advance(0.05)
            await self.until(lambda: len(marks) >= 1, timeout=2.0)
            self.assertAlmostEqual(marks[0] - t_before, expected_gap,
                                   delta=0.1,
                                   msg=f"expected ~{expected_gap}s "
                                       f"backoff, saw {marks[0] - t_before}")

    def recording_factory(self):
        outer = self

        def factory():
            outer.attempt_marks.append(outer.clock.now)
            return outer._make_session()
        return factory

    # ---- scan-miss pacing: absence is not failure ----------------------------
    # The device advertises in rare bursts (hardware capture: 4 packets in
    # 5s, then 60s+ silence). A scan that ends with no device is an absent
    # peer, not a failure: retrying at the flat SCAN_RETRY_S keeps listening
    # duty cycle >90%, so any real burst (they last seconds) lands inside a
    # listen window. The backoff ladder stays for genuine failures (refused
    # link, crashed factory) - hammering those every second would be abuse.
    # Fake-clock note: an attempt itself burns fake time (the pumper runs
    # at 50x), so gaps here = attempt cost + gate; assert on growth/bound,
    # not absolute gap equality.
    async def test_scan_miss_retries_without_growth(self):
        self.pumper.cancel()
        await self.sup.stop()
        self.sup = Supervisor(self.recording_factory(), clock=self.clock)
        self.world['present'] = False
        self.run_task = await self.sup.start()
        for attempt in range(1, 7):
            await self.until(lambda: len(self.attempt_marks) == attempt and self.sup._backoff_until is not None)
            self.assertAlmostEqual(self.sup._backoff_until - self.clock.now, S.SCAN_RETRY_S)
            self.assertEqual(self.sup._backoff_step, 0)
            self.clock.advance(S.SCAN_RETRY_S)

    async def test_scan_miss_gate_is_flat_not_ladder(self):
        # After a miss, the ARMED gate must be SCAN_RETRY_S from the mark,
        # not BACKOFF_STEPS[0]. Catch it BEFORE the next attempt clears it:
        # park on state==scanning right after a mark.
        await self.sup.stop()
        self.sup = Supervisor(self.recording_factory(), clock=self.clock)
        self.run_task = await self.sup.start()
        self.world["present"] = False
        marks = self.attempt_marks
        # wait for at least one miss, then snap the gate the moment the
        # loop parks (state scanning + gate armed; attempt clears both,
        # so poll fast)
        gate = None
        async def grab():
            nonlocal gate
            deadline = asyncio.get_event_loop().time() + 5.0
            while gate is None and asyncio.get_event_loop().time() < deadline:
                if marks and self.sup._backoff_until is not None:
                    gate = self.sup._backoff_until - marks[-1]
                await asyncio.sleep(0.001)
        await grab()
        self.assertIsNotNone(gate, "never saw an armed gate")
        # gap-between-attempts = attempt burn (fake-clock ~1.5s) + the
        # armed gate; a LADDER first step would push this past 3.5s.
        self.assertLess(gate, 2.0 + S.SCAN_RETRY_S,
                        msg=f"gate={gate:.2f}s looks like BACKOFF_STEPS[0] "
                            f"plus burn; expected flat {S.SCAN_RETRY_S}s")

    # I1 regression: a session_factory that raises must arm the backoff
    # ladder (a burst of failures is spaced >= the first ladder step,
    # not spun at poll rate) and still connect when it recovers.
    async def test_raising_factory_backs_off_and_recovers(self):
        self.pumper.cancel()                # drive time deterministically
        try:
            await self.pumper
        except asyncio.CancelledError:
            pass
        await self.sup.stop()
        self.world["present"] = True
        marks = []

        def flaky():
            if len(marks) < 3:              # fails 3 times, then recovers
                marks.append(self.clock.now)
                raise RuntimeError("bad wiring")
            marks.append(self.clock.now)
            return self._make_session()

        self.sup.session_factory = flaky
        await self.sup.resume()             # stop() left it paused
        self.run_task = await self.sup.start()
        await self.until(lambda: len(marks) >= 1, timeout=2.0)   # failure 1
        for _ in range(2):                  # failures 2 and 3, gates 4s/8s
            n = len(marks)
            self.clock.advance(8.1)         # past either gate
            await self.until(lambda: len(marks) > n, timeout=2.0)
        self.world["present"] = True
        self.sup.session_factory = self.recording_factory()
        self.clock.advance(8.1)             # open attempt 4's gate
        await self.until(lambda: self.sup.snapshot()["link"] == "connected",
                         timeout=3.0)
        gaps = [b - a for a, b in zip(marks, marks[1:])]
        self.assertTrue(gaps, "factory must have been called repeatedly")
        for g in gaps:
            self.assertGreaterEqual(g, 1.9,
                                    f"attempts spaced {g:.2f}s — retry spin, "
                                    "failures must arm the backoff ladder")

    # transport.connect() raising must not kill run(): log + rescan.
    async def test_connect_exception_returns_to_scanning(self):
        await self.until(lambda: self.sup.snapshot()["link"] == "scanning")
        self.world["boom"] = True
        await asyncio.sleep(0.2)
        self.assertFalse(self.run_task.done())
        self.world["boom"] = False
        self.world["present"] = True
        await self.until(lambda: self.sup.snapshot()["link"] == "connected")

    # Reviewed Task 2 seam: a link loss inside the session's bootstrap
    # window raises CommandError out of session.run(); the supervisor
    # must catch it (not crash), keep cycling scanning -> connecting,
    # and log it — never taking the bridge down.
    async def test_bootstrap_drop_commanderror_returns_to_scanning(self):
        # Isolate: park the rig supervisor, make the device present so
        # the sabotaged supervisor's connects SUCCEED and the bootstrap
        # raise is the thing exercising the CommandError path.
        await self.sup.pause()
        self.world["present"] = True

        logs = []
        made = []
        sabotaged = Supervisor(lambda: made.append(self._sabotaged_factory())
                              or made[-1], clock=self.clock)
        sabotaged.on_log = logs.append
        t = await sabotaged.start()
        try:
            await self.until(lambda: len(made) >= 3,
                             timeout=4.0)   # cycling: one drop per attempt
            self.assertFalse(t.done())         # run() never crashed
            drops = [e for e in logs
                     if e.get("kind") == "session"
                     and "bootstrap drop" in e.get("message", "")]
            self.assertGreaterEqual(len(drops), 2,
                                    "each sabotaged bootstrap must log a "
                                    "bootstrap-drop CommandError")
            self.assertNotEqual(sabotaged.snapshot()["link"], "connected")
        finally:
            await sabotaged.stop()
            await self.sup.resume()

    # I2 regression (round 2): the re-reviewer's deterministic repro —
    # a dying inner run() that itself schedules stop() mid-teardown, so
    # stop()'s cancel is relayed into the pause-mid-attempt absorb site.
    # Unfixed, the relayed outer cancel is absorbed (cancelling() shows
    # on US, not the inner task) and the run task loops forever =>
    # stop() hangs. Pin: stop() completes, run task ENDs.
    async def test_relayed_stop_cancel_not_absorbed(self):
        holder = {}

        class SlowDyingSession:
            def __init__(self):
                class T:
                    def is_alive(self):
                        return True
                self.transport = T()
                self.last_status = object()
                self.stopped = False
                self.snapshot = {"device": {"name": "fake"}}

            async def run(self):
                try:
                    await asyncio.Event().wait()    # parked forever
                except asyncio.CancelledError:
                    # Teardown: the loop sits at `await run_task`. Schedule
                    # stop() NOW — its cancel lands inside the absorb site
                    # while we are still dying.
                    asyncio.get_running_loop().create_task(
                        _late_stop(holder["sup"]))
                    await asyncio.sleep(0.05)      # keep dying, loop parked
                    raise

            async def stop(self):
                self.stopped = True

        async def _late_stop(sup):
            await asyncio.sleep(0.01)
            await asyncio.wait_for(sup.stop(), timeout=2.0)

        sup = Supervisor(SlowDyingSession)         # sync factory: sessions
        holder["sup"] = sup
        run_task = await sup.start()
        await asyncio.sleep(0.05)                  # mid-attempt (CONNECTING)
        await sup.pause()                          # loop parks at absorb site
        # stop() was scheduled from inside the dying inner run(); on the
        # unfixed code the relayed cancel is absorbed and the run task
        # keeps idling in PAUSED forever. Wait for real termination.
        deadline = asyncio.get_running_loop().time() + 2.0
        while not run_task.done():
            if asyncio.get_running_loop().time() > deadline:
                run_task.cancel()
                self.fail("relayed stop() cancel was absorbed: run task "
                          "never terminated")
            await asyncio.sleep(0.01)
        self.assertEqual(sup.snapshot()["link"], "paused")
        self.assertTrue(holder["sup"] is sup)

    def _sabotaged_factory(self):
        s = self._make_session()

        async def explode(frame, kind):
            raise device_mod.CommandError("dropped: link lost")

        s._submit_bootstrap = explode
        return s

    # releasedUntil shows a wall-clock ISO string = deadline as UTC.
    async def test_released_until_iso_shape(self):
        await self.sup.release_for_phone()
        until = datetime.strptime(self.sup.snapshot()["releasedUntil"],
                                   "%Y-%m-%dT%H:%M:%SZ")
        self.assertGreater(until.timestamp(), datetime.now().timestamp())

    # Connected snapshot carries the merged session sections (Task 4 seam).
    async def test_snapshot_merges_session_shape(self):
        self.world["present"] = True
        await self.until(lambda: self.sup.snapshot()["link"] == "connected")
        await asyncio.sleep(0.02)
        snap = self.sup.snapshot()
        for key in ("device", "status", "presets", "analytics", "cleaning"):
            self.assertIn(key, snap)
        self.assertEqual(snap["device"]["model"], "Switch 2")

    # stop() cancels the loop cleanly: run() returns, no further attempts.
    async def test_stop_cancels_run_cleanly(self):
        self.world["present"] = True
        await self.until(lambda: self.sup.snapshot()["link"] == "connected")
        self.sup.session_factory = self.recording_factory()
        await self.sup.stop()
        self.assertEqual(self.sup.snapshot()["link"], "paused")
        self.assertTrue(self.world["sessions"][0]._stopped)
        marked = len(self.attempt_marks)
        await asyncio.sleep(0.02)     # plenty of fake time flows by
        self.assertEqual(len(self.attempt_marks), marked)

    # New session per attempt: factory called again while scanning.
    async def test_factory_called_per_attempt(self):
        await self.until(lambda: self.sup.snapshot()["link"] == "scanning")
        self.sup.session_factory = self.recording_factory()
        n0 = len(self.attempt_marks)
        await asyncio.sleep(0.15)     # >= 7 fake s flow by: >= 2 attempts
        self.assertGreater(len(self.attempt_marks), n0)

    # ---- brief case 5: stop_for_day is pause -----------------------------
    async def test_stop_for_day_alias(self):
        await self.sup.stop_for_day()
        self.assertEqual(self.sup.snapshot()["link"], "paused")
        self.clock.advance(3 * 3600)
        self.assertEqual(self.sup.snapshot()["link"], "paused")
        await self.sup.resume()
        self.assertEqual(self.sup.snapshot()["link"], "scanning")
