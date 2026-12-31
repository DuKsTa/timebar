"use strict";
// Names and page titles come from websites, so they only ever go into the page as text, never as HTML.

const CATEGORIES = ["productive", "social", "entertainment", "neutral"];
const PRESETS = { today: "Today", yesterday: "Yesterday", 7: "7 days", 30: "30 days", 90: "90 days", all: "All" };
const LOG_ROWS = 25;
const $ = (id) => document.getElementById(id);

let data = null;
let latestRequest = 0;
const open = new Set(); // what's been expanded, so that a refresh doesn't close it

// --- Small helpers -----------------------------------------------------------

function fill(node, props, children) {
  for (const [key, value] of Object.entries(props || {})) {
    if (key.startsWith("on")) node.addEventListener(key.slice(2), value);
    else if (value !== undefined && value !== false) node.setAttribute(key, value === true ? "" : value);
  }
  node.append(...children.flat(Infinity).filter((child) => child !== null && child !== undefined));
  return node;
}
const h = (tag, props, ...children) => fill(document.createElement(tag), props, children);
const s = (tag, props, ...children) => fill(document.createElementNS("http://www.w3.org/2000/svg", tag), props, children);

const sum = (list) => list.reduce((a, b) => a + b, 0);
const total = (by) => sum(Object.values(by));
const capital = (text) => text[0].toUpperCase() + text.slice(1);
const plural = (n, word) => `${n.toLocaleString("en")} ${word}${n === 1 ? "" : "s"}`;
const percent = (x) => (x === null ? "–" : `${Math.round(x * 100)}%`);

function median(list) {
  const sorted = [...list].sort((a, b) => a - b);
  const middle = sorted.length >> 1;
  return sorted.length % 2 ? sorted[middle] : (sorted[middle - 1] + sorted[middle]) / 2;
}

function duration(secs) {
  if (secs === null) return "–";
  if (secs < 60) return `${Math.floor(secs)}s`;
  const minutes = Math.floor(secs / 60);
  return minutes < 60 ? `${minutes}m` : `${Math.floor(minutes / 60)}h ${String(minutes % 60).padStart(2, "0")}m`;
}

const toDate = (iso) => new Date(`${iso}T00:00`);
const toIso = (d) => `${d.getFullYear()}-${String(d.getMonth() + 1).padStart(2, "0")}-${String(d.getDate()).padStart(2, "0")}`;
const shift = (iso, days) => { const d = toDate(iso); d.setDate(d.getDate() + days); return toIso(d); };
const axisTime = (secs) => duration(secs).replace(" 00m", "");
const today = () => toIso(new Date());
const dayName = (iso) => toDate(iso).toLocaleDateString("en-GB", { weekday: "short", day: "numeric", month: "short" });
const shortDay = (iso) => toDate(iso).toLocaleDateString("en-GB", { day: "numeric", month: "short" });
const clock = (ts) => new Date(ts * 1000).toLocaleTimeString("en-GB", { hour: "2-digit", minute: "2-digit" });
const hourName = (hour) => `${String(hour).padStart(2, "0")}:00`;

function countBy(list, key) {
  const groups = new Map();
  for (const item of list) {
    const name = key(item);
    if (!groups.has(name)) groups.set(name, []);
    groups.get(name).push(item);
  }
  return [...groups].sort((a, b) => b[1].length - a[1].length);
}

// --- Date range: kept in the address, so that reload and Back work --------------

function rangeOf(key) {
  if (key === "today") return [today(), today()];
  if (key === "yesterday") return [shift(today(), -1), shift(today(), -1)];
  if (key === "all") return ["2000-01-01", today()];
  if (/^\d+$/.test(key)) return [shift(today(), 1 - Number(key)), today()];
  const [from, to] = key.split("..");
  return [from, to || from];
}
function currentKey() {
  const key = location.hash.slice(1);
  return key in PRESETS || /^\d{4}-\d\d-\d\d(\.\.\d{4}-\d\d-\d\d)?$/.test(key) ? key : "7";
}
const goTo = (from, to) => { location.hash = from === to ? from : `${from}..${to}`; };

function step(direction) {
  const length = data.days.length;
  const to = shift(data.to, direction * length);
  goTo(shift(data.from, direction * length), to > data.today ? data.today : to);
}

