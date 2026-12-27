const get = (id) => document.getElementById(id);
const dayStart = (date) => new Date(date.getFullYear(), date.getMonth(), date.getDate());
const monthStart = (date, offset = 0) => new Date(date.getFullYear(), date.getMonth() + offset, 1);
const shiftDays = (date, days) => new Date(date.getFullYear(), date.getMonth(), date.getDate() + days);
const dayNumber = (date) => Date.UTC(date.getFullYear(), date.getMonth(), date.getDate()) / 86400000;
const shortDate = (date) => date.toLocaleDateString(undefined, { month: 'short', day: 'numeric' });
const hourLabel = (hour) => `${hour % 12 || 12} ${hour < 12 ? 'AM' : 'PM'}`;
const clockTime = (date) => date.toLocaleTimeString('en-US', { hour12: true });
const shortTime = (date) => date.toLocaleTimeString('en-US', { hour: 'numeric', minute: '2-digit', hour12: true });

function elapsed(milliseconds) {
  const minutes = Math.floor(milliseconds / 60000);
  if (minutes < 1) return 'less than a minute';
  if (minutes < 60) return `${minutes}m`;
  const hours = Math.floor(minutes / 60);
  if (hours < 24) return `${hours}h ${minutes % 60}m`;
  return `${Math.floor(hours / 24)}d ${hours % 24}h`;
}

export function inferredDays(gaps) {
  const days = new Map();
  for (const { earliest, latest, cycles } of gaps) {
    const day = dayNumber(new Date(latest));
    if (earliest > latest || dayNumber(new Date(earliest)) !== day) continue;
    days.set(day, (days.get(day) || 0) + cycles);
  }
  return days;
}

export function summarize(rows, now, inferred = new Map()) {
  const today = dayStart(now);
  const week = shiftDays(today, -today.getDay());
  const month = monthStart(now);
  const totals = [today, week, month].map(start => rows.filter(row => row.started >= start).length);
  const last = rows[0]?.started;
  const since = now - last;
  const ago = since < 60000 ? 'just now' : `${elapsed(since)} ago`;
  const extra = inferred.get(dayNumber(today)) || 0;
  const count = extra ? `${totals[0]} + ${extra} inferred` : totals[0];
  const label = `${count} today` + (rows.length ? ` · ${inferred.size ? 'last logged' : 'last session'} ${ago}` : '');
  const first = rows.at(-1)?.started;
  const days = rows.length ? Math.max(1, dayNumber(now) - dayNumber(new Date(first)) + 1) : 1;
  const average = (rows.length / days).toFixed(1);
  const gap = rows.length > 1 ? elapsed((last - first) / (rows.length - 1)) : null;
  return { totals: [...totals, rows.length], label, average, gap, ago, daily: `${count} today` };
}

export function buckets(rows, now, range) {
  const today = dayStart(now);
  const week = shiftDays(today, -today.getDay());
  const sizes = { hour: 24, day: 7, week: 8, month: 12 };
  const size = sizes[range];
  const bins = Array.from({ length: size }, (_, index) => {
    const offset = index - size + 1;
    if (range === 'hour') return { label: hourLabel(index), current: index === now.getHours(), count: 0 };
    const date = range === 'month' ? monthStart(now, offset)
      : range === 'week' ? shiftDays(week, offset * 7) : shiftDays(today, offset);
    const label = range === 'month' ? date.toLocaleDateString(undefined, { month: 'short' }) : shortDate(date);
    return { label, current: !offset, count: 0 };
  });
  for (const row of rows) {
    const date = new Date(row.started);
    let index;
    if (range === 'hour') {
      if (dayNumber(date) !== dayNumber(now)) continue;
      index = date.getHours();
    } else if (range === 'month') {
      index = size - 1 + (date.getFullYear() - now.getFullYear()) * 12 + date.getMonth() - now.getMonth();
    } else if (range === 'week') {
      index = size - 1 + Math.floor((dayNumber(date) - dayNumber(week)) / 7);
    } else {
      index = size - 1 + dayNumber(date) - dayNumber(now);
    }
    if (bins[index]) bins[index].count++;
  }
  return bins;
}

function element(tag, text = '') {
  const node = document.createElement(tag);
  node.textContent = text;
  return node;
}

function chart(rows, range, now) {
  const titles = { hour: 'Today by hour', day: 'Last 7 days', week: 'Last 8 weeks', month: 'Last 12 months' };
  get('trendTitle').textContent = titles[range];
  for (const button of get('trendRange').children) {
    button.classList.toggle('active', button.dataset.range === range);
    button.setAttribute('aria-pressed', button.dataset.range === range);
  }
  const bins = buckets(rows, now, range);
  get('historyChart').dataset.range = range;
  const peak = Math.max(1, ...bins.map(bin => bin.count));
  get('historyChart').replaceChildren(...bins.map(({ label, count, current }, index) => {
    const column = element('div');
    const bar = element('span');
    bar.style.height = `${100 * count / peak}%`;
    if (!count) bar.className = 'empty';
    if (current) column.className = 'current';
    column.title = `${label}: ${count}`;
    column.setAttribute('role', 'img');
    column.setAttribute('aria-label', column.title);
    const tick = range === 'hour' && index % 3 ? '' : label;
    column.append(element('div', count || ''), bar, element('small', tick));
    return column;
  }));
}

