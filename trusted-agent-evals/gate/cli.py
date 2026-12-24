"""agenteval: the command line."""

from __future__ import annotations

import argparse
import getpass
import json
import os
import random
import sys
import time
from pathlib import Path
from typing import Any

import sqlalchemy as sa
import yaml

from core.config import dump_config, load_config
from core.platform import Platform, Settings
from core.store import Refused, now, registry, report, task

POLICIES = Path(__file__).parent.parent / "policies"


def save_report(p: Platform, record: dict[str, Any]) -> None:
    p.store.write(
        report.delete().where(report.c.domain == p.adapter.name),
        report.insert().values(domain=p.adapter.name, at=now(), record=record),
    )


def cmd_import(p: Platform, a) -> None:
    from replay.capture import import_tasks, read_jsonl

    print(f"{import_tasks(p.store, p.adapter, read_jsonl(a.traces), a.traces)} tasks imported")


def cmd_outcomes(p: Platform, a) -> None:
    from replay.capture import add_outcomes, read_jsonl

    print(json.dumps(add_outcomes(p.store, p.adapter, read_jsonl(a.file), a.file)))


def cmd_dataset(p: Platform, a) -> None:
    from gate.gate import freeze
    from replay.capture import promote

    promote(p.store, p.adapter, a.idle)
    print(json.dumps(freeze(p.store, a.name, p.adapter.name, a.kind, a.limit)))


def _config(p: Platform, name: str):
    return load_config(Path(name), p.catalog) if name.endswith((".yaml", ".yml")) else p.store.get_config(name)


def cmd_run(p: Platform, a) -> None:
    from gateway.tracker import PLAIN
    from replay.evaluate import evaluate

    p.store.add_config(PLAIN)
    print(evaluate(p, a.dataset, _config(p, a.config), a.repeats, a.processes, a.force))


def cmd_worker(p: Platform, a) -> None:
    from connectors import sync as connectors
    from optimize import autofix, moves, ops, specialist
    from optimize.modelday import check
    from replay.evaluate import work

    if a.run:  # a helper for one evaluation, and nothing else
        work(p, a.run)
        return
    looked = -1e9
    while True:
        if p.settings.model_day_budget > 0 and not a.once:
            check(p)
        if time.monotonic() - looked > 600:
            looked = time.monotonic()
            connectors.sync_all(p)
            ops.watch(p)
        specialist.advance(p, 1)
        moves.advance(p, 1)
        if not a.once:
            autofix.look(p)
        p.refresh_judge()  # a rubric may have been approved in the console since
        work(p, a.run)
        if a.once:
            return
        time.sleep(2)


def cmd_model_day(p: Platform, a) -> None:
    from optimize import modelday

    if a.model:
        ids = [modelday.start(p, a.model, "asked", a.processes)]
    else:
        ids = modelday.check(p, a.processes)
        if not ids:
            print("no new model and no changed price since the last look")
    for d in modelday.listing(p):
        if d["day_id"] in ids:
            print(f"{d['model']}: {d['record'].get('verdict', d['status'])}. {d['record'].get('why', '')}")


def cmd_connect(p: Platform, a) -> None:
    import yaml

    from connectors import sync
    from connectors.catalog import SPECS

    if a.sub == "types":
        for s in SPECS.values():
            print(
                f"{s.name:13} {s.group:26} {', '.join(s.gives):18} needs {', '.join((*s.settings, *s.free, *s.secrets))}"
            )
        print(
            f"{'sql':13} {'Data and BI':26} {'outcomes, signals':18} needs query, and url with the database's address"
        )
    elif a.sub in ("add", "test"):
        c = sync.Connection.model_validate(yaml.safe_load(Path(a.file).read_text()))
        if a.sub == "add":
            sync.save(p, c, a.by)
        else:
            r = sync.preview(p, c)
            print(
                f"{r['rows']} rows, {r['matched']} belong to a known task. Values: {', '.join(r['values']) or 'none'}"
            )
            print("\n".join(f"  {k}: {v}" for k, v in r["fields"].items()))
    elif a.sub == "sync":
        for x in sync.listing(p):
            if x["connection"]["use"] != "documents":
                state = sync.sync(p, x["connection"]["name"])
                print(f"{x['connection']['name']}: {state['error'] or state['counts']}")


