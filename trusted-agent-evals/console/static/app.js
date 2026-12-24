// The console's screens. One place per question, and every screen links to where its numbers come from and lead to.

import { agree, api, bars, box, button, count, empty, h, hideTip, lineChart, link, mark, money, more, none, part, plural, share, sheet, stat, stats, table, tip, verdict, when, words } from "./ui.js";

let me = null, timer = null, turn = 0, feeds = null;
const app = document.getElementById("app");
const can = (what) => Boolean(me && me.may.includes(what));
const upper = (t) => t[0].toUpperCase() + t.slice(1);

/** Title, one line, and what can be done here. */
const head = (title, text, ...actions) => h("header", {}, h("div", { class: "row apart" }, h("h1", {}, title), h("div", { class: "row" }, actions)), text && h("p", {}, text));
const tabs = (screen, on, list) => h("div", { class: "tabs", role: "navigation", "aria-label": "Views" }, list.filter(Boolean).map(([key, name, n]) =>
  h("a", { href: `#${screen}${key ? "/" + key : ""}`, "aria-current": key === on && "page" }, name, n > 0 && h("span", { class: "count" }, n))));

// -- where things come from -----------------------------------------------------------------

/** The systems behind a screen, linked to their connection. */
function from(use, before, nothing) {
  const list = feeds.feeds[use], open = can("review");
  const one = (x) => (open && x.connected ? link("connections", x.name) : x.name);
  return h("p", { class: "from" }, list.length ? [before, " ", list.map((x, i) => [i > 0 && (i === list.length - 1 ? " and " : ", "), one(x), x.error && mark("bad", "not reading")])] : [nothing, " ", open && link("connections", "Connect a source")]);
}

const seenOn = (id) => { const x = id && changeTitles[id]; return x ? h("a", { href: "#changes/setup:" + id }, x) : id === "as-is" ? "As it was" : id; };
let changeTitles = {};

// -- changes: words for each stage ----------------------------------------------------------

const STAGES = {
  ready: ["Ready for your decision", "wait"], to_train: ["Waits to be trained", "wait"], testing: ["Being tested", "wait"], rollout: ["Rolling out", "wait"], live: ["Live", "good"],
  backup: ["Cleared as a backup", "good"], accepted: ["Meets the terms", "good"], not_accepted: ["Doesn't meet the terms", "bad"], blocked: ["Blocked by the test", "bad"], not_worth: ["Not worth it", "bad"],
  stepped_back: ["Stepped back", "bad"], not_tested: ["Couldn't be tested", "bad"], outdated: ["Test is out of date", "wait"], replaced: ["Replaced since", "wait"],
};
const GROUPS = [["Waiting for you", ["ready", "to_train"]], ["Under way", ["testing", "rollout"]], ["In use", ["live", "backup"]], ["Decided or stopped", ["blocked", "not_worth", "stepped_back", "not_tested", "outdated", "replaced", "accepted", "not_accepted"]]];
const cheaper = (cut) => (cut === null || cut === undefined ? none : `${share(Math.abs(cut))} ${cut >= 0 ? "cheaper" : "dearer"}`);

const changeTable = (rows) => table([
  ["Change", (x) => h("div", {}, h("a", { class: "strong", href: "#changes/" + x.id }, x.title), h("div", { class: "small muted" }, x.sub))],
  ["Cost", (x) => (x.test ? cheaper(x.test.cut) : none)],
  ["Success", (x) => (x.test ? `${share(x.test.success_before)} → ${share(x.test.success)}` : none)],
  ["State", (x) => h("div", {}, mark(STAGES[x.stage][1], STAGES[x.stage][0]), x.approved_by && h("div", { class: "small muted" }, `by ${x.approved_by}`))]], rows, "", "even");

const changeTabs = (on) => tabs("changes", on, [["", "All changes"], ["find", "Find savings"], ["try", "Try an idea"], ["own", "Train your own model"], ["providers", "Models and providers"]]);

/** Found, tested, approved, rolling out, live: how far this change has come. */
function steps(x) {
  const failed = ["blocked", "not_worth", "not_tested", "not_accepted"].includes(x.stage), t = x.test, r = x.rollout;
  const at = { testing: 1, to_train: 1, ready: 2, outdated: 2, rollout: 3, stepped_back: 3, live: 5, replaced: 5 }[x.stage] ?? 1;
  const list = [["Found", x.origin], ["Tested", failed ? STAGES[x.stage][0] : t && at > 1 ? `On ${plural(t.tasks, "past task")}` : x.stage === "to_train" ? "Needs training" : "Under way"],
    ["Approval", x.approved_by ? `By ${x.approved_by}` : at === 2 ? "Your decision" : ""], ["Rolling out", r ? (r.status === "running" ? `${share(r.share, 0)} of new tasks` : r.status === "finished" ? "Finished" : "Stopped") : at > 3 ? "Done" : ""], ["Live", x.stage === "live" ? "For all new tasks" : x.stage === "replaced" ? "Replaced since" : ""]];
  return h("ol", { class: "steps" }, list.map(([name, note], i) => h("li", { class: i < at ? "done" : i === at ? (failed ? "bad" : "on") : x.stage === "stepped_back" && i === 3 ? "bad" : "" }, h("strong", {}, name), h("span", {}, note))));
}

async function approve(x) {
  const what = x.stage === "backup" ? `Use ${x.setup} for everything?` : `${x.title}?`;
  if (!(await agree(`${what} It begins with a small share of new tasks and grows only while it holds up. Your name is recorded.`, "Start"))) return;
  await api(`releases/${x.id}/approve`, {}); await render();
}
async function rollBack(previous) {
  if (await agree(`Go back to ${previous ? changeTitles[previous] || previous : "the agent as it was"} for new tasks?`, "Roll back")) { await api("rollback", {}); await render(); }
}

/** Past cases where the new setup and today's differ. */
async function differences(day, name) {
  const list = await api(`modelday/${day}/cases`);
  const said = (x) => Object.entries(x.decisions).map(([k, n]) => (n > 1 ? `${k} (${n}×)` : k)).join(", ");
  const side = (x, title) => h("div", {}, h("div", { class: "small muted" }, title), h("strong", {}, said(x)), " ", x.severe && mark("bad", "Severe"),
    h("div", { class: "small" }, typeof x.answer === "string" ? x.answer : x.answer.message || JSON.stringify(x.answer)), h("a", { class: "small", href: "#tasks/" + x.run_id }, "Open the task"));
  const some = (kind, title) => { const xs = list.filter((x) => x.kind === kind); return xs.length > 0 && [h("h3", {}, title), xs.map((x) => h("div", { class: "case" }, h("div", {}, h("div", { class: "small muted" }, x.task), "Should be ", h("strong", {}, x.verified)), side(x.live, "Live today"), side(x.new, name)))]; };
  return list.length ? h("div", {}, some("worse", "It gets these wrong, and today's setup gets them right"), some("better", "It gets these right, and today's setup gets them wrong")) : h("p", { class: "muted" }, "Both setups gave the same results.");
}