async function load() {
  const request = ++latestRequest;
  const [from, to] = rangeOf(currentKey());
  renderPresets();
  $("main").classList.add("loading");
  let result;
  try {
    const response = await fetch(`/api/data?${new URLSearchParams({ from, to })}`);
    result = await response.json();
  } catch {
    result = { error: "TimeBar isn't running. Open it, then choose Open Dashboard again." };
  }
  if (request !== latestRequest) return; // another range was chosen in the meantime
  $("main").classList.remove("loading");
  const nothing = !result.error && !total(result.totals);
  $("message").textContent = result.error || (nothing ? "Nothing was tracked in this period." : "");
  $("message").hidden = !$("message").textContent;
  $("main").hidden = Boolean(result.error) || nothing;
  if (result.error) return;
  data = result;
  renderRange();
  if (!nothing) render();
}

// --- Tooltip -----------------------------------------------------------------

// Each line is [value, label, category to show as a colour key].
function showTip(x, y, title, lines) {
  const tip = $("tooltip");
  tip.replaceChildren(h("div", { class: "title" }, title), ...lines.map(([value, label, category]) =>
    h("div", null, category ? h("i", { class: category }) : null, h("strong", null, value), h("span", null, label))));
  tip.hidden = false;
  const box = tip.getBoundingClientRect();
  tip.style.left = `${Math.max(8, Math.min(x + 14, innerWidth - box.width - 8))}px`;
  tip.style.top = `${y + 18 + box.height > innerHeight ? y - box.height - 12 : y + 18}px`;
}
const hideTip = () => { $("tooltip").hidden = true; };

function tipProps(title, lines) {
  return {
    onpointermove: (e) => showTip(e.clientX, e.clientY, title, lines),
    onpointerleave: hideTip,
    onfocus: (e) => {
      const box = e.target.getBoundingClientRect();
      if (e.target.matches(":focus-visible")) showTip(box.left, box.top + 20, title, lines);
    },
    onblur: hideTip,
  };
}
const categoryLines = (by) => CATEGORIES.filter((c) => by[c]).map((c) => [duration(by[c]), c, c]);

// --- Building blocks ---------------------------------------------------------

function table(headers, rows) {
  const cell = (tag) => (value, i) => h(tag, { class: i ? "number" : undefined }, value);
  return h("div", { class: "scroll" }, h("table", null,
    h("thead", null, h("tr", null, headers.map(cell("th")))),
    h("tbody", null, rows.map((row) => h("tr", null, row.map(cell("td")))))));
}

// A card with a heading. With `asTable`, it also gets a button that shows the numbers instead.
function card(id, title, subtitle, draw, asTable) {
  const node = $(id);
  const key = `table:${id}`;
  const body = h("div");
  const toggle = asTable && h("button", {
    "aria-pressed": String(open.has(key)),
    onclick: () => { toggleOpen(key); card(id, title, subtitle, draw, asTable); $(id).querySelector("button").focus(); },
  }, open.has(key) ? "Show chart" : "Show table");
  node.replaceChildren(h("div", { class: "head" },
    h("div", null, h("h3", null, title), h("p", { class: "sub" }, subtitle)), toggle || null), body);
  const content = open.has(key) && asTable ? asTable() : draw(body.clientWidth);
  body.append(...[content].flat(Infinity));
}
function toggleOpen(key) {
  if (!open.delete(key)) open.add(key);
}

const legend = (...extra) => h("div", { class: "legend" },
  CATEGORIES.map((c) => h("span", null, h("i", { class: c }), capital(c))), extra);

function niceStep(max, steps) {
  return steps.find((size) => max / size <= 4) || steps[steps.length - 1] * Math.ceil(max / steps[steps.length - 1] / 4);
}
const TIME_STEPS = [15, 30, 60, 300, 600, 900, 1800, 3600, 7200, 10800, 14400, 21600];
const NUMBER_STEPS = [1, 2, 5, 10, 20, 25, 50, 100, 200, 250, 500, 1000];