def cmd_customer(a) -> None:
    from gate.customers import create

    folder = create(a.name, Path(a.root), a.domain, a.gateway_port, a.console_port)
    print(f"{folder} holds everything for {a.name}. Edit catalog.yaml, add people to users.yaml, then:")
    print(f"docker compose -f {folder / 'compose.yaml'} up -d")


def cmd_move(p: Platform, a) -> None:
    """agenteval leave PROVIDER-OR-MODEL --to MODEL, and agenteval accept MODEL."""
    from optimize import moves

    by = getpass.getuser()
    id_ = moves.ask_leave(p, a.leaving, a.to, by) if a.cmd_is == "leave" else moves.ask_accept(p, a.model, by)
    moves.advance(p, a.processes)
    d = next(x for x in moves.listing(p) if x["id"] == id_)
    print(f"{d['verdict'].upper() if d.get('verdict') else 'STOPPED'}: {d['why']}")
    for x in d.get("checks", []):
        print(f"  {'pass' if x['passed'] else 'FAIL'}  {x['name']}: {x['detail']}")
    if d.get("evidence"):
        print(f"evidence: decision {d['evidence']}")


def cmd_worth(p: Platform, a) -> None:
    from optimize.worth import ledger

    r = ledger(p)
    print(f"saved on models in {r['window_days']} days: ${r['saved']:,.2f}")
    for k, v in r["costs"].items():
        print(f"  less {k}: ${v:,.2f}")
    print(f"net: ${r['net']:,.2f}")
    if r["payback_days"] is not None:
        print(
            f"at {r['cases_per_month']:,.0f} cases a month, what was spent once is earned back in {r['payback_days']:,.0f} days"
        )


def cmd_specialist(p: Platform, a) -> None:
    from optimize import specialist

    if a.sub == "steps":
        for s in specialist.steps(p):
            like = f"{s['alike']:.0%} {s['usual']}" if s["alike"] is not None else ""
            print(
                f"{s['step']:28} {s['calls_per_day']:8,.0f}/day  ${s['cost_per_month']:8,.2f}/month  {s['examples']:6} examples  {like}"
            )
    elif a.sub == "export":
        rows, used = specialist.examples(p, a.step)
        for name, data in zip(("training", "validation"), specialist.as_files(p, rows), strict=True):
            Path(a.out, f"{name}.jsonl").write_bytes(data)
        print(f"{len(rows)} examples from {len(used)} tasks with a verified good outcome")
    elif a.sub == "train":
        print(specialist.create(p, a.name, a.step, a.cloud, a.base, a.by, a.agreed, a.anyway))
    elif a.sub == "register":
        specialist.register(p, a.id, a.served_as)
        print("registered; the worker tests it next")
    else:
        for x in specialist.listing(p):
            print(f"{x['id']}  {x['name']:20} {x['status']:9} {x['verdict'] or ''}  {x['why'] or ''}")


def cmd_today(p: Platform, a) -> None:
    from optimize import ops

    ops.watch(p)
    for x in ops.today(p) or [{"level": "", "title": "Nothing needs you right now", "detail": "", "action": ""}]:
        print(f"{x['level']:7} {x['title']}. {x['detail']} {x['action']}")


def cmd_evidence(p: Platform, a) -> None:
    from console import evidence

    if a.check:
        problems = evidence.check(p, Path(a.check).read_bytes())
        if problems:
            raise Refused("; ".join(problems))
        print("unchanged since it was made")
    else:
        Path(a.out).write_bytes(evidence.build(p, a.days, a.by))
        print(a.out)


def cmd_edges(p: Platform, a) -> None:
    from optimize import edges

    if a.sub == "invent":
        print(f"{edges.invent(p, a.by)} new cases wait for a person to confirm the right answer")
    elif a.sub == "test":
        r = edges.test(p, a.config, a.processes)
        print(f"{r['config']}: {r['right']} of {r['cases']} right")
    else:
        for e in edges.listing(p):
            print(
                f"{e['task_id'][:8]}  {e['status']:9}  {e['what']}  proposed: {e['proposed']}  decided: {e['decided']}"
            )