function changeView(x, all) {
  const t = x.test, d = x.decision, day = x.day, own = x.own, r = x.rollout, may = can("release");
  const served = h("input", { type: "text", "aria-label": "Its name at the cloud", placeholder: "Its name at the cloud" }), cases = h("div", {});
  const actions = [
    may && (x.stage === "ready" || x.stage === "backup") && button(x.stage === "backup" ? "Use for everything" : "Approve and start", () => approve(x), { class: x.stage === "ready" ? "main" : "" }),
    may && x.stage === "live" && button("Roll back", () => rollBack(all.previous)),
    may && x.stage === "rollout" && button("Stop and go back", () => rollBack(r.control === "as-is" ? null : r.control)),
  ];
  const n = r && r.numbers, pct = (s, k) => (s.graded ? share(s[k] / s.graded) : none);
  return [h("p", { class: "back" }, link("changes", "← All changes")),
    head(x.title, null, actions),
    h("p", { class: "lead" }, x.sub, ". ", d && !t.cut ? "" : t && `${cheaper(t.cut).replace(/^./, (c) => c.toUpperCase())} per successful task.`),
    steps(x),
    x.stage === "testing" && h("p", {}, mark("wait", upper((day || own).stage || "Waiting for a worker")), ". You don't have to stay here."),
    x.stage === "outdated" && h("p", {}, "What is live has changed since this test. Test it again before deciding."),
    x.stage === "to_train" && may && h("div", { class: "row" }, served, button("It is trained", async () => { await api(`specialists/${x.id}/register`, { served_as: served.value.trim() }); await render(); }, { class: "main" })),
    t && part("What the test showed", `Both setups ran the same ${plural(t.tasks, "past task")}. ${x.against === "as-is" ? "Compared with the agent as it was." : x.against ? `Compared with "${changeTitles[x.against] || x.against}", which was live.` : ""}`,
      stats(stat("Cost per successful task", `${money(t.cost_before)} → ${money(t.cost)}`), stat("Success", `${share(t.success_before)} → ${share(t.success)}`, t.worse !== undefined && `${plural(t.worse, "case")} worse, ${count(t.better)} better`), stat("Severe errors", `${share(t.severe_before, 2)} → ${share(t.severe, 2)}`),
        x.monthly_saving !== null && stat("Saving a month (estimate)", money(x.monthly_saving), own && `Training cost ${money(own.training_cost)}`)),
      (t.failed || []).length > 0 && h("ul", { class: "failed" }, t.failed.map((f) => h("li", {}, f))),
      day && day.evidence && can("traces") && day.reason !== "leaving" && h("div", { class: "row" }, button("Compare the answers side by side", async () => cases.replaceChildren(await differences(day.id, day.model)))), cases,
      d && more("All checks", h("ul", { class: "plain" }, Object.entries(d.checks).map(([k, c]) => h("li", {}, mark(c.passed ? "good" : "bad", upper(words(k))), h("span", { class: "muted small" }, " " + c.detail)))),
        h("p", { class: "muted small" }, `Tested ${when(d.at)}. Dataset ${d.versions.dataset.hash.slice(0, 12)}, config ${d.versions.configs.candidate.hash.slice(0, 12)}, graders ${Object.entries(d.versions.graders).map((g) => g.join(" ")).join(", ")}`)),
      day && day.tried && day.tried.length > 1 && more("What else was tried", table([["New model for", (y) => h("div", {}, y.where, h("div", { class: "small muted" }, y.steps.join(", ")))], ["Estimated cut", (y) => share(y.estimated_cut), true],
        ["Development tasks", (y) => (y.dev ? (y.dev.result === "ship" ? mark("good", "Passed") : mark("bad", "Dropped")) : none)], ["Final test", (y) => (y.test ? (y.test.result === "ship" ? mark("good", "Passed") : mark("bad", "Blocked")) : none)]], day.tried))),
    !t && x.why && h("p", {}, x.why),
    day && day.checks && !d && part("The agreed terms", null, table([["Term", (y) => y.name], ["Result", (y) => (y.passed ? mark("good", "Met") : mark("bad", "Not met"))], ["Measured", (y) => y.detail]], day.checks)),
    day && day.backup_of && day.backup_of.length > 0 && h("p", {}, mark("wait", `${day.backup_of.join(", ")} would lose a backup. Name another one in the catalog first.`)),
    own && own.still_uploaded > 0 && x.stage !== "testing" && h("p", {}, mark("bad", "The examples could not be deleted at the cloud. Remove them there.")),
    r && part("Rollout", `New tasks are split at random between this and ${r.control === "as-is" ? "the agent as it was" : changeTitles[r.control] || r.control}.`,
      r.status === "running" && h("ol", { class: "stages" }, all.stages.map((s) => h("li", { class: s < r.share ? "done" : s === r.share ? "on" : "" }, share(s, 0)))),
      n && table([["", (s) => s[0]], ["Tasks", (s) => count(s[1].tasks), true], ["Success", (s) => pct(s[1], "passed"), true], ["Severe errors", (s) => count(s[1].severe), true], ["Failed calls", (s) => plural(s[1].broken, "task"), true], ["Cost per task", (s) => (s[1].tasks ? money(s[1].cost) : none), true]], [["New", n.new], ["As before", n.old]]),
      n && h("p", { class: "small muted" }, n.missing.length ? `Before it grows it needs ${n.missing.join(", and ")}.` : "Ready to grow at the next check."),
      h("details", { open: r.status === "reverted" }, h("summary", {}, "What happened"), h("ul", {}, r.events.map((e) => h("li", {}, `${when(e.at)}: ${e.what}`))))),
    x.parts && x.parts.length > 0 && part("What it changes", null, h("ul", {}, x.parts.map((y) => h("li", {}, y)))),
    part("Connected to", null, h("ul", { class: "links" },
      h("li", {}, h("span", {}, "Came from"), x.found_in === "reliability" ? link("reliability", "Reliability") : link("changes/" + x.found_in, { find: "Find savings", own: "Train your own model", providers: "Models and providers", try: "Try an idea" }[x.found_in]), h("em", {}, x.origin)),
      d && h("li", {}, h("span", {}, "Judged by"), can("review") ? link("connections", "Verified outcomes") : "Verified outcomes", h("em", {}, feeds.feeds.outcomes.map((y) => y.name).join(", "))),
      x.setup && ["live", "rollout", "replaced", "stepped_back"].includes(x.stage) && can("traces") && h("li", {}, h("span", {}, "Used by"), link("tasks/setup:" + x.setup, "Tasks that ran on it")),
      d && d.backup_for.length > 0 && h("li", {}, h("span", {}, "Protects"), link("reliability", d.backup_for.join(", ")), h("em", {}, "Takes over in an outage")),
      x.approved_by && can("audit") && h("li", {}, h("span", {}, "On record in"), link("records", "Audit log")))),
  ];
}

const launch = (r) => r.can_launch && can("release") && !r.days.some((d) => d.model === "next-model") && part("Try a model launch", "Demo only. A provider releases next-model at a third of the price, and it is tested by itself in a minute or two.",
  button("Launch next-model", async () => { await api("demo/launch", {}); await new Promise((ok) => setTimeout(ok, 1500)); location.hash = "changes"; }));

// -- screens --------------------------------------------------------------------------------