// Columns, each made of [category, value] parts. Items: {label, parts, tip: [title, lines], click}
function columns(width, items, { steps, format }) {
  const height = 190, left = 44, bottom = 22, top = 8;
  const plot = height - bottom - top;
  const highest = Math.max(...items.map((item) => sum(item.parts.map((part) => part[1]))), 0);
  const size = niceStep(highest || steps[0], steps);
  const max = Math.max(size, Math.ceil(highest / size) * size);
  const y = (value) => top + plot * (1 - value / max);
  const slot = (width - left) / items.length;
  const bar = Math.max(1, Math.min(24, slot - 2));
  const every = Math.ceil(Math.max(...items.map((item) => item.label.length)) * 7.5 / slot);
  const chart = s("svg", { viewBox: `0 0 ${width} ${height}`, height });
  for (let value = 0; value <= max; value += size) {
    chart.append(
      s("line", { class: value ? "gridline" : "baseline", x1: left, x2: width, y1: y(value), y2: y(value) }),
      s("text", { x: left - 8, y: y(value) + 4, "text-anchor": "end" }, value ? format(value) : "0"));
  }
  items.forEach((item, i) => {
    const x = left + slot * i + (slot - bar) / 2;
    const parts = item.parts.filter((part) => part[1] > 0);
    let base = 0;
    parts.forEach(([category, value], n) => {
      const isTop = n === parts.length - 1;
      const y0 = y(base), y1 = y(base += value);
      const tall = Math.max(0.5, y0 - y1 - (isTop || y0 - y1 < 4 ? 0 : 2)); // the gap between parts
      const r = isTop ? Math.min(4, bar / 2, tall) : 0;
      chart.append(s("path", { class: category, d:
        `M${x},${y0}v${r - tall}q0,${-r} ${r},${-r}h${bar - 2 * r}q${r},0 ${r},${r}v${tall - r}z` }));
    });
    if (i % every === 0) {
      chart.append(s("text", { x: x + bar / 2, y: height - 5, "text-anchor": "middle" }, item.label));
    }
    chart.append(s("rect", {
      class: item.click ? "hit link" : "hit", x: left + slot * i, y: top, width: slot, height: plot,
      tabindex: items.length <= 31 ? 0 : undefined, role: item.click ? "button" : "img",
      "aria-label": [item.tip[0], ...item.tip[1].map((line) => `${line[0]} ${line[1]}`)].join(", "),
      onclick: item.click, onkeydown: item.click && ((e) => { if (e.key === "Enter") item.click(); }),
      ...tipProps(...item.tip),
    }));
  });
  return chart;
}

// Horizontal bars. Items: {name, parts, values: [text], tip, small, detail}
function bars(items, labels, group) {
  const longest = Math.max(...items.map((item) => sum(item.parts.map((part) => part[1]))));
  const wide = labels.length === 4 ? " wide" : "";
  return h("div", { class: "rows" },
    h("div", { class: `row labels${wide}` }, labels.map((label) => h("span", null, label))),
    items.map((item) => {
      const key = `${group}:${item.name}`;
      const cells = [
        h("span", { class: "name", title: item.name }, item.name, item.small ? h("small", null, item.small) : null),
        h("span", { class: "bar" }, item.parts.filter((part) => part[1] > 0).map(([category, value]) => {
          const part = h("i", { class: category });
          part.style.width = `${100 * value / longest}%`;
          return part;
        })),
        item.values.map((value, i) => h("span", { class: i ? "muted" : undefined }, value)),
      ];
      if (!item.detail) return h("div", { class: `row${wide}`, ...tipProps(...item.tip) }, cells);
      const detail = h("div", { class: "pages", hidden: !open.has(key) }, item.detail());
      const row = h("button", {
        class: `row${wide}`, "aria-expanded": String(open.has(key)), ...tipProps(...item.tip),
        onclick: () => {
          toggleOpen(key);
          detail.hidden = !open.has(key);
          row.setAttribute("aria-expanded", String(open.has(key)));
        },
      }, cells);
      return h("div", null, row, detail);
    }));
}

const nothing = (text) => h("p", { class: "empty" }, text);

// --- The page ------------------------------------------------------------------