def cmd_rulebook(p: Platform, a) -> None:
    from graders import rulebook

    if a.sub == "draft":
        print(rulebook.draft(p, a.model, Path(a.policy).read_text(), a.owner, a.by))
    elif a.sub == "approve":
        rulebook.approve(p, a.id, a.by)
    else:
        book = rulebook.get(p, a.id)
        past = rulebook.backtest(p, book["rules"])
        for r in book["rules"]:
            s = past["rules"][r.id]
            how = (
                f"exact; applied {s['applies']}x, {s['against']} decided otherwise" if r.exact else f"judge ({r.note})"
            )
            print(f"{r.id}  {r.text}\n    {how}; owner: {r.owner or 'none'}")


def cmd_gate(p: Platform, a) -> int:
    from gate.gate import decide, load_policy
    from gate.report import as_text

    r = decide(p.store, a.baseline, a.candidate, load_policy(Path(a.policy)))
    if a.json:
        Path(a.json).write_text(json.dumps(r, indent=2, default=str))
    print(as_text(r))
    return 0 if r["result"] == "ship" else 1


def cmd_waste(p: Platform, a) -> None:
    from gate.report import waste_text
    from optimize.waste import analyse, traces_for

    found = analyse(traces_for(p.store, a.dataset), p.catalog, p.adapter)
    if not found["tasks"]:
        raise Refused("no trace of the agent as it is; run `agenteval run --config as-is` on this dataset first")
    save_report(p, found)
    print(json.dumps(found, indent=2) if a.json else waste_text(found))


def cmd_suggest(p: Platform, a) -> None:
    from gate.gate import load_policy
    from gateway.tracker import PLAIN
    from optimize.suggest import suggest, try_out
    from optimize.waste import analyse, traces_for
    from replay.evaluate import evaluate

    found = analyse(traces_for(p.store, a.dataset), p.catalog, p.adapter)
    if not found["tasks"]:
        raise Refused("no trace of the agent as it is; run `agenteval run --config as-is` on this dataset first")
    save_report(p, found)
    configs, advice = suggest(found, p.catalog, p.adapter, a.prefix)
    out = Path(a.out)
    out.mkdir(parents=True, exist_ok=True)
    for cfg in configs:
        dump_config(cfg, out / f"{cfg.config_id}.yaml")
        print(f"{cfg.config_id}: {cfg.description}")
    for line in advice:
        print("by hand: " + line)
    if not a.test or not configs:
        return
    if p.store.get_dataset(a.dataset)["kind"] != "dev":
        raise Refused("suggestions are tried out on a development set; keep the test set for the final decision")

    def run_one(cfg):
        return evaluate(p, a.dataset, cfg, a.repeats, a.processes)

    base = run_one(PLAIN)
    done = try_out(p.store, configs, base, load_policy(Path(a.policy)), a.prefix, run_one)
    for name, r in done["tried"].items():
        cut = r["cost"]["cut"]
        why = "" if r["result"] == "ship" else "  " + "; ".join(k for k, c in r["checks"].items() if not c["passed"])
        print(f"{'kept' if r['result'] == 'ship' else 'dropped'}  {name}  cost cut "
              f"{'n/a' if cut is None else f'{cut:.1%}'}{why}")  # fmt: skip
    if done["best"]:
        dump_config(done["best"], out / f"{done['best'].config_id}.yaml")
        print(f"best: {out / done['best'].config_id}.yaml. Now run it once on a frozen test set.")


def cmd_approve(p: Platform, a) -> None:
    from gate import rollout
    from gate.gate import approve

    if a.at_once:
        print(f"{approve(p.store, a.decision, a.by)} is live for new tasks")
    else:
        r = rollout.start(p.store, a.decision, a.by, rollout.load(p.settings.rollout_policy))
        print(f"{r['config_id']} now gets {r['share']:.0%} of new tasks; the running gateway takes it from there")