const screens = {
  home: { name: "Home", needs: "overview", live: true, async draw([view]) {
    const bar = tabs("home", view === "money" ? "money" : "", [["", "Now"], ["money", "Money"]]);
    if (view === "money") return moneyView(bar);
    const [o, items, all] = await Promise.all([api("overview"), api("today"), api("changes")]);
    const live = all.changes.find((x) => x.stage === "live"), ready = all.changes.filter((x) => x.stage === "ready").length;
    const sources = Object.values(feeds.feeds).flat().filter((x) => x.connected).length;
    const node = (to, label, value, note) => h("li", {}, h(to ? "a" : "div", { href: to && "#" + to }, h("span", {}, label), h("strong", {}, value), h("em", {}, note)));
    const tone = { urgent: "bad", soon: "wait", info: "good" };
    const go = (x) => (x.change ? "changes/" + x.change : (ALIAS[x.screen] || x.screen));
    return [head("Home", null), bar,
      h("section", { class: "hero" }, h("div", { class: "value" }, o.proven ? share(o.proven.cut) : none), h("div", {}, h("p", { class: "lead" }, o.proven ? "cheaper per successful task, proven on your own past work" : "Nothing is proven until a change passes its test and someone approves it."),
        o.proven && h("p", { class: "muted" }, `Success went from ${share(o.proven.success_before)} to ${share(o.proven.success_after)} on the same ${plural(o.proven.tasks, "task")}. `, live && link("changes/" + live.id, "See the change")))),
      h("ol", { class: "loop", "aria-label": "How the parts connect" },
        node(can("review") && "connections", "Your systems", count(sources), "connected"),
        node(can("traces") && "tasks", "Tasks", count(o.total.tasks), `${share(feeds.tasks ? feeds.verified / feeds.tasks : 0, 0)} verified`),
        node(can("review") && "review", "Review", count(feeds.waiting + feeds.flagged), "need a person"),
        node("changes", "Changes", count(ready), "tested and ready"),
        node(live ? "changes/" + live.id : "changes", "Live setup", share((o.after || o.before).success), "success now")),
      part("Needs you", null, items.length ? h("ul", { class: "todo" }, items.map((x) => { const to = x.screen && go(x), open = to && screens[to.split("/")[0]] && can(screens[to.split("/")[0]].needs);
        return h("li", {}, mark(tone[x.level], h(open ? "a" : "span", { class: "strong", href: open && "#" + to }, x.title)), h("p", { class: "small muted" }, x.detail, x.level !== "info" && ` ${x.action}`),
          x.alert_id && can("review") && button("Done", async () => { await api(`alerts/${x.alert_id}/seen`, {}); await render(); }, { class: "plain", "aria-label": `Done: ${x.title}` })); })) : h("p", { class: "muted" }, "Nothing right now.")),
      part(`Last ${o.window_days} days`, null, stats(stat("Spend", money(o.total.cost), plural(o.total.tasks, "task")), stat("Saved so far", o.saving ? money(o.saving.so_far) : none, "See the full account", "#home/money"),
        stat("Severe errors", count(o.total.severe), `In ${plural(o.total.graded, "verified task")}`, can("traces") && "#tasks/severe"), stat("Kept running by a backup", plural(o.failover.tasks, "task"), "During outages", "#reliability")),
      h("h3", {}, "Cost per task"), lineChart(o.days.map((d) => d.day), [
        { name: "Agent as it was", values: o.days.map((d) => (d.tasks_before ? d.before / d.tasks_before : null)) },
        { name: "After the change", values: o.days.map((d) => (d.tasks_after ? d.after / d.tasks_after : null)) }], money))];
  } },

  review: { name: "Review", needs: "review", live: true, async draw([view]) {
    const [r, hints] = await Promise.all([api("holds"), api("hints")]);
    const bar = tabs("review", ["flagged", "earlier"].includes(view) ? view : "", [["", "Waiting actions", r.waiting.length], ["flagged", "Flagged tasks", hints.tasks.length], ["earlier", "Earlier"]]);
    if (view === "flagged") return [head("Review", "Another system says something went wrong, and nobody has checked. Your answer becomes a verified outcome."), bar, from("signals", "Flagged by", "No system sends hints yet."),
      hints.tasks.length ? h("div", {}, hints.tasks.map((x) => { const pick = h("select", { "aria-label": "Right answer" }, h("option", { value: "" }, "Right answer…"), hints.decisions.map((d) => h("option", { value: d }, words(d)))), note = h("input", { type: "text", "aria-label": "Why", placeholder: "Why (optional)" });
        return h("div", { class: "case wide" }, h("div", {}, h("div", {}, h("strong", {}, x.run_id ? link("tasks/" + x.run_id, x.task || "Task") : x.task), `, agent decided ${words(x.decision || "nothing")}`), x.signals.slice(-4).map((s) => h("div", { class: "muted" }, upper(s.slice(s.indexOf(": ") + 2))))),
          h("div", { class: "row" }, pick, note, button("Confirm", async () => { if (!pick.value) throw new Error("Choose the right answer."); await api("hints/" + x.task_id, { decision: pick.value, note: note.value || null }); await render(); }))); })) : empty("Nothing is flagged.")];
    const state = { blocked: ["bad", "Blocked by a rule"], approved: ["good", "Allowed"], rejected: ["bad", "Refused"], expired: ["wait", "No answer in time"] };
    if (view === "earlier") return [head("Review", "What was stopped, allowed or refused."), bar,
      table([["When", (x) => when(x.at)], ["Task", (x) => (x.run_id && can("traces") ? link("tasks/" + x.run_id, x.external_id || "Task") : x.external_id || none)], ["Action", (x) => words(x.tool)], ["Rule", (x) => link("rules", words(x.guard))], ["Result", (x) => h("div", {}, mark(...state[x.status]), x.by && h("div", { class: "small muted" }, `by ${x.by}`))]], r.past)];
    const facts = (a) => Object.entries(a).map(([k, v]) => [h("dt", {}, upper(words(k))), h("dd", {}, typeof v === "object" ? JSON.stringify(v) : String(v))]);
    return [head("Review", `The agent is waiting and hasn't acted. Without an answer within ${Math.round(r.wait_s / 60) || 1} minutes, it won't.`), bar,
      r.waiting.length ? r.waiting.map((x) => { const args = h("dl", {}, facts(x.arguments));
        return box(h("div", { class: "row apart" }, h("h2", {}, `${upper(words(x.tool))} for ${x.external_id || "an unknown task"}`), h("span", { class: "small muted" }, when(x.at))), h("p", {}, x.reason, " ", h("a", { class: "small", href: "#rules" }, "See the rules")), args,
          h("div", { class: "row" }, button("Allow", async () => { await api("holds/" + x.id, { approve: true }); await render(); }, { class: "main" }), button("Refuse", async () => { await api("holds/" + x.id, { approve: false }); await render(); }),
            button("Show personal details", async () => args.replaceChildren(...facts((await api(`holds/${x.id}/reveal`, {})).arguments).flat()), { class: "plain" }), x.run_id && can("traces") && link("tasks/" + x.run_id, "See the conversation"))); }) : empty("Nothing is waiting for a decision.")];
  } },

  tasks: { name: "Tasks", needs: "traces", async draw([id]) {
    const kinds = [["all", "All"], ["failed", "Wrong answers"], ["severe", "Severe errors"], ["failover", "Used a backup"], ["stopped", "Stopped or held"]];
    const setup = id && id.startsWith("setup:") ? id.slice(6) : "", only = kinds.some(([k]) => k === id) ? id : "all";
    if (id && !setup && only !== id) return taskView(id);
    const list = h("div", {});
    let page = 0;
    const load = async () => {
      const r = await api(`traces?page=${page}&only=${only}&setup=${encodeURIComponent(setup)}`);
      list.replaceChildren(table([["Task", (x) => h("div", {}, h("a", { class: "strong", href: "#tasks/" + x.run_id }, x.external_id || x.run_id.slice(0, 8)), x.helper && h("div", { class: "small muted" }, "Sub-agent"))], ["When", (x) => when(x.at)],
        ["Decision", (x) => x.decision || none], ["Outcome", verdict], ["Setup", (x) => seenOn(x.config)], ["Cost", (x) => money(x.cost), true]], r.rows, "No tasks match."),
      h("div", { class: "row" }, page > 0 && button("Newer", async () => { page -= 1; await load(); }), r.more && button("Older", async () => { page += 1; await load(); })));
    };
    await load();
    return [head("Tasks", "Everything the agent did, with personal data replaced."), setup ? h("p", {}, "On ", seenOn(setup), ". ", link("tasks", "Show all tasks")) : tabs("tasks", only === "all" ? "" : only, kinds.map(([k, n]) => [k === "all" ? "" : k, n])), from("outcomes", "Right or wrong according to", "Nothing says yet whether the agent was right."), list];
  } },

  changes: { name: "Changes", needs: "overview", live: true, async draw([view]) {
    if (["find", "try", "own", "providers"].includes(view)) return { find: findView, try: tryView, own: ownView, providers: providersView }[view]();
    const all = await api("changes");
    if (view) { const x = all.changes.find((y) => y.id === view || (view.startsWith("setup:") && y.setup === view.slice(6))); return x ? changeView(x, all) : [head("Changes"), empty("This change is no longer listed.", link("changes", "All changes"))]; }
    const live = all.changes.find((x) => x.stage === "live");
    return [head("Changes", "Every change is tested on your own past work, and a person decides.", can("release") && button(all.passthrough ? "Resume changes" : "Pause all changes", async () => { await api("passthrough", { on: !all.passthrough }); await render(); })), changeTabs(""),
      all.passthrough && h("p", { class: "notice" }, "Paused. The agent runs as it was built, without any change."), !live && !all.passthrough && all.active && h("p", { class: "muted" }, `Live: ${all.active}`),
      GROUPS.map(([title, keys]) => { const rows = all.changes.filter((x) => keys.includes(x.stage)); return rows.length > 0 && part(title, null, changeTable(rows)); }),
      !all.changes.length && empty("No change has been tested yet.", link("changes/find", "Find savings"))];
  } },

  rules: { name: "Rules", needs: "review", async draw([view]) {
    return { judge: rubricView, cases: casesView }[view]?.() || rulebookView();
  } },

  reliability: { name: "Reliability", needs: "overview", live: true, async draw() {
    const [r, all] = await Promise.all([api("reliability"), api("changes")]);
    const proof = (model) => all.changes.find((x) => x.decision && x.decision.backup_for.includes(x.day ? "" : model) && x.stage === "backup");
    const both = [["Used a backup", r.with_failover], ["Same setup, no backup", r.without]];
    const now = (x) => (x.now ? { up: mark("good", "Up"), slowed: mark("wait", "Slowed by the provider"), returning: mark("wait", `Returning, ${share(x.now.share, 0)} of its tasks`), down: mark("bad", "Down") }[x.now.state] : x.state === "down" ? mark("bad", "Down") : mark("good", "Up"));
    const used = r.models.filter((m) => m.path.length > 1 || m.moved_calls || (m.now && m.now.per_second > 0)), rest = r.models.filter((m) => !used.includes(m));
    const rows = (list) => table([["Model", (x) => h("div", {}, h("strong", {}, x.model), h("div", { class: "small muted" }, x.provider))], ["State", now],
      ["If it fails", (x) => { const next = x.path.slice(1); return next.length ? next.map((n) => { const p = proof(x.model); return h("div", {}, n.usable ? ["→ ", h("strong", {}, n.model), " ", p && h("a", { class: "small", href: "#changes/" + p.id }, "tested")] : h("span", { class: "muted" }, `${n.model}: ${n.why_not}`)); }) : mark("wait", "No backup"); }],
      ["Calls a second", (x) => (x.now ? x.now.per_second.toFixed(1) : none), true], ["Waiting", (x) => (x.now ? count(x.now.waiting) : none), true]], list);
    return [head("Reliability", "If a model fails, its calls move to a backup that has already passed your tests, slowly enough not to overload it."),
      part("Models in use", null, rows(used.length ? used : r.models), used.length > 0 && rest.length > 0 && more(plural(rest.length, "other approved model"), rows(rest)),
        r.models.some((m) => m.path.length < 2) && can("release") && h("p", { class: "small" }, "A model without a backup? ", link("changes/providers", "Test another model on your past work"), ".")),
      r.outages && can("release") && part("Try an outage", "Demo only. New tasks arrive every few seconds; watch their calls move.", h("div", { class: "row" }, r.providers.map((p) => { const down = r.outages.includes(p);
        return button(`${down ? "Bring back" : "Take down"} ${p}`, async () => { await api("demo/outage", { provider: p, down: !down }); await render(); }); }))),
      part("Outages", null, table([["Model", (x) => x.model], ["Moved to", (x) => x.backup || h("span", { class: "error" }, "No usable backup")], ["From", (x) => when(x.from)], ["Until", (x) => (x.to ? when(x.to) : mark("bad", "Still down"))]], r.incidents, "None so far."),
        can("traces") && r.incidents.length > 0 && h("p", { class: "small" }, link("tasks/failover", "See the tasks that used a backup")),
        more("What outages did to cost and quality", table([["Tasks of the last 30 days", (x) => x[0]], ["Tasks", (x) => count(x[1].tasks), true], ["Cost per task", (x) => money(x[1].cost_per_task), true], ["Success", (x) => share(x[1].success), true], ["Severe errors", (x) => count(x[1].severe), true]], both),
          r.gateways > 0 && h("p", { class: "small muted" }, `Since the gateway started: ${count(r.pressure.moved)} calls moved, ${count(r.pressure.waited)} waited, ${count(r.pressure.throttled)} throttled by a provider, ${count(r.pressure.retried)} retried, ${count(r.pressure.refused)} refused.`)))];
  } },

  connections: { name: "Connections", needs: "review", async draw() { return connectionsView(); } },

  records: { name: "Records", needs: "release", async draw([view]) {
    const log = can("audit"), pack = view === "evidence" || !log, bar = log && tabs("records", pack ? "evidence" : "", [["", "Audit log"], ["evidence", "Evidence pack"]]);
    if (!pack) return [head("Records", "Who did what. The latest 200 entries."), bar, table([["When", (x) => when(x.at)], ["Who", (x) => h("div", {}, x.who, h("div", { class: "small muted" }, x.role))], ["What", (x) => upper(x.action)], ["On", (x) => h("code", {}, x.target || "")]], await api("audit"))];
    const days = h("select", { "aria-label": "Period" }, [30, 90, 180, 365].map((d) => h("option", { value: d, selected: d === 90 }, `Last ${d} days`)));
    return [head("Records", "One signed file for auditors, risk and legal. It holds no customer content."), bar,
      box(h("div", { class: "row" }, days, button("Download", async () => { const a = h("a", { href: `/api/evidence?days=${days.value}`, download: "" }); document.body.append(a); a.click(); a.remove(); }, { class: "main" }))),
      part("What is in it", null, h("ul", {}, [["Every change with its test results, checks and approver", "changes"], ["Every rollout, stage by stage", "changes"], ["Every action that was stopped, allowed or refused", "review/earlier"], ["Outages and where calls went", "reliability"], ["The rulebooks, judge rubrics and approved models", "rules"]].map(([t, to]) => h("li", {}, link(to, t))), h("li", {}, "The audit log")),
        h("p", { class: "small muted" }, "Each file is listed with its hash. Check it later with ", h("code", {}, "agenteval evidence --check"), "."))];
  } },
};

