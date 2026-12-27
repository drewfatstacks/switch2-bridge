"""DeviceSession + SimTransport tests: 250 ms write queue, snapshot, link loss.

Ports the brief's six mandated cases (test names verbatim) plus the
CommandError contract from the Interfaces block.
"""

import asyncio
import unittest

from bridge import protocol
from bridge.device import CommandError, DeviceSession
from bridge.transport import SimTransport


class RecordingTransport(SimTransport):
    """SimTransport that timestamps every host write that reaches the link."""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.wrote_at = []          # [(loop.time(), frame bytes)]

    async def write(self, data):
        self.wrote_at.append((asyncio.get_running_loop().time(), bytes(data)))
        await super().write(data)


async def _until(predicate, timeout=2.0):
    """Poll `predicate` every 10 ms until true (deterministic test timing)."""
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while not predicate():
        if loop.time() > deadline:
            raise AssertionError("condition never became true")
        await asyncio.sleep(0.01)


class SessionTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.changes, self.logs = [], []
        self.sim = RecordingTransport()
        self.session = DeviceSession(
            self.sim, on_change=self.changes.append, on_log=self.logs.append)
        self.run_task = asyncio.create_task(self.session.run())
        await asyncio.sleep(0.3)      # connected, burst dump applied, first A9 seen

    async def asyncTearDown(self):
        await self.session.stop()
        self.run_task.cancel()
        try:
            await self.run_task
        except asyncio.CancelledError:
            pass

    def tx_kinds(self):
        return [e["kind"] for e in self.logs if e["dir"] == "tx"]