function render() {
  const oneDay = data.from === data.to;
  const pulls = data.log.filter((session) => session.pulled_to);
  hideTip();
  renderStats();
  $("trends").classList.toggle("single", oneDay);
  $("average").hidden = oneDay;
  if (oneDay) renderHours();
  else { renderDays(); renderAverage(); }
  renderTimeline();
  renderPulls(pulls);
  renderWhere();
  renderLog(oneDay);
}

function renderPresets() {
  const now = rangeOf(currentKey()).join();
  $("presets").replaceChildren(...["today", "yesterday", "7", "30", "90", "all"].map((key) => h("button", {
    "aria-pressed": String(rangeOf(key).join() === now), onclick: () => { location.hash = key; },
  }, PRESETS[key])));
}

function renderRange() {
  $("range").textContent = data.from === data.to ? dayName(data.from) : `${shortDay(data.from)} – ${shortDay(data.to)}`;
  $("earlier").disabled = data.from <= data.oldest;
  $("later").disabled = data.to >= data.today;
}

function renderStats() {
  const before = data.previous;
  const period = data.days.length === 1 ? "the day before" : `previous ${data.days.length} days`;
  const change = (now, then, format) => {
    if (now === null || !before || then === null) return null;
    const text = format(Math.abs(now - then));
    return now === then || /^0\D*$/.test(text) ? `same as ${period}` : `${now > then ? "↑" : "↓"} ${text} vs ${period}`;
  };
  const hours = data.totals.productive / 3600;
  const stats = [
    ["Tracked", duration(total(data.totals)), `${duration(data.totals.productive)} productive`],
    ["Focus", percent(data.focus), change(data.focus, before && before.focus, (x) => `${Math.round(x * 100)} pts`)],
    ["Average session", duration(data.average), change(data.average, before && before.average, duration)],
    ["Longest session", duration(data.longest), `of ${plural(data.sessions, "session")}`],
    ["Pulled away", `${data.pulled}×`, hours >= 0.25 ? `${(data.pulled / hours).toFixed(1)} per productive hour` : null],
  ];
  $("stats").replaceChildren(...stats.map(([label, value, note]) =>
    h("div", { class: "stat" }, h("span", null, label), h("strong", null, value), h("span", null, note || " "))));
}

function renderDays() {
  card("time", "Time per day", "Select a day to look at it on its own.", (width) => [
    columns(width, data.days.map((day) => ({
      label: shortDay(day.date),
      parts: CATEGORIES.map((c) => [c, day.totals[c]]),
      tip: [`${dayName(day.date)} · Focus ${percent(day.focus)}`, categoryLines(day.totals)],
      click: () => goTo(day.date, day.date),
    })), { steps: TIME_STEPS, format: axisTime }), legend(),
  ], () => table(["Day", ...CATEGORIES.map(capital), "Focus"], data.days.map((day) =>
    [dayName(day.date), ...CATEGORIES.map((c) => duration(day.totals[c])), percent(day.focus)])));
}

function renderAverage() {
  card("average", "Average session per day", "Higher means longer stretches without getting pulled away.", (width) =>
    columns(width, data.days.map((day) => ({
      label: shortDay(day.date),
      parts: [["productive", day.average || 0]],
      tip: [dayName(day.date), [[duration(day.average), "average session"], [duration(day.longest), "longest"],
        [`${day.pulled}×`, "pulled away"]]],
      click: () => goTo(day.date, day.date),
    })), { steps: TIME_STEPS, format: axisTime }),
  () => table(["Day", "Average", "Longest", "Sessions", "Pulled away"], data.days.map((day) =>
    [dayName(day.date), duration(day.average), duration(day.longest), day.sessions, day.pulled])));
}

function renderHours() {
  const hours = data.hours.map((by, hour) => ({ by, hour })).filter(({ by }) => total(by));
  const span = data.hours.map((by, hour) => ({ by, hour })).slice(hours[0].hour, hours[hours.length - 1].hour + 1);
  card("time", "Time per hour", "What each hour of the day went on.", (width) => [
    columns(width, span.map(({ by, hour }) => ({
      label: hourName(hour), parts: CATEGORIES.map((c) => [c, by[c] || 0]),
      tip: [`${hourName(hour)} – ${hourName((hour + 1) % 24)}`, categoryLines(by)],
    })), { steps: TIME_STEPS, format: axisTime }), legend(),
  ], () => table(["Hour", ...CATEGORIES.map(capital)], span.map(({ by, hour }) =>
    [hourName(hour), ...CATEGORIES.map((c) => duration(by[c] || 0))])));
}

