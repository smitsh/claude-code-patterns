// The console. Text from the server is only ever set as text, never as HTML.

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

const card = (title, sub, ...kids) => h("section", { class: "card" }, title && h("h2", {}, title), sub && h("div", { class: "sub" }, sub), kids);
const tile = (label, value, note) => h("div", { class: "card tile" }, h("div", { class: "label" }, label), h("div", { class: "value" }, value), h("div", { class: "note" }, note));
const heading = (title, text) => h("header", {}, h("h1", {}, title), h("p", {}, text));

function table(columns, rows, empty = "Nothing here yet.") {
  if (!rows.length) return h("p", { class: "muted" }, empty);
  return h("div", { class: "scroll" }, h("table", {},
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
  const W = 760, H = 250, L = 58, R = 14, T = 12, B = 26;
  const x = (i) => L + (i * (W - L - R)) / Math.max(1, days.length - 1);
  const top = Math.max(...series.flatMap((k) => k.values.filter((v) => v !== null)), 1e-9);
  const size = 10 ** Math.floor(Math.log10(top / 4));
  const step = [1, 2, 2.5, 5, 10].map((m) => m * size).find((v) => v * 4 >= top);
  const y = (v) => H - B - (v / (step * 4)) * (H - T - B);
  const every = Math.ceil(days.length / 7);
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

// -- screens --------------------------------------------------------------------------------

const screens = {
  today: { name: "Today", needs: "overview", live: true, async draw() {
    const items = await api("today");
    const tone = { urgent: ["bad", "Now"], soon: ["wait", "Soon"], info: ["good", "When you like"] };
    return [heading("Today", "Everything that needs a person, and nothing else. An item disappears once its cause is gone."),
      items.length ? items.map((x) => card(x.title, null, h("p", {}, mark(...tone[x.level])), h("p", {}, x.detail), h("p", {}, h("strong", {}, "What to do: "), x.action),
        h("div", { class: "row" }, x.screen && allowed(x.screen) && h("a", { href: "#" + x.screen }, `Open ${screens[x.screen].name}`), x.since && h("span", { class: "small muted" }, `Since ${when(x.since)}`),
          x.alert_id && me.may.includes("review") && button("I've dealt with it", async () => { await api(`alerts/${x.alert_id}/seen`, {}); await render(); })))) : card(null, null, h("p", {}, mark("good", "Nothing needs you right now")))];
  } },

  business: { name: "Business results", needs: "overview", async draw() {
    const [r, w] = await Promise.all([api("business"), api("worth")]), can = allowed("business", "release"), i = { ...r.inputs };
    const spent = { replays: "Replays to find and prove changes", judge: "The judge's own calls", drafting: "Drafting rubrics and rulebooks", training: "Training own models", running: "Running this platform", fee: "What this platform costs" };
    const names = { hourly_cost: "Cost of an hour of staff time ($)", minutes_per_case: "Minutes for a person to do one case", minutes_per_review: "Minutes to review a held action", minutes_per_rework: "Minutes to put a wrong answer right", cost_per_severe_error: "Cost of one severe error ($)", cases_per_month: "Cases a month (0: go by the last week)", fee_per_month: "What this platform costs a month ($)", platform_per_month: "Servers and storage for it a month ($)" };
    const costs = { models: "Models", reviews: "Reviewing held actions", handed_over: "Cases passed on to a person", rework: "Putting wrong answers right", severe: "Severe errors" };
    return [heading("Business results", `What the last ${r.window_days} days cost and delivered, with people's time included.`),
      r.ready ? h("div", { class: "tiles" }, tile("Cost per case solved by the agent", r.per_resolved === null ? none : money(r.per_resolved), `Of which models: ${money(r.model_cost_per_case)} a case`),
        tile("Saved against doing it all by hand", money(r.saved), `By hand: ${money(r.by_people)}. With the agent: ${money(r.total)}`), tile("Staff time saved", plural(r.hours_saved, "hour"), "After reviews, rework and cases passed on"),
        tile("Solved without a person", count(r.resolved), `Of ${plural(r.cases, "finished case")}`)) : card("Fill in your own figures first", null, h("p", {}, "The console knows what models cost, not what your people's time costs. No result is shown until you give at least the first two figures.")),
      h("div", { class: "split" }, r.ready && card("Where the money goes", null, table([["", (x) => costs[x[0]]], ["Cost", (x) => money(x[1]), true]], Object.entries(r.costs))),
        card("Your figures", can ? null : "An approver can change these.", h("div", { class: "form" }, Object.entries(names).map(([k, t]) => h("label", {}, t, h("input", { type: "number", min: 0, step: "any", value: i[k], disabled: !can, oninput: (e) => { i[k] = Number(e.target.value) || 0; } }))),
          can && button("Save", async () => { await api("business", i); await render(); }, { class: "main" })))),
      card("Does the platform pay for itself?", `Everything spent to find and prove savings in the last ${w.window_days} days is charged against them.`,
        h("div", { class: "tiles" }, tile("Saved on models", money(w.saved), "Against the agent as it was"), tile("Spent to get there", money(Object.values(w.costs).reduce((a, b) => a + b, 0)), `${plural(w.replays, "replay")}, fees and running costs`),
          tile(w.net >= 0 ? "Left over" : "Not earned back yet", money(w.net), "Saved less spent, last 30 days"),
          tile("At your volume", money(w.monthly_net), `A month, after costs. ${count(w.cases_per_month)} cases, ${w.given_volume ? "as you stated" : "at last week's pace"}. ${w.payback_days === null ? "It does not pay for itself at this volume." : `One-off costs are earned back in ${plural(w.payback_days, "day")}.`}`)),
        h("details", {}, h("summary", {}, "What was spent"), table([["", (x) => spent[x[0]]], ["Cost", (x) => money(x[1]), true]], Object.entries(w.costs)),
          w.break_even_cases !== null && h("p", { class: "small muted" }, `It pays for itself from about ${plural(w.break_even_cases, "case")} a month, with one-off costs spread over a year.`))),
      h("p", { class: "small muted" }, `How this is worked out: ${count(r.verified)} of ${plural(r.cases, "finished case")} have a verified outcome, and the rest are assumed to go the same way. Cases passed on are charged as if a person did them from the start. ${r.unfinished ? `${plural(r.unfinished, "unfinished task")} not counted.` : ""}`)];
  } },

  hints: { name: "Worth a look", needs: "review", live: true, async draw() {
    const r = await api("hints");
    return [heading("Worth a look", "Other systems hint that something went wrong here, such as a reopened ticket or an error, and nobody has verified the outcome. A hint never counts by itself; your answer does."),
      r.tasks.length ? card(null, null, r.tasks.map((x) => { const pick = h("select", { "aria-label": "Right answer" }, r.decisions.map((d) => h("option", { value: d, ...(d === x.decision ? { selected: true } : {}) }, d))), note = h("input", { type: "text", "aria-label": "Why", placeholder: "Why (optional)" });
        return h("div", { class: "case wide" }, h("div", {}, h("strong", {}, x.run_id ? h("a", { href: "#traces/" + x.run_id }, x.task || "Task") : x.task), ` The agent decided ${x.decision || "nothing"}.`, h("ul", { class: "small" }, x.signals.slice(-4).map((s) => h("li", {}, s)))),
          h("div", { class: "row" }, pick, note, button("This is right", async () => { await api("hints/" + x.task_id, { decision: pick.value, note: note.value || null }); await render(); }))); })) : card(null, null, h("p", { class: "muted" }, "Nothing to look at. Hints arrive from your connections, or from any system that posts to /v1/signals."))];
  } },

  connectors: { name: "Connections", needs: "review", async draw() {
    const r = await api("connectors"), can = allowed("connectors", "release");
    const about = { outcomes: "Verified outcomes: grade tasks", signals: "Hints: show where to look", documents: "A policy: for the rulebook", traces: "Past agent work: to replay" };
    const form = h("div", { class: "form" }), result = h("div", {});
    const show = (k) => {
      const f = {}, text = (key, label, value = "", hint = "") => h("label", {}, label, (f[key] = h("input", { type: "text", value, placeholder: hint })));
      const use = h("select", {}, k.gives.map((g) => h("option", { value: g }, about[g])));
      const read = () => { const pairs = Object.fromEntries((f.values ? f.values.value : "").split(",").map((x) => x.split("=").map((y) => y.trim())).filter((x) => x.length === 2 && x[0]));
        return { name: f.name.value.trim(), type: k.type, use: use.value, settings: Object.fromEntries(k.settings.map((s) => [s, f["s:" + s].value.trim()])), secrets: Object.fromEntries(k.secrets.map((s) => [s, f["k:" + s].value.trim()])),
          mapping: { external_id: f.external_id ? f.external_id.value : "external_id", at: f.at && f.at.value ? f.at.value : null, value: f.value ? f.value.value || null : null, values: use.value === "outcomes" ? pairs : {} } }; };
      const maps = k.gives.includes("signals");
      form.replaceChildren(h("h3", {}, k.title), k.note ? h("p", { class: "small muted" }, k.note) : "", h("label", {}, "What it is for", use), text("name", "Name", k.type), ...k.settings.map((s) => text("s:" + s, s.replaceAll("_", " "))),
        ...k.secrets.map((s) => text("k:" + s, `Environment variable that holds the ${s.replaceAll("_", " ")}`, `${k.type}_${s}`.toUpperCase())),
        ...(maps ? [text("external_id", "Field with the case number", k.fields.external_id || "external_id"), text("at", "Field with the time", k.fields.at || ""), text("value", "Field that says how it went", k.fields.value || ""), text("values", "For verified outcomes: what its values mean", "", `for example solved = ${r.decisions[0]}, reopened = ${r.decisions.at(-1)}`)] : []),
        h("div", { class: "row" }, button("Try it", async () => { const t = await api("connectors/test", read()); result.replaceChildren(h("p", {}, `${plural(t.rows, "row")} read, ${count(t.matched)} belong to a task known here.`), t.values.length ? h("p", {}, `Values found: ${t.values.join(", ")}`) : "", h("details", {}, h("summary", {}, "Fields"), h("ul", { class: "small" }, Object.entries(t.fields).map(([n, y]) => h("li", {}, h("code", {}, n), ` ${y}`))))); }),
          button("Save", async () => { await api("connectors", read()); await render(); }, { class: "main" })), result);
      form.scrollIntoView({ block: "nearest" });
    };
    const groups = [...new Set(r.kinds.map((k) => k.group))];
    return [heading("Connections", "Bring in what other systems know: verified outcomes, hints, policies and past agent work. Rows are matched to tasks by your own case number."),
      r.connections.length > 0 && card("Connected", null, table([["Name", (x) => h("div", {}, x.connection.name, h("div", { class: "small muted" }, x.connection.type))], ["For", (x) => about[x.connection.use]], ["Last read", (x) => (!x.state.last ? "not yet" : h("div", {}, x.state.error ? mark("bad", "Failed") : mark("good", when(x.state.last)), h("div", { class: "small muted" }, x.state.error || Object.entries(x.state.counts || {}).map(([k, v]) => `${count(v)} ${k}`).join(", "))))],
        ["", (x) => can && h("div", { class: "row" }, x.connection.use !== "documents" && button("Read now", async () => { await api(`connectors/${x.connection.name}/sync`, {}); await render(); }), button("Remove", async () => { if (await agree(`Remove ${x.connection.name}? What it already brought in stays.`, "Remove")) { await api(`connectors/${x.connection.name}/remove`, {}); await render(); } }))]], r.connections)),
      can && card("Add a connection", "Secrets stay in environment variables; only their names are kept here.", groups.map((g) => h("div", {}, h("h3", {}, g), h("div", { class: "row" }, r.kinds.filter((k) => k.group === g).map((k) => h("button", { type: "button", onclick: () => show(k) }, k.title))))), form),
      card("Anything else", null, h("p", {}, "Any system that can call a webhook, such as Segment, can post to ", h("code", {}, "/v1/outcomes"), " or ", h("code", {}, "/v1/signals"), " on the gateway. Alerts and daily numbers go out to Datadog, Splunk, New Relic, PagerDuty and Slack once their keys are set."))];
  } },

  edges: { name: "Invented cases", needs: "review", async draw() {
    const r = await api("edges");
    const waiting = r.cases.filter((x) => x.status === "proposed"), kept = r.cases.filter((x) => x.status === "confirmed");
    const change = (x) => h("div", { class: "small muted" }, Object.entries(x.changes).map(([k, v]) => `${k} = ${JSON.stringify(v)}`).join(", "));
    return [heading("Invented cases", "Situations your past work never contained: right at a limit, or with two rules pulling different ways. They are finished tasks with a few facts changed, and stay apart from real work."),
      card(null, null, h("div", { class: "row" }, r.rulebook ? button("Invent cases from the rulebook", async () => { await api("edges/invent", {}); await render(); }, { class: waiting.length ? "" : "main" }) : h("p", {}, "Approve a rulebook first: its limits show where the difficult cases are."),
        kept.length > 0 && button(`Test the live setup on ${plural(kept.length, "case")}`, async () => { await api("edges/test", {}); await render(); }, { class: "main" }))),
      waiting.length > 0 && card("What is the right answer?", "A case counts only once you have said so.", waiting.map((x) => { const pick = h("select", { "aria-label": "Right answer" }, r.decisions.map((d) => h("option", { value: d, ...(d === x.proposed ? { selected: true } : {}) }, d)));
        return h("div", { class: "case wide" }, h("div", {}, h("strong", {}, x.what), change(x), h("div", { class: "small" }, x.proposed ? `The rulebook says ${x.proposed}: ${x.because}` : x.because)), h("div", { class: "row" }, pick, button("Confirm", async () => { await api("edges/" + x.task_id, { decision: pick.value }); await render(); }), button("Makes no sense", async () => { await api("edges/" + x.task_id, { decision: null }); await render(); }))); })),
      kept.length > 0 && card("Confirmed", null, table([["Case", (x) => h("div", {}, x.what, change(x))], ["Right answer", (x) => h("div", {}, x.decided, h("div", { class: "small muted" }, x.decided_by))], ["Last test", (x) => (!x.last ? "not tested yet" : h("div", {}, x.last.passed ? mark("good", "Right") : mark("bad", x.last.decision ? `Answered ${x.last.decision}` : `No valid answer (${x.last.status})`), h("div", { class: "small muted" }, x.last.config)))]], kept))];
  } },

  evidence: { name: "Evidence", needs: "release", async draw() {
    const days = h("select", { id: "e-days" }, [30, 90, 180, 365].map((d) => h("option", { value: d, ...(d === 90 ? { selected: true } : {}) }, `Last ${d} days`)));
    return [heading("Evidence", "One file for auditors, risk and legal: who approved what, on which test results, and every action that was stopped or reviewed."),
      card("Make a pack", "It holds no customer content. Each file is listed with its hash and the list is signed, so later changes can be found with agenteval evidence --check.", h("div", { class: "row" }, h("label", { for: "e-days" }, "Period"), days,
        button("Download", async () => { const a = h("a", { href: `/api/evidence?days=${days.value}`, download: "" }); document.body.append(a); a.click(); a.remove(); }, { class: "main" }))),
      card("What is in it", null, h("ul", {}, ["A one-page summary", "Every release test with its results, checks and approver", "Every gradual rollout, stage by stage", "Every action that was stopped, or that a person allowed or refused", "Outages and where calls went", "The console's log of who did what", "The rulebooks, judge rubrics, agent rules and approved models"].map((x) => h("li", {}, x))))];
  } },

  overview: { name: "Overview", needs: "overview", live: true, async draw() {
    const o = await api("overview");
    const before = o.before.cost_per_task, after = o.after && o.after.cost_per_task;
    const bad = (t) => (t.graded ? `${count(t.severe)} in ${plural(t.graded, "verified task")}` : "no verified tasks");
    const asked = ["pending", "approved", "rejected", "expired"].reduce((n, k) => n + (o.actions[k] || 0), 0);
    const todo = [
      o.actions.pending && [`${plural(o.actions.pending, "action")} waiting for a person`, "review"],
      o.open_incidents && [`${plural(o.open_incidents, "model")} down; backups are answering`, "reliability"],
      o.to_approve && [`${plural(o.to_approve, "tested change")} could be made live`, "releases"],
      o.ungraded && [`${plural(o.ungraded, "task")} without a verified outcome yet`, null],
    ].filter(Boolean);
    return [heading("Overview", `What the agent costs, whether it still gets things right, and what needs a decision. Last ${o.window_days} days.`),
      card(null, null, h("div", { class: "hero" },
        h("div", {}, h("div", { class: "muted" }, "Proven cut in cost per successful task"), h("div", { class: "value" }, o.proven ? share(o.proven.cut) : none)),
        h("p", { class: "why" }, o.proven
          ? `Measured by running the live release and the setup it replaced on the same ${count(o.proven.tasks)} past tasks. The true figure is very likely between ${share(o.proven.low)} and ${share(o.proven.high)}. Success went from ${share(o.proven.success_before)} to ${share(o.proven.success_after)}. Approved by ${o.proven.approved_by}.`
          : "Nothing is proven until a change passes the release gate and someone approves it."))),
      h("div", { class: "tiles" },
        tile("Spend", money(o.total.cost), plural(o.total.tasks, "task")),
        tile("Saved so far", o.saving ? money(o.saving.so_far) : none, "Live tasks since the release, against the earlier cost per task"),
        tile("Saving per month (estimate)", o.saving ? money(o.saving.monthly) : none, `If volume stays at ${count(o.monthly_tasks)} tasks a month`),
        tile("Success rate", share((o.after || o.before).success), o.after ? `${share(o.before.success)} before the release` : "Tasks with a verified outcome"),
        tile("Severe errors", count(o.total.severe), o.after ? `Before: ${bad(o.before)}. Now: ${bad(o.after)}` : bad(o.before)),
        tile("Risky actions stopped", count(o.actions.blocked), `${count(asked)} more sent to a person first`),
        tile("Tasks kept running by failover", count(o.failover.tasks), plural(o.failover.calls, "call") + " moved to a backup model")),
      h("div", { class: "split" },
        card("Cost per task", "Average of all live tasks started that day.", lineChart(o.days.map((d) => d.day), [
          { name: "Agent as it was", values: o.days.map((d) => (d.tasks_before ? d.before / d.tasks_before : null)) },
          { name: "After the release", values: o.days.map((d) => (d.tasks_after ? d.after / d.tasks_after : null)) }], money)),
        card("Needs attention", null, todo.length ? h("ul", { class: "plain" }, todo.map(([t, to]) => h("li", {}, to && allowed(to) ? h("a", { href: "#" + to }, t) : t))) : h("p", { class: "muted" }, "Nothing right now.")),
      ),
      after && before && h("p", { class: "muted small" }, `Live traffic agrees with the test: ${money(before)} per task before, ${money(after)} now. The live figure also moves with the mix of tasks; the proven one does not, because both sides ran the same tasks.`)];
  } },

  savings: { name: "Savings", needs: "overview", async draw() {
    const w = await api("waste");
    if (!w) return [heading("Savings", "No waste report yet. Run `agenteval suggest` on a frozen set of past tasks.")];
    const m = w.cache_misses;
    const label = { changing_text: "Text that changes near the start", unstable_order: "Tools or fields in changing order", history_rewritten: "History rewritten by the agent", expired: "Cache expired between calls", routed_elsewhere: "Sent to a server without the cache" };
    const found = [...m.causes.map((c) => ({ name: label[c.cause], value: c.cost_per_task })),
      ...w.large_results.map((x) => ({ name: `Large results from ${x.tool}`, value: x.cost_per_task, tip: "bulky fields: " + (x.drop.join(", ") || "none") })),
      ...w.stale_history.map((x) => ({ name: `Old results from ${x.tool} sent again`, value: x.cost_per_task }))].sort((a, b) => b.value - a.value);
    return [heading("Savings", `Where the money goes, from ${plural(w.tasks, "past task")} at ${money(w.cost_per_task)} each. ${share(w.cache_hit, 0)} of input was read from the cheaper cache.`),
      card("Avoidable cost per task", "These overlap, so they do not add up. Each is an estimate until its fix has been tested.", bars(found, money)),
      card("Fixes, each tested on its own", "Replayed on past tasks of the development set. The ones that passed were combined and tested again before the final test.",
        table([["Change", (r) => h("div", {}, h("div", {}, r.what), h("code", { class: "muted" }, r.config))],
          ["Result", (r) => h("div", {}, r.result === "ship" ? mark("good", "Passed") : mark("bad", "Dropped"), r.failed.map((f) => h("div", { class: "small muted" }, f)))],
          ["Cost cut", (r) => share(r.cut), true], ["Tasks", (r) => count(r.tasks), true]], w.tried, "No fixes tried yet."))];
  } },

  whatif: { name: "What if", needs: "overview", async draw() {
    const w = await api("whatif");
    const picked = { drop_fields: {}, move_changing_text: false, fixed_order: false, compact_after: null, model: null, small_model: null, small_steps: [] };
    const answer = h("div", { "aria-live": "polite" });
    let turnNo = 0, last = null;
    const changed = () => { turnNo += 1; last = null; estimate(turnNo); };
    const tick = (id, text, note, set) => h("label", { class: "tick", for: id }, h("input", { type: "checkbox", id, onchange: (e) => { set(e.target.checked); changed(); } }), h("span", {}, text, note && h("span", { class: "small muted" }, " " + note)));
    const pick = (id, text, choices, set) => h("label", { class: "field", for: id }, text, h("select", { id, onchange: (e) => { set(e.target.value || null); changed(); } }, choices.map(([v, t]) => h("option", { value: v }, t))));
    const small = w.models.filter((m) => m.size === "small");
    const bulky = w.tools.map((t) => ({ ...t, fields: t.fields.filter((f) => f.tokens >= 20) })).filter((t) => t.fields.length);
    async function estimate(mine) {
      let e;
      try { e = await api("whatif/estimate", picked); } catch (x) { if (mine === turnNo) answer.replaceChildren(h("p", { class: "muted" }, x.message === "nothing has been changed yet" ? "Choose a change to see what it would do." : x.message)); return; }
      if (mine !== turnNo) return;
      last = e;
      const names = [...new Set([...Object.keys(e.now.parts), ...Object.keys(e.then.parts)])];
      const most = Math.max(...names.map((n) => Math.max(e.now.parts[n] || 0, e.then.parts[n] || 0)));
      const bar = (v, k) => h("div", { class: "track" }, h("div", { class: "lane" }, h("div", { class: "fill " + k, "data-w": v / most })), h("span", { class: "small" }, count(v)));
      const rows = names.map((n) => h("div", { class: "bar pair" }, h("span", {}, n), h("div", {}, bar(e.now.parts[n] || 0, "k1"), bar(e.then.parts[n] || 0, "k2"))));
      answer.replaceChildren(
        h("div", { class: "hero" }, h("div", {}, h("div", { class: "small muted" }, "Estimated cost change"), h("div", { class: "value" }, `${e.cut >= 0 ? "−" : "+"}${share(Math.abs(e.cut))}`)),
          h("div", { class: "why" }, h("p", {}, `${money(e.now.cost)} → ${money(e.then.cost)} per task. Input ${count(e.now.input)} → ${count(e.then.input)} tokens, ${share(e.now.cached / e.now.input, 0)} → ${share(e.then.cached / e.then.input, 0)} read from the cache.`),
            h("p", { class: "small muted" }, `Worked out from ${plural(e.tasks, "recorded task")}, without calling a model. For the setup as it is, the same method comes within ${share(Math.abs(e.error))} of the real bill. It assumes the agent takes the same steps, and says nothing about whether its answers stay right.`))),
        h("h3", {}, "What the context is made of, tokens sent per task"),
        h("div", { class: "legend" }, h("span", {}, h("i", { class: "k1" }), "Now"), h("span", {}, h("i", { class: "k2" }), "With the change")), h("div", {}, rows),
        allowed("whatif", "release") ? h("div", { class: "row" }, button(`Test it on ${plural(w.dataset_tasks, "past task")}`, async () => {
          if (last !== e) return;
          if (await agree(`Replay ${plural(w.dataset_tasks, "past task")} with this change? It calls the models, up to three times per task at about ${money(e.then.cost)} each, and carries out no real action.`, "Start the test")) { await api("whatif/test", picked); await render(); }
        }, { class: "main" })) : h("p", { class: "small muted" }, "An approver can test this on past tasks."));
      for (const x of answer.querySelectorAll("[data-w]")) x.style.width = Math.max(0.3, x.dataset.w * 100) + "%";
    }
    const tests = h("div", {});
    const showTests = (rows) => tests.replaceChildren(table([["Change", (r) => h("div", {}, h("div", {}, r.what), h("code", { class: "muted" }, r.config))],
      ["Result", (r) => (r.left ? mark("wait", `${plural(r.left, "replay")} to go`) : h("div", {}, r.result === "ship" ? mark("good", "Quality held") : mark("bad", "Did not pass"), r.failed.map((f) => h("div", { class: "small muted" }, f))))],
      ["Measured cost cut", (r) => (r.left ? none : share(r.cost.cut)), true], ["Success", (r) => (r.left ? none : `${share(r.success.baseline)} → ${share(r.success.candidate)}`), true]], rows, "Nothing tested yet."));
    showTests(w.tests);
    const again = async () => { if (!tests.isConnected) return; const n = await api("whatif").catch(() => null); if (n) showTests(n.tests); if (!n || n.tests.some((t) => t.left)) setTimeout(again, 4000); };
    if (w.tests.some((t) => t.left)) setTimeout(again, 4000);
    answer.replaceChildren(h("p", { class: "muted" }, "Choose a change to see what it would do."));
    return [heading("What if", "Try a different context setup. You get an estimate at once, and proof only by replaying past tasks. Nothing here changes what is live."),
      h("div", { class: "split even" }, card("Change the context", null,
        bulky.map((t) => h("fieldset", {}, h("legend", {}, "Leave out of ", h("code", {}, t.tool), " results"), t.fields.map((f, i) => tick(`f-${t.tool}-${i}`, f.field, `about ${count(f.tokens)} tokens each time`, (on) => {
          const now = new Set(picked.drop_fields[t.tool] || []); if (on) now.add(f.field); else now.delete(f.field); picked.drop_fields[t.tool] = [...now]; })))),
        h("fieldset", {}, h("legend", {}, "Order"), w.changing_text.length > 0 && tick("w-move", "Move changing text to the end", w.changing_text.map((x) => x.replace(/^\^/, "")).join(" "), (on) => { picked.move_changing_text = on; }),
          tick("w-order", "Send tools and fields in a fixed order", "", (on) => { picked.fixed_order = on; })),
        h("fieldset", {}, h("legend", {}, "Old results and models"),
          pick("w-old", "Shorten old tool results, when that pays", [["", "Never"], ["3", "After 3 more calls"], ["5", "After 5 more calls"]], (v) => { picked.compact_after = v && Number(v); }),
          pick("w-model", "Model for every step", [["", "As it is"], ...w.models.map((m) => [m.model, m.model])], (v) => { picked.model = v; }),
          small.length > 0 && h("div", {}, h("div", { class: "small muted" }, `Or only these steps on ${small[0].model}`), w.steps.map((x, i) => tick(`s-${i}`, h("code", {}, x.step_type), "", (on) => {
            const now = new Set(picked.small_steps); if (on) now.add(x.step_type); else now.delete(x.step_type); picked.small_steps = [...now]; picked.small_model = now.size ? small[0].model : null; }))))),
        card("Estimate", null, answer)),
      card("Tests", "Replayed on development tasks with the recorded tool answers. A change that holds up here still has to pass the release gate on tasks nobody has tuned against.", tests)];
  } },

  own: { name: "Own models", needs: "overview", async draw() {
    const r = await api("specialists"), can = allowed("own", "release"), picked = new Set(), box = h("div", {});
    const names = Object.entries(r.clouds).flatMap(([c, x]) => x.bases.map((b) => [c, b]));
    const compare = async () => {
      if (!picked.size) { box.replaceChildren(); return; }
      const offers = await api("specialists/offers", { steps: [...picked] });
      const name = h("input", { type: "text", "aria-label": "Name", placeholder: "Name, such as order-lookup" }), ok = h("input", { type: "checkbox" }), anyway = h("input", { type: "checkbox" });
      const where = h("select", { "aria-label": "Neocloud" }, names.map(([c, b], n) => h("option", { value: n }, `${b} at ${c}`)));
      const scale = (o) => (o.cases_per_month ? r.cases_per_month / o.cases_per_month : 1);
      box.replaceChildren(h("h3", {}, "What these steps cost"), table([["At", (o) => h("div", {}, o.cloud, h("div", { class: "small muted" }, o.base))], ["Today, a month", (o) => money(o.now * scale(o)), true], ["There, per token", (o) => (o.per_token === null ? none : money(o.per_token * scale(o))), true],
        ["There, one GPU", (o) => (o.dedicated === null ? none : money(o.dedicated)), true], ["A GPU is cheaper from", (o) => (o.break_even_calls_per_day === null ? none : `${count(o.break_even_calls_per_day)} calls a day`), true]], offers, "No neocloud is set up. List one in NEOCLOUDS."),
        ...offers.filter((o) => o.gpus).map((o) => h("p", {}, h("strong", {}, `${o.base} at ${o.cloud}: `), `${plural(o.gpus.gpus, "GPU")} would carry the busiest minutes alone, ${share(o.gpus.used, 0)} used on average, for ${money(o.gpus.gpu_cost)} a month. `,
          o.gpus.mix && (o.gpus.mix.gpus ? `Cheapest: ${plural(o.gpus.mix.gpus, "GPU")}, with ${share(o.gpus.mix.per_token_calls)} of calls paid per token, for ${money(o.gpus.mix.cost)}.` : `Cheapest: no GPU of your own, all paid per token, for ${money(o.gpus.mix.cost)}.`))),
        h("p", { class: "small muted" }, `At ${count(r.cases_per_month)} cases a month. Token prices only; the replays measure the real difference.`),
        can && names.length > 0 && h("div", { class: "form" }, h("label", {}, "Name", name), h("label", {}, "Train", where),
          h("label", { class: "check" }, ok, " My company agrees to train on these verified examples there, and the terms of the model that wrote them allow it."), h("label", { class: "check" }, anyway, " Go ahead even if it won't pay for itself soon."),
          h("div", { class: "row" }, button("Export the examples and train", async () => { const [cloud, base] = names[where.value]; await api("specialists", { name: name.value.trim(), steps: [...picked], cloud, base, agreed: ok.checked, anyway: anyway.checked }); await render(); }, { class: "main" }))));
    };
    const one = (d) => { const t = d.test || d.dev, served = h("input", { type: "text", "aria-label": "Its name at the cloud", placeholder: "Its name at the cloud" });
      const titles = { training: `${d.name} is being trained`, exported: `${d.name} waits for you to train it`, testing: `Testing ${d.name} on your past work`, stopped: `${d.name} was stopped` };
      return card(titles[d.status] || (d.verdict === "switch" ? `${d.name} is ready to take over` : d.dev || d.test ? `${d.name} did not hold up` : `${d.name} is not worth switching to`), `${d.base} at ${d.cloud}, for ${d.steps.join(", ")}. Trained on ${plural(d.examples, "example")} from ${plural(d.tasks, "verified task")}, agreed by ${d.by}.`,
        d.status === "testing" && h("p", {}, mark("wait", d.stage || "Waiting for a worker")), d.why && h("p", {}, d.why),
        t && t.cut !== null && h("div", { class: "tiles" }, tile("Cost per successful task", `${money(t.cost_before)} → ${money(t.cost)}`, `${share(Math.abs(t.cut))} ${t.cut >= 0 ? "lower" : "higher"} than what is live, on ${plural(t.tasks, "past task")} it never saw`), tile("Success", `${share(t.success_before)} → ${share(t.success)}`, `${plural(t.worse, "case")} worse, ${count(t.better)} better`),
          tile("Severe errors", `${share(t.severe_before, 2)} → ${share(t.severe, 2)}`, "Share of runs"), d.monthly_saving !== null && tile("Saving per month (estimate)", money(d.monthly_saving), `Training cost ${money(d.training_cost)}`)),
        t && t.failed.length > 0 && h("ul", {}, t.failed.map((f) => h("li", {}, f))), d.still_uploaded > 0 && d.status !== "training" && h("p", {}, mark("bad", "The examples could not be deleted at the cloud. Remove them there.")),
        d.approved_by && h("p", {}, mark("good", `Approved by ${d.approved_by}`)),
        can && d.status === "exported" && h("div", { class: "row" }, served, button("It is trained", async () => { await api(`specialists/${d.id}/register`, { served_as: served.value.trim() }); await render(); })),
        can && d.verdict === "switch" && !d.approved_by && button("Start the switch", async () => { if (await agree(`Use ${d.name} for ${d.steps.join(", ")}? It begins with a small share of new tasks and grows only while it holds up. The model that does these steps today stays as its backup. Your name is recorded.`, "Start")) { await api(`releases/${d.evidence}/approve`, {}); await render(); } }, { class: "main" })); };
    return [heading("Own models", "Narrow steps that are always answered the same few ways don't need a large model. Train a small one on your verified work, prove it on tasks it never saw, and move over gradually."),
      r.models.map(one), card("Steps worth a model of their own", "The best ones cost a lot in total, are answered alike, and have plenty of verified examples.", table([["", (x) => can && h("input", { type: "checkbox", "aria-label": x.step, onchange: async (e) => { (e.target.checked ? picked.add(x.step) : picked.delete(x.step)); await compare(); } })], ["Step", (x) => h("div", {}, h("code", {}, x.step), h("div", { class: "small muted" }, x.model))],
        ["Share of model cost", (x) => share(x.share), true], ["Cost per call", (x) => money(x.cost_per_call), true], ["Answered alike", (x) => (x.alike === null ? none : h("div", {}, share(x.alike, 0), h("div", { class: "small muted" }, x.usual))), true], ["Verified examples", (x) => count(x.examples), true]], r.steps, "No live tasks yet."), box)];
  } },

  modelday: { name: "New models", needs: "overview", live: true, async draw() {
    const r = await api("modelday"), days = r.days.filter((d) => ["new", "price", "asked"].includes(d.reason));
    const reason = { new: "New in the catalog", price: "Its price changed", asked: "Asked for by a person" };
    const one = (d) => {
      const t = d.result && d.result.test, box = h("div", {});
      const said = (x) => Object.entries(x.decisions).map(([k, n]) => (n > 1 ? `${k} (${n}×)` : k)).join(", ");
      const side = (x, name) => h("div", {}, h("div", { class: "small muted" }, name), h("strong", {}, said(x)), " ", x.severe && mark("bad", "Severe"),
        h("div", { class: "small" }, typeof x.answer === "string" ? x.answer : x.answer.message || JSON.stringify(x.answer)), h("a", { class: "small", href: "#traces/" + x.run_id }, "Full conversation"));
      const showCases = async () => {
        const list = await api(`modelday/${d.id}/cases`);
        const part = (kind, title) => { const xs = list.filter((x) => x.kind === kind); return xs.length > 0 && h("div", {}, h("h3", {}, title), xs.map((x) => h("div", { class: "case" },
          h("div", {}, h("div", { class: "small muted" }, x.task), "Should be ", h("strong", {}, x.verified)), side(x.live, "Live today"), side(x.new, d.model)))); };
        box.replaceChildren(...[part("worse", `Past cases ${d.model} gets wrong and today's setup gets right`), part("better", `Past cases ${d.model} gets right and today's setup gets wrong`), !list.length && h("p", { class: "muted" }, "None: both setups gave the same results.")].filter(Boolean));
      };
      const title = d.status === "running" ? `Testing ${d.model} on your past work` : d.verdict === "switch" ? `Switch ${d.result.where} to ${d.model}` : `Don't switch to ${d.model}`;
      return card(d.status === "stopped" ? `${d.model} could not be tested` : title, `${reason[d.reason]}, ${when(d.at)}${d.provider ? `, from ${d.provider}` : ""}.`,
        d.status === "running" && h("p", {}, mark("wait", d.stage[0].toUpperCase() + d.stage.slice(1)), " You don't have to stay here."),
        d.why && h("p", {}, d.why),
        t && h("div", { class: "tiles" }, tile("Cost per successful task", `${money(t.cost_before)} → ${money(t.cost)}`, `${share(Math.abs(t.cut))} ${t.cut >= 0 ? "lower" : "higher"}, measured on ${plural(t.tasks, "past task")}`),
          tile("Success", `${share(t.success_before)} → ${share(t.success)}`, `${plural(t.worse, "case")} worse, ${count(t.better)} better`),
          tile("Severe errors", `${share(t.severe_before, 2)} → ${share(t.severe, 2)}`, "Share of runs"),
          tile("Saving per month (estimate)", money(d.monthly_saving), `At ${count(r.monthly_tasks)} tasks a month`)),
        t && t.failed.length > 0 && h("ul", {}, t.failed.map((f) => h("li", {}, f))),
        d.tried && h("details", {}, h("summary", {}, "What was tried"), table([["New model for", (x) => h("div", {}, x.where, h("div", { class: "small muted" }, x.steps.join(", ")))], ["Estimated cut", (x) => share(x.estimated_cut), true],
          ["Development tasks", (x) => (x.dev ? h("div", {}, x.dev.result === "ship" ? mark("good", "Passed") : mark("bad", "Dropped"), h("div", { class: "small muted" }, `${share(x.dev.cut)} cheaper, success ${share(x.dev.success)}`)) : none)],
          ["Test set", (x) => (x.test ? (x.test.result === "ship" ? mark("good", "Passed") : mark("bad", "Blocked")) : none)]], d.tried),
          d.test_set_uses > 0 && h("p", { class: "small muted" }, `This test set has now judged ${plural(d.test_set_uses, "change")}. Freeze a fresh one from time to time, because a set that is used often becomes easier to pass by luck.`)),
        d.outdated && h("p", {}, mark("wait", "What is live has changed since this test, so the comparison is out of date.")),
        d.approved_by && h("p", {}, mark("good", `Approved by ${d.approved_by}`)),
        d.evidence && h("div", { class: "row" }, d.verdict === "switch" && !d.approved_by && !d.outdated && allowed("modelday", "release") && button("Start the switch", async () => {
          if (await agree(`Use ${d.model} for ${d.result.where}? It begins with a small share of new tasks and grows only while it holds up. Your name is recorded.`, "Start")) { await api(`releases/${d.evidence}/approve`, {}); await render(); } }, { class: "main" }),
          allowed("modelday", "traces") && button("Compare the answers side by side", showCases)), box);
    };
    return [heading("New models", "When a model is added or a price changes, it is tried on your own past work, and the verdict lands here. Nothing switches until a person says so."),
      r.can_launch && allowed("modelday", "release") && !r.days.some((d) => d.model === "next-model") && card("Try a model launch", "Demo only. A provider releases next-model at a third of the price. It takes a minute or two to test.", button("Launch next-model", async () => { await api("demo/launch", {}); await new Promise((ok) => setTimeout(ok, 1500)); await render(); }, { class: "main" })),
      !r.automatic && card(null, null, h("p", {}, "Automatic tests are off. Set MODEL_DAY_BUDGET to what one test may cost.")),
      days.length ? days.map(one) : card(null, null, h("p", { class: "muted" }, "No new model or price since the last look."))];
  } },

  moves: { name: "Vendors", needs: "overview", live: true, async draw() {
    const r = await api("moves"), can = allowed("moves", "release"), ready = r.models.filter((m) => m.approved);
    const choose = (label, list) => h("select", { "aria-label": label }, list.map((x) => h("option", { value: x }, x)));
    const busy = (d) => d.status === "queued" || d.status === "running";
    const state = (d) => busy(d) && h("p", {}, mark("wait", d.stage[0].toUpperCase() + d.stage.slice(1)), " You don't have to stay here.");
    const leave = (d) => { const tried = d.tried && d.tried[0], t = tried && (tried.test || tried.dev);
      const title = busy(d) ? `Testing work without ${d.leaving}` : d.status === "stopped" ? `Leaving ${d.leaving} could not be tested` : d.verdict === "switch" ? `You can leave ${d.leaving}` : d.verdict === "none" ? `${d.leaving} is not in use` : `Leaving ${d.leaving} would cost quality`;
      return card(title, `Its work would go to ${d.model}. Asked for by ${d.by}, ${when(d.at)}.`, state(d), d.why && h("p", {}, d.why),
        t && h("div", { class: "tiles" }, tile("Cost per successful task", `${money(t.cost_before)} → ${money(t.cost)}`, `${share(Math.abs(t.cut))} ${t.cut >= 0 ? "lower" : "higher"}, measured on ${plural(t.tasks, "past task")}`), tile("Success", `${share(t.success_before)} → ${share(t.success)}`, `${plural(t.worse, "case")} worse, ${count(t.better)} better`), tile("Severe errors", `${share(t.severe_before, 2)} → ${share(t.severe, 2)}`, "Share of runs")),
        t && t.failed.length > 0 && h("ul", {}, t.failed.map((f) => h("li", {}, f))),
        d.backup_of && d.backup_of.length > 0 && h("p", {}, mark("wait", `${d.backup_of.join(", ")} would lose a backup. Name another one in the catalog first.`)),
        d.approved_by && h("p", {}, mark("good", `Approved by ${d.approved_by}`)),
        can && d.verdict === "switch" && !d.approved_by && !d.outdated && button("Start the switch", async () => { if (await agree(`Move everything ${d.leaving} does to ${d.model}? It begins with a small share of new tasks and grows only while it holds up. Your name is recorded.`, "Start")) { await api(`releases/${d.evidence}/approve`, {}); await render(); } }, { class: "main" })); };
    const accept = (d) => card(busy(d) ? `Testing ${d.model} against the agreed terms` : d.status === "stopped" ? `${d.model} could not be tested` : d.verdict === "accept" ? `${d.model} meets the terms` : `${d.model} does not meet the terms`, `Acceptance test, asked for by ${d.by}, ${when(d.at)}.`, state(d), d.why && h("p", {}, d.why),
      d.checks && table([["Term", (x) => x.name], ["Result", (x) => (x.passed ? mark("good", "Met") : mark("bad", "Not met"))], ["Measured", (x) => x.detail]], d.checks));
    const from = choose("Leave", [...new Set(r.models.flatMap((m) => [m.provider, m.name]))]), to = choose("Move its work to", ready.map((m) => m.name)), vendor = choose("Agent or model", ready.map((m) => m.name)), t = r.terms;
    const fits = () => { const gone = r.models.find((m) => m.name === from.value); for (const x of to.options) x.disabled = r.models.some((m) => m.name === x.value && (gone ? m === gone : m.provider === from.value)); if (to.selectedOptions[0].disabled) to.value = ([...to.options].find((x) => !x.disabled) || {}).value; };
    from.addEventListener("change", fits); fits();
    return [heading("Vendors", "Change providers, or hold a vendor's agent to agreed terms, on your own past work first."),
      can && h("div", { class: "tiles" }, card("Leave a provider", "Finds what would happen if everything it does moved elsewhere.", h("div", { class: "form" }, h("label", {}, "Leave", from), h("label", {}, "Move its work to", to), h("div", { class: "row" }, button("Test it", async () => { await api("moves/leave", { leaving: from.value, to: to.value }); await render(); }, { class: "main" })))),
        card("Acceptance test", `At least ${share(t.min_success)} success and at most ${share(t.max_severe_rate, 2)} severe errors, proven on ${count(t.needed)} or more cases.`, h("div", { class: "form" }, h("label", {}, "Agent or model", vendor), h("div", { class: "row" }, button("Test it", async () => { await api("moves/accept", { model: vendor.value }); await render(); }, { class: "main" }))))),
      r.moves.map((d) => (d.reason === "leaving" ? leave(d) : accept(d)))];
  } },

  models: { name: "Models", needs: "overview", async draw() {
    const m = await api("models");
    const state = { proven: ["good", "Proven on the test set"], screened: ["wait", "Passed on development tasks"], try: ["wait", "Worth testing"], keep: ["wait", "Keep"] };
    return [heading("Models", "The best model for a step is the cheapest one that kept quality when your own past tasks were replayed. Until that has been tested, a saving is only an estimate."),
      card("Which model for which step", `Based on ${plural(m.report_tasks, "past task")}. Savings compare with the agent as it was, one step at a time and before any other fix, so they do not add up with those.`,
        table([["Step", (r) => h("code", {}, r.step_type)], ["Share of cost", (r) => share(r.share, 0), true], ["Was", (r) => r.current],
          ["Recommended", (r) => h("strong", {}, r.recommended)], ["Evidence", (r) => mark(...state[r.status])],
          ["Saving per task", (r) => (r.saving_per_task ? money(r.saving_per_task) : none), true], ["Why", (r) => h("span", { class: "small" }, r.why)]], m.steps, "No waste report yet.")),
      card("Approved models", "US dollars per million tokens. Only models cleared for customer data can be used at all.",
        table([["Model", (r) => r.model], ["Provider", (r) => r.provider], ["Customer data", (r) => (r.approved ? mark("good", "Cleared") : mark("bad", "Not cleared"))],
          ["Input", (r) => "$" + r.input.toFixed(2), true], ["Cached input", (r) => "$" + r.cached.toFixed(2), true], ["Output", (r) => "$" + r.output.toFixed(2), true]], m.catalog))];
  } },

  reliability: { name: "Reliability", needs: "overview", live: true, async draw() {
    const r = await api("reliability");
    const both = [["Tasks that used a backup", r.with_failover], ["Other tasks on the same setup", r.without]];
    return [heading("Reliability", "A model that fails is skipped, and its calls move to the backups at a pace that starts low and doubles every ten seconds, within their limits. Urgent calls go first; what fits nowhere waits briefly and is then refused with a time to retry. A recovered model gets its tasks back in steps."),
      r.gateways > 0 && card("Right now", `As reported by ${plural(r.gateways, "gateway process", "gateway processes")} in the last seconds.`,
        table([["Model", (x) => x.model], ["State", (x) => (!x.now ? none : { up: mark("good", "Up"), slowed: mark("wait", "Slowed down by the provider"), returning: mark("wait", `Returning: ${share(x.now.share)} of its tasks`), down: mark("bad", "Down") }[x.now.state])],
          ["Calls a second", (x) => (x.now ? x.now.per_second.toFixed(1) : none), true], ["Allowed", (x) => (x.now && x.now.allowed !== null ? x.now.allowed.toFixed(1) : "no known limit"), true], ["Waiting", (x) => (x.now ? count(x.now.waiting) : none), true]], r.models),
        h("p", { class: "small muted" }, `Since the gateway started: ${count(r.pressure.moved)} calls moved, ${count(r.pressure.waited)} waited their turn, ${count(r.pressure.throttled)} throttled by a provider, ${count(r.pressure.retried)} retried, ${count(r.pressure.refused)} refused.`)),
      card("Failover paths", "A backup takes traffic only if it is cleared for customer data and has passed the release gate on your tasks.",
        r.models.map((m) => h("div", { class: "path" }, m.path.map((n, i) => [i > 0 && h("span", { class: "muted" }, "→ then"),
          h("div", { class: "node" + (n.usable ? "" : " off") }, h("div", {}, h("strong", {}, n.model), " ", (r.models.find((x) => x.model === n.model).state === "down") ? mark("bad", "Down") : mark("good", "Up")),
            h("div", { class: "small muted" }, n.usable ? n.provider : `${n.provider}; not used: ${n.why_not}`))]),
        m.path.length === 1 && h("span", { class: "muted small" }, "no backup set")))),
      r.outages && allowed("releases", "release") && card("Try an outage", "Demo only. New tickets arrive every few seconds; watch their calls move to the backup.", h("div", { class: "row" }, r.providers.map((p) => {
        const down = r.outages.includes(p);
        return button(`${down ? "Bring back" : "Take down"} ${p}`, async () => { await api("demo/outage", { provider: p, down: !down }); await render(); });
      }))),
      card("Outages", null, table([["Model", (x) => x.model], ["Moved to", (x) => x.backup || h("span", { class: "error" }, "no usable backup")], ["Cause", (x) => x.reason], ["From", (x) => when(x.from)], ["Until", (x) => (x.to ? when(x.to) : mark("bad", "Still down"))]], r.incidents, "No outages so far.")),
      card("What failover did to cost and quality", "Last 30 days.", table([["", (x) => x[0]], ["Tasks", (x) => count(x[1].tasks), true], ["Cost per task", (x) => money(x[1].cost_per_task), true], ["Success", (x) => share(x[1].success), true], ["Verified", (x) => count(x[1].graded), true], ["Severe errors", (x) => count(x[1].severe), true]], both))];
  } },

  releases: { name: "Releases", needs: "overview", live: true, async draw() {
    const r = await api("releases");
    const can = me.may.includes("release");
    return [heading("Releases", "Every change is compared with the agent as it was on the same frozen past tasks. All checks must pass, and then a named person decides."),
      card(null, null, h("div", { class: "row apart" }, h("div", {}, "Live now: ", h("strong", {}, r.active || "the agent as it is"), r.passthrough && h("span", {}, " ", mark("wait", "paused: requests go through unchanged"))),
        can && h("div", { class: "row" }, r.active && button("Roll back", async () => {
          if (await agree(`Go back to ${r.previous || "the agent as it was"} for new tasks?`, "Roll back")) { await api("rollback", {}); await render(); }
        }), button(r.passthrough ? "Resume the release" : "Pause all changes", async () => { await api("passthrough", { on: !r.passthrough }); await render(); })))),
      r.rollouts.slice(0, 5).map((x) => { const n = x.numbers, pct = (s, k) => (s.graded ? share(s[k] / s.graded) : none); const name = { running: `${x.config} is on trial with ${share(x.share)} of new tasks`, finished: `${x.config} went fully live`, reverted: `${x.config} was stepped back automatically`, stopped: `${x.config} was stopped` }[x.status];
        return card(name, `Approved by ${x.approved_by}. New tasks are split at random between it and ${x.control === "as-is" ? "the agent as it is" : x.control}.`,
          x.status === "running" && h("ol", { class: "stages" }, r.stages.map((s) => h("li", { class: s < x.share ? "done" : s === x.share ? "on" : "" }, share(s)))),
          n && table([["", (s) => s[0]], ["Tasks", (s) => count(s[1].tasks), true], ["Verified", (s) => count(s[1].graded), true], ["Success", (s) => pct(s[1], "passed"), true], ["Severe errors", (s) => count(s[1].severe), true], ["Failed calls", (s) => plural(s[1].broken, "task"), true], ["Cost per task", (s) => (s[1].tasks ? money(s[1].cost) : none), true]], [["On trial", n.new], ["As before", n.old]]),
          n && h("p", {}, n.missing.length ? `Before it grows it needs ${n.missing.join(", and ")}.` : "Ready to grow at the next check."),
          h("details", { open: x.status === "reverted" }, h("summary", {}, "What happened"), h("ul", {}, x.events.map((e) => h("li", {}, `${when(e.at)}: ${e.what}`)))),
          x.status === "running" && can && button("Stop and go back", async () => { if (await agree(`Give all new tasks to ${x.control === "as-is" ? "the agent as it is" : x.control} again?`, "Stop")) { await api("rollback", {}); await render(); } })); }),
      r.decisions.map((d) => card(d.config, d.what,
        h("div", { class: "row apart" }, h("div", { class: "row" }, d.result === "ship" ? mark("good", "Passed the gate") : mark("bad", "Blocked by the gate"), d.live && h("strong", {}, "Live"), d.result === "ship" && d.backup_for.length > 0 && h("strong", {}, `Cleared as a backup for ${d.backup_for.join(", ")}`),
          h("span", { class: "muted small" }, `${when(d.at)}, ${plural(d.success.tasks, "task")} of ${d.versions.dataset.name}${d.approved_by ? `; approved by ${d.approved_by}` : ""}`)),
        can && d.result === "ship" && !d.approved_by && button(d.backup_for.length ? "Use for everything" : "Make live", async () => { if (await agree(`Start giving ${d.config} to new tasks? It begins with a small share and grows only while it holds up. Your name is recorded.`, "Start")) { await api(`releases/${d.id}/approve`, {}); await render(); } }, { class: d.backup_for.length ? "" : "main" })),
        h("p", {}, `Cost per successful task ${money(d.cost.baseline)} → ${money(d.cost.candidate)}`, d.cost.cut !== null && ` (${share(Math.abs(d.cost.cut))} ${d.cost.cut >= 0 ? "lower" : "higher"})`, `. Success ${share(d.success.baseline)} → ${share(d.success.candidate)}. Severe errors ${share(d.severe.baseline_rate, 2)} → ${share(d.severe.candidate_rate, 2)}.`),
        h("details", { open: d.result !== "ship" }, h("summary", {}, "Checks"), h("ul", { class: "plain" }, Object.entries(d.checks).map(([k, c]) => h("li", {}, mark(c.passed ? "good" : "bad", words(k)), h("span", { class: "muted small" }, "  " + c.detail)))),
          h("p", { class: "muted small" }, `Dataset ${d.versions.dataset.hash.slice(0, 12)}, config ${d.versions.configs.candidate.hash.slice(0, 12)}, graders ${Object.entries(d.versions.graders).map((g) => g.join(" ")).join(", ")}`))))];
  } },

  review: { name: "Review", needs: "review", live: true, async draw() {
    const r = await api("holds");
    const item = (x) => {
      const args = h("pre", {}, JSON.stringify(x.arguments, null, 2));
      return card(`${x.tool} for ${x.external_id || "an unknown task"}`, x.reason, args, h("div", { class: "row" },
        button("Allow", async () => { await api("holds/" + x.id, { approve: true }); await render(); }, { class: "main" }),
        button("Refuse", async () => { await api("holds/" + x.id, { approve: false }); await render(); }),
        button("Show personal details", async () => { args.textContent = JSON.stringify((await api(`holds/${x.id}/reveal`, {})).arguments, null, 2); }),
        x.run_id && allowed("traces") && h("a", { href: "#traces/" + x.run_id }, "See the conversation"),
        h("span", { class: "muted small" }, "asked " + when(x.at))));
    };
    const state = { blocked: ["bad", "Blocked by policy"], approved: ["good", "Allowed"], rejected: ["bad", "Refused"], expired: ["wait", "No answer in time"] };
    return [heading("Review", `The agent is waiting for these. It has not acted yet. Without an answer within ${Math.round(r.wait_s / 60) || 1} min the action is not carried out.`),
      r.waiting.length ? r.waiting.map(item) : card(null, null, h("p", { class: "muted" }, "Nothing is waiting for a decision.")),
      card("Earlier", null, table([["When", (x) => when(x.at)], ["Task", (x) => x.external_id || none], ["Action", (x) => h("code", {}, x.tool)], ["Rule", (x) => x.guard], ["Result", (x) => mark(...state[x.status])], ["By", (x) => x.by || "policy"]], r.past))];
  } },

  rulebook: { name: "Rulebook", needs: "review", async draw() {
    const [r, linked] = await Promise.all([api("rulebook"), api("connectors")]);
    const papers = linked.connections.filter((x) => x.connection.use === "documents");
    const can = allowed("rulebook", "release");
    const model = h("select", { id: "b-model" }, r.models.map((m) => h("option", { value: m }, m)));
    const owner = h("input", { id: "b-owner", type: "text", placeholder: "for example Head of Returns" });
    const text = h("textarea", { id: "b-text", rows: 8, placeholder: "Paste the policy, one requirement per line if you can." });
    const file = h("input", { id: "b-file", type: "file", accept: ".txt,.md,text/plain", onchange: async (e) => { if (e.target.files[0]) text.value = await e.target.files[0].text(); } });
    const says = (c) => `${c.fact} ${c.op} ${c.than_fact || JSON.stringify(c.value)}`;
    const one = (b) => {
      const open = b.status === "draft", rules = b.rules.map((x) => ({ ...x })), list = h("ol", { class: "rules" });
      const save = () => api("rulebook/" + b.book_id, { rules: rules.map(({ exact, stops, ...x }) => x) });
      const drawRules = () => list.replaceChildren(...rules.map((x, i) => { const s = b.past && b.past.rules[x.id]; return h("li", {},
        open ? h("textarea", { "aria-label": `Rule ${i + 1}`, rows: 2, oninput: (e) => { x.text = e.target.value; } }, x.text) : h("p", {}, x.text),
        h("p", { class: "small" }, x.exact ? mark("good", "Checked exactly.") : mark("wait", "Left to the AI judge,"), x.exact ? ` When ${x.when.map(says).join(" and ")}, the answer must be ${x.expect.join(" or ")}.` : ` because ${x.note}.`),
        x.exact && s && h("p", { class: "small" }, `In ${count(b.past.tasks)} finished tasks it applied to ${count(s.applies)}. People decided as it says in ${count(s.agrees)}`, s.settled_earlier ? `, and an earlier rule settled ${count(s.settled_earlier)}` : "", s.unknown ? `; ${count(s.unknown)} lacked the facts` : "", ". ",
          s.against > 0 && h("span", {}, mark("bad", `${plural(s.against, "past decision")} went against it:`), " ", s.otherwise.slice(0, 5).map((o) => [o.run_id ? h("a", { href: "#traces/" + o.run_id }, o.task) : o.task, ` (${o.verified}) `]))),
        h("div", { class: "row small" }, open ? h("label", {}, "Owner ", h("input", { type: "text", value: x.owner, oninput: (e) => { x.owner = e.target.value; } })) : h("span", { class: "muted" }, `Owner: ${x.owner}`),
          x.stops.length > 0 && (open ? h("label", {}, `If the agent tries ${x.stops.join(", ")} anyway `, h("select", { onchange: (e) => { x.enforce = e.target.value; } }, [["block", "stop it"], ["hold", "ask a person"], ["off", "let it through"]].map(([v, t]) => h("option", { value: v, ...(v === x.enforce ? { selected: true } : {}) }, t)))) : h("span", { class: "muted" }, { block: "Stops ", hold: "Asks a person before ", off: "Doesn't stop " }[x.enforce] + x.stops.join(", "))),
          open ? h("label", { class: "tick" }, h("input", { type: "checkbox", ...(x.severe ? { checked: true } : {}), onchange: (e) => { x.severe = e.target.checked; } }), "Breaking it is severe") : x.severe && mark("bad", "Breaking it is severe"),
          open && h("button", { type: "button", disabled: i === 0, onclick: () => { [rules[i - 1], rules[i]] = [rules[i], rules[i - 1]]; drawRules(); } }, "Move up"),
          open && h("button", { type: "button", onclick: () => { rules.splice(i, 1); drawRules(); } }, "Remove"))); }));
      drawRules();
      const name = (id) => { const x = b.rules.find((y) => y.id === id); return x ? x.text : id; };
      return card({ draft: "Draft", approved: "Rulebook in use", replaced: "Earlier rulebook" }[b.status], `Read from the policy by ${b.model}, asked for by ${b.created_by}, ${when(b.at)}${b.approved_by ? `; approved by ${b.approved_by}` : ""}. An earlier rule wins over a later one.`,
        list, b.past && b.past.clashes.length > 0 && h("div", {}, h("h3", {}, "Rules that ask for different things"), h("ul", {}, b.past.clashes.map((x) => h("li", {}, `"${name(x.first)}" and "${name(x.second)}" both applied to ${plural(x.tasks, "past task")}. The first one wins; change the order if that is wrong.`)))),
        b.questions.length > 0 && h("div", {}, h("h3", {}, "The policy leaves open"), h("ul", {}, b.questions.map((q) => h("li", {}, q)))),
        b.dropped.length > 0 && h("div", {}, h("h3", {}, "Left out"), h("ul", {}, b.dropped.map((d) => h("li", {}, `${d.text} (${d.why})`)))),
        h("details", {}, h("summary", {}, "The policy as given"), h("pre", {}, b.policy)),
        open && h("div", { class: "row" }, button("Save", async () => { await save(); await render(); }),
          can && button("Approve", async () => { if (await agree("Put this rulebook to work? Its guards act on live tasks within seconds. Your name is recorded.", "Approve")) { await save(); await api(`rulebook/${b.book_id}/approve`, {}); await render(); } }, { class: "main" })),
        b.status === "approved" && h("p", { class: "small" }, r.judge ? mark("good", "The judge agrees with your experts on this rulebook") : mark("wait", "The AI judge isn't grading with it yet."), !r.judge && ` Exact rules work already. The judge must first agree with two experts on at least 100 answers: agenteval rubric labels ${b.book_id} --out labels.jsonl`));
    };
    return [heading("Rulebook", "Your policy in your own words, put to work: exact rules stop wrong actions and check every answer, and the rest guide the AI judge. Nothing counts until a person approves it."),
      card("Start from a policy", "The text goes to the model you choose, with the names of the fields your tools return. Each rule is tried on past work before anyone approves it.", h("div", { class: "form" }, h("label", { for: "b-text" }, "Policy"), text, h("div", { class: "row" }, h("label", { for: "b-file" }, "Or a text file"), file, papers.map((x) => button(`Read it from ${x.connection.name}`, async () => { text.value = (await api(`connectors/${x.connection.name}/read`, {})).text; }))), h("div", { class: "row" }, h("label", { for: "b-owner" }, "Owner of these rules"), owner, h("label", { for: "b-model" }, "Model"), model,
        button("Read the policy", async () => { await api("rulebook", { model: model.value, text: text.value, owner: owner.value }); await render(); }, { class: "main" })))),
      r.books.map(one)];
  } },

  rubrics: { name: "Rubrics", needs: "review", async draw() {
    const r = await api("rubrics");
    const can = allowed("rubrics", "release");
    const model = h("select", { id: "r-model" }, r.models.map((m) => h("option", { value: m }, m)));
    const one = (x) => {
      const open = x.status === "draft", rules = x.criteria.map((c) => ({ ...c }));
      const list = h("ol", { class: "rules" });
      const save = async () => { await api("rubrics/" + x.rubric_id, { criteria: rules.map((c) => ({ ...c, text: c.text.trim() })) }); };
      const drawRules = () => list.replaceChildren(...rules.map((c, i) => h("li", {},
        open ? h("textarea", { id: `${x.rubric_id}-${i}`, "aria-label": `Rule ${i + 1}`, rows: 2, oninput: (e) => { c.text = e.target.value; } }, c.text) : h("p", {}, c.text),
        h("div", { class: "row small" }, open ? h("label", { class: "tick" }, h("input", { type: "checkbox", ...(c.severe ? { checked: true } : {}), onchange: (e) => { c.severe = e.target.checked; } }), "Breaking it is severe") : c.severe && mark("bad", "Breaking it is severe"),
          h("span", { class: "muted" }, c.tasks.length ? `${plural(c.tasks.length, "past task")} support it:` : "Added by a person"),
          c.tasks.slice(0, 3).map((t) => (r.tasks[t] ? h("a", { href: "#traces/" + r.tasks[t].run_id }, r.tasks[t].name) : h("code", {}, t.slice(0, 8)))),
          open && h("button", { type: "button", onclick: () => { rules.splice(i, 1); drawRules(); } }, "Remove")))));
      drawRules();
      return card(x.in_use ? "Rubric in use" : open ? "Draft" : "Earlier rubric", `Written by ${x.model} from ${plural(x.read, "past task")}, ${count(x.corrected)} of them corrected by an expert. Asked for by ${x.created_by}, ${when(x.at)}${x.edited_by ? `; edited by ${x.edited_by}` : ""}${x.approved_by ? `; approved by ${x.approved_by}` : ""}.`,
        list, x.questions.length > 0 && h("div", {}, h("h3", {}, "The past tasks leave open"), h("ul", {}, x.questions.map((q) => h("li", {}, q)))),
        x.dropped.length > 0 && h("div", {}, h("h3", {}, "Proposed but left out"), h("ul", {}, x.dropped.map((d) => h("li", {}, d.text || "A rule that is not shown", h("span", { class: "small muted" }, ` (${d.why}) `),
          open && d.text && h("button", { type: "button", onclick: (e) => { rules.push({ text: d.text, severe: false, tasks: [] }); drawRules(); e.target.disabled = true; } }, "Add it anyway"))))),
        open && h("div", { class: "row" }, h("button", { type: "button", onclick: () => { rules.push({ text: "", severe: false, tasks: [] }); drawRules(); list.lastChild.querySelector("textarea").focus(); } }, "Add a rule"),
          button("Save", async () => { await save(); await render(); }),
          can && button("Approve", async () => { if (await agree("Approve this rubric? Your name is recorded, and it can't be changed afterwards.", "Approve")) { await save(); await api(`rubrics/${x.rubric_id}/approve`, {}); await render(); } }, { class: "main" })),
        x.in_use && h("p", { class: "small" }, r.judge ? mark("good", "The judge agrees with your experts and may grade") : mark("wait", "Not grading yet"), !r.judge && ` The judge must first agree with two experts on at least 100 answers from other tasks: agenteval rubric labels ${x.rubric_id} --out labels.jsonl`));
    };
    return [heading("Rubrics", "Rules for the AI judge, which grades tasks that have no verified outcome. They are drafted from your own finished work and mean nothing until a person has approved them."),
      card("Draft from past work", "Reads up to 40 finished tasks with personal data already replaced: first those where an expert overruled the agent, then an even mix. Test sets are never read. The tasks are sent to the model you choose.",
        h("div", { class: "row" }, h("label", { for: "r-model" }, "Model"), model, button("Draft a rubric", async () => { await api("rubrics", { model: model.value }); await render(); }, { class: "main" }))),
      r.rubrics.map(one)];
  } },

  traces: { name: "Traces", needs: "traces", async draw([id]) {
    if (id) return traceView(id);
    const box = h("div", {}), only = h("select", { "aria-label": "Show", onchange: () => { page = 0; load(); } },
      [["all", "All tasks"], ["failed", "Wrong answers"], ["severe", "Severe errors"], ["failover", "Used a backup model"], ["stopped", "Had an action stopped or held"]].map(([v, t]) => h("option", { value: v }, t)));
    let page = 0;
    const load = async () => {
      const r = await api(`traces?page=${page}&only=${only.value}`);
      box.replaceChildren(table([["Task", (x) => h("div", {}, h("a", { href: "#traces/" + x.run_id }, x.external_id || x.run_id.slice(0, 8)), x.helper && h("div", { class: "small muted" }, "sub-agent"))], ["Agent", (x) => x.agent_id || none], ["When", (x) => when(x.at)], ["Setup", (x) => x.config],
        ["Decision", (x) => x.decision || none], ["Outcome", verdict], ["Calls", (x) => count(x.calls), true], ["Cost", (x) => money(x.cost), true]], r.rows, "No tasks match."),
      h("div", { class: "row" }, page > 0 && button("Newer", async () => { page -= 1; await load(); }), r.more && button("Older", async () => { page += 1; await load(); })));
    };
    await load();
    return [heading("Traces", "Every live task. Personal data was replaced with placeholders before anything was stored, and opening a trace is logged."), h("div", { class: "row" }, only), card(null, null, box)];
  } },

  audit: { name: "Audit log", needs: "audit", async draw() {
    return [heading("Audit log", "Who signed in, looked at a trace, saw personal details, or changed something. The latest 200 entries."),
      card(null, null, table([["When", (x) => when(x.at)], ["Who", (x) => x.who], ["Role", (x) => x.role], ["What", (x) => x.action], ["On", (x) => h("code", {}, x.target || "")]], await api("audit")))];
  } },
};

async function traceView(id) {
  const t = await api("traces/" + encodeURIComponent(id));
  const state = { blocked: "blocked by policy", approved: "allowed", rejected: "refused", expired: "not answered in time", pending: "waiting" };
  return [heading("Trace", `Task ${t.task_id.slice(0, 12)}, ${when(t.at)}, setup ${t.config}`), h("div", { class: "row" }, h("a", { href: "#traces" }, "← All traces"), t.parent && h("a", { href: "#traces/" + t.parent }, "The agent that asked for this"),
    (t.helpers || []).map((x, i) => h("a", { href: "#traces/" + x.run_id }, `Sub-agent ${i + 1} (${money(x.cost)})`))),
    h("div", { class: "tiles" }, tile("Cost", money(t.cost), plural(t.steps.length, "model call")), tile("Decision", t.decision || none, verdict(t)),
      tile("Verified by", t.verified ? t.verified.verified_by : "Nobody yet", t.verified ? "Source: " + t.verified.source : "Graded once the outcome is known")),
    t.stopped.length > 0 && card("Stopped or held", null, table([["Action", (x) => h("code", {}, x.tool)], ["Rule", (x) => x.guard], ["Reason", (x) => x.reason], ["Result", (x) => state[x.status] + (x.by ? ` by ${x.by}` : "")]], t.stopped)),
    card("Model calls", null, table([["Step", (x) => h("code", {}, x.step_type)], ["Model", (x) => h("span", {}, x.model, x.failover_from && h("div", { class: "small muted" }, `backup for ${x.failover_from}`), x.escalated && h("div", { class: "small muted" }, `answer rejected: ${words(x.escalated)}`))],
      ["Status", (x) => (x.status === 200 ? mark("good", "OK") : mark("bad", String(x.status)))], ["Input", (x) => count(x.input_tokens), true], ["From cache", (x) => (x.input_tokens ? share(x.cached_tokens / x.input_tokens, 0) : none), true], ["Output", (x) => count(x.output_tokens), true], ["Cost", (x) => money(x.cost), true]], t.steps)),
    card("Conversation", "As stored, with personal data replaced.", t.messages.map((m) => h("div", { class: "msg " + m.role }, h("div", { class: "small muted" }, m.role), m.text && h("pre", {}, m.text), m.calls.map((c) => h("pre", {}, "→ " + c)))))];
}

// -- frame ----------------------------------------------------------------------------------

let me = null, timer = null, turn = 0;
const menu = {
  "": ["today", "overview", "business"], Improve: ["savings", "whatif", "own", "modelday", "models"], Release: ["moves", "releases", "reliability"],
  Check: ["review", "hints", "rulebook", "rubrics", "edges", "traces"], "Set up": ["connectors", "evidence", "audit"],
};
const app = document.getElementById("app");
const allowed = (screen, may) => Boolean(me && me.may.includes(may || screens[screen].needs));

function signIn(message) {
  me = null; clearTimeout(timer);
  const input = h("input", { type: "password", autocomplete: "current-password", id: "token", required: true });
  const error = h("p", { class: "error", role: "alert" }, message || "");
  app.replaceChildren(h("main", { class: "login", id: "main" }, h("div", { class: "card" }, h("h1", {}, "Agent console"), h("form", { onsubmit: async (e) => {
    e.preventDefault();
    try { await api("login", { token: input.value.trim() }); await start(); } catch (x) { error.textContent = x.message; }
  } }, h("label", { for: "token" }, "Access token"), input, error, h("button", { class: "main" }, "Sign in")))));
  input.focus();
  api("signin").then((w) => w.sso && document.querySelector(".login .card h1").after(h("p", {}, h("a", { class: "button main", href: "/api/sso/start" }, "Sign in with your company account")), h("p", { class: "small muted" }, "Or use an access token.")), () => {});
}

async function render(quiet = false) {
  clearTimeout(timer); hideTip();
  const mine = ++turn;
  let [name, ...rest] = location.hash.slice(1).split("/");
  if (!screens[name] || !allowed(name)) [name, rest] = ["overview", []];
  const main = document.getElementById("main");
  let content;
  try { content = await screens[name].draw(rest); } catch (e) {
    if (e.status === 401) return signIn("Your session has ended. Sign in again.");
    if (quiet) { timer = setTimeout(() => render(true), 10000); return; }
    content = [heading(screens[name].name, ""), card(null, null, h("p", { class: "error" }, e.message), button("Try again", () => render()))];
  }
  if (mine !== turn) return; // a newer screen has been asked for
  main.replaceChildren(...content.flat(3).filter(Boolean));
  if (!quiet) scrollTo(0, 0);
  document.title = `${screens[name].name} · Agent console`;
  for (const a of document.querySelectorAll("nav a")) {
    if (a.hash === "#" + name) a.setAttribute("aria-current", "page"); else a.removeAttribute("aria-current");
  }
  if (allowed("review")) {
    const n = await api("holds").then((r) => r.waiting.length, () => 0);
    const link = document.querySelector('nav a[href="#review"]');
    link?.querySelector(".count")?.remove();
    if (n) link?.append(h("span", { class: "count" }, n));
  }
  // Do not redraw under someone who is reading a table, a chart or a form.
  const busy = () => document.hidden || !tip.hidden || main.contains(document.activeElement) || main.querySelector("details[open]");
  const again = () => { timer = setTimeout(() => (busy() ? again() : render(true)), 5000); };
  if (screens[name].live) again();
}

async function start() {
  try { me = await api("me"); } catch (e) { const said = new URLSearchParams(location.search).get("problem"); return signIn(e.status === 401 ? said || "" : e.message); }
  if (location.search) history.replaceState(null, "", location.pathname + location.hash);
  app.replaceChildren(...(me.simulated ? [h("div", { class: "sim" }, "Simulated models and made-up tasks. No figure here predicts what a real agent would save.")] : []),
    h("div", { class: "frame" }, h("nav", { "aria-label": "Screens" }, h("strong", {}, "Agent console"),
      Object.entries(menu).map(([title, keys]) => { const mine = keys.filter((k) => allowed(k)); return mine.length > 0 && [title && h("h2", {}, title), mine.map((k) => h("a", { href: "#" + k }, screens[k].name))]; }),
      h("div", { class: "who small" }, h("span", {}, `${me.name} (${me.role})`), h("button", { type: "button", onclick: async () => { await api("logout", {}); signIn(); } }, "Sign out"))),
    h("main", { id: "main", tabindex: -1 }, h("p", { class: "muted" }, "Loading…"))));
  await render();
}

addEventListener("hashchange", () => me && render());
start();