// -- home: money ----------------------------------------------------------------------------

async function moneyView(bar) {
  const [r, w] = await Promise.all([api("business"), api("worth")]), may = can("release"), i = { ...r.inputs };
  const spent = { replays: "Tests on past work", judge: "The AI judge's calls", drafting: "Drafting rules", training: "Training own models", running: "Running this platform", fee: "This platform's fee" };
  const names = { hourly_cost: "An hour of staff time ($)", minutes_per_case: "Minutes for a person to do one case", minutes_per_review: "Minutes to review a held action", minutes_per_rework: "Minutes to put a wrong answer right", cost_per_severe_error: "One severe error ($)", cases_per_month: "Cases a month (0: last week's pace)", fee_per_month: "This platform's fee a month ($)", platform_per_month: "Servers for it a month ($)" };
  const costs = { models: "Models", reviews: "Reviewing held actions", handed_over: "Cases passed on to a person", rework: "Putting wrong answers right", severe: "Severe errors" };
  const edit = () => sheet("Your figures", h("div", { class: "form two" }, Object.entries(names).map(([k, t]) => h("label", {}, t, h("input", { type: "number", min: 0, step: "any", value: i[k], disabled: !may, oninput: (e) => { i[k] = Number(e.target.value) || 0; } })))),
    may ? button("Save", async () => { await api("business", i); document.querySelector("dialog").close(); await render(); }, { class: "main" }) : h("p", { class: "muted" }, "An approver can change these."));
  const ask = h("button", { type: "button", onclick: edit }, may ? "Change your figures" : "See the figures used");
  return [head("Home", null, ask), bar,
    r.ready ? part("The agent against doing it by hand", `Last ${r.window_days} days, with people's time included.`,
      stats(stat("Cost per case solved", r.per_resolved === null ? none : money(r.per_resolved), `Models are ${money(r.model_cost_per_case)} of it`), stat("Saved", money(r.saved), `${money(r.by_people)} by hand, ${money(r.total)} with the agent`), stat("Staff time saved", plural(r.hours_saved, "hour")), stat("Solved without a person", count(r.resolved), `Of ${plural(r.cases, "finished case")}`, can("traces") && "#tasks")),
      h("h3", {}, "Where the money goes"), bars(Object.entries(r.costs).map(([k, v]) => ({ name: costs[k], value: v })), money),
      h("p", { class: "small muted" }, `${count(r.verified)} of ${plural(r.cases, "finished case")} have a verified outcome; the rest are assumed to go the same way.`)) : empty("Give your own figures first. The console knows what models cost, not what your people's time costs.", ask),
    part("Does this platform pay for itself?", "Everything spent on finding and proving savings is charged against them.",
      stats(stat(`At ${count(w.cases_per_month)} cases a month`, money(w.monthly_net), `Left over a month, after costs. ${w.payback_days === null ? "It doesn't pay for itself at this volume." : `One-off costs are earned back in ${plural(w.payback_days, "day")}.`}`), stat("Last 30 days, as it went", money(w.net), `${money(w.saved)} saved on models, ${money(Object.values(w.costs).reduce((a, b) => a + b, 0))} spent`),
        w.break_even_cases !== null && stat("Breaks even at", `${count(w.break_even_cases)} cases`, "A month, one-off costs spread over a year")),
      more("What was spent", table([["", (x) => spent[x[0]]], ["Cost", (x) => money(x[1]), true]], Object.entries(w.costs)), h("p", { class: "small" }, `${plural(w.replays, "replay")}. `, link("changes", "See the changes they tested"))))];
}

// -- changes: finding them ------------------------------------------------------------------

async function findView() {
  const [w, m] = await Promise.all([api("waste"), api("models")]), top = [head("Changes", "Where the money goes, and what would cut it."), changeTabs("find")];
  if (!w) return [...top, empty("No savings report yet. Run agenteval suggest on a frozen set of past tasks.")];
  const miss = w.cache_misses, state = { proven: ["good", "Proven"], screened: ["wait", "Passed a first test"], try: ["wait", "Worth testing"], keep: ["wait", "Keep"] };
  const label = { changing_text: "Text that changes near the start", unstable_order: "Tools or fields in changing order", history_rewritten: "History rewritten by the agent", expired: "Cache expired between calls", routed_elsewhere: "Sent to a server without the cache" };
  const found = [...miss.causes.map((c) => ({ name: label[c.cause], value: c.cost_per_task })), ...w.large_results.map((x) => ({ name: `Large results from ${words(x.tool)}`, value: x.cost_per_task, tip: "bulky fields: " + (x.drop.join(", ") || "none") })),
    ...w.stale_history.map((x) => ({ name: `Old results from ${words(x.tool)} sent again`, value: x.cost_per_task }))].sort((a, b) => b.value - a.value);
  return [...top, part("Avoidable cost per task", `Estimates from ${plural(w.tasks, "past task")} at ${money(w.cost_per_task)} each. They overlap, so they don't add up.`, bars(found, money)),
    part("Fixes tried", "Each alone, on development tasks. Those that passed were combined and given the final test.", table([["Fix", (r) => (r.what.startsWith("Combines ") ? "All that passed, together" : r.what)], ["Result", (r) => h("div", {}, r.result === "ship" ? mark("good", "Passed") : mark("bad", "Dropped"), r.failed.map((f) => h("div", { class: "small muted" }, f)))], ["Cost cut", (r) => share(r.cut), true]], w.tried.filter((r) => r.config.startsWith("fix-") && !/\+|-without-/.test(r.config)), "None yet.")),
    part("Cheapest model that holds up, step by step", null, table([["Step", (r) => h("code", {}, r.step_type)], ["Was", (r) => r.current], ["Recommended", (r) => h("strong", {}, r.recommended)], ["Evidence", (r) => h("div", {}, mark(...state[r.status]), h("div", { class: "small muted" }, r.why))], ["Saving per task", (r) => (r.saving_per_task ? money(r.saving_per_task) : none), true]], m.steps, "No report yet."),
      h("p", { class: "small" }, "Want to go further? ", link("changes/try", "Try an idea"), " or ", link("changes/own", "train your own small model"), "."))];
}

