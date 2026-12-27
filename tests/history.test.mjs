import test from 'node:test';
import assert from 'node:assert/strict';
import { buckets, historyCsv, inferredDays, summarize } from '../web/history.js';

const session = (...args) => ({ started: new Date(...args).getTime() });

test('widget counts local starts and rolls over at midnight', () => {
  const now = new Date(2026, 11, 13, 0, 14);
  const rows = [session(2026, 11, 12, 22), session(2026, 10, 30)];
  assert.equal(summarize(rows, now).label, '0 today · last session 2h 14m ago');
  assert.deepEqual(summarize(rows, now).totals, [0, 0, 1, 2]);
  assert.equal(summarize([], now).label, '0 today');
  rows.unshift(session(2026, 11, 13, 0, 14));
  assert.equal(summarize(rows, now).label, '1 today · last session just now');
});

test('waiting view keeps the elapsed time when the daily count resets', () => {
  const rows = [session(2026, 11, 12, 22, 30)];
  const before = summarize(rows, new Date(2026, 11, 12, 22, 40));
  assert.equal(before.daily, '1 today');
  assert.equal(before.ago, '10m ago');
  const after = summarize(rows, new Date(2026, 11, 13));
  assert.equal(after.daily, '0 today');
  assert.equal(after.ago, '1h 30m ago');
});

test('hourly labels use AM/PM while keeping midnight-to-evening order', () => {
  const hours = buckets([], new Date(2026, 11, 12, 22, 30), 'hour');
  assert.deepEqual([0, 1, 11, 12, 13, 21, 23].map(hour => hours[hour].label),
    ['12 AM', '1 AM', '11 AM', '12 PM', '1 PM', '9 PM', '11 PM']);
  assert.equal(hours.find(hour => hour.current).label, '10 PM');
});

test('calendar buckets cross months, years and local clock changes', () => {
  const now = new Date(2026, 2, 9, 15);
  const rows = [session(2026, 2, 9, 14), session(2026, 2, 8, 23),
    session(2026, 2, 7), session(2025, 11, 31), session(2024, 11, 31)];
  const counts = range => buckets(rows, now, range).map(bin => bin.count);
  assert.equal(counts('hour')[14], 1);
  assert.equal(counts('hour')[23], 0);
  assert.deepEqual(counts('day').slice(-3), [1, 1, 1]);
  assert.deepEqual(counts('week').slice(-2), [1, 2]);
  assert.deepEqual(counts('month').slice(-4), [1, 0, 0, 3]);
  assert.equal(summarize(rows.slice(0, 3), now).average, '1.0');
});

test('only same-day gaps affect estimates, never last session or measured totals', () => {
  const now = new Date(2026, 11, 13, 10);
  const today = new Date(2026, 11, 13).getTime();
  const inferred = inferredDays([
    { earliest: today - 1, latest: today + 1, cycles: 8 },
    { earliest: today, latest: today + 1000, cycles: 2 },
    { earliest: today + 2000, latest: today + 3000, cycles: 1 },
  ]);
  const report = summarize([session(2026, 11, 13, 8)], now, inferred);
  assert.equal(report.label, '1 + 3 inferred today · last logged 2h 0m ago');
  assert.deepEqual(report.totals, [1, 1, 1, 1]);
  assert.equal(summarize([], now, inferred).label, '0 + 3 inferred today');
  assert.equal(summarize([], new Date(2026, 11, 14), inferred).label, '0 today');
});

test('CSV uses UTC and leaves missing values blank', () => {
  assert.equal(historyCsv([{ started: 0, duration: null, preset: 3, tempF: 450 }]).split('\r\n')[1],
    '1970-01-01T00:00:00.000Z,,3,450,');
});