class TestConnectAndCommands(SessionTest):
    async def test_connect_dump_and_snapshot(self):
        snap = self.session.snapshot
        self.assertEqual(snap["device"]["name"], "Switch 2 Demo")
        self.assertEqual(snap["analytics"]["totalHeatingCycles"], 12)
        self.assertEqual(snap["presets"]["5"]["tempF"], 540)
        self.assertEqual(snap["status"]["battery"], 43)
        self.assertEqual(snap["device"]["serial"], "00000001")
        self.assertEqual(snap["device"]["model"], "Switch 2")
        self.assertEqual(snap["cleaning"], {"active": False, "secondsLeft": 0})
        self.assertIn("clock_sync", self.tx_kinds())
        self.assertIn("request_dump", self.tx_kinds())
        changed = any(c is snap or c == snap for c in self.changes)
        self.assertTrue(changed, "on_change must fire after snapshot mutation")

    async def test_firmware_in_device_snapshot(self):
        # The transport carries a DIS firmware string (BleakTransport reads
        # 0x2A26 at connect; SimTransport reports "sim"); run() folds it
        # into snapshot["device"]["firmware"] and on_change carries it.
        await _until(lambda: self.session.snapshot["device"].get("firmware"))
        self.assertEqual(self.session.snapshot["device"]["firmware"], "sim")
        self.assertTrue(any(c["device"].get("firmware") for c in self.changes),
                        "on_change must carry the firmware string")

    async def test_start_heat_writes_echoed_b9(self):
        # The write must equal protocol.encode_settings(last A9, heating True) —
        # every other field echoed from the last status frame.
        last_a9 = None
        for e in self.logs:
            if e["dir"] == "rx" and e["kind"] == "status":
                last_a9 = e["hex"]
        self.assertIsNotNone(last_a9, "sim must stream A9 status frames")
        expected = protocol.encode_settings(
            protocol.decode_frame(bytes.fromhex(last_a9)), {"heating": True})
        await self.session.start_heat()
        await asyncio.sleep(0.35)     # drain writes it after the write gap
        heats = [e for e in self.logs if e["dir"] == "tx" and e["kind"] == "start_heat"]
        self.assertEqual(len(heats), 1)
        self.assertEqual(bytes.fromhex(heats[0]["hex"]), expected)

    async def test_rapid_commands_serialize(self):
        # Three rapid writes serialize; each pair >= 250 ms apart; no raise;
        # final snapshot reflects the last write (heating True).
        await asyncio.gather(self.session.start_heat(),
                             self.session.stop_heat(),
                             self.session.start_heat())
        kinds = self.tx_kinds()
        self.assertEqual(kinds[-3:], ["start_heat", "stop_heat", "start_heat"])
        self.assertGreaterEqual(len(self.sim.wrote_at), 5)   # + clock + dump
        await asyncio.sleep(0.9)       # let the queue drain fully
        self.assertTrue(self.session.snapshot["status"]["heating"] is True)
        for (t1, f1), (t2, f2) in zip(self.sim.wrote_at, self.sim.wrote_at[1:]):
            self.assertGreaterEqual(t2 - t1, 0.25)

    async def test_cancelled_queued_command_is_never_sent(self):
        await self.session.set_setting({'brightness': 10})
        pending = asyncio.create_task(self.session.start_heat())
        await asyncio.sleep(0.03)
        pending.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await pending
        await self.session.set_setting({'brightness': 20})
        self.assertNotIn('start_heat', self.tx_kinds())
        self.assertEqual(self.session.last_status['brightness'], 20)
        self.assertFalse(self.session.last_status['heating'])

    async def test_write_gap_enforced(self):
        await asyncio.gather(self.session.start_heat(),
                             self.session.set_setting({"brightness": 42}),
                             self.session.set_preset_temp(3, 480))
        await asyncio.sleep(0.9)
        stamps = [t for t, _ in self.sim.wrote_at]
        self.assertGreaterEqual(len(stamps), 5)   # clock + dump + 3 commands
        deltas = [b - a for a, b in zip(stamps, stamps[1:])]
        for d in deltas:
            self.assertGreaterEqual(d, 0.25)
        snap = self.session.snapshot
        self.assertEqual(snap["status"]["brightness"], 42)
        self.assertTrue(snap['status']['heating'])
        self.assertEqual(snap["presets"]["3"]["tempF"], 480)

    async def test_cleaning_roundtrip(self):
        await self.session.clean_start()
        await asyncio.sleep(0.05)
        self.assertTrue(self.session.snapshot["cleaning"]["active"] is True)
        self.assertEqual(self.session.snapshot["cleaning"]["secondsLeft"], 37)
        self.assertEqual(self.session.snapshot["status"]["heating"], True)
        await self.session.clean_stop()
        await asyncio.sleep(0.05)
        self.assertTrue(self.session.snapshot["cleaning"]["active"] is False)
        self.assertEqual(self.session.snapshot["status"]["heating"], False)

    async def test_rename_and_custom_color_reflect_in_snapshot(self):
        await self.session.rename("Test Name")
        await asyncio.sleep(0.6)       # two spaced writes
        self.assertEqual(self.session.snapshot["device"]["name"], "Test Name")
        await self.session.set_custom_color(2, 10, 20, 30)
        await asyncio.sleep(0.3)
        self.assertEqual(self.session.snapshot["customColors"]["2"],
                         {"r": 10, "g": 20, "b": 30})

    async def test_set_hold_time_and_profile_enqueue_right_frames(self):
        """Final-review M3: the experimental write ops must reach the wire
        with the exact encoder bytes (the sim stays silent on B7/B5 —
        faithfully mirroring 'fw V2.0.0 may ignore' — so the tx frames are
        the proof, exactly like the encoders' byte-verified tests)."""
        await self.session.set_hold_time(2, 45)
        await asyncio.sleep(0.35)     # drain after the 250 ms gap
        await self.session.set_heating_profile(2, 0xB1)
        await asyncio.sleep(0.35)
        kinds = self.tx_kinds()
        self.assertIn("set_hold_time", kinds)
        self.assertIn("set_heating_profile", kinds)
        hold = [e for e in self.logs
                if e["dir"] == "tx" and e["kind"] == "set_hold_time"]
        prof = [e for e in self.logs
                if e["dir"] == "tx" and e["kind"] == "set_heating_profile"]
        self.assertEqual(len(hold), 1)
        self.assertEqual(len(prof), 1)
        # byte-exact against the encoders (already pinned in test_protocol)
        self.assertEqual(bytes.fromhex(hold[0]["hex"]),
                         protocol.encode_set_hold_time(2, 45))
        self.assertEqual(bytes.fromhex(prof[0]["hex"]),
                         protocol.encode_set_heating_profile(2, 0xB1))
        # and they actually hit the link (RecordingTransport saw them too)
        self.assertTrue(any(f[0] == 0xB7 for _, f in self.sim.wrote_at))
        self.assertTrue(any(f[0] == 0xB5 for _, f in self.sim.wrote_at))

    async def test_hold_profile_out_of_range_raise_without_writing(self):
        """Range violations must raise BEFORE anything touches the queue:
        the encoder's ProtocolError propagates, no tx lands."""
        n_tx = len(self.sim.wrote_at)
        with self.assertRaises(protocol.ProtocolError):
            await self.session.set_hold_time(2, 91)     # holdS limit: 10..90
        with self.assertRaises(protocol.ProtocolError):
            await self.session.set_heating_profile(2, 0x42)   # unknown code
        await asyncio.sleep(0.3)
        self.assertEqual(len(self.sim.wrote_at), n_tx)
        self.assertNotIn("set_hold_time", self.tx_kinds())
        self.assertNotIn("set_heating_profile", self.tx_kinds())


