"""Supervisor: always-on owner of the Switch 2 link.

One `run()` task drives the five-state lifecycle — snapshot exposes
exactly `scanning`, `connecting`, `connected`, `released`, `paused` in
`["link"]` (Task 4's JSON depends on those strings verbatim).

Semantics carried from the spec:

- Auto-connect: while ACTIVE the loop attempts a connect; failed
  attempts (device off — `transport.connect()` returns False) back off
  2s -> 4s -> 8s -> capped at 15s, so a device powering on mid-backoff
  is found within ~15s worst case. Backoff resets after any attempt
  that reached the device (got frames).
- Link loss: `DeviceSession.run()` returns when the transport fires
  `on_link_lost` — or raises `CommandError` if the loss lands inside
  the ~0.5s bootstrap window (reviewed Task 2 seam). Either way the
  supervisor stops (disposes) the dead session and builds a FRESH one
  from `session_factory` for the next attempt; a stopped session is
  never reused. Any other exception is logged and the loop returns to
  scanning — the device link must never take the bridge down.
- Release for phone: drop the link, auto-resume after
  `RELEASE_MINUTES` (30) measured on the INJECTED clock — tests jump
  the clock, never really sleep.
- Pause / stop-for-day: sticky; no clock lifts it, only `resume()`
  (or a process restart). `stop_for_day` is an alias of `pause`.
- `stop()` cancels the run task cleanly and disposes the session.

`snapshot()` merges `link` + `releasedUntil` with the live session
snapshot sections (Task 4 freezes the exact combined JSON).
"""

import asyncio
from collections.abc import Callable
from datetime import datetime, timedelta, timezone
import time

from .device import CommandError, DeviceSession

RELEASE_MINUTES = 30

# Failed-connect backoff (device off), seconds, per the spec.
BACKOFF_STEPS = (2.0, 4.0, 8.0)
BACKOFF_CAP = 15.0
# Scan-MISS retry: the scan window closed without hearing the device.
# Hardware capture (2026-11-24): the Switch advertises in rare bursts
# (~4 packets in 5s separated by 60s+ silence). Absence is not failure:
# retry flat so the radio listens >90% of the time and any real burst
# lands inside a window. The ladder above stays for genuine failures
# (refused link, crashed factory) - those must not be hammered.
SCAN_RETRY_S = 0.15
FIRST_STATUS_TIMEOUT_S = 8.0
STARTUP_LIMIT_S = 45.0
POLL_S = 0.02             # connected-state supervision tick (real time)
IDLE_S = 0.1              # paused/released poll cadence (real time)
STOP_WAIT_S = 2.0          # stop()'s bound on the run task finishing

SCANNING = "scanning"
CONNECTING = "connecting"
CONNECTED = "connected"
RELEASED = "released"
PAUSED = "paused"
MISS = "miss"                 # _attempt_connection sentinel: scan heard nothing