// The timeline has its own days, so you can look closely at one without changing the rest of the page.
// null: the latest day in the page's period. "period": all of it. Otherwise a day, or "from..to".
let timelineChoice = null;
let timelineRequest = 0;

function timelineRange() {
  if (timelineChoice === "period") return [data.from, data.to];
  if (timelineChoice) return rangeOf(timelineChoice);
  const latest = data.timeline[data.timeline.length - 1].date;
  return [latest, latest];
}

function chooseTimeline(choice) {
  timelineChoice = choice;
  renderTimeline();
}

async function renderTimeline() {
  const request = ++timelineRequest;
  const [from, to] = timelineRange();
  renderTimelinePicker(from, to);
  let source = data;
  // What the page already has is enough, unless the days are outside its period or it left out the oldest ones.
  if (timelineChoice !== "period" && (from < data.timeline[0].date || to > data.to)) {
    $("timeline-body").classList.add("loading");
    try {
      source = await (await fetch(`/api/data?${new URLSearchParams({ from, to })}`)).json();
    } catch {
      source = { error: "TimeBar isn't running. Open it, then choose Open Dashboard again." };
    }
    if (request !== timelineRequest) return; // other days were chosen in the meantime
  }
  $("timeline-body").classList.remove("loading");
  $("timeline-note").textContent = "Each minute in the colour of what it mostly went on.";
  hideTip();
  if (source.error) {
    $("timeline-body").replaceChildren(nothing(source.error));
    return;
  }
  const inRange = (day) => day.date >= from && day.date <= to;
  const days = source.timeline.filter(inRange);
  if (!days.length) {
    $("timeline-body").replaceChildren(nothing(from === to ? "Nothing was tracked on this day." : "Nothing was tracked on these days."));
    return;
  }
  if (source.days.filter((day) => inRange(day) && total(day.totals)).length > days.length) {
    $("timeline-note").textContent += ` Showing the last ${days.length} days with activity.`;
  }
  $("timeline-body").replaceChildren(...drawTimeline(days, source.log, from === to, $("timeline-body").clientWidth));
}

function renderTimelinePicker(from, to) {
  const yesterday = shift(data.today, -1);
  const oneDay = from === to && timelineChoice !== "period";
  const named = { [data.today]: "Today", [yesterday]: "Yesterday" };
  const days = data.timeline.map((day) => day.date).reverse();
  if (oneDay && !days.includes(from)) days.push(from);
  const option = (value, text) => h("option", { value }, text);
  $("timeline-days").replaceChildren(
    option(data.today, "Today"), option(yesterday, "Yesterday"),
    h("optgroup", { label: "Day" }, days.filter((day) => !named[day]).map((day) => option(day, dayName(day)))),
    h("optgroup", { label: "Several days" },
      data.from === data.to ? null : option("period", `${shortDay(data.from)} – ${shortDay(data.to)}`),
      option("dates", "Choose dates…")));
  $("timeline-days").value = timelineChoice === "period" ? "period" : oneDay && !choosingDates ? from : "dates";
  $("timeline-dates").hidden = $("timeline-days").value !== "dates";
  for (const [id, value] of [["timeline-from", from], ["timeline-to", to]]) {
    $(id).min = data.oldest;
    $(id).max = data.today;
    if ($(id).value !== value) $(id).value = value;
  }
  $("timeline-earlier").disabled = from <= data.oldest;
  $("timeline-later").disabled = to >= data.today;
}

let choosingDates = false; // keeps the date boxes open, even if both have the same day in them

function stepTimeline(direction) {
  const [from, to] = timelineRange();
  const length = Math.round((toDate(to) - toDate(from)) / 86400000) + 1;
  const last = shift(to, direction * length);
  chooseTimeline(`${shift(from, direction * length)}..${last > data.today ? data.today : last}`);
}