class TestFailureModes(SessionTest):
    async def test_link_lost_clears_queue(self):
        # Cut the power MID-DRAIN: fire commands, wait until the first is
        # written and the writer is mid-pace on the second, then cut. The
        # gather must settle within the timeout (no orphans) — the commands
        # that never reached the link raise CommandError, and the whole
        # queue settles in one shot, never 250 ms per queued item.
        cmds = [asyncio.create_task(self.session.start_heat()),
                asyncio.create_task(self.session.stop_heat()),
                asyncio.create_task(self.session.set_setting({"brightness": 42}))]
        await _until(lambda: any(f[0] == 0xB9 for _, f in self.sim.wrote_at))
        await asyncio.sleep(0.05)     # write 1's future has settled; writer
        self.sim.simulate_power_off()  # is now mid-pace on write 2
        results = await asyncio.wait_for(
            asyncio.gather(*cmds, return_exceptions=True), timeout=1.0)
        self.assertTrue(all(r is None
                            or (isinstance(r, CommandError) and "dropped" in str(r))
                            for r in results), results)
        self.assertEqual([isinstance(r, CommandError) for r in results].count(True),
                         2)          # exactly the two unwritten commands
        await asyncio.wait_for(self.run_task, timeout=1.0)    # run() exited
        self.assertFalse(self.session.transport.is_alive())
        n_logs, n_changes = len(self.logs), len(self.changes)
        await asyncio.wait_for(self.session.stop(), timeout=1.0)   # idempotent
        await self.session.stop()
        await asyncio.sleep(0.3)
        self.assertEqual(len(self.logs), n_logs)
        self.assertEqual(len(self.changes), n_changes)

    async def test_commands_raise_without_status_or_after_link_lost(self):
        # Fresh session: no A9 seen yet, link never connected.
        session = DeviceSession(SimTransport())
        with self.assertRaises(CommandError):
            await session.start_heat()
        with self.assertRaises(CommandError):
            await session.clean_start()
        # After a drop: link dead raises CommandError.
        self.sim.simulate_power_off()
        await asyncio.sleep(0.02)
        with self.assertRaises(CommandError):
            await session.start_heat()

    async def test_power_cut_mid_drain_settles_all_futures(self):
        # Regression (C1/I2): a future mid-pace AND one still queued when
        # the link dies. Both settle (rise as CommandError) with NO hang and
        # NO 250 ms-per-item crawl — the drain is one pass, not paced.
        task = asyncio.gather(
            self.session.start_heat(),
            self.session.set_setting({"brightness": 10}),
            self.session.set_setting({"brightness": 20}),
            return_exceptions=True)
        await _until(lambda: any(f[0] == 0xB9
                                 for _, f in self.sim.wrote_at))
        await asyncio.sleep(0.05)     # write 1 settled; writer mid-pace
        self.sim.simulate_power_off()
        results = await asyncio.wait_for(task, timeout=1.0)
        raised = [r for r in results if isinstance(r, CommandError)]
        self.assertEqual(len(raised), 2, results)   # unwritten ones raised
        self.assertIn("dropped: link lost", str(raised[0]))

    async def test_run_after_stop_returns_immediately(self):
        # Regression (C2): run() on a stopped session must not reconnect,
        # not re-fire callbacks, and not hang — transport stays dead.
        await self.session.stop()
        n_logs, n_changes = len(self.logs), len(self.changes)
        await asyncio.wait_for(self.session.run(), timeout=1.0)
        self.assertFalse(self.sim.is_alive())
        await asyncio.sleep(0.3)
        self.assertEqual(len(self.logs), n_logs)
        self.assertEqual(len(self.changes), n_changes)

    async def test_stop_ends_callbacks(self):
        # Brief's cleanup shape: stop() then cancel; nothing else hangs.
        n_logs, n_changes = len(self.logs), len(self.changes)
        await self.session.stop()
        await asyncio.sleep(0.3)
        self.assertEqual(len(self.logs), n_logs)
        self.assertEqual(len(self.changes), n_changes)


