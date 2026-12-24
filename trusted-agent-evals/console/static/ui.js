// Pieces shared by all screens. Text from the server is only ever set as text, never as HTML.

const SVG = "http://www.w3.org/2000/svg";

function make(node, props, kids) {
  for (const [k, v] of Object.entries(props || {})) {
    if (v === null || v === undefined || v === false) continue;
    if (k.startsWith("on")) node.addEventListener(k.slice(2), v);
    else node.setAttribute(k, v === true ? "" : v);
  }
  node.append(...kids.flat(3).filter((x) => x !== null && x !== undefined && x !== false));
  return node;
}
const h = (tag, props, ...kids) => make(document.createElement(tag), props, kids);
const s = (tag, props, ...kids) => make(document.createElementNS(SVG, tag), props, kids);

// -- words and numbers ----------------------------------------------------------------------

const none = "–";
const money = (v) => (v === null || v === undefined ? none
  : v === 0 ? "$0" : (v < 0 ? "-$" : "$") + Math.abs(v).toLocaleString("en-US", Math.abs(v) >= 1
    ? { minimumFractionDigits: 2, maximumFractionDigits: 2 } : { minimumFractionDigits: 4, maximumFractionDigits: 4 }));
const share = (v, d = 1) => (v === null || v === undefined ? none : (v * 100).toFixed(d) + "%");
const count = (v) => Math.round(v || 0).toLocaleString("en-US");
const plural = (n, one, many = one + "s") => `${count(n)} ${Math.round(n) === 1 ? one : many}`;
const when = (t) => (t ? new Date(t).toLocaleString([], { month: "short", day: "numeric", hour: "2-digit", minute: "2-digit" }) : none);
const day = (t) => new Date(t + "T12:00").toLocaleDateString([], { month: "short", day: "numeric" });
const words = (t) => (t || "").replaceAll("_", " ");
const mark = (kind, text) => h("span", { class: "mark " + kind, "data-icon": { good: "✓", bad: "✕", wait: "•" }[kind] }, text);

// -- talking to the server ------------------------------------------------------------------

class Failed extends Error {
  constructor(status, message) { super(message); this.status = status; }
}

async function api(path, body) {
  const options = body === undefined ? {} : {
    method: "POST", body: JSON.stringify(body), headers: { "content-type": "application/json", "x-console": "1" },
  };
  let r;
  try { r = await fetch("/api/" + path, options); } catch { throw new Failed(0, "The server cannot be reached."); }
  const data = await r.json().catch(() => ({}));
  if (!r.ok) throw new Failed(r.status, typeof data.detail === "string" ? data.detail : "Something went wrong.");
  return data;
}

// -- pieces ---------------------------------------------------------------------------------

/** A titled part of a screen. No box: space and a heading are enough to tell parts apart. */
const part = (title, sub, ...kids) => h("section", { class: "part" }, title && h("h2", {}, title), sub && h("p", { class: "sub" }, sub), kids);
const box = (...kids) => h("section", { class: "box" }, kids);
const stat = (label, value, note, to) => h(to ? "a" : "div", { class: "stat", href: to }, h("div", { class: "label" }, label), h("div", { class: "value" }, value), note && h("div", { class: "note" }, note));
const stats = (...kids) => h("div", { class: "stats" }, kids);
const more = (title, ...kids) => h("details", {}, h("summary", {}, title), kids);
const empty = (text, ...kids) => h("div", { class: "empty" }, h("p", {}, text), kids);
const link = (to, ...text) => h("a", { href: "#" + to }, text);

function table(columns, rows, empty = "Nothing here yet.", kind = "") {
  if (!rows.length) return h("p", { class: "muted" }, empty);
  return h("div", { class: "scroll" }, h("table", { class: kind },
    h("thead", {}, h("tr", {}, columns.map(([name, , num]) => h("th", { class: num && "num", scope: "col" }, name)))),
    h("tbody", {}, rows.map((r) => h("tr", {}, columns.map(([, get, num]) => h("td", { class: num && "num" }, get(r))))))));
}

function button(text, action, props = {}) {
  const error = h("span", { class: "error small", role: "alert" });
  const b = h("button", { type: "button", ...props, onclick: async () => {
    b.disabled = true; error.textContent = "";
    try { await action(); } catch (e) { error.textContent = e.message; } finally { b.disabled = false; }
  } }, text);
  return h("span", { class: "row" }, b, error);
}

/** Ask in the page itself. Resolves to true only when the person agrees. */
function agree(question, yes) {
  return new Promise((done) => {
    const box = h("dialog", { "aria-label": question }, h("p", {}, question), h("div", { class: "row" },
      h("button", { type: "button", class: "main", onclick: () => box.close("yes") }, yes), h("button", { type: "button", onclick: () => box.close("") }, "Cancel")));
    box.addEventListener("close", () => { box.remove(); done(box.returnValue === "yes"); });
    document.body.append(box); box.showModal();
  });
}

/** A form or a list on top of the page. Returns a function that closes it. */
function sheet(title, ...kids) {
  const top = h("dialog", { class: "sheet", "aria-label": title }, h("div", { class: "row apart" }, h("h2", {}, title), h("button", { type: "button", class: "plain", "aria-label": "Close", onclick: () => top.close() }, "✕")), kids);
  top.addEventListener("close", () => top.remove());
  document.body.append(top); top.showModal();
  return () => top.close();
}