function heatmap(rows) {
  const hours = Array.from({ length: 7 }, () => Array(24).fill(0));
  for (const row of rows) {
    const date = new Date(row.started);
    hours[date.getDay()][date.getHours()]++;
  }
  const peak = Math.max(1, ...hours.flat());
  const grid = get('historyHours');
  grid.replaceChildren(element('div'));
  for (let hour = 0; hour < 24; hour += 3) {
    const tick = element('div', hourLabel(hour));
    tick.style.gridColumn = 'span 3';
    grid.append(tick);
  }
  hours.forEach((counts, day) => {
    const name = weekdays[day];
    grid.append(element('div', name));
    counts.forEach((count, hour) => {
      const cell = element('span');
      cell.title = `${name} ${hourLabel(hour)} · ${count} starts`;
      cell.setAttribute('role', 'img');
      cell.setAttribute('aria-label', cell.title);
      if (count) {
        cell.dataset.active = '';
        cell.style.setProperty('--intensity', 0.25 + 0.75 * count / peak);
      }
      grid.append(cell);
    });
  });
}

const weekdays = ['Sun', 'Mon', 'Tue', 'Wed', 'Thu', 'Fri', 'Sat'];

function calendar(rows, selected, unit, select, inferred) {
  const month = monthStart(selected);
  const end = monthStart(month, 1);
  const grid = get('historyCalendar');
  const days = new Map();
  for (const row of rows) {
    if (row.started < month || row.started >= end) continue;
    const day = new Date(row.started).getDate();
    if (!days.has(day)) days.set(day, []);
    days.get(day).push(row);
  }
  get('calendarTitle').textContent = month.toLocaleDateString(undefined, { month: 'long', year: 'numeric' });
  get('nextMonth').disabled = end > new Date();
  grid.replaceChildren(...weekdays.map(name => element('span', name)));
  for (let date = month; date < end; date = shiftDays(date, 1)) {
    const day = date.getDate();
    const count = days.get(day)?.length || 0;
    const button = element('button', day);
    if (day === 1) button.style.gridColumnStart = date.getDay() + 1;
    button.disabled = date > new Date();
    button.setAttribute('aria-pressed', day === selected.getDate());
    const extra = inferred.get(dayNumber(date)) || 0;
    button.setAttribute('aria-label', `${shortDate(date)}: ${count} tracked, ${extra} inferred`);
    if (count || extra) button.append(element('strong', extra ? `${count}+${extra}*` : count));
    button.onclick = () => {
      select(date);
      grid.querySelector('[aria-pressed="true"]').focus();
    };
    grid.append(button);
  }
  const sessions = days.get(selected.getDate()) || [];
  const extra = inferred.get(dayNumber(selected)) || 0;
  get('historyDate').textContent = `${shortDate(selected)} · ${sessions.length} tracked` +
    (extra ? ` + ${extra} inferred cycles* (time unknown)` : '');
  get('historyRows').replaceChildren(...sessions.map(row => {
    const line = element('tr');
    const temp = row[`temp${unit}`];
    const cells = [clockTime(new Date(row.started)), row.preset ?? '—',
      temp == null ? '—' : `${temp}°${unit}`, row.duration == null ? '—' : `${row.duration}s`];
    line.append(...cells.map(value => element('td', value)));
    return line;
  }));
}

export function historyCsv(rows) {
  const lines = rows.map(row => [new Date(row.started).toISOString(), row.duration,
    row.preset, row.tempF, row.tempC].join(','));
  return ['start_utc,duration_seconds,preset,target_f,target_c', ...lines].join('\r\n');
}

function renderCounter(counter, gaps) {
  const summary = get('cycleSummary');
  if (counter) {
    const observed = new Date(counter.observed);
    summary.replaceChildren('Lifetime cycles: ', element('strong', counter.lifetime.toLocaleString()),
      ' · Untracked: ', element('strong', counter.untracked.toLocaleString()),
      ` · Last device report: ${observed.toLocaleDateString()} ${clockTime(observed)}`);
  } else {
    summary.textContent = 'Waiting for the device’s lifetime counter.';
  }
  get('gapDetails').hidden = !gaps.length;
  const total = gaps.reduce((sum, gap) => sum + gap.cycles, 0);
  get('gapTitle').textContent = `${total} inferred since tracking began · view gaps`;
  get('gapList').replaceChildren(...gaps.map(({ earliest, latest, cycles }) => {
    const start = new Date(earliest);
    const end = new Date(latest);
    const date = dayNumber(start) === dayNumber(end) ? end.toLocaleDateString()
      : `${start.toLocaleDateString()} – ${end.toLocaleDateString()} (day unknown)`;
    return element('li', `${date} · ${cycles} inferred cycle${cycles === 1 ? '' : 's'}`);
  }));
}