function drawTimeline(days, log, oneDay, width) {
  const firstHour = Math.floor(Math.min(...days.map((day) => day.runs[0][0])) / 60);
  const lastHour = Math.ceil(Math.max(...days.map((day) => day.runs[day.runs.length - 1][1])) / 60);
  const from = firstHour * 60, length = (lastHour - firstHour) * 60;
  const label = oneDay ? 0 : 82;
  const w = width - label;
  const x = (minute) => w * (minute - from) / length;
  const strip = oneDay ? 40 : 12;
  const rows = days.map((day) => {
    const minute = (ts) => (ts - day.start) / 60;
    const sessions = log.filter((session) => minute(session.end) > 0 && minute(session.start) < 1440);
    const pulls = sessions.filter((session) => session.pulled_to && minute(session.end) < 1440);
    const chart = s("svg", { viewBox: `0 0 ${w} ${strip + 18}`, height: strip + 18, role: "img",
      "aria-label": `${dayName(day.date)}: ${plural(sessions.length, "session")}, pulled away ${pulls.length} times` });
    for (const [start, end, category] of day.runs) {
      chart.append(s("rect", { class: category, x: x(start), y: 8, width: x(end) - x(start) + 0.3, height: strip }));
    }
    for (const session of sessions) {
      const start = Math.max(0, minute(session.start)), end = Math.min(1440, minute(session.end));
      chart.append(s("rect", { class: "stretch", x: x(start), y: strip + 11, width: Math.max(1, x(end) - x(start)), height: 3 }));
    }
    for (const session of pulls) {
      chart.append(s("rect", { class: "tick", x: x(minute(session.end)) - 1, y: 0, width: 2, height: 7 }));
    }
    chart.addEventListener("pointermove", (e) => {
      const at = from + length * (e.clientX - chart.getBoundingClientRect().left) / w;
      const near = pulls.map((session) => [Math.abs(x(minute(session.end)) - x(at)), session]).sort((a, b) => a[0] - b[0])[0];
      const session = sessions.find((one) => minute(one.start) <= at && at <= minute(one.end));
      const run = day.runs.find(([start, end]) => start <= at && at < end);
      if (near && near[0] < 5) {
        const pull = near[1];
        showTip(e.clientX, e.clientY, `${clock(pull.end)} · Pulled away`, [[pull.pulled_to, `from ${pull.last}`, pull.pulled_category],
          [duration(pull.secs), "of work before it"], [duration(pull.distracted), "of distraction after it"]]);
      } else if (run || session) {
        showTip(e.clientX, e.clientY, clock(day.start + at * 60), [
          ...(run ? [["Mostly " + run[2], "", run[2]]] : []),
          ...(session ? [[duration(session.secs), `session, ${clock(session.start)} – ${clock(session.end)}`],
            ...session.work.slice(0, 3).map(([name, secs]) => [duration(secs), name])] : []),
        ]);
      } else hideTip();
    });
    chart.addEventListener("pointerleave", hideTip);
    return oneDay ? chart : h("div", { class: "day" },
      h("button", { onclick: () => { choosingDates = false; chooseTimeline(day.date); } }, dayName(day.date)), chart);
  });
  const every = [1, 2, 3, 4, 6].find((n) => w / (length / 60) * n >= 48) || 6;
  const axis = s("svg", { viewBox: `0 0 ${w} 18`, height: 18 });
  for (let hour = firstHour; hour <= lastHour; hour += every) {
    const anchor = hour === firstHour ? "start" : hour === lastHour ? "end" : "middle";
    axis.append(s("text", { x: x(hour * 60), y: 12, "text-anchor": anchor }, hourName(hour % 24)));
  }
  return [...rows, oneDay ? axis : h("div", { class: "day" }, h("span"), axis), legend(
    h("span", null, h("i", { class: "tick" }), "Pulled away"), h("span", null, h("i", { class: "line" }), "Focus session"))];
}

