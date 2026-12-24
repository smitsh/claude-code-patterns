// Stands in for the server in the published preview: recorded answers, and changes that last until a reload.
{
  const real = window.fetch.bind(window);
  let data, got;
  const ready = real("recorded.json").then((r) => r.json()).then((d) => { data = d; got = d.get; });
  const roles = { executive: ["overview"], reviewer: ["overview", "traces", "review"], approver: ["overview", "traces", "review", "release"], admin: ["overview", "traces", "review", "release", "audit"] };
  let role = "admin";
  const log = (action, target = "") => got.audit.unshift({ at: new Date().toISOString(), who: `Demo ${role}`, role, action, target });
  class No extends Error { constructor(status, text) { super(text); this.status = status; } }
  const copy = (x) => JSON.parse(JSON.stringify(x));
  const only = { all: () => true, failed: (r) => r.passed === false, severe: (r) => r.severity, failover: (r) => r.failover, stopped: (r) => r.stopped };

  function read(path) {
    const [name, query] = path.split("?");
    if (name === "me") {
      if (!role) throw new No(400, "In this preview the token is the name of a role: executive, reviewer, approver or admin.");
      return { name: `Demo ${role}`, role, may: roles[role], agent: "demo", simulated: true, demo: true };
    }
    if (name === "signin") return { sso: false };
    if (name.startsWith("modelday/")) return data.cases[name.split("/")[1]] || [];
    if (name === "traces") {
      const q = new URLSearchParams(query), setup = q.get("setup");
      const rows = got.traces.rows.filter(only[q.get("only")] || only.all).filter((r) => !setup || r.config === setup);
      return { rows, more: false };
    }
    if (name.startsWith("traces/")) {
      const found = data.traces[decodeURIComponent(name.slice(7))];
      if (!found) throw new No(404, "This preview holds only some of the traces, and this one is not among them.");
      return found;
    }
    if (!(name in got)) throw new No(404, "Not in this preview.");
    return got[name];
  }

  function write(path, body) {
    const [name, id, what] = path.split("/");
    if (path === "login") {
      if (!roles[body.token]) throw new No(401, "Type a role: executive, reviewer, approver or admin.");
      role = body.token; log("signed in"); return {};
    }
    if (path === "logout") { role = null; return {}; }
    if (name === "holds") {
      const x = got.holds.waiting.find((h) => h.id === id);
      if (what === "reveal") { log("revealed arguments", id); return { arguments: data.revealed[id] || x.arguments }; }
      got.holds.waiting = got.holds.waiting.filter((h) => h !== x);
      const left = got.feeds.waiting = got.holds.waiting.length;
      got.today = got.today.filter((t) => t.screen !== "review" || left).map((t) => (t.screen === "review" ? { ...t, title: `${left} action${left > 1 ? "s" : ""} waiting for a person` } : t));
      got.holds.past.unshift({ ...x, status: body.approve ? "approved" : "rejected", by: `Demo ${role}` });
      log(body.approve ? "allowed action" : "refused action", id); return {};
    }
    if (name === "releases") {
      const c = got.changes, x = c.changes.find((y) => y.id === id);
      if (c.changes.some((y) => y.stage === "rollout")) throw new No(409, "another change is still rolling out");
      Object.assign(x, { stage: "rollout", approved_by: `Demo ${role}` });
      x.rollout = { decision: id, config: x.setup, control: c.active || "as-is", status: "running", share: c.stages[0], approved_by: x.approved_by, numbers: null,
        events: [{ at: new Date().toISOString(), what: `started with ${c.stages[0] * 100}% of new tasks` }] };
      got.today = got.today.filter((t) => t.change !== id);
      log("approved release", `${id} (${x.setup})`); return {};
    }
    if (path === "rollback") {
      const c = got.changes, now = new Date().toISOString(), on = c.changes.find((y) => y.stage === "rollout"), live = c.changes.find((y) => y.stage === "live");
      if (on) { on.stage = "stepped_back"; on.rollout.status = "stopped"; on.rollout.events.push({ at: now, what: "stopped by a person" }); }
      else if (live) { live.stage = "replaced"; c.active = null; for (const y of c.changes) if (y.stage === "ready") y.stage = "outdated"; }
      log("rolled back", c.active || "as-is"); return {};
    }
    if (path === "passthrough") { got.changes.passthrough = body.on; log(body.on ? "passthrough on" : "passthrough off"); return {}; }
    if (name === "hints") {
      got.hints.tasks = got.hints.tasks.filter((t) => t.task_id !== id); got.feeds.flagged = got.hints.tasks.length; got.feeds.verified += 1;
      const people = got.feeds.feeds.outcomes.find((x) => x.name === "People in Review");
      if (people) people.tasks += 1; else got.feeds.feeds.outcomes.push({ name: "People in Review", system: null, connected: false, last: null, error: null, tasks: 1 });
      log("verified outcome", id); return {};
    }
    if (path === "demo/outage") {
      const r = got.reliability, now = new Date().toISOString();
      r.outages = r.outages.filter((x) => x !== body.provider).concat(body.down ? [body.provider] : []);
      for (const m of r.models.filter((x) => x.provider === body.provider)) {
        m.state = body.down ? "down" : "up";
        const backup = m.path.slice(1).find((x) => x.usable);
        if (body.down) r.incidents.unshift({ model: m.model, backup: backup ? backup.model : null, reason: "simulated outage", from: now, to: null });
        else for (const i of r.incidents) if (i.model === m.model && !i.to) i.to = now;
      }
      log(body.down ? "simulated outage on" : "simulated outage off", body.provider); return {};
    }
    if (path === "whatif/estimate") {
      const found = data.estimates[data.key.map((k) => JSON.stringify(k === "drop" ? (body.drop_fields.get_order || []).length > 0 : k === "small_steps" ? [...body.small_steps].sort() : body[k])).join("|")];
      if (found === null) throw new No(409, "nothing has been changed yet");
      if (!found) throw new No(409, "This preview has no estimate for that combination. Choose either one model for every step, or some steps on the small model.");
      return found;
    }
    if (name === "alerts") { got.today = got.today.filter((x) => x.alert_id !== id); log("dealt with alert", id); return {}; }
    if (path === "specialists/offers") return data.offers[[...body.steps].sort().join("|")] || [];
    if (["specialists", "moves", "connectors", "edges", "rulebook", "business", "modelday", "demo"].includes(name)) throw new No(409, "This step needs the full version, because this preview has no server. What you see here comes from real runs of the simulated agent.");
    if (path === "whatif/test") throw new No(409, "Replays need the full version, because this preview has no server. The results below are from real runs of the simulated agent.");
    if (path === "rubrics") {
      const made = { ...copy(data.draft), rubric_id: "draft" + got.rubrics.rubrics.length, at: new Date().toISOString(), created_by: `Demo ${role}` };
      got.rubrics.rubrics.unshift(made); log("drafted rubric from past tasks", made.rubric_id); return { id: made.rubric_id };
    }
    if (name === "rubrics") {
      const r = got.rubrics.rubrics.find((x) => x.rubric_id === id);
      if (what === "approve") {
        for (const x of got.rubrics.rubrics) x.in_use = false;
        Object.assign(r, { status: "approved", approved_by: `Demo ${role}`, in_use: true }); log("approved rubric", id); return {};
      }
      if (body.criteria.some((c) => c.text.trim().length < 8)) throw new No(400, "Each rule needs at least 8 characters.");
      Object.assign(r, { criteria: body.criteria, edited_by: `Demo ${role}` }); log("edited rubric", id); return {};
    }
    throw new No(404, "Not in this preview.");
  }

  document.addEventListener("click", (e) => {
    const a = e.target.closest && e.target.closest('a[href^="/api/"]');
    if (!a) return;
    e.preventDefault();
    const note = document.createElement("p");
    note.textContent = "Downloads need the full version, because this preview has no server.";
    document.querySelector("main .card").append(note);
  }, true);

  window.fetch = async (url, options = {}) => {
    try {
      await ready;
      const path = url.replace(/^\/api\//, "");
      return new Response(JSON.stringify(copy(options.body ? write(path, JSON.parse(options.body)) : read(path))));
    } catch (e) {
      return new Response(JSON.stringify({ detail: e.message }), { status: e.status || 500 });
    }
  };
}