class Supervisor:
    """Owns exactly one DeviceSession at a time, plus its lifecycle."""

    def __init__(self, session_factory: Callable[[], DeviceSession],
                 clock: Callable[[], float] = time.monotonic):
        self.session_factory = session_factory
        self.clock = clock
        self.on_log = None                      # optional diagnostic sink
        self.on_state = None                    # transition sink (old, new)
        self.state = SCANNING
        self.session: DeviceSession | None = None
        self.released_until = None               # deadline, clock() space
        self.released_until_iso = None          # wall-clock display string
        self._task: asyncio.Task | None = None
        self._backoff_until = None               # next-attempt gate, clock()
        self._backoff_step = 0
        self._scan_started = None

    def set_state(self, new):
        """Route every state write through one place, firing on_state.

        The server subscribes on_state to mark the snapshot dirty so link
        transitions (e.g. connected -> scanning on device power-off) reach
        WS clients immediately instead of waiting for the next device frame.
        """
        old = self.state
        if new == old:
            return                               # no transition, no ping
        self.state = new
        if new in (PAUSED, RELEASED):
            self._scan_started = None
        if self.on_state is not None:
            try:
                self.on_state(old, new)
            except Exception as e:               # a sink must never kill the loop
                self._log("error", f"on_state sink failed: {e}")

    # ---- control surface (Task 4 /api/service) ---------------------------

    async def pause(self):
        """Sticky: drop any link and stop scanning until resume()."""
        self.set_state(PAUSED)
        self.released_until = None
        self.released_until_iso = None
        await self._dispose_session()

    stop_for_day = pause                        # the alias the UI calls

    async def resume(self):
        """Return to ACTIVE from pause or released."""
        if self.state not in (PAUSED, RELEASED):
            return
        self.released_until = None
        self.released_until_iso = None
        self._backoff_until = None               # prompt reconnect on resume
        self._backoff_step = 0
        if self.state != SCANNING:
            self.set_state(SCANNING)

    async def release_for_phone(self):
        """Drop the link now; auto-resume after RELEASE_MINUTES."""
        self.released_until = self.clock() + RELEASE_MINUTES * 60
        now_utc = datetime.now(timezone.utc)
        self.released_until_iso = (now_utc + timedelta(
            minutes=RELEASE_MINUTES)).strftime("%Y-%m-%dT%H:%M:%SZ")
        self.set_state(RELEASED)
        await self._dispose_session()

    # ---- diagnostics -------------------------------------------------------

    def snapshot(self) -> dict:
        out = {"link": self.state, "releasedUntil": None}
        if self.state == RELEASED:
            out["releasedUntil"] = self.released_until_iso
        if self.session is not None:
            out.update(self.session.snapshot)
        return out

    def _log(self, kind: str, message: str):
        if not self.on_log:
            return
        try:
            self.on_log({"dir": "sys", "kind": kind, "message": message})
        except Exception:
            pass                # a raising sink must not kill the run loop

    # ---- lifecycle ---------------------------------------------------------

    async def start(self) -> asyncio.Task:
        """Start the run loop; returns its task (callers may supervise)."""
        if self._task is None or self._task.done():
            self._task = asyncio.get_running_loop().create_task(self.run())
        return self._task

    async def stop(self):
        """Cancel the run loop and dispose the session. Idempotent.

        The run task is awaited with a bound: even a future absorb-mode
        defect in the loop could never wedge stop() (and its callers)
        permanently. On the rare bound expiry the task is re-cancelled
        and abandoned (it is self-terminating by design); the session is
        still disposed and the state settles to paused either way.
        """
        task, self._task = self._task, None
        if task is not None:
            task.cancel()
            try:
                await asyncio.wait_for(asyncio.shield(task),
                                       timeout=STOP_WAIT_S)
            except asyncio.TimeoutError:
                task.cancel()                 # one more push, then abandon
                self._log("error", "run loop did not stop in time")
            except asyncio.CancelledError:
                pass
        await self._dispose_session()
        if self.state != PAUSED:
            self.set_state(PAUSED)              # stopped reads as paused

    async def _dispose_session(self):
        session, self.session = self.session, None
        if session is not None:
            try:
                await session.stop()
            except Exception as e:               # teardown must not raise
                self._log("error", f"session stop failed: {e}")

    async def run(self):
        """Scan -> connect -> supervise, forever (until cancelled)."""
        while True:
            if self.state == PAUSED:
                await asyncio.sleep(IDLE_S)
                continue
            if self.state == RELEASED:
                if self.released_until is not None \
                        and self.clock() >= self.released_until:
                    self.set_state(SCANNING)    # auto-resume fires
                    self.released_until = None
                    self.released_until_iso = None
                    self._backoff_until = None  # fresh scan pass
                    self._backoff_step = 0
                else:
                    await asyncio.sleep(IDLE_S)
                    continue
            if self._backoff_until is not None \
                    and self.clock() < self._backoff_until:
                await asyncio.sleep(POLL_S)      # yield; clock keeps flowing
                continue
            try:
                reached_device = await self._attempt_connection()
            except asyncio.CancelledError:
                raise
            except Exception as e:              # never take the bridge down
                self._log("error", f"attempt crashed: {e}")
                await asyncio.sleep(POLL_S)
                continue
            if reached_device is None:           # pause/release interrupted
                continue
            if self.state in (PAUSED, RELEASED):
                continue            # control surface owns the loop; punt
            if reached_device is MISS:
                # Scan window closed without hearing the device: absent
                # peer, not a failure - flat retry keeps the listening
                # duty cycle >90% so any real advertising burst (they are
                # seconds long, >=60s apart on this hardware) lands in a
                # window. The backoff ladder stays for genuine failures.
                self._backoff_until = self.clock() + SCAN_RETRY_S
                self.set_state(SCANNING)
                continue
            if reached_device:
                self._backoff_until = None      # success resets the ladder
                self._backoff_step = 0
            else:
                wait = BACKOFF_STEPS[self._backoff_step] \
                    if self._backoff_step < len(BACKOFF_STEPS) else BACKOFF_CAP
                self._backoff_step += 1
                self._backoff_until = self.clock() + wait
                self.set_state(SCANNING)         # idle under the new gate

    # One connect attempt: build a fresh session, supervise until link loss.
    # Returns True if the device was reached, False if the attempt genuinely
    # failed (factory crash, connect refused, radio blew up - ladders apply),
    # None if pause()/release()/stop() took the session away mid-attempt,
    # "miss" if the scan window closed without hearing the device at all
    # (absence: flat SCAN_RETRY_S, not the backoff ladder).
    async def _attempt_connection(self):
        self._backoff_until = None               # gate owned by the attempt
        if self._scan_started is None:
            self._scan_started = time.monotonic()
        detected = None
        linked = None
        session = None
        try:
            session = self.session_factory()
            self.session = session
            run_task = asyncio.get_running_loop().create_task(session.run())
        except Exception as e:                   # factory/wiring blew up
            self._log("error", f"session factory failed: {e}")
            await self._dispose_session()         # session may be half-built
            if self.state not in (PAUSED, RELEASED):
                self.set_state(SCANNING)
            return False                         # standard ladder arms
        try:
            while not run_task.done():
                if self.state in (PAUSED, RELEASED):
                    # Control surface won: cancel + dispose, keep state.
                    run_task.cancel()
                    try:
                        await run_task
                    except asyncio.CancelledError:
                        # Two ways to reach CE here: the inner task dying
                        # of OUR cancel (cancelling() == 0 on this outer
                        # task) — absorb; or stop()'s cancel relayed
                        # through the still-dying inner task
                        # (cancelling() >= 1) — must propagate, else
                        # stop() awaits a task that never ends.
                        if asyncio.current_task().cancelling() > 0:
                            await self._dispose_session()
                            raise
                        asyncio.current_task().uncancel()   # returns int, not awaitable
                    except Exception:
                        pass
                    await self._dispose_session()
                    return None
                if self.state == SCANNING and not getattr(session.transport, 'discovering', False):
                    detected = time.monotonic()
                    elapsed = detected - (self._scan_started or detected)
                    self._log('discovery', f'Device found after {elapsed:.2f}s in scan mode')
                    self._scan_started = None
                    self.set_state(CONNECTING)
                if self.state == CONNECTING and session.transport.is_alive():
                    now = time.monotonic()
                    if linked is None:
                        linked = now
                    if session.last_status is not None:
                        self._log('ready', f'Bluetooth {linked - detected:.2f}s, first status {now - linked:.2f}s')
                        self.set_state(CONNECTED)
                    elif (now - linked >= STARTUP_LIMIT_S or
                          (session.startup_progress_at is not None and
                           now - session.startup_progress_at >= FIRST_STATUS_TIMEOUT_S)):
                        phase = 'Bluetooth setup' if session.startup_progress_at is None else 'Device sync'
                        self._log('error', f'{phase} timed out after {now - linked:.2f}s without status; retrying')
                        run_task.cancel()
                        await asyncio.gather(run_task, return_exceptions=True)
                        await self._dispose_session()
                        return False
                await asyncio.sleep(POLL_S)
            # Normal return: transport fired on_link_lost (or never had it) —
            # or the CONTROL SURFACE disposed the session out from under us
            # (release/pause run on this same loop: _dispose_session stops
            # the session, run_task completes "normally", and this attempt
            # must NOT report a device result the run loop would act on).
            await run_task
            if self.state in (PAUSED, RELEASED):
                await self._dispose_session()
                return None                      # interrupted, not a result
            reached = session.last_status is not None
            if not reached:
                failure = getattr(session.transport, 'failure', None)
                await self._dispose_session()
                if failure:
                    self._log('error', failure)
                    return False
                return MISS                      # scan heard nothing: absence
        except asyncio.CancelledError:
            run_task.cancel()
            try:
                await run_task
            except asyncio.CancelledError:
                if asyncio.current_task().cancelling() > 0:
                    await self._dispose_session()
                    raise
                asyncio.current_task().uncancel()   # returns int, not awaitable
            except Exception:
                pass
            await self._dispose_session()
            raise
        except CommandError as e:
            # Reviewed Task 2 seam: a drop inside the bootstrap window
            # raises instead of hanging. Treat as just another link loss.
            self._log("session", f"bootstrap drop: {e}")
            reached = False
        except Exception as e:                  # radio blew up: log, rescan
            self._log("error", f"session attempt failed: {e}")
            reached = False
        await self._dispose_session()           # never reuse a session
        # A control-surface call that landed while run_task was finishing
        # owns the state (and disposed the session itself): leave it alone.
        if self.state not in (PAUSED, RELEASED):
            self.set_state(SCANNING)
        return reached
