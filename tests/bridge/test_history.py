import tempfile
import unittest
from pathlib import Path

from bridge.history import SessionHistory


def frame(heating, cleaning=False):
    return {"status": {"heating": heating, "preset": 2},
            "presets": {"2": {"tempF": 450, "tempC": 232}},
            "cleaning": {"active": cleaning}}


def reading(total, heating=False, serial='device'):
    return {**frame(heating), 'device': {'serial': serial}, 'analytics': {'totalHeatingCycles': total}}


class TestHistory(unittest.TestCase):
    def test_gap_survives_restart_without_creating_sessions(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / 'sessions.sqlite3'
            history = SessionHistory(path)
            history.observe(reading(1624), 1)
            self.assertEqual(history.report()['gaps'], [])
            history.disconnect(8)
            history.disconnect(9)
            history.close()
            reopened = SessionHistory(path)
            try:
                reopened.observe(reading(1627), 15)
                reopened.observe(reading(1627), 16)
                reopened.disconnect(17)
                reopened.observe(reading(1627), 18)
                report = reopened.report()
                self.assertEqual(report['sessions'], [])
                self.assertEqual(report['counter']['untracked'], 1627)
                self.assertEqual(report['gaps'], [{'earliest': 8000, 'latest': 15000, 'cycles': 3}])
            finally:
                reopened.close()

    def test_delayed_counter_deducts_already_tracked_starts(self):
        history = SessionHistory()
        self.addCleanup(history.close)
        history.observe(reading(1624), 1)
        history.observe(reading(1624, True), 2)
        history.observe(reading(1624), 3)
        history.disconnect(4)
        history.observe(reading(1624), 5)
        history.disconnect(6)
        history.observe(reading(1627), 7)
        history.observe(reading(1628, True), 8)
        report = history.report()
        self.assertEqual(len(report['sessions']), 2)
        self.assertEqual(report['counter']['untracked'], 1626)
        self.assertEqual(report['gaps'], [{'earliest': 6000, 'latest': 7000, 'cycles': 2}])

    def test_existing_history_late_serial_reset_and_device_change(self):
        history = SessionHistory()
        self.addCleanup(history.close)
        history.observe(frame(False), 1)
        history.observe(frame(True), 2)
        history.observe(reading(1624, serial=None), 3)
        self.assertIsNone(history.report()['counter'])
        history.observe(reading(1624), 4)
        self.assertEqual(history.report()['counter']['untracked'], 1623)
        history.observe(reading(0), 5)
        history.observe(reading(2000, serial='other'), 6)
        self.assertEqual(history.report()['gaps'], [])
        self.assertEqual(history.report()['counter']['lifetime'], 2000)
        self.assertEqual(len(history.rows()), 1)

    def test_duplicate_frames_and_restart(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "sessions.sqlite3"
            history = SessionHistory(path)
            history.observe(frame(False), 1)
            history.observe(frame(True), 2)
            history.observe(frame(True), 3)
            history.observe(frame(False), 39)
            history.observe(frame(False), 40)
            history.close()
            reopened = SessionHistory(path)
            try:
                self.assertEqual(reopened.rows(), [{"started": 2000, "duration": 37,
                                                    "preset": 2, "tempF": 450, "tempC": 232}])
            finally:
                reopened.close()

    def test_known_cleaning_increment_is_not_a_session_gap(self):
        history = SessionHistory()
        self.addCleanup(history.close)
        history.observe(reading(100), 1)
        history.observe({**reading(101, True), 'cleaning': {'active': True}}, 2)
        history.observe(reading(101), 3)
        self.assertEqual(history.report()['gaps'], [])
        self.assertEqual(history.rows(), [])
        self.assertEqual(history.report()['counter']['lifetime'], 101)

    def test_cleaning_either_frame_order(self):
        history = SessionHistory()
        self.addCleanup(history.close)
        for index, state in enumerate([(False, False), (False, True), (True, True),
                                       (True, False), (False, False), (True, False),
                                       (True, True), (False, True), (False, False)]):
            history.observe(frame(*state), index)
        self.assertEqual(history.rows(), [])
        history.observe(frame(True), 10)
        self.assertEqual(len(history.rows()), 1)

    def test_reconnect_does_not_invent_start_or_duration(self):
        history = SessionHistory()
        self.addCleanup(history.close)
        history.observe(frame(None), 0)
        history.observe(frame(True), 1)
        history.observe(frame(False), 2)
        self.assertEqual(history.rows(), [])
        history.observe(frame(True), 3)
        history.disconnect()
        history.observe(frame(True), 4)
        history.observe(frame(False), 5)
        history.observe(frame(True), 6)
        history.observe(frame(False), 10)
        self.assertEqual([(row['started'], row['duration']) for row in history.rows()],
                         [(6000, 4), (3000, None)])