async function tryView() {
  const w = await api("whatif");
  const picked = { drop_fields: {}, move_changing_text: false, fixed_order: false, compact_after: null, model: null, small_model: null, small_steps: [] };
  const answer = h("div", { "aria-live": "polite", class: "answer" }), choose = () => h("p", { class: "muted" }, "Choose a change to see at once what it would cost.");
  let turnNo = 0, last = null;
  const changed = () => { turnNo += 1; last = null; estimate(turnNo); };
  const tick = (id, text, note, set) => h("label", { class: "tick", for: id }, h("input", { type: "checkbox", id, onchange: (e) => { set(e.target.checked); changed(); } }), h("span", {}, text, note && h("span", { class: "small muted" }, " " + note)));
  const pick = (id, text, choices, set) => h("label", { class: "field", for: id }, text, h("select", { id, onchange: (e) => { set(e.target.value || null); changed(); } }, choices.map(([v, t]) => h("option", { value: v }, t))));
  const small = w.models.filter((m) => m.size === "small" && !m.own);
  const bulky = w.tools.map((t) => ({ ...t, fields: t.fields.filter((f) => f.tokens >= 20) })).filter((t) => t.fields.length);
  async function estimate(mine) {
    let e;
    try { e = await api("whatif/estimate", picked); } catch (x) { if (mine === turnNo) answer.replaceChildren(x.message === "nothing has been changed yet" ? choose() : h("p", { class: "muted" }, x.message)); return; }
    if (mine !== turnNo) return;
    last = e;
    const names = [...new Set([...Object.keys(e.now.parts), ...Object.keys(e.then.parts)])], most = Math.max(...names.map((n) => Math.max(e.now.parts[n] || 0, e.then.parts[n] || 0)));
    const bar = (v, k) => h("div", { class: "track" }, h("div", { class: "lane" }, h("div", { class: "fill " + k, "data-w": v / most })), h("span", { class: "small" }, count(v)));
    answer.replaceChildren(h("div", { class: "value" }, cheaper(e.cut)), h("p", {}, `${money(e.now.cost)} → ${money(e.then.cost)} per task, estimated from ${plural(e.tasks, "recorded task")}.`),
      can("release") ? h("div", { class: "row" }, button(`Test it on ${plural(w.dataset_tasks, "past task")}`, async () => {
        if (last !== e) return;
        if (await agree(`Replay ${plural(w.dataset_tasks, "past task")} with this change? It calls the models, up to three times per task at about ${money(e.then.cost)} each, and carries out no real action.`, "Start the test")) { await api("whatif/test", picked); await render(); }
      }, { class: "main" })) : h("p", { class: "small muted" }, "An approver can test this on past tasks."),
      h("p", { class: "small muted" }, "The estimate says nothing about whether answers stay right. Only the test does."),
      more("What the context is made of", h("div", { class: "legend" }, h("span", {}, h("i", { class: "k1" }), "Now"), h("span", {}, h("i", { class: "k2" }), "With the change")), names.map((n) => h("div", { class: "bar pair" }, h("span", {}, n), h("div", {}, bar(e.now.parts[n] || 0, "k1"), bar(e.then.parts[n] || 0, "k2")))),
        h("p", { class: "small muted" }, `Tokens sent per task. Input ${count(e.now.input)} → ${count(e.then.input)}, read from cache ${share(e.now.cached / e.now.input, 0)} → ${share(e.then.cached / e.then.input, 0)}. For today's setup this method comes within ${share(Math.abs(e.error))} of the real bill.`)));
    for (const x of answer.querySelectorAll("[data-w]")) x.style.width = Math.max(0.3, x.dataset.w * 100) + "%";
  }
  const tests = h("div", {});
  const showTests = (rows) => tests.replaceChildren(table([["Idea", (r) => r.what], ["Result", (r) => (r.left ? mark("wait", `${plural(r.left, "replay")} to go`) : h("div", {}, r.result === "ship" ? mark("good", "Quality held") : mark("bad", "Did not pass"), r.failed.map((f) => h("div", { class: "small muted" }, f))))],
    ["Cost", (r) => (r.left ? none : cheaper(r.cost.cut))], ["Success", (r) => (r.left ? none : `${share(r.success.baseline)} → ${share(r.success.candidate)}`)]], rows, "None yet."));
  showTests(w.tests);
  const again = async () => { if (!tests.isConnected) return; const n = await api("whatif").catch(() => null); if (n) showTests(n.tests); if (!n || n.tests.some((t) => t.left)) setTimeout(again, 4000); };
  if (w.tests.some((t) => t.left)) setTimeout(again, 4000);
  answer.replaceChildren(choose());
  return [head("Changes", "Try a different setup. Nothing here touches what is live."), changeTabs("try"),
    h("div", { class: "split" }, h("div", {},
      bulky.map((t) => h("fieldset", {}, h("legend", {}, "Leave out of ", h("code", {}, t.tool), " results"), t.fields.map((f, i) => tick(`f-${t.tool}-${i}`, words(f.field), `about ${count(f.tokens)} tokens each time`, (on) => {
        const now = new Set(picked.drop_fields[t.tool] || []); if (on) now.add(f.field); else now.delete(f.field); picked.drop_fields[t.tool] = [...now]; })))),
      h("fieldset", {}, h("legend", {}, "Order"), w.changing_text.length > 0 && tick("w-move", "Move changing text to the end", w.changing_text.map((x) => x.replace(/^\^/, "")).join(" "), (on) => { picked.move_changing_text = on; }), tick("w-order", "Send tools and fields in a fixed order", "", (on) => { picked.fixed_order = on; })),
      h("fieldset", {}, h("legend", {}, "Old results"), pick("w-old", "Shorten old tool results, when that pays", [["", "Never"], ["3", "After 3 more calls"], ["5", "After 5 more calls"]], (v) => { picked.compact_after = v && Number(v); })),
      h("fieldset", {}, h("legend", {}, "Model"), pick("w-model", "For every step", [["", "As it is"], ...w.models.map((m) => [m.model, m.model])], (v) => { picked.model = v; }),
        small.length > 0 && [h("div", { class: "small muted" }, `Or only these steps on ${small[0].model}`), w.steps.map((x, i) => tick(`s-${i}`, h("code", {}, x.step_type), "", (on) => {
          const now = new Set(picked.small_steps); if (on) now.add(x.step_type); else now.delete(x.step_type); picked.small_steps = [...now]; picked.small_model = now.size ? small[0].model : null; }))])), answer),
    part("Ideas tested", "On development tasks. One that holds up still has to pass the final test before it can go live.", tests)];
}

async function ownView() {
  const [r, all] = await Promise.all([api("specialists"), api("changes")]), may = can("release"), picked = new Set(), offer = h("div", {});
  const mine = all.changes.filter((x) => x.own), names = Object.entries(r.clouds).flatMap(([c, x]) => x.bases.map((b) => [c, b]));
  const compare = async () => {
    if (!picked.size) { offer.replaceChildren(); return; }
    const offers = await api("specialists/offers", { steps: [...picked] });
    const name = h("input", { type: "text", placeholder: "such as order-lookup" }), ok = h("input", { type: "checkbox" }), anyway = h("input", { type: "checkbox" });
    const where = h("select", {}, names.map(([c, b], n) => h("option", { value: n }, `${b} at ${c}`))), scale = (o) => (o.cases_per_month ? r.cases_per_month / o.cases_per_month : 1);
    offer.replaceChildren(h("h3", {}, `What these steps cost at ${count(r.cases_per_month)} cases a month`), table([["At", (o) => h("div", {}, o.cloud, h("div", { class: "small muted" }, o.base))], ["Today", (o) => money(o.now * scale(o)), true], ["There, per token", (o) => (o.per_token === null ? none : money(o.per_token * scale(o))), true],
      ["There, one GPU", (o) => (o.dedicated === null ? none : money(o.dedicated)), true]], offers, "No neocloud is set up. List one in NEOCLOUDS."),
      ...offers.filter((o) => o.gpus).map((o) => h("p", { class: "small muted" }, `${plural(o.gpus.gpus, "GPU")} would carry the busiest minutes alone, ${share(o.gpus.used, 0)} used on average. `, o.gpus.mix && (o.gpus.mix.gpus ? `Cheapest: ${plural(o.gpus.mix.gpus, "GPU")}, with ${share(o.gpus.mix.per_token_calls)} of calls paid per token, for ${money(o.gpus.mix.cost)}.` : `Cheapest: all paid per token, for ${money(o.gpus.mix.cost)}.`), o.break_even_calls_per_day !== null && ` A GPU is cheaper from ${count(o.break_even_calls_per_day)} calls a day.`)),
      may && names.length > 0 ? h("div", { class: "form" }, h("div", { class: "form two" }, h("label", {}, "Name", name), h("label", {}, "Train", where)), h("label", { class: "check" }, ok, " My company agrees to train on these verified examples there, and the terms of the model that wrote them allow it."), h("label", { class: "check" }, anyway, " Go ahead even if it won't pay for itself soon."),
        button("Export the examples and train", async () => { const [cloud, base] = names[where.value]; await api("specialists", { name: name.value.trim(), steps: [...picked], cloud, base, agreed: ok.checked, anyway: anyway.checked }); location.hash = "changes"; }, { class: "main" })) : "");
  };
  return [head("Changes", "Steps that are always answered the same few ways don't need a large model. Train a small one on your verified work."), changeTabs("own"),
    mine.length > 0 && part("Your models", null, changeTable(mine)),
    part("Choose steps", "The best ones cost a lot, are answered alike and have many verified examples.", table([["", (x) => may && h("input", { type: "checkbox", "aria-label": x.step, onchange: async (e) => { (e.target.checked ? picked.add(x.step) : picked.delete(x.step)); await compare(); } })], ["Step", (x) => h("div", {}, h("code", {}, x.step), h("div", { class: "small muted" }, x.model))],
      ["Share of model cost", (x) => share(x.share, 0), true], ["Answered alike", (x) => (x.alike === null ? none : share(x.alike, 0)), true], ["Verified examples", (x) => count(x.examples), true]], r.steps, "No live tasks yet."), offer, from("outcomes", "Examples are verified by", "There are no verified examples yet."))];
}

async function providersView() {
  const [r, m, days, all] = await Promise.all([api("moves"), api("models"), api("modelday"), api("changes")]), may = can("release"), ready = r.models.filter((x) => x.approved);
  const choose = (list) => h("select", {}, list.map((x) => h("option", { value: x }, x)));
  const leaving = choose([...new Set(r.models.flatMap((x) => [x.provider, x.name]))]), to = choose(ready.map((x) => x.name)), vendor = choose(ready.map((x) => x.name)), t = r.terms;
  const fits = () => { const gone = r.models.find((x) => x.name === leaving.value); for (const o of to.options) o.disabled = r.models.some((x) => x.name === o.value && (gone ? x === gone : x.provider === leaving.value)); if (to.selectedOptions[0]?.disabled) to.value = ([...to.options].find((o) => !o.disabled) || {}).value; };
  leaving.addEventListener("change", fits); fits();
  const mine = all.changes.filter((x) => x.day);
  return [head("Changes", "New models are tested on your past work by themselves. You can also ask."), changeTabs("providers"),
    mine.length > 0 && part("Tested so far", null, changeTable(mine)),
    !days.automatic && h("p", { class: "notice" }, "Automatic tests of new models are off. Set MODEL_DAY_BUDGET to what one test may cost."), launch(days),
    may && h("div", { class: "split even" }, part("Could we leave a provider?", "See what happens if its work moves elsewhere.", h("div", { class: "form" }, h("label", {}, "Leave", leaving), h("label", {}, "Move its work to", to), button("Test it", async () => { await api("moves/leave", { leaving: leaving.value, to: to.value }); location.hash = "changes"; }))),
      part("Does a vendor's agent hold up?", `At least ${share(t.min_success, 0)} success and at most ${share(t.max_severe_rate, 0)} severe errors, on ${count(t.needed)} or more cases.`, h("div", { class: "form" }, h("label", {}, "Agent or model", vendor), button("Test it", async () => { await api("moves/accept", { model: vendor.value }); location.hash = "changes"; })))),
    part("Approved models", "US dollars per million tokens.", table([["Model", (x) => h("div", {}, x.model, h("div", { class: "small muted" }, x.provider))], ["Customer data", (x) => (x.approved ? mark("good", "Cleared") : mark("bad", "Not cleared"))], ["Input", (x) => "$" + x.input.toFixed(2), true], ["Cached", (x) => "$" + x.cached.toFixed(2), true], ["Output", (x) => "$" + x.output.toFixed(2), true]], m.catalog))];
}