export function initHistory(summary) {
  const widget = matchMedia('(max-width: 699.9px)');
  const message = get('historyMessage');
  const details = get('historyDetails');
  const download = get('historyExport');
  let rows = [];
  let inferred = new Map();
  let range = 'day';
  let today = dayStart(new Date());
  let selected = today;
  let unit = 'F';
  let previous;
  let request = 0;
  let loaded = false;
  let restricted = false;

  function select(date) {
    selected = date;
    calendar(rows, selected, unit, select, inferred);
  }

  function renderDetails() {
    if (!details.open) return;
    heatmap(rows);
    select(selected);
  }

  function render() {
    if (!loaded) return;
    const now = new Date();
    if (dayNumber(today) !== dayNumber(now)) {
      const followToday = dayNumber(selected) === dayNumber(today);
      today = dayStart(now);
      if (followToday) selected = today;
      if (details.open) select(selected);
    }
    const { totals, label, average, gap, ago, daily } = summarize(rows, now, inferred);
    summary.textContent = label;
    get('lastSession').hidden = !rows.length;
    if (rows.length) {
      const last = new Date(rows[0].started);
      const time = get('lastTime');
      time.dateTime = last.toISOString();
      time.textContent = dayNumber(last) === dayNumber(now) ? shortTime(last) : `${shortDate(last)}, ${shortTime(last)}`;
      get('lastCount').textContent = daily;
      get('lastElapsed').textContent = ago;
    }
    if (widget.matches && location.hash !== '#sessions') return;
    get('historyTotals').replaceChildren(...['Today', 'This week', 'This month', 'All tracked'].map((name, index) => {
      const group = element('div');
      group.append(element('dt', name), element('dd', totals[index]));
      if (index < 3) {
        const start = [now, shiftDays(now, -now.getDay()), monthStart(now)][index];
        let extra = 0;
        for (const [day, count] of inferred) {
          if (day >= dayNumber(start) && day <= dayNumber(now)) extra += count;
        }
        if (extra) group.append(element('small', `+ ${extra} inferred`));
      }
      return group;
    }));
    chart(rows, range, now);
    get('historyAverages').textContent = rows.length
      ? `${average}/day since ${new Date(rows.at(-1).started).toLocaleDateString()}` + (gap ? ` · ${gap} between starts on average` : '')
      : 'No sessions recorded yet. Tracking starts with the next heating cycle while connected.';
  }

  async function refresh() {
    if (restricted) return;
    const token = ++request;
    try {
      const response = await fetch('/api/history/report', { cache: 'no-store' });
      if (!response.ok) throw new Error(response.status);
      const data = await response.json();
      if (token !== request) return;
      rows = data.sessions;
      inferred = inferredDays(data.gaps);
      renderCounter(data.counter, data.gaps);
      loaded = true;
      message.hidden = true;
      get('historyContent').hidden = false;
      download.disabled = !rows.length;
      render();
      renderDetails();
    } catch (error) {
      if (token !== request) return;
      restricted = error.message === '403';
      loaded = false;
      summary.textContent = '';
      get('lastSession').hidden = true;
      message.hidden = false;
      message.textContent = restricted ? 'Connect to the bridge over your private LAN to view history.' : 'Session history unavailable. Retrying…';
      get('historyContent').hidden = true;
      download.disabled = true;
    }
  }

  get('trendRange').onclick = event => {
    if (!event.target.dataset.range) return;
    range = event.target.dataset.range;
    chart(rows, range, new Date());
  };
  details.ontoggle = renderDetails;
  get('prevMonth').onclick = () => select(monthStart(selected, -1));
  get('nextMonth').onclick = () => select(monthStart(selected, 1));
  download.onclick = () => {
    const link = element('a');
    link.href = URL.createObjectURL(new Blob([historyCsv(rows)], { type: 'text/csv' }));
    link.download = 'ember-sessions.csv';
    link.click();
    setTimeout(() => URL.revokeObjectURL(link.href), 1000);
  };
  widget.addEventListener('change', render);
  window.addEventListener('hashchange', render);
  document.addEventListener('visibilitychange', () => { if (!document.hidden) refresh(); });
  setInterval(() => {
    if (document.hidden) return;
    if (loaded) render();
    else refresh();
  }, 30000);
  return snapshot => {
    if (!snapshot) {
      previous = undefined;
      return;
    }
    unit = snapshot.status?.unit === 'C' ? 'C' : 'F';
    const state = [snapshot.link, snapshot.status?.heating, snapshot.cleaning?.active, unit,
      snapshot.device?.serial, snapshot.analytics?.totalHeatingCycles].join(':');
    if (previous !== state) refresh();
    previous = state;
  };
}