function renderPulls(pulls) {
  const none = () => nothing("You weren't pulled away in this period.");
  const typical = (list) => median(list.map((session) => session.distracted));
  const targets = countBy(pulls, (session) => session.pulled_to);
  const pairs = countBy(pulls, (session) => `${session.last} → ${session.pulled_to}`);
  const row = (what) => ([name, list]) => ({
    name, parts: [[list[0].pulled_category, list.length]], values: [list.length, duration(typical(list))],
    tip: [name, [[`${list.length}×`, `${percent(list.length / pulls.length)} of the times you were pulled away`, list[0].pulled_category],
      [duration(typical(list)), "typical time distracted"], [duration(sum(list.map((one) => one.distracted))), `distracted in total ${what}`]]],
  });

  $("insight").textContent = "";
  if (pulls.length >= 5) {
    const [name, list] = targets[0];
    const quick = pulls.filter((session) => session.secs < 60).length;
    $("insight").textContent = `${name} did it ${list.length} of ${pulls.length} times (${percent(list.length / pulls.length)}), `
      + `most often straight from ${countBy(list, (one) => one.last)[0][0]}. ${percent(quick / pulls.length)} of the time, `
      + "you'd been back at work for less than a minute.";
  }

  card("pulled-to", "What pulls you away", "What ended your session, and how long you were typically distracted before getting back to it.",
    () => (pulls.length ? bars(targets.slice(0, 10).map(row("afterwards")), ["", "", "Times", "Gone for"], "to") : none()));
  card("pulled-from", "What you were doing", "The last productive thing before it, and where you went.",
    () => (pulls.length ? bars(pairs.slice(0, 10).map(row("afterwards")), ["", "", "Times", "Gone for"], "pair") : none()));

  const edges = [["< 1m", 60], ["1–5m", 300], ["5–15m", 900], ["15–30m", 1800], ["30–60m", 3600], ["1h +", Infinity]];
  const buckets = edges.map(([label, end], i) => ({
    label, count: pulls.filter((one) => one.secs < end && one.secs >= (i ? edges[i - 1][1] : 0)).length }));
  card("pulled-after", "How long you'd been working", "Productive time in the session before you were pulled away.",
    (width) => (pulls.length ? columns(width, buckets.map(({ label, count }) => ({
      label, parts: [["productive", count]],
      tip: [`${label} of work`, [[`${count}×`, `pulled away, ${percent(count / pulls.length)}`]]],
    })), { steps: NUMBER_STEPS, format: String }) : none()),
    () => table(["Work before it", "Times"], buckets.map(({ label, count }) => [label, count])));

  const at = countBy(pulls, (session) => new Date(session.end * 1000).getHours());
  const hours = data.hours.map((by, hour) => {
    const count = (at.find(([one]) => one === hour) || [0, []])[1].length;
    const productive = by.productive || 0;
    return { hour, count, productive, rate: productive >= 900 ? count / (productive / 3600) : null };
  });
  card("pulled-when", "When it happens",
    "Times per hour of productive work, by time of day. Left blank with under 15 minutes of work.",
    (width) => (pulls.length ? columns(width, hours.map(({ hour, count, productive, rate }) => ({
      label: hourName(hour).slice(0, 2), parts: [["productive", rate || 0]],
      tip: [`${hourName(hour)} – ${hourName((hour + 1) % 24)}`, [[rate === null ? "–" : rate.toFixed(1), "per productive hour"],
        [`${count}×`, "pulled away"], [duration(productive), "productive"]]],
    })), { steps: NUMBER_STEPS, format: String }) : none()),
    () => table(["Hour", "Per productive hour", "Times", "Productive"], hours.map(({ hour, count, productive, rate }) =>
      [hourName(hour), rate === null ? "–" : rate.toFixed(1), count, duration(productive)])));
}

function renderWhere() {
  const all = total(data.totals);
  const row = (item) => ({
    name: item.name, small: item.unsorted ? "unsorted" : null,
    parts: CATEGORIES.map((c) => [c, item.by[c] || 0]), values: [duration(item.secs)],
    tip: [`${item.name} · ${percent(item.secs / all)} of your time`, categoryLines(item.by)],
    detail: item.pages && (() => item.pages.map(([title, secs]) =>
      h("div", null, h("span", { class: "name", title }, title), h("span", null, duration(secs))))),
  });
  const unsorted = sum(data.unsorted.map(([, secs]) => secs));
  $("unsorted").textContent = unsorted >= 60
    ? `${duration(unsorted)} is unsorted, mostly ${data.unsorted.slice(0, 3).map(([name]) => name).join(", ")}. It counts as `
      + "neutral, so it can't pull you away. To sort it, choose Edit Categories… in the TimeBar menu." : "";
  const long = (items) => items.filter((item) => item.secs >= 60);
  card("apps", "Applications", "Browsers are split by what you did in them.",
    () => (long(data.apps).length ? [bars(long(data.apps).map(row), ["", "", "Time"], "app"), legend()] : nothing("Nothing over a minute yet.")));
  card("sites", "Websites", "Select one to see its pages, or its channels for YouTube.",
    () => (long(data.sites).length ? [bars(long(data.sites).map(row), ["", "", "Time"], "site"), legend()] : nothing("Nothing over a minute yet.")));
}