// -- rules ----------------------------------------------------------------------------------

const ruleTabs = (on) => tabs("rules", on, [["", "Rulebook"], ["cases", "Test cases"], ["judge", "AI judge"]]);

async function rulebookView() {
  const [r, linked] = await Promise.all([api("rulebook"), api("connectors")]), may = can("release");
  const papers = linked.connections.filter((x) => x.connection.use === "documents");
  const start = () => {
    const model = h("select", {}, r.models.map((m) => h("option", { value: m }, m))), owner = h("input", { type: "text", placeholder: "such as Head of Returns" });
    const text = h("textarea", { rows: 9, placeholder: "Paste the policy, one requirement per line if you can." });
    const file = h("input", { type: "file", accept: ".txt,.md,text/plain", onchange: async (e) => { if (e.target.files[0]) text.value = await e.target.files[0].text(); } });
    const close = sheet("Start from a policy", h("div", { class: "form" }, papers.length > 0 ? h("div", { class: "row" }, papers.map((x) => button(`Read it from ${x.connection.name}`, async () => { text.value = (await api(`connectors/${x.connection.name}/read`, {})).text; }))) : "", h("label", {}, "Policy", text), h("label", {}, "Or a text file", file), h("div", { class: "form two" }, h("label", {}, "Owner of these rules", owner), h("label", {}, "Model that reads it", model)),
      button("Read the policy", async () => { await api("rulebook", { model: model.value, text: text.value, owner: owner.value }); close(); await render(); }, { class: "main" })), h("p", { class: "small muted" }, "The text goes to that model. Nothing counts until a person approves it."));
  };
  const plain = (fact) => words(fact.split(".").pop()), reads = { "==": "is", "!=": "isn't", ">": "is over", ">=": "is at least", "<": "is under", "<=": "is at most", in: "is one of" };
  const says = (c) => `${plain(c.fact)} ${reads[c.op] || c.op} ${c.than_fact ? plain(c.than_fact) : Array.isArray(c.value) ? c.value.join(", ") : c.value}`;
  const one = (b) => {
    const open = b.status === "draft", rules = b.rules.map((x) => ({ ...x })), list = h("ol", { class: "rules" });
    const save = () => api("rulebook/" + b.book_id, { rules: rules.map(({ exact, stops, ...x }) => x) });
    const drawRules = () => list.replaceChildren(...rules.map((x, i) => { const s = b.past && b.past.rules[x.id]; return h("li", {},
      open ? h("textarea", { "aria-label": `Rule ${i + 1}`, rows: 2, oninput: (e) => { x.text = e.target.value; } }, x.text) : h("p", {}, h("strong", {}, x.text)),
      h("p", { class: "small" }, x.exact ? mark("good", "Checked exactly.") : mark("wait", "Left to the AI judge,"), x.exact ? ` When ${x.when.map(says).join(" and ")}, the answer must be ${x.expect.join(" or ")}.` : ` because ${x.note}.`),
      x.exact && s && h("p", { class: "small muted" }, `Applied to ${count(s.applies)} of ${count(b.past.tasks)} finished tasks; people agreed in ${count(s.agrees)}`, s.settled_earlier ? `, an earlier rule settled ${count(s.settled_earlier)}` : "", s.unknown ? `, ${count(s.unknown)} lacked the facts` : "", ". ",
        s.against > 0 && h("span", {}, mark("bad", `${plural(s.against, "decision")} went against it:`), " ", s.otherwise.slice(0, 5).map((o) => [o.run_id && can("traces") ? link("tasks/" + o.run_id, o.task) : o.task, ` (${o.verified}) `]))),
      open ? h("div", { class: "row small" }, h("label", {}, "Owner ", h("input", { type: "text", value: x.owner, oninput: (e) => { x.owner = e.target.value; } })),
        x.stops.length > 0 && h("label", {}, `If the agent tries to ${x.stops.map(words).join(", ")} anyway `, h("select", { onchange: (e) => { x.enforce = e.target.value; } }, [["block", "stop it"], ["hold", "ask a person"], ["off", "let it through"]].map(([v, t]) => h("option", { value: v, selected: v === x.enforce }, t)))),
        h("label", { class: "tick" }, h("input", { type: "checkbox", checked: x.severe, onchange: (e) => { x.severe = e.target.checked; } }), "Breaking it is severe"),
        h("button", { type: "button", disabled: i === 0, onclick: () => { [rules[i - 1], rules[i]] = [rules[i], rules[i - 1]]; drawRules(); } }, "Move up"), h("button", { type: "button", onclick: () => { rules.splice(i, 1); drawRules(); } }, "Remove"))
        : h("p", { class: "small muted" }, [x.owner && `Owner: ${x.owner}`, x.stops.length > 0 && { block: "Stops ", hold: "Asks a person before ", off: "Doesn't stop " }[x.enforce] + x.stops.map(words).join(", "), x.severe && "Breaking it is severe"].filter(Boolean).join(" · "))); }));
    drawRules();
    const name = (id) => { const x = b.rules.find((y) => y.id === id); return x ? x.text : id; };
    return part({ draft: "Draft", approved: "In use", replaced: "Earlier" }[b.status], `Read from the policy by ${b.model}, ${when(b.at)}${b.approved_by ? `. Approved by ${b.approved_by}` : ""}. An earlier rule wins over a later one.`, list,
      b.past && b.past.clashes.length > 0 && [h("h3", {}, "Rules that ask for different things"), h("ul", {}, b.past.clashes.map((x) => h("li", {}, `"${name(x.first)}" and "${name(x.second)}" both applied to ${plural(x.tasks, "past task")}. The first one wins.`)))],
      b.questions.length > 0 && [h("h3", {}, "The policy leaves open"), h("ul", {}, b.questions.map((q) => h("li", {}, q)))],
      more("The policy as given", b.dropped.length > 0 && h("p", { class: "small" }, "Left out: ", b.dropped.map((d) => `${d.text} (${d.why})`).join("; ")), h("pre", {}, b.policy)),
      open && h("div", { class: "row" }, may && button("Approve", async () => { if (await agree("Put this rulebook to work? Its guards act on live tasks within seconds. Your name is recorded.", "Approve")) { await save(); await api(`rulebook/${b.book_id}/approve`, {}); await render(); } }, { class: "main" }), button("Save", async () => { await save(); await render(); })),
      b.status === "approved" && h("ul", { class: "links" }, h("li", {}, h("span", {}, "Stops actions in"), link("review/earlier", "Review")), h("li", {}, h("span", {}, "Tested with"), link("rules/cases", "Test cases at each limit")),
        h("li", {}, h("span", {}, "AI judge"), r.judge ? mark("good", "Agrees with your experts on this rulebook") : h("em", {}, `Not grading yet. It must first agree with two experts on 100 answers: agenteval rubric labels ${b.book_id} --out labels.jsonl`))));
  };
  const now = r.books.filter((b) => b.status !== "replaced"), old = r.books.filter((b) => b.status === "replaced");
  return [head("Rules", "Your policy in your own words. Exact rules stop wrong actions; the rest guide the AI judge.", h("button", { type: "button", class: now.length ? "" : "main", onclick: start }, "Start from a policy")), ruleTabs(""), from("documents", "The policy can be read from", "No policy source is connected, so paste the text."),
    now.length ? now.map(one) : empty("No rulebook yet."), old.length > 0 && more(plural(old.length, "earlier rulebook"), old.map(one))];
}

async function casesView() {
  const r = await api("edges"), waiting = r.cases.filter((x) => x.status === "proposed"), kept = r.cases.filter((x) => x.status === "confirmed");
  const change = (x) => h("div", { class: "small muted" }, Object.entries(x.changes).map(([k, v]) => `${words(k)} = ${JSON.stringify(v)}`).join(", "));
  return [head("Rules", "Past tasks with a few facts changed, to sit right at a limit or between two rules.", r.rulebook && button("Invent cases", async () => { await api("edges/invent", {}); await render(); }, { class: r.cases.length ? "" : "main" }), kept.length > 0 && button(`Test the live setup on ${plural(kept.length, "case")}`, async () => { await api("edges/test", {}); await render(); }, { class: "main" })), ruleTabs("cases"),
    !r.rulebook && empty("Approve a rulebook first: its limits show where the difficult cases are.", link("rules", "Open the rulebook")), r.rulebook && !r.cases.length && empty("No cases yet."),
    waiting.length > 0 && part("What is the right answer?", "A case counts only once you have said so.", waiting.map((x) => { const pick = h("select", { "aria-label": "Right answer" }, r.decisions.map((d) => h("option", { value: d, selected: d === x.proposed }, d)));
      return h("div", { class: "case wide" }, h("div", {}, h("strong", {}, x.what), change(x), h("div", { class: "small" }, x.proposed ? `The rulebook says ${x.proposed}: ${x.because}` : x.because)), h("div", { class: "row" }, pick, button("Confirm", async () => { await api("edges/" + x.task_id, { decision: pick.value }); await render(); }), button("Makes no sense", async () => { await api("edges/" + x.task_id, { decision: null }); await render(); }, { class: "plain" }))); })),
    kept.length > 0 && part("Confirmed", null, table([["Case", (x) => h("div", {}, x.what, change(x))], ["Right answer", (x) => h("div", {}, x.decided, h("div", { class: "small muted" }, `by ${x.decided_by}`))], ["Last test", (x) => (!x.last ? "Not tested yet" : h("div", {}, x.last.passed ? mark("good", "Right") : mark("bad", x.last.decision ? `Answered ${x.last.decision}` : `No valid answer (${x.last.status})`), h("div", { class: "small muted" }, seenOn(x.last.config))))]], kept))];
}