const tip = document.getElementById("tip");
function showTip(event, ...kids) {
  tip.replaceChildren(...kids.flat());
  tip.hidden = false;
  const box = tip.getBoundingClientRect();
  tip.style.left = Math.min(event.clientX + 14, innerWidth - box.width - 8) + "px";
  tip.style.top = Math.max(8, event.clientY - box.height - 12) + "px";
}
const hideTip = () => { tip.hidden = true; };

function bars(rows, format) {
  const most = Math.max(...rows.map((r) => r.value), 1e-9);
  return h("div", {}, rows.map((r) => {
    const fill = h("div", { class: "fill" });
    fill.style.width = `${(r.value / most) * 78}%`;
    return h("div", { class: "bar", onpointermove: (e) => showTip(e, h("b", {}, format(r.value)), r.tip || r.name), onpointerleave: hideTip },
      h("div", {}, r.name), h("div", { class: "track" }, fill, h("span", { class: "num small" }, format(r.value))));
  }));
}

function lineChart(days, series, format) {
  const W = Math.min(1000, innerWidth - 32), H = W > 600 ? 230 : 190, L = 58, R = 14, T = 12, B = 26;
  const x = (i) => L + (i * (W - L - R)) / Math.max(1, days.length - 1);
  const top = Math.max(...series.flatMap((k) => k.values.filter((v) => v !== null)), 1e-9);
  const size = 10 ** Math.floor(Math.log10(top / 4));
  const step = [1, 2, 2.5, 5, 10].map((m) => m * size).find((v) => v * 4 >= top);
  const y = (v) => H - B - (v / (step * 4)) * (H - T - B);
  const every = Math.ceil(days.length / (W > 600 ? 8 : 4));
  const hair = s("line", { class: "hair", y1: T, y2: H - B, visibility: "hidden" });
  const lines = series.map((k, n) => {
    let d = "", pen = "M";
    k.values.forEach((v, i) => { if (v === null) pen = "M"; else { d += `${pen}${x(i)} ${y(v)}`; pen = "L"; } });
    const last = k.values.findLastIndex((v) => v !== null);
    return [s("path", { class: `line s${n + 1}`, d }), last >= 0 && s("circle", { class: `dot f${n + 1}`, cx: x(last), cy: y(k.values[last]), r: 5 })];
  });
  const show = (i, e) => {
    hair.setAttribute("x1", x(i)); hair.setAttribute("x2", x(i)); hair.setAttribute("visibility", "visible");
    showTip(e, h("div", { class: "muted" }, day(days[i])), series.map((k, n) => k.values[i] !== null
      && h("div", {}, h("i", { class: "k" + (n + 1) }), h("b", {}, format(k.values[i])), k.name)).filter(Boolean));
  };
  const leave = () => { hideTip(); hair.setAttribute("visibility", "hidden"); };
  let at = days.length - 1;
  const svg = s("svg", {
    viewBox: `0 0 ${W} ${H}`, role: "img", tabindex: 0, "aria-label": series.map((k) => k.name).join(" and ") + " by day. The table below has the values.",
    onpointermove: (e) => {
      const box = svg.getBoundingClientRect();
      at = Math.round((((e.clientX - box.left) / box.width) * W - L) / ((W - L - R) / Math.max(1, days.length - 1)));
      at = Math.max(0, Math.min(days.length - 1, at)); show(at, e);
    },
    onpointerleave: leave, onblur: leave,
    onkeydown: (e) => {
      const move = { ArrowLeft: -1, ArrowRight: 1 }[e.key];
      if (!move) return;
      e.preventDefault(); at = Math.max(0, Math.min(days.length - 1, at + move));
      const box = svg.getBoundingClientRect();
      show(at, { clientX: box.left + (x(at) / W) * box.width, clientY: box.top + 40 });
    },
  },
  [0, 1, 2, 3, 4].map((n) => [s("line", { class: n ? "grid" : "base", x1: L, x2: W - R, y1: y(step * n), y2: y(step * n) }),
    s("text", { x: L - 8, y: y(step * n) + 4, "text-anchor": "end" }, "$" + (step * n).toFixed(step < 0.1 ? 2 : step < 1 ? 1 : 0))]),
  days.map((d, i) => i % every === 0 && s("text", { x: x(i), y: H - 6, "text-anchor": i ? "middle" : "start" }, day(d))),
  hair, lines);
  return h("div", {},
    series.length > 1 && h("div", { class: "legend" }, series.map((k, n) => h("span", {}, h("i", { class: "k" + (n + 1) }), k.name))),
    svg, h("details", {}, h("summary", {}, "Show as a table"),
      table([["Day", (r) => day(r.d)], ...series.map((k) => [k.name, (r) => (k.values[r.i] === null ? none : format(k.values[r.i])), true])], days.map((d, i) => ({ d, i })))));
}

const verdict = (r) => (r.severity ? mark("bad", words(r.severity)) : r.passed === true ? mark("good", "Correct")
  : r.passed === false ? mark("bad", "Wrong") : mark("wait", "Not verified yet"));

export { h, s, none, money, share, count, plural, when, day, words, mark, Failed, api, part, box, stat, stats, more, empty, link, table, button, agree, sheet, tip, showTip, hideTip, bars, lineChart, verdict };
