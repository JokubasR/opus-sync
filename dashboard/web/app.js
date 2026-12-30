'use strict';
const byId = (id) => document.getElementById(id);
const text = (id, value) => {
  byId(id).textContent = value;
};
const make = (parent, tag, content, className) => {
  const node = document.createElement(tag);
  if (content !== undefined) node.textContent = content;
  if (className) node.className = className;
  parent.append(node);
  return node;
};
const svg = (parent, name, attrs = {}) => {
  const node = document.createElementNS('http://www.w3.org/2000/svg', name);
  for (const [k, v] of Object.entries(attrs)) node.setAttribute(k, v);
  parent.append(node);
  return node;
};
const localTime = (options) => new Intl.DateTimeFormat('en-GB', { timeZone: 'Europe/Vilnius', ...options });
const hhmm = localTime({ hour: '2-digit', minute: '2-digit', hourCycle: 'h23' });
const clock = localTime({ hour: '2-digit', minute: '2-digit', second: '2-digit', hourCycle: 'h23' });
const calendar = localTime({ day: 'numeric', month: 'short' });
const stamp = (date) => hhmm.format(new Date(date));
const day = (date) => calendar.format(new Date(date));
const number = (n) => n.toLocaleString('en-GB');
const duration = (ms) => {
  if (!ms) return '—';
  const seconds = Math.round(ms / 1000);
  return seconds < 60 ? (ms / 1000).toFixed(1) + 's' : Math.floor(seconds / 60) + 'm ' + (seconds % 60) + 's';
};
const pct = (r) => (r?.unique ? (r.matched / r.unique) * 100 : null);
const counts = (r) => (r?.unique ? number(r.matched) + ' / ' + number(r.unique) : '—');
const labels = {
  applied: 'Applied',
  unchanged: 'Unchanged',
  preview: 'Preview',
  failed: 'Failed',
  blocked: 'Blocked',
  healthy: 'In sync',
  warning: 'Check sync',
  error: 'Sync issue',
  running: 'Syncing',
  waiting: 'Waiting',
  offline: 'Offline',
};
const size = 12;
let data,
  offline = false,
  fetching = false,
  metric = 'rate',
  hours = 24,
  filter = 'live',
  page = 0,
  expanded = null;
let received = 0,
  points = [],
  cursor = -1;
