"""Session edges from the BLE loop, serialized onto a single SQLite worker."""

from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import logging
import sqlite3
import time


class SessionHistory:
    def __init__(self, path=None):
        self.path = path
        self._worker = ThreadPoolExecutor(max_workers=1, thread_name_prefix="history")
        self._db = None
        self._counter = None
        self.disconnect()

    def _connect(self):
        if self._db is None:
            if self.path:
                Path(self.path).parent.mkdir(parents=True, exist_ok=True)
            db = sqlite3.connect(self.path or ":memory:", timeout=1)
            db.execute("""CREATE TABLE IF NOT EXISTS sessions (
                started INTEGER PRIMARY KEY, duration INTEGER,
                preset INTEGER, tempF INTEGER, tempC INTEGER)""")
            db.execute("""CREATE TABLE IF NOT EXISTS cycle_checkpoint (
                id INTEGER PRIMARY KEY CHECK (id = 1), serial TEXT, lifetime INTEGER,
                accounted INTEGER, observed INTEGER, offline INTEGER, untracked INTEGER)""")
            db.execute("""CREATE TABLE IF NOT EXISTS cycle_gaps (
                earliest INTEGER, latest INTEGER, cycles INTEGER)""")
            self._db = db
        return self._db

    def _write(self, sql, values):
        try:
            with self._connect() as db:
                db.execute(sql, values)
        except (OSError, sqlite3.Error):
            logging.exception("Could not save session history")

    def disconnect(self, now=None):
        if self._counter is not None:
            stamp = round((time.time() if now is None else now) * 1000)
            self._worker.submit(self._write, 'UPDATE cycle_checkpoint SET offline=? WHERE offline IS NULL', (stamp,))
        self._counter = None
        self._start = None
        self._heating = None

    def _reconcile(self, serial, lifetime, stamp, cleaning):
        try:
            with self._connect() as db:
                tracked = db.execute('SELECT COUNT(*) FROM sessions').fetchone()[0]
                prior = db.execute('''SELECT serial, lifetime, accounted, observed, offline, untracked
                                      FROM cycle_checkpoint''').fetchone()
                if not prior or prior[0] != serial or lifetime < prior[1]:
                    accounted = tracked
                    untracked = max(0, lifetime - tracked) if not prior else lifetime
                else:
                    _, old, accounted, observed, offline, untracked = prior
                    delta = lifetime - old
                    if cleaning and delta:
                        delta -= 1
                        untracked += 1
                    matched = min(delta, max(0, tracked - accounted))
                    accounted = min(tracked, accounted + matched)
                    missing = delta - matched
                    if missing:
                        earliest = offline if offline is not None and observed <= offline <= stamp else observed
                        db.execute('INSERT INTO cycle_gaps VALUES (?, ?, ?)', (earliest, stamp, missing))
                        untracked += missing
                db.execute('INSERT OR REPLACE INTO cycle_checkpoint VALUES (1, ?, ?, ?, ?, NULL, ?)',
                           (serial, lifetime, accounted, stamp, untracked))
        except (OSError, sqlite3.Error):
            logging.exception('Could not reconcile device counter')

    def observe(self, snapshot, now=None):
        stamp = round((time.time() if now is None else now) * 1000)
        self._observe_heat(snapshot, stamp)
        lifetime = (snapshot.get('analytics') or {}).get('totalHeatingCycles')
        serial = (snapshot.get('device') or {}).get('serial')
        if serial and lifetime is not None and self._counter != (serial, lifetime):
            self._counter = (serial, lifetime)
            cleaning = bool((snapshot.get('cleaning') or {}).get('active'))
            self._worker.submit(self._reconcile, serial, lifetime, stamp, cleaning)

    def _observe_heat(self, snapshot, stamp):
        status = snapshot.get("status") or {}
        heating = status.get("heating")
        if (snapshot.get("cleaning") or {}).get("active"):
            if self._start is not None:
                self._worker.submit(self._write, "DELETE FROM sessions WHERE started=?", (self._start,))
            self._start = None
            self._heating = None
            return
        if heating is None or heating == self._heating:
            return
        previous, self._heating = self._heating, heating
        if not heating:
            if self._start is not None:
                duration = max(0, round((stamp - self._start) / 1000))
                self._worker.submit(self._write, "UPDATE sessions SET duration=? WHERE started=?",
                                    (duration, self._start))
                self._start = None
        elif previous is False:
            self._start = stamp
            slot = status.get("preset")
            preset = (snapshot.get("presets") or {}).get(str(slot)) or {}
            self._worker.submit(self._write, "INSERT INTO sessions VALUES (?, NULL, ?, ?, ?)",
                                (stamp, slot, preset.get("tempF"), preset.get("tempC")))

    def _rows(self):
        db = self._connect()
        db.row_factory = sqlite3.Row
        return [dict(row) for row in db.execute("SELECT * FROM sessions ORDER BY started DESC")]

    def rows(self):
        return self._worker.submit(self._rows).result(timeout=4)

    def _report(self):
        rows = self._rows()
        checkpoint = self._db.execute('SELECT lifetime, untracked, observed FROM cycle_checkpoint').fetchone()
        gaps = self._db.execute('SELECT earliest, latest, cycles FROM cycle_gaps ORDER BY latest DESC')
        return {'sessions': rows, 'counter': dict(checkpoint) if checkpoint else None,
                'gaps': [dict(gap) for gap in gaps]}

    def report(self):
        return self._worker.submit(self._report).result(timeout=4)

    def _close(self):
        if self._db is not None:
            self._db.close()

    def close(self):
        self._worker.submit(self._close)
        self._worker.shutdown()