def cmd_rollback(p: Platform, a) -> None:
    from gate.gate import rollback

    print(f"new tasks now use {rollback(p.store) or 'the agent as it is'}")


def cmd_passthrough(p: Platform, a) -> None:
    p.store.write(registry.update().values(passthrough=a.state == "on"))
    print(f"passthrough is {a.state}: requests are {'not ' if a.state == 'on' else ''}optimized; guards still apply")


def cmd_judge(p: Platform, a) -> int:
    from replay.capture import read_jsonl

    judges = [g for g in p.adapter.graders() if g.name == "judge"]
    if not judges:
        raise Refused("set JUDGE_MODEL, and approve a rubric or set JUDGE_RUBRIC")
    r = judges[0].calibrate(list(read_jsonl(a.labels)))
    print(json.dumps(r, indent=2))
    return 0 if r["accepted"] else 1


def cmd_rubric(p: Platform, a) -> None:
    from graders import rubric

    if a.sub == "draft":
        a.id = rubric.draft(p, a.model, a.by, a.limit)
    elif a.sub == "edit":
        rules = yaml.safe_load(Path(a.file).read_text())
        rubric.edit(p, a.id, [rubric.Criterion.model_validate(c) for c in rules], a.by)
    elif a.sub == "approve":
        rubric.approve(p, a.id, a.by)
    elif a.sub == "labels":
        rows = rubric.label_sheet(p, a.id, a.limit)
        Path(a.out).write_text("".join(json.dumps(r) + "\n" for r in rows))
        print(f"{len(rows)} answers written to {a.out}, for two experts to label. It holds redacted customer data.")
        return
    r = rubric.get(p, a.id)
    print(f"# {a.id}: {r['status']}, from {len(r['read_tasks'])} past tasks, {r['corrected']} with a correction")
    print(yaml.safe_dump(r["criteria"], sort_keys=False, allow_unicode=True))
    for q in r["questions"]:
        print(f"# open question: {q}")


def cmd_sample(p: Platform, a) -> None:
    """Print stored, redacted records so that a person can look for personal data that slipped through."""
    rows = p.store.rows(sa.select(task.c.task_id).where(task.c.domain == p.adapter.name, task.c.has_input))
    for r in random.sample(rows, min(a.n, len(rows))):
        print(json.dumps({"task_id": r["task_id"], **p.store.get_record(r["task_id"])}))


def cmd_purge(p: Platform, a) -> None:
    print(f"{p.store.purge_expired()} expired tasks deleted")


def cmd_otel(p: Platform, a) -> None:
    from gateway.otel import export

    print(f"{export(p.store, a.endpoint, a.minutes)} spans sent")


def gateway_app():
    """One of several gateway processes, set up from the environment."""
    from gateway import keeper

    p = Platform(Settings.from_env())
    app, engine, *_ = p.gateway()
    keeper.start(p, engine)
    return app


def cmd_serve(p: Platform, a) -> None:
    import uvicorn

    from gateway import keeper

    if a.what == "gateway" and a.processes > 1:
        # Each process gets its share of the providers' limits.
        os.environ["GATEWAY_REPLICAS"] = str(p.settings.gateway_replicas * a.processes)
        uvicorn.run(
            "gate.cli:gateway_app", factory=True, workers=a.processes, host=a.host, port=a.port, log_level="warning"
        )
        return
    if a.what == "gateway":
        app, engine, *_ = p.gateway()
        keeper.start(p, engine)
    else:
        from console.app import create_console, load_users
        from console.sso import Sso

        sso = Sso.load(p.settings.oidc_config)
        users = load_users(p.settings.console_users) if p.settings.console_users or not sso else []
        app = create_console(p, users, secure=not a.insecure_cookie, sso=sso)
    uvicorn.run(app, host=a.host, port=a.port, log_level="warning")


def cmd_user(a) -> None:
    from console.app import new_user

    print(new_user(a.name, a.role))


def cmd_demo(a) -> None:
    from console.demo import main

    main(Path(a.folder), a.port, a.processes, a.quick, a.domain)


def parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(prog="agenteval", description=__doc__)
    sub = ap.add_subparsers(dest="cmd", required=True)

    def add(name: str, fn, text: str, *args, standalone: bool = False) -> None:
        sp = sub.add_parser(name, help=text, description=text)
        for flags, kw in args:
            sp.add_argument(*flags, **kw)
        sp.set_defaults(fn=fn, standalone=standalone)

    def arg(*flags: str, **kw: Any):
        return flags, kw

    jobs = arg("--processes", "-j", type=int, default=1)
    add("demo", cmd_demo, "Fill a folder with simulated data and open the console",
        arg("--folder", default="demo-data"), arg("--port", type=int, default=8700), arg("-j", "--processes", type=int, default=4),
        arg("--domain", default="demo", choices=["demo", "lending", "prior_auth", "it_support"],
            help="which simulated industry; demo is refunds"),
        arg("--quick", action="store_true", help="a tenth of the tasks; the gate will ask for more"), standalone=True)  # fmt: skip
    add("serve", cmd_serve, "Run the gateway or the console", arg("what", choices=["gateway", "console"]),
        arg("--host", default="127.0.0.1"), arg("--port", type=int, default=8000),
        arg("--processes", type=int, default=1, help="gateway processes on this machine; needs Postgres"),
        arg("--insecure-cookie", action="store_true", help="allow sign-in over plain HTTP, for a laptop only"))  # fmt: skip
    add("customer", cmd_customer, "Write a separate deployment for one more customer", arg("name"), arg("--root", default="customers"),
        arg("--domain", required=True), arg("--gateway-port", type=int, required=True),
        arg("--console-port", type=int, required=True), standalone=True)  # fmt: skip
    add("user", cmd_user, "Make a console sign-in token", arg("name"), arg("role"), standalone=True)
    add("import", cmd_import, "Load exported traces (JSONL)", arg("traces"))
    add("outcomes", cmd_outcomes, "Load verified outcomes (JSONL)", arg("file"))
    sp = sub.add_parser("dataset", help="Freeze a set of past tasks").add_subparsers(dest="sub", required=True)
    fz = sp.add_parser("freeze")
    fz.add_argument("name")
    fz.add_argument("--kind", choices=["dev", "test"], default="dev")
    fz.add_argument("--limit", type=int)
    fz.add_argument("--idle", type=float, default=600, help="seconds of silence after which a live task has ended")
    fz.set_defaults(fn=cmd_dataset, standalone=False)
    add("run", cmd_run, "Replay a dataset with a config and print the run id", arg("--dataset", required=True),
        arg("--config", required=True, help="as-is, a config id, or a YAML file"),
        arg("--repeats", type=int, default=3), jobs, arg("--force", action="store_true"))  # fmt: skip
    add("model-day", cmd_model_day, "Test what is new in the catalog on past work", arg("--model"), jobs)
    add("worker", cmd_worker, "Work through queued replays", arg("--run"), arg("--once", action="store_true"))
    add("gate", cmd_gate, "Compare two runs; exits with 1 when the change is blocked", arg("--baseline", required=True),
        arg("--candidate", required=True), arg("--policy", default=str(POLICIES / "default.yaml")), arg("--json"))  # fmt: skip
    add(
        "waste",
        cmd_waste,
        "Show where the money goes",
        arg("--dataset", required=True),
        arg("--json", action="store_true"),
    )
    add("suggest", cmd_suggest, "Write fixes as configs, and try them out with --test", arg("--dataset", required=True),
        arg("--out", default="suggested"), arg("--prefix", default="fix"), arg("--test", action="store_true"),
        arg("--repeats", type=int, default=3), jobs, arg("--policy", default=str(POLICIES / "dev.yaml")))  # fmt: skip
    add(
        "approve",
        cmd_approve,
        "Make a passing change live",
        arg("decision"),
        arg("--by", required=True),
        arg("--at-once", action="store_true", help="skip the gradual rollout"),
    )
    add("rollback", cmd_rollback, "Go back to the previous live config")
    add("passthrough", cmd_passthrough, "Stop or resume optimizing at once", arg("state", choices=["on", "off"]))
    add("calibrate-judge", cmd_judge, "Compare the AI judge with expert labels", arg("labels"))
    sp = sub.add_parser("rubric", help="Draft a grading rubric from past work").add_subparsers(
        dest="sub", required=True
    )
    for name, args in {
        "draft": [arg("--model", required=True), arg("--by", required=True), arg("--limit", type=int, default=40)],
        "show": [arg("id")],
        "edit": [arg("id"), arg("file", help="YAML list of rules, as `show` prints it"), arg("--by", required=True)],
        "approve": [arg("id"), arg("--by", required=True)],
        "labels": [arg("id"), arg("--out", required=True), arg("--limit", type=int, default=150)],
    }.items():
        one = sp.add_parser(name)
        for flags, kw in args:
            one.add_argument(*flags, **kw)
        one.set_defaults(fn=cmd_rubric, standalone=False)
    for group, fn, about, subs in (
        ("rulebook", cmd_rulebook, "Turn a written policy into rules", {
            "draft": [arg("policy", help="text file"), arg("--model", required=True), arg("--owner", default=""),
                      arg("--by", required=True)],
            "show": [arg("id")], "approve": [arg("id"), arg("--by", required=True)]}),
        ("connect", cmd_connect, "Bring in outcomes, hints, traces and policies from other systems", {
            "types": [], "test": [arg("file", help="YAML")], "add": [arg("file"), arg("--by", required=True)], "sync": []}),
        ("specialist", cmd_specialist, "Train a small model of your own for a narrow step", {
            "steps": [], "list": [], "export": [arg("--step", nargs="+", required=True), arg("--out", default=".")],
            "train": [arg("name"), arg("--step", nargs="+", required=True), arg("--cloud", required=True),
                      arg("--base", required=True), arg("--by", required=True),
                      arg("--agreed", action="store_true", help="your company agrees to train on these examples there"),
                      arg("--anyway", action="store_true", help="even if it will not pay for itself soon")],
            "register": [arg("id"), arg("served_as", help="the model's name at the cloud")]}),
        ("edges", cmd_edges, "Invent difficult cases from the rulebook's limits", {
            "invent": [arg("--by", required=True)], "list": [], "test": [arg("--config"), jobs]}),
    ):  # fmt: skip
        sp = sub.add_parser(group, help=about).add_subparsers(dest="sub", required=True)
        for name, args in subs.items():
            one = sp.add_parser(name)
            for flags, kw in args:
                one.add_argument(*flags, **kw)
            one.set_defaults(fn=fn, standalone=False)
    add("today", cmd_today, "Everything that needs a person")
    add("leave", cmd_move, "Test doing without a provider or a model", arg("leaving"), arg("--to", required=True),
        arg("--processes", type=int, default=1), arg("--cmd-is", default="leave", help=argparse.SUPPRESS))  # fmt: skip
    add("accept", cmd_move, "Hold a vendor's agent to the agreed terms on past work", arg("model"),
        arg("--processes", type=int, default=1), arg("--cmd-is", default="accept", help=argparse.SUPPRESS))  # fmt: skip
    add("worth", cmd_worth, "What was saved, less everything spent to get there")
    add(
        "evidence",
        cmd_evidence,
        "Make or check the pack for auditors",
        arg("--out", default="evidence.zip"),
        arg("--days", type=int, default=90),
        arg("--by", default="command line"),
        arg("--check", metavar="FILE"),
    )
    add("sample", cmd_sample, "Print redacted records for a check by hand", arg("-n", type=int, default=100))
    add("purge", cmd_purge, "Delete what is past its retention date")
    add("otel", cmd_otel, "Send recent spans to an OpenTelemetry collector", arg("--endpoint", required=True),
        arg("--minutes", type=float, default=60))  # fmt: skip
    return ap


def main(argv: list[str] | None = None) -> int:
    a = parser().parse_args(argv)
    try:
        if a.standalone:
            return a.fn(a) or 0
        return a.fn(Platform(Settings.from_env()), a) or 0
    except (Refused, ValueError, OSError) as e:
        print(f"agenteval: {e}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