const now = () => Date.parse(data.generated) + performance.now() - received;
const live = () => data.runs.filter((r) => r.mode === 'apply');
const isHistory = () => location.hash === '#history';
const isUnmatched = () => location.hash === '#unmatched';
const unresolved = (snapshot) => snapshot.songs.filter((song) => song.source !== 'ignored').length;
const success = (r) => r.status === 'applied' || r.status === 'unchanged';
const header = (health, message) => {
  byId('health').className = 'pill ' + health;
  text('health', labels[health]);
  byId('notice').hidden = !message;
  byId('notice').className = health;
  text('notice', message);
};
function relative(date, future = false) {
  const minutes = (Date.parse(date) - now()) / 60000;
  if (future && minutes <= 0) return 'Due now';
  if (!future && minutes > -1) return 'Just now';
  const n = Math.abs(minutes);
  const delta =
    n < 60
      ? Math.max(1, future ? Math.ceil(n) : Math.floor(n)) + ' min'
      : n < 1440
        ? Math.floor(n / 60) + 'h'
        : Math.floor(n / 1440) + 'd';
  return future ? 'In ' + delta : delta + ' ago';
}
function exposure() {
  if (!data || offline) return;
  const last = live()[0];
  const pending =
    data.pending && data.job !== 'running'
      ? ' ' +
        number(data.pending) +
        (data.pending === 1 ? ' addition' : ' additions') +
        ' awaiting verification.'
      : '';
  const cooldown = data.cooldown_until ? ' Spotify pause until ' + stamp(data.cooldown_until) + '.' : '';
  const lastGood = last && !success(last) && live().find(success);
  const good = lastGood
    ? ' Last successful run ' + day(lastGood.started) + ' at ' + stamp(lastGood.started) + '.'
    : '';
  header(data.health, (data.message + good + pending + cooldown).trim());
  text('last', last ? stamp(last.started) : '—');
  text('last-detail', last ? relative(last.started) + ' · ' + labels[last.status] : 'No completed syncs');
  const working = data.job === 'running';
  text('next', data.next ? stamp(data.next) : '—');
  text(
    'next-detail',
    data.next
      ? relative(data.next, true) + ' · Every 30 min'
      : working
        ? 'Sync in progress'
        : data.timer === 'stopped'
          ? 'Timer stopped'
          : 'Schedule unavailable',
  );
  text(
    'timer',
    { active: 'Timer active', stopped: 'Timer stopped', unknown: 'Timer unknown' }[data.timer] +
      ' · Read-only',
  );
}
function deltas(node, plan) {
  make(node, 'span', '+' + number(plan.add), 'up');
  make(node, 'span', '−' + number(plan.remove), 'down');
}
function overview() {
  const runs = live();
  const last = runs[0];
  for (const key of ['main', 'dnb']) {
    const source = runs.find((r) => r.playlists[key]);
    const plan = source?.playlists[key];
    const verified = source?.verified.includes(key);
    text(key + '-count', plan ? number(verified ? plan.projected : plan.before) : '—');
    const note = byId(key + '-detail');
    note.replaceChildren();
    if (!plan) note.textContent = 'No playlist data';
    else if (!verified || source !== last)
      note.textContent = 'Last seen ' + day(source.started) + ' · ' + stamp(source.started);
    else if (!plan.add && !plan.remove) note.textContent = 'No changes';
    else {
      deltas(note, plan);
      make(note, 'span', 'last sync');
    }
  }
  const facts = byId('facts');
  facts.replaceChildren();
  text('outcome', last ? day(last.started) + ' · ' + stamp(last.started) : '');
  const details = data.unmatched && data.unmatched.started === last?.started;
  for (const [key, value] of [
    ['LRT entries', last?.rows ? number(last.rows) : '—'],
    ['Unique songs', last?.unique ? number(last.unique) : '—'],
    [
      'Unmatched',
      details
        ? number(unresolved(data.unmatched))
        : last?.unique && success(last)
          ? number(last.unique - last.matched)
          : '—',
    ],
    ['Spotify calls', last ? number(last.calls) : '—'],
    ['Searches', last ? number(last.searches) : '—'],
    ['Processing', last ? duration(last.elapsed_ms) : '—'],
  ]) {
    const row = make(facts, 'div');
    make(row, 'dt', key);
    if (key === 'Unmatched' && details) {
      const link = make(make(row, 'dd'), 'a', value + ' ↗');
      link.href = '#unmatched';
      link.setAttribute('aria-label', 'View ' + value + ' unmatched songs');
    } else make(row, 'dd', value);
  }
  draw();
}
const metrics = {
  rate: { value: pct, format: (n) => n.toFixed(1) + '%', legend: (r) => counts(r) + ' songs matched' },
  calls: {
    value: (r) => r.calls,
    format: number,
    legend: (r) => number(r.searches) + ' searches · ' + number(r.cache) + ' cached matches',
  },
  duration: {
    value: (r) => (r.elapsed_ms ? r.elapsed_ms / 1000 : null),
    format: (n) => duration(n * 1000),
    legend: () => 'Sync processing time',
  },
};
function draw() {
  if (!data || isHistory() || isUnmatched()) return;
  const m = metrics[metric],
    runs = live();
  const last = runs[0];
  const value = last ? m.value(last) : null;
  text('measurement', value === null ? '—' : m.format(value));
  text('measure-note', value === null ? 'No recent data' : m.legend(last));
  const graph = byId('graph'),
    plot = byId('trend');
  const width = graph.clientWidth,
    height = graph.clientHeight;
  plot.replaceChildren();
  hideTip();
  points = [];
  if (!width) return;
  const end = now(),
    start = hours ? end - hours * 3600000 : Math.min(end - 3600000, Date.parse(runs.at(-1)?.started) || end);
  const samples = runs.filter((r) => Date.parse(r.started) >= start && m.value(r) !== null).reverse();
  byId('no-points').hidden = !!samples.length;
  if (!samples.length) return;
  const values = samples.map(m.value);
  const min = Math.min(...values),
    max = Math.max(...values);
  const pad = metric === 'rate' ? Math.max(0.15, (max - min) * 0.16) : Math.max(1, (max - min) * 0.12);
  const low = Math.max(0, metric === 'rate' ? min - pad : Math.floor(min - pad));
  const high = metric === 'rate' ? Math.min(100, max + pad) : Math.ceil(max + pad);
  const yMax = height - 28,
    yMin = 10,
    x0 = metric === 'rate' ? 48 : 43,
    x1 = width - 10;
  const x = (t) => x0 + ((x1 - x0) * (t - start)) / (end - start);
  const y = (n) => yMax - ((n - low) / (high - low)) * (yMax - yMin);
  const defs = svg(plot, 'defs');
  const gradient = svg(defs, 'linearGradient', { id: 'shade', x2: 0, y2: 1 });
  svg(gradient, 'stop', { offset: '0%', 'stop-color': '#baff77', 'stop-opacity': 0.26 });
  svg(gradient, 'stop', { offset: '100%', 'stop-color': '#baff77', 'stop-opacity': 0.01 });
  const tick = (px, py, t, anchor) => {
    const label = svg(plot, 'text', { x: px, y: py, 'text-anchor': anchor });
    label.textContent = t;
  };
  for (let i = 0; i < 4; i++) {
    const n = low + ((high - low) * i) / 3;
    const label = metric === 'rate' ? n.toFixed(1) + '%' : Math.round(n) + (metric === 'duration' ? 's' : '');
    tick(0, y(n) + 4, label, 'start');
    svg(plot, 'line', { x1: x0, y1: y(n), x2: x1, y2: y(n), stroke: '#36564b', 'stroke-dasharray': '3 4' });
  }
  const ticks = width < 480 ? 3 : 6;
  for (let i = 0; i <= ticks; i++) {
    const time = start + ((end - start) * i) / ticks;
    const when =
      hours === 0 && end - start > 86400000 && width > 530 ? day(time) + ' ' + stamp(time) : stamp(time);
    tick(x(time), height - 4, i === ticks ? 'Now' : when, i === ticks ? 'end' : i === 0 ? 'start' : 'middle');
  }
  points = samples.map((r) => ({ x: x(Date.parse(r.started)), y: y(m.value(r)), r }));
  plot.setAttribute(
    'aria-label',
    samples.length +
      ' runs from ' +
      day(samples[0].started) +
      '. Low ' +
      m.format(min) +
      ', high ' +
      m.format(max),
  );
  let groups = [];
  for (const p of points) {
    const previous = groups.at(-1)?.at(-1);
    if (!previous || Date.parse(p.r.started) - Date.parse(previous.r.started) > 55 * 60000) groups.push([]);
    groups.at(-1).push(p);
  }
  for (const group of groups) {
    const path = 'M' + group.map((p) => p.x + ',' + p.y).join(' L');
    svg(plot, 'path', { d: path + ' V' + yMax + ' H' + group[0].x + 'Z', fill: 'url(#shade)' });
    svg(plot, 'path', {
      d: path,
      fill: 'none',
      stroke: '#c8f884',
      'stroke-width': 2.4,
      'stroke-linecap': 'round',
      'stroke-linejoin': 'round',
    });
    if (group.length === 1 || points.length < 16) {
      group.forEach((p) => svg(plot, 'circle', { cx: p.x, cy: p.y, r: 3, fill: '#c8f884' }));
    }
  }
  const p = points.at(-1);
  svg(plot, 'circle', { cx: p.x, cy: p.y, r: 8, fill: '#c8f884', 'fill-opacity': 0.17 });
  svg(plot, 'circle', { cx: p.x, cy: p.y, r: 4, fill: '#c8f884', stroke: '#142f28', 'stroke-width': 1 });
  svg(plot, 'g', { id: 'hover-mark' });
}
function hideTip() {
  byId('tip').hidden = true;
  byId('hover-mark')?.replaceChildren();
  cursor = -1;
}
function showTip(i) {
  if (!points.length) return;
  cursor = Math.min(points.length - 1, Math.max(i, 0));
  const { x, y, r } = points[cursor];
  const hover = byId('hover-mark'),
    tip = byId('tip');
  hover.replaceChildren();
  svg(hover, 'line', {
    x1: x,
    x2: x,
    y1: 0,
    y2: byId('graph').clientHeight - 26,
    stroke: '#e6ffd9',
    'stroke-dasharray': '3 4',
  });
  svg(hover, 'circle', { cx: x, cy: y, r: 5, stroke: '#102e27', 'stroke-width': 2, fill: '#c8f884' });
  tip.textContent =
    day(r.started) +
    ' · ' +
    stamp(r.started) +
    '\n' +
    metrics[metric].format(metrics[metric].value(r)) +
    ' · ' +
    labels[r.status];
  tip.hidden = false;
  tip.style.left =
    (x + tip.offsetWidth + 16 > byId('graph').clientWidth ? Math.max(0, x - tip.offsetWidth - 12) : x + 12) +
    'px';
  tip.style.top = Math.max(0, y - tip.offsetHeight / 2) + 'px';
}
function addDetails(row, run) {
  const cell = make(row, 'td');
  cell.colSpan = 8;
  const list = make(cell, 'div', undefined, 'detail-content');
  if (run.reason) make(list, 'p', run.reason);
  const item = (name, info) => {
    const part = make(list, 'div');
    make(part, 'b', name);
    make(part, 'span', info);
  };
  for (const [key, label] of [
    ['main', 'Main'],
    ['dnb', 'Drum & bass'],
  ]) {
    const p = run.playlists[key];
    if (!p) {
      item(label, 'No plan');
      continue;
    }
    const verified = run.verified.includes(key);
    item(
      label + ' · ' + (verified ? 'Verified' : 'Planned'),
      p.before + ' → ' + p.projected + ' tracks (+' + p.add + ' / −' + p.remove + ')',
    );
  }
  item('Spotify calls', number(run.calls) + ' total · ' + number(run.searches) + ' searches');
  item('LRT airplay', number(run.rows) + ' entries · ' + number(run.unique) + ' songs');
  item('Unmatched', run.unique ? number(run.unique - run.matched) + ' songs' : '—');
  item('Cache', number(run.cache) + ' matches');
  item('Recordings', number(run.distinct_tracks) + ' distinct · ' + number(run.dnb) + ' DnB');
  item('Processing', duration(run.elapsed_ms));
}
function summary(id, metrics) {
  const row = byId(id);
  row.replaceChildren();
  for (const [label, value] of metrics) {
    const item = make(row, 'div');
    make(item, 'span', label);
    make(item, 'strong', value);
  }
}
const reasons = {
  'no results': 'No results',
  unverified: 'Unverified results',
  'cached miss': 'Cached miss',
  ignored: 'Skipped by rule',
};
const fold = (s) => s.toLowerCase().normalize('NFD').replace(/\p{M}/gu, '');
function songList() {
  const snapshot = data?.unmatched;
  if (!snapshot) return;
  const reason = byId('song-reason').value;
  const terms = fold(byId('song-search').value).trim().split(/\s+/);
  const songs = snapshot.songs.filter((song) => {
    if (reason && song.source !== reason) return false;
    const credit = fold(song.artist + ' ' + song.title);
    return terms.every((part) => credit.includes(part));
  });
  songs.sort((a, b) => Date.parse(b.played) - Date.parse(a.played));
  const total = snapshot.songs.length;
  const prefix = songs.length === total ? '' : number(songs.length) + ' of ';
  text('song-count', prefix + number(total) + (total === 1 ? ' song' : ' songs'));
  byId('song-empty').hidden = !!songs.length;
  text('song-empty', total ? 'No songs match these filters.' : 'All songs matched.');
  const rows = byId('songs');
  rows.replaceChildren();
  for (const song of songs) {
    const row = make(rows, 'tr');
    make(row, 'td', song.title, 'song-title');
    make(row, 'td', song.artist, 'song-artist');
    const time = make(make(row, 'td'), 'time', stamp(song.played));
    time.dateTime = song.played;
    make(time, 'span', day(song.played));
    const color =
      song.source === 'ignored' ? 'waiting' : song.source === 'unverified' ? 'warning' : 'preview';
    const badge = make(make(row, 'td'), 'span', reasons[song.source], 'pill ' + color);
    if (song.source === 'cached miss') badge.title = 'An earlier search today found no verified match.';
    const link = make(make(row, 'td'), 'a', 'Spotify ↗');
    link.href = 'https://open.spotify.com/search/' + encodeURIComponent(song.artist + ' ' + song.title);
    link.target = '_blank';
    link.rel = 'noopener noreferrer';
    link.setAttribute('aria-label', 'Search Spotify for ' + song.title + ' by ' + song.artist);
  }
}
function unmatched() {
  const snapshot = data.unmatched;
  byId('song-summary').hidden = byId('song-table').hidden = !snapshot;
  byId('song-tools').hidden = !snapshot?.songs.length;
  if (!snapshot) {
    text('song-date', 'Song details are unavailable for the latest successful sync.');
    return;
  }
  text(
    'song-date',
    'Latest successful sync · ' + day(snapshot.started) + ' at ' + stamp(snapshot.started) + ' Vilnius time',
  );
  const missed = unresolved(snapshot);
  summary('song-summary', [
    ['Matched songs', counts(snapshot)],
    ['Match rate', snapshot.unique ? metrics.rate.format(pct(snapshot)) : '—'],
    ['Unmatched', number(missed)],
    ['Skipped by rule', number(snapshot.songs.length - missed)],
  ]);
  const select = byId('song-reason');
  const selected = select.value;
  select.replaceChildren(new Option('All reasons', ''));
  for (const [source, label] of Object.entries(reasons)) {
    const count = snapshot.songs.filter((song) => song.source === source).length;
    if (count || source === selected) select.add(new Option(label + ' (' + number(count) + ')', source));
  }
  select.value = selected;
  songList();
}
function historyTable() {
  const full = isHistory();
  byId('health-summary').hidden = !full;
  if (full) {
    const recent = live().filter((r) => Date.parse(r.started) >= now() - 86400000);
    const applied = recent.filter(success);
    const total = (key) =>
      applied.reduce((sum, r) => sum + Object.values(r.playlists).reduce((n, p) => n + p[key], 0), 0);
    summary('health-summary', [
      ['Live runs · 24h', recent.length],
      ['Successful', applied.length],
      ['Failed or blocked', recent.length - applied.length],
      ['Verified edits', '+' + total('add') + ' / −' + total('remove')],
    ]);
  }
  let runs = full && filter === 'preview' ? data.runs.filter((r) => r.mode === 'preview') : live();
  if (full && filter === 'issues') runs = runs.filter((r) => !success(r));
  const table = byId('records');
  table.replaceChildren();
  page = Math.min(page, Math.max(0, Math.ceil(runs.length / size) - 1));
  const from = full ? page * size : 0;
  const portion = runs.slice(from, full ? from + size : 5);
  for (const run of portion) {
    const row = make(table, 'tr', undefined, 'run');
    const start = make(make(row, 'td'), 'time', stamp(run.started));
    start.dateTime = run.started;
    make(start, 'span', day(run.started));
    make(make(row, 'td'), 'span', labels[run.status], 'pill ' + run.status);
    make(row, 'td', counts(run)).dataset.label = 'Matched';
    for (const [key, label] of [
      ['main', 'Main'],
      ['dnb', 'DnB'],
    ]) {
      const cell = make(row, 'td');
      cell.dataset.label = label;
      const change = run.playlists[key];
      if (!change || (!run.verified.includes(key) && run.mode !== 'preview')) {
        cell.textContent = '—';
        cell.title = change ? 'Unverified. See details for plan.' : 'No plan';
      } else if (change.add || change.remove) {
        deltas(cell, change);
        if (run.mode === 'preview') cell.title = 'Proposed only';
      } else cell.textContent = '0';
    }
    make(row, 'td', number(run.calls));
    make(row, 'td', duration(run.elapsed_ms));
    const button = make(make(row, 'td'), 'button', undefined, 'expander');
    button.setAttribute('aria-label', 'Run details for ' + day(run.started) + ' at ' + stamp(run.started));
    const icon = svg(button, 'svg', { viewBox: '0 0 24 24', 'aria-hidden': 'true' });
    svg(icon, 'path', { d: 'M5 9l7 7 7-7' });
    const open = expanded === run.started;
    button.setAttribute('aria-expanded', String(open));
    if (open) {
      row.classList.add('open');
      addDetails(make(table, 'tr', undefined, 'detail'), run);
    }
    row.onclick = () => {
      expanded = open ? null : run.started;
      const index = portion.indexOf(run);
      historyTable();
      table.querySelectorAll('button')[index].focus({ preventScroll: true });
    };
  }
  byId('empty').hidden = !!runs.length;
  text(
    'empty',
    filter === 'issues'
      ? 'No failed or blocked syncs in the saved history.'
      : 'No recorded runs in this view.',
  );
  byId('pager').hidden = !full || !runs.length;
  text('range', from + 1 + '–' + (from + portion.length) + ' of ' + runs.length);
  byId('prev').disabled = !page;
  byId('more').disabled = from + size >= runs.length;
}
function route() {
  const full = isHistory();
  const songs = isUnmatched();
  text('page-title', songs ? 'Unmatched songs' : full ? 'Run history' : 'Sync overview');
  text('activity-title', full ? 'Saved runs' : 'Recent runs');
  byId('overview').hidden = full || songs;
  byId('unmatched').hidden = !songs;
  byId('activity').hidden = songs;
  byId('health-summary').hidden = !full;
  byId('filters').hidden = !full;
  byId('all-runs').hidden = full;
  document.querySelector('nav [aria-current]')?.removeAttribute('aria-current');
  byId(songs ? 'unmatched-link' : full ? 'history-link' : 'overview-link').setAttribute(
    'aria-current',
    'page',
  );
  page = 0;
  expanded = null;
  if (data) render();
  window.scrollTo(0, 0);
}
function render() {
  exposure();
  if (isUnmatched()) return unmatched();
  if (!isHistory()) overview();
  historyTable();
}
async function refresh() {
  if (fetching) return;
  fetching = true;
  const ctrl = new AbortController();
  const timeout = setTimeout(() => ctrl.abort(), 8000);
  byId('refresh').disabled = true;
  try {
    const response = await fetch('/status.json', { cache: 'no-store', signal: ctrl.signal });
    if (!response.ok) throw new Error();
    const update = await response.json();
    if (!Array.isArray(update.runs) || !update.generated) throw new Error();
    const changed =
      !data ||
      data.runs[0]?.started !== update.runs[0]?.started ||
      data.runs.length !== update.runs.length ||
      data.unmatched?.started !== update.unmatched?.started;
    data = update;
    received = performance.now();
    offline = false;
    text('checked', 'Updated ' + clock.format(new Date(data.generated)));
    if (changed) render();
    else {
      exposure();
      if (!isHistory() && cursor === -1) draw();
    }
  } catch {
    offline = true;
    text('checked', 'Refresh failed');
    header(
      'offline',
      data
        ? 'Could not reach DietPi. Showing data from ' +
            day(data.generated) +
            ' at ' +
            stamp(data.generated) +
            '.'
        : 'Could not load the dashboard. Retrying in 30 seconds.',
    );
    if (!data) {
      text('empty', 'Run history unavailable');
      text('song-date', 'Song details unavailable');
    }
    text('next-detail', 'Schedule unavailable');
    text('timer', 'Last refresh failed');
  } finally {
    clearTimeout(timeout);
    byId('refresh').disabled = false;
    fetching = false;
  }
}
function controls(key, select) {
  const buttons = document.querySelectorAll('button[data-' + key + ']');
  buttons.forEach(
    (b) =>
      (b.onclick = () => {
        buttons.forEach((other) => other.setAttribute('aria-pressed', String(other === b)));
        select(b.dataset[key]);
      }),
  );
}
controls('metric', (key) => {
  metric = key;
  draw();
});
controls('period', (value) => {
  hours = Number(value);
  draw();
});
controls('filter', (value) => {
  filter = value;
  page = 0;
  expanded = null;
  if (data) historyTable();
});
byId('refresh').onclick = refresh;
byId('song-search').oninput = songList;
byId('song-reason').onchange = songList;
byId('prev').onclick = () => {
  page--;
  expanded = null;
  historyTable();
};
byId('more').onclick = () => {
  page++;
  expanded = null;
  historyTable();
};
const graph = byId('graph');
graph.onpointermove = (e) => {
  const x = e.clientX - graph.getBoundingClientRect().left;
  if (points.length)
    showTip(points.reduce((i, p, j) => (Math.abs(p.x - x) < Math.abs(points[i].x - x) ? j : i), 0));
};
graph.onpointerleave = graph.onblur = hideTip;
graph.onkeydown = (e) => {
  if (e.key === 'Escape') hideTip();
  if (e.key === 'ArrowRight' || e.key === 'ArrowLeft') {
    e.preventDefault();
    showTip(cursor < 0 ? points.length - 1 : cursor + (e.key === 'ArrowRight' ? 1 : -1));
  }
};
const wave = byId('waves');
for (let i = 1; i < 12; i++) {
  const path = wave.cloneNode(false);
  path.removeAttribute('id');
  path.setAttribute('transform', 'translate(0 ' + 6 * i + ')');
  wave.parentNode.append(path);
}
new ResizeObserver(draw).observe(graph);
window.addEventListener('hashchange', route);
document.addEventListener('visibilitychange', () => {
  if (!document.hidden) refresh();
});
route();
refresh();
setInterval(() => {
  if (!document.hidden) refresh();
}, 30000);
setInterval(exposure, 10000);