class TestBootstrapWindowLifecycle(unittest.IsolatedAsyncioTestCase):
    """Carried Task-3 review finding: run() must own its writer everywhere.

    The writer is created before the bootstrap writes (clock_sync +
    REQUEST_DUMP), which can raise (link loss -> CommandError, a raising
    on_log sink, stop() racing in) while the writer sits parked on the
    outbox with nothing to wake it. run()'s finally must cover the whole
    writer lifetime, not just the _link_lost.wait() tail.
    """

    def _make(self):
        self.sim = SimTransport()
        self.session = DeviceSession(self.sim)

    async def asyncTearDown(self):
        # Every test here must be able to dispose cleanly.
        await self.session.stop()
        self.assertFalse(self.sim.is_alive())

    async def test_bootstrap_raise_cancels_writer(self):
        # RED driver: a raise landing between writer creation and the
        # protected region. The sink exploding on the first tx log is
        # deterministic: connect's rx logs are already applied (kinds
        # 'status', 'clock', ... never 'clock_sync'), then _submit_bootstrap
        # logs tx 'clock_sync' with the writer already created.
        def exploding_sink(entry):
            if entry.get("kind") == "clock_sync":
                raise RuntimeError("log sink blew up")
        self._make()
        self.session.on_log = exploding_sink
        run_task = asyncio.create_task(self.session.run())
        with self.assertRaises(RuntimeError):
            await asyncio.wait_for(run_task, timeout=1.0)
        # The writer must not survive run(): fixed code cancels it in the
        # finally before the raise escapes (unfixed leaves it parked on
        # outbox.get() forever -- self._writer still references it).
        self.assertIsNone(self.session._writer)
        # And the session still disposes cleanly afterwards.
        await asyncio.wait_for(self.session.stop(), timeout=1.0)

    async def test_stop_during_bootstrap_leaves_no_writer(self):
        # stop() landing mid-bootstrap: dispose is clean, no writer task
        # left alive, run() exits, nothing later re-creates the writer.
        self._make()
        reached = asyncio.Event()

        async def parked_bootstrap(frame, kind):
            reached.set()
            await asyncio.Event().wait()      # never returns

        self.session._submit_bootstrap = parked_bootstrap
        run_task = asyncio.create_task(self.session.run())
        await asyncio.wait_for(reached.wait(), timeout=1.0)
        writer = self.session._writer
        self.assertIsNotNone(writer)          # mid-bootstrap: writer exists
        await asyncio.wait_for(self.session.stop(), timeout=1.0)
        run_task.cancel()                     # parked past the latch; release
        try:
            await run_task
        except asyncio.CancelledError:
            pass
        self.assertTrue(writer.done() or writer.cancelled(),
                        "writer task must be dead after stop()")
        self.assertIsNone(self.session._writer)
        self.assertTrue(self.session._stopped)


if __name__ == "__main__":
    unittest.main()