function renderLog(oneDay) {
  const isShort = (session) => session.secs < 60;
  const showShort = open.has("log:short"), showAll = open.has("log:all");
  const matching = data.log.filter((session) => showShort || !isShort(session)).reverse();
  const shown = showAll ? matching : matching.slice(0, LOG_ROWS);
  const ending = (session) => {
    if (session.pulled_to) {
      return [h("i", { class: `dot ${session.pulled_category}` }), session.pulled_to, h("span", { class: "sub" }, ` from ${session.last}`)];
    }
    const going = Date.now() / 1000 - session.end < 300;
    return [h("span", { class: "sub" }, going ? "Still going" : "Time away")];
  };
  const more = (key, text) => h("button", { onclick: () => { toggleOpen(key); renderLog(oneDay); } }, text);
  const short = data.log.filter(isShort).length;
  card("log", "Focus sessions", "Newest first. “Time away” means 5 minutes without anything productive, such as a break.", () => [
    shown.length ? h("div", { class: "scroll" }, h("table", null,
      h("thead", null, h("tr", null, h("th", null, "When"), h("th", { class: "number" }, "Productive"),
        h("th", null, "Mostly on"), h("th", null, "Ended by"), h("th", { class: "number" }, "Distracted after"))),
      h("tbody", null, shown.map((session) => h("tr", null,
        h("td", { class: "when" }, `${oneDay ? "" : `${dayName(toIso(new Date(session.start * 1000)))}, `}${clock(session.start)} – ${clock(session.end)}`),
        h("td", { class: "number" }, duration(session.secs)),
        h("td", null, session.work.slice(0, 3).map(([name]) => name).join(", ")),
        h("td", null, ending(session)),
        h("td", { class: "number" }, session.distracted ? duration(session.distracted) : "–")))))) : nothing("No sessions of a minute or more."),
    h("div", { class: "more" },
      matching.length > LOG_ROWS ? more("log:all", showAll ? "Show fewer" : `Show all ${matching.length}`) : null,
      short ? more("log:short", showShort ? "Hide sessions under a minute" : `Include ${plural(short, "session")} under a minute`) : null),
  ]);
}

// --- Start ---------------------------------------------------------------------

$("earlier").addEventListener("click", () => step(-1));
$("later").addEventListener("click", () => step(1));
$("timeline-earlier").addEventListener("click", () => stepTimeline(-1));
$("timeline-later").addEventListener("click", () => stepTimeline(1));
$("timeline-days").addEventListener("change", (e) => {
  choosingDates = e.target.value === "dates";
  if (choosingDates) chooseTimeline(timelineRange().join(".."));
  else chooseTimeline(e.target.value);
});
for (const id of ["timeline-from", "timeline-to"]) {
  $(id).addEventListener("change", () => {
    const [from, to] = [$("timeline-from"), $("timeline-to")];
    if (!from.value || !to.value || !from.validity.valid || !to.validity.valid) return; // still typing
    chooseTimeline([from.value, to.value].sort().join(".."));
  });
}
addEventListener("hashchange", () => { timelineChoice = null; choosingDates = false; load(); });
document.addEventListener("visibilitychange", () => { if (!document.hidden) load(); });
const connection = new EventSource("/api/open"); // when the last page's connection closes, the server stops
let resizing;
let lastWidth = innerWidth;
addEventListener("resize", () => {
  if (innerWidth === lastWidth) return;
  lastWidth = innerWidth;
  clearTimeout(resizing);
  resizing = setTimeout(() => { if (data && !$("main").hidden) render(); }, 150);
});
load();