async function rubricView() {
  const r = await api("rubrics"), may = can("release"), model = h("select", { "aria-label": "Model" }, r.models.map((m) => h("option", { value: m }, m)));
  const one = (x) => {
    const open = x.status === "draft", rules = x.criteria.map((c) => ({ ...c })), list = h("ol", { class: "rules" });
    const save = async () => { await api("rubrics/" + x.rubric_id, { criteria: rules.map((c) => ({ ...c, text: c.text.trim() })) }); };
    const drawRules = () => list.replaceChildren(...rules.map((c, i) => h("li", {}, open ? h("textarea", { "aria-label": `Rule ${i + 1}`, rows: 2, oninput: (e) => { c.text = e.target.value; } }, c.text) : h("p", {}, h("strong", {}, c.text)),
      h("div", { class: "row small" }, open ? h("label", { class: "tick" }, h("input", { type: "checkbox", checked: c.severe, onchange: (e) => { c.severe = e.target.checked; } }), "Breaking it is severe") : c.severe && mark("bad", "Breaking it is severe"),
        h("span", { class: "muted" }, c.tasks.length ? `From ${plural(c.tasks.length, "past task")}:` : x.read ? "Added by a person" : ""), c.tasks.slice(0, 3).map((t) => (r.tasks[t] && can("traces") ? link("tasks/" + r.tasks[t].run_id, r.tasks[t].name) : h("code", {}, t.slice(0, 8)))),
        open && h("button", { type: "button", class: "plain", onclick: () => { rules.splice(i, 1); drawRules(); } }, "Remove")))));
    drawRules();
    return part(x.in_use ? "In use" : open ? "Draft" : "Earlier", (x.read ? `Written by ${x.model} from ${plural(x.read, "past task")}, ${count(x.corrected)} of them corrected by an expert, ${when(x.at)}` : `Taken from your rulebook, ${when(x.at)}`) + `${x.approved_by ? `. Approved by ${x.approved_by}` : ""}.`, list,
      x.questions.length > 0 && [h("h3", {}, "The past tasks leave open"), h("ul", {}, x.questions.map((q) => h("li", {}, q)))],
      x.dropped.length > 0 && more(`${plural(x.dropped.length, "rule")} left out`, h("ul", {}, x.dropped.map((d) => h("li", {}, d.text || "A rule that is not shown", h("span", { class: "small muted" }, ` (${d.why}) `), open && d.text && h("button", { type: "button", onclick: (e) => { rules.push({ text: d.text, severe: false, tasks: [] }); drawRules(); e.target.disabled = true; } }, "Add it anyway"))))),
      open && h("div", { class: "row" }, may && button("Approve", async () => { if (await agree("Approve this rubric? Your name is recorded, and it can't be changed afterwards.", "Approve")) { await save(); await api(`rubrics/${x.rubric_id}/approve`, {}); await render(); } }, { class: "main" }), button("Save", async () => { await save(); await render(); }),
        h("button", { type: "button", onclick: () => { rules.push({ text: "", severe: false, tasks: [] }); drawRules(); list.lastChild.querySelector("textarea").focus(); } }, "Add a rule")),
      x.in_use && h("p", { class: "small" }, r.judge ? mark("good", "The judge agrees with your experts and may grade") : mark("wait", "Not grading yet."), !r.judge && ` It must first agree with two experts on 100 answers: agenteval rubric labels ${x.rubric_id} --out labels.jsonl`));
  };
  return [head("Rules", "The AI judge grades tasks that nobody has verified. Its rules are drafted from your own finished work."), ruleTabs("judge"), from("outcomes", "Learns from outcomes verified by", "It needs verified outcomes to learn from."),
    h("div", { class: "row" }, model, button("Draft from past work", async () => { await api("rubrics", { model: model.value }); await render(); }, { class: r.rubrics.length ? "" : "main" }), h("span", { class: "small muted" }, "Sends up to 40 finished tasks to that model, personal data replaced.")),
    r.rubrics.length ? r.rubrics.map(one) : empty("No rubric yet.")];
}

// -- connections: what comes in, and where it goes ------------------------------------------

async function connectionsView() {
  const [r, all] = await Promise.all([api("connectors"), api("changes")]), may = can("release"), f = feeds, tested = all.changes.filter((x) => x.decision).length;
  const NEEDS = [
    ["outcomes", "Verified outcomes", "What the right answer turned out to be", [["tasks", "Tasks", `${count(f.verified)} of ${count(f.tasks)} graded`], ["changes", "Changes", `${plural(tested, "change")} tested against them`], ["changes/own", "Own models", "Trained only on verified work"]]],
    ["signals", "Hints", "Signs that something went wrong, such as a reopened ticket", [["review/flagged", "Review", `${plural(f.flagged, "task")} to check`]]],
    ["documents", "Policies", "The rules your people follow", [["rules", "Rules", f.rulebooks.approved ? "A rulebook is in use" : "No rulebook yet"]]],
    ["traces", "Past agent work", "Finished conversations from before, or from agents outside the gateway", [["changes/find", "Find savings", "More tasks to test on"]]],
  ];
  const act = (x) => { const name = x.name, error = h("p", { class: "error" }); const docs = f.feeds.documents.includes(x);
    const close = sheet(name, h("p", { class: "muted" }, `${x.system}. ${x.last ? `Last read ${when(x.last)}.` : "Not read yet."}`), x.error && h("p", {}, mark("bad", x.error)), h("div", { class: "row" },
      !docs && button("Read now", async () => { const s = await api(`connectors/${name}/sync`, {}); if (s.error) { error.textContent = s.error; return; } close(); await render(); }, { class: "main" }),
      button("Remove", async () => { if (await agree(`Remove ${name}? What it already brought in stays.`, "Remove")) { await api(`connectors/${name}/remove`, {}); close(); await render(); } })), error); };
  const source = (x, use) => h("li", {}, x.connected && may ? h("button", { type: "button", class: "source", onclick: () => act(x) }, x.name) : h("strong", {}, x.name),
    h("div", { class: "small muted" }, x.error ? mark("bad", "Last read failed") : x.tasks !== null ? `${plural(x.tasks, "task")}` : x.system, x.last && !x.error && `, read ${when(x.last)}`));
  return [head("Connections", "What your systems bring in, and where it is used."),
    h("div", { class: "flow" }, h("div", { class: "top", "aria-hidden": "true" }, h("span", {}, "From"), h("span", {}, "Brings in"), h("span", {}, "Used in")),
      NEEDS.map(([use, title, what, to]) => h("section", { class: f.feeds[use].length ? "" : "off" },
        h("div", { class: "in" }, f.feeds[use].length > 0 && h("ul", {}, f.feeds[use].map((x) => source(x, use))), may ? h("button", { type: "button", class: f.feeds[use].length ? "plain" : "", onclick: () => connect(r, use, title) }, f.feeds[use].length ? "Connect another" : "Connect") : !f.feeds[use].length && h("p", { class: "muted" }, "Not connected")),
        h("div", { class: "what" }, h("h2", {}, title), h("p", { class: "small muted" }, what)),
        h("ul", { class: "out" }, to.map(([where, name, note]) => h("li", {}, link(where, name), h("div", { class: "small muted" }, note))))))),
    part("Alerts going out", null, h("p", {}, f.alerts_to.length ? `What needs a person is also sent to ${f.alerts_to.join(", ")}.` : "Nothing yet. Set the key for Datadog, Splunk, New Relic, PagerDuty or Slack, and what needs a person is sent there too."))];
}

function connect(r, use, title) {
  const fits = r.kinds.filter((k) => k.gives.includes(use)), body = h("div", {}), push = { outcomes: "/v1/outcomes", signals: "/v1/signals" }[use];
  const find = h("input", { type: "search", placeholder: "Find a system", "aria-label": "Find a system", oninput: () => draw() }), list = h("div", {});
  const draw = () => { const want = find.value.trim().toLowerCase(), hit = fits.filter((k) => (k.title + " " + (k.note || "")).toLowerCase().includes(want));
    list.replaceChildren(...[...new Set(hit.map((k) => k.group))].map((g) => h("div", { class: "group" }, h("h3", {}, g), h("div", { class: "row" }, hit.filter((k) => k.group === g).map((k) => h("button", { type: "button", onclick: () => form(k) }, k.title))))), hit.length ? "" : h("p", { class: "muted" }, "Not in the list.")); };
  const form = (k) => {
    const f = {}, result = h("div", {}), text = (key, label, value = "", hint = "") => h("label", {}, label, (f[key] = h("input", { type: "text", value, placeholder: hint })));
    const read = () => { const pairs = Object.fromEntries((f.values ? f.values.value : "").split(",").map((x) => x.split("=").map((y) => y.trim())).filter((x) => x.length === 2 && x[0]));
      return { name: f.name.value.trim(), type: k.type, use, settings: Object.fromEntries(k.settings.map((s) => [s, f["s:" + s].value.trim()])), secrets: Object.fromEntries(k.secrets.map((s) => [s, f["k:" + s].value.trim()])),
        mapping: { external_id: f.external_id ? f.external_id.value : "external_id", at: f.at && f.at.value ? f.at.value : null, value: f.value ? f.value.value || null : null, values: use === "outcomes" ? pairs : {} } }; };
    const maps = use === "outcomes" || use === "signals";
    body.replaceChildren(h("button", { type: "button", class: "plain", onclick: pick }, "← Other systems"), h("h2", {}, k.title), k.note ? h("p", { class: "small muted" }, k.note) : "",
      h("div", { class: "form two" }, text("name", "Name", k.type), k.settings.map((s) => text("s:" + s, upper(words(s)))), k.secrets.map((s) => text("k:" + s, `Environment variable with the ${words(s)}`, `${k.type}_${s}`.toUpperCase()))),
      maps ? h("div", {}, h("h3", {}, "Where to find things in its rows"), h("div", { class: "form two" }, text("external_id", "Your case number", k.fields.external_id || "external_id"), text("at", "Time", k.fields.at || ""), text("value", "How it went", k.fields.value || ""), use === "outcomes" && text("values", "What its values mean", "", `solved = ${r.decisions[0]}, reopened = ${r.decisions.at(-1)}`))) : "",
      h("div", { class: "row" }, button("Save", async () => { await api("connectors", read()); close(); await render(); }, { class: "main" }), button("Try it first", async () => { const t = await api("connectors/test", read()); result.replaceChildren(h("p", {}, `${plural(t.rows, "row")} read, ${count(t.matched)} belong to a task known here.`), t.values.length ? h("p", {}, `Values found: ${t.values.join(", ")}`) : "", more("Fields", h("ul", { class: "small" }, Object.entries(t.fields).map(([n, y]) => h("li", {}, h("code", {}, n), ` ${y}`))))); })), result,
      h("p", { class: "small muted" }, "Secrets stay in environment variables; only their names are kept here."));
  };
  const pick = () => { draw(); body.replaceChildren(fits.length > 8 ? find : "", list, push ? h("p", { class: "small muted" }, "Any other system can post to ", h("code", {}, push), " on the gateway.") : ""); };
  pick();
  const close = sheet(`Connect a source of ${title.toLowerCase()}`, body);
}

// -- one task -------------------------------------------------------------------------------

async function taskView(id) {
  const t = await api("traces/" + encodeURIComponent(id));
  const state = { blocked: "blocked by a rule", approved: "allowed", rejected: "refused", expired: "not answered in time", pending: "waiting" };
  const source = t.verified && t.verified.source.startsWith("connector:") ? t.verified.source.slice(10) : null;
  return [h("p", { class: "back" }, link("tasks", "← All tasks")), head(t.decision ? `Decided: ${words(t.decision)}` : "Task", `${when(t.at)}, task ${t.task_id.slice(0, 12)}`),
    stats(stat("Outcome", verdict(t), t.verified ? `Verified by ${t.verified.verified_by}` : "Nobody has verified it yet", source && can("review") && "#connections"), stat("Setup", seenOn(t.config)), stat("Cost", money(t.cost), plural(t.steps.length, "model call"))),
    (t.parent || (t.helpers || []).length > 0) && h("p", {}, t.parent && link("tasks/" + t.parent, "The agent that asked for this"), (t.helpers || []).map((x, i) => [" ", link("tasks/" + x.run_id, `Sub-agent ${i + 1} (${money(x.cost)})`)])),
    t.stopped.length > 0 && part("Stopped or held", null, table([["Action", (x) => words(x.tool)], ["Rule", (x) => (can("review") ? link("rules", words(x.guard)) : words(x.guard))], ["Reason", (x) => x.reason], ["Result", (x) => upper(state[x.status]) + (x.by ? ` by ${x.by}` : "")]], t.stopped)),
    part("Conversation", null, t.messages.map((m) => h("div", { class: "msg " + m.role }, h("div", { class: "small muted" }, upper(m.role)), m.text && (m.text.length > 600 ? h("details", { class: "long" }, h("summary", {}, h("code", {}, m.text.slice(0, 160).replace(/\s+/g, " ") + "…")), h("pre", {}, m.text)) : h("pre", {}, m.text)), m.calls.map((c) => h("pre", {}, "→ " + c))))),
    more("Model calls", table([["Step", (x) => h("code", {}, x.step_type)], ["Model", (x) => h("span", {}, x.model, x.failover_from && h("div", { class: "small muted" }, link("reliability", `Backup for ${x.failover_from}`)), x.escalated && h("div", { class: "small muted" }, `Answer rejected: ${words(x.escalated)}`))],
      ["Status", (x) => (x.status === 200 ? mark("good", "OK") : mark("bad", String(x.status)))], ["Input", (x) => count(x.input_tokens), true], ["From cache", (x) => (x.input_tokens ? share(x.cached_tokens / x.input_tokens, 0) : none), true], ["Output", (x) => count(x.output_tokens), true], ["Cost", (x) => money(x.cost), true]], t.steps))];
}

// -- frame ----------------------------------------------------------------------------------

// Alerts name screens by their earlier names, and people have bookmarks.
const ALIAS = { today: "home", overview: "home", business: "home/money", hints: "review/flagged", traces: "tasks", releases: "changes", savings: "changes/find", waste: "changes/find", models: "changes/find", whatif: "changes/try", own: "changes/own", modelday: "changes/providers", moves: "changes/providers", rulebook: "rules", rubrics: "rules/judge", edges: "rules/cases", connectors: "connections", evidence: "records/evidence", audit: "records" };

function signIn(message) {
  me = null; clearTimeout(timer);
  const input = h("input", { type: "password", autocomplete: "current-password", id: "token", required: true }), error = h("p", { class: "error", role: "alert" }, message || "");
  app.replaceChildren(h("main", { class: "login", id: "main" }, h("div", { class: "box" }, h("h1", {}, "Agent console"), h("form", { onsubmit: async (e) => {
    e.preventDefault();
    try { await api("login", { token: input.value.trim() }); await start(); } catch (x) { error.textContent = x.message; }
  } }, h("label", { for: "token" }, "Access token"), input, error, h("button", { class: "main" }, "Sign in")))));
  input.focus();
  api("signin").then((w) => w.sso && document.querySelector(".login h1").after(h("p", {}, h("a", { class: "button main", href: "/api/sso/start" }, "Sign in with your company account")), h("p", { class: "small muted" }, "Or use an access token.")), () => {});
}

async function render(quiet = false) {
  clearTimeout(timer); hideTip();
  const mine = ++turn;
  let [name, ...rest] = decodeURIComponent(location.hash.slice(1)).split("/");
  if (ALIAS[name]) [name, ...rest] = [...ALIAS[name].split("/"), ...rest];
  if (!screens[name] || !can(screens[name].needs)) [name, rest] = ["home", []];
  const main = document.getElementById("main");
  let content;
  try {
    feeds = await api("feeds");
    if (name === "tasks" || name === "changes" || name === "rules") changeTitles = (await api("changes")).titles;
    content = await screens[name].draw(rest);
  } catch (e) {
    if (e.status === 401) return signIn("Your session has ended. Sign in again.");
    if (quiet) { timer = setTimeout(() => render(true), 10000); return; }
    content = [head(screens[name].name), empty(e.message, button("Try again", () => render()))];
  }
  if (mine !== turn) return; // a newer screen has been asked for
  main.replaceChildren(...content.flat(3).filter(Boolean));
  if (!quiet) scrollTo(0, 0);
  document.title = `${screens[name].name} · Agent console`;
  const waiting = { review: feeds ? feeds.waiting + feeds.flagged : 0 };
  for (const a of document.querySelectorAll("nav a")) {
    const key = a.hash.slice(1), n = waiting[key];
    if (key === name) a.setAttribute("aria-current", "page"); else a.removeAttribute("aria-current");
    a.querySelector(".count")?.remove();
    if (n) a.append(h("span", { class: "count" }, n));
  }
  // Do not redraw under someone who is reading a table, a chart or a form.
  const busy = () => document.hidden || !tip.hidden || document.querySelector("dialog") || main.contains(document.activeElement) || main.querySelector("details[open]");
  const again = () => { timer = setTimeout(() => (busy() ? again() : render(true)), 5000); };
  if (screens[name].live) again();
}

async function start() {
  try { me = await api("me"); } catch (e) { const said = new URLSearchParams(location.search).get("problem"); return signIn(e.status === 401 ? said || "" : e.message); }
  if (location.search) history.replaceState(null, "", location.pathname + location.hash);
  const item = (k) => can(screens[k].needs) && h("a", { href: "#" + k }, screens[k].name);
  app.replaceChildren(h("div", { class: "frame" }, h("nav", { "aria-label": "Screens" }, h("strong", {}, "Agent console"), ["home", "review", "tasks", "changes", "rules", "reliability"].map(item), h("hr", {}), ["connections", "records"].map(item),
    h("div", { class: "who small" }, h("span", {}, me.name), h("button", { type: "button", class: "plain", onclick: async () => { await api("logout", {}); signIn(); } }, "Sign out"))),
  h("div", { class: "page" }, me.simulated && h("p", { class: "sim" }, "Simulated models and made-up tasks. No figure here predicts what a real agent would save."), h("main", { id: "main", tabindex: -1 }, h("p", { class: "muted" }, "Loading…")))));
  await render();
}

addEventListener("hashchange", () => { for (const d of document.querySelectorAll("dialog")) d.close(); if (me) render(); });
start();
