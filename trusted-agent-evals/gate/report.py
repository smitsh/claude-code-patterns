"""The gate's verdict as text, for a terminal or a build log."""

from __future__ import annotations

from typing import Any


def as_text(r: dict[str, Any]) -> str:
    c, s = r["cost"], r["success"]
    arms = r["versions"]["configs"]
    lines = [
        f"{r['result'].upper()}  {arms['candidate']['id']} against {arms['baseline']['id']} on "
        f"{r['versions']['dataset']['name']} ({s['tasks']} tasks)",
        "",
        *(f"  {'pass' if x['passed'] else 'FAIL'}  {name}: {x['detail']}" for name, x in r["checks"].items()),
        "",
        f"  success  {s['baseline']:.1%} -> {s['candidate']:.1%}",
    ]
    if c["cut"] is not None:
        lo, hi = c["interval_95"] or (None, None)
        span = f" (95% interval {lo:.1%} to {hi:.1%})" if lo is not None else ""
        lines.append(
            f"  cost per successful task  ${c['baseline']:.4f} -> ${c['candidate']:.4f}, {c['cut']:.1%} lower{span}"
        )
    if r["severe"]["new_tasks"]:
        shown = ", ".join(f"{t['task_id']} ({', '.join(t['kinds'])})" for t in r["severe"]["new_tasks"][:10])
        lines.append(f"  new severe errors in {len(r['severe']['new_tasks'])} tasks: {shown}")
    if r["regressions"]:
        lines.append(f"  worse on {len(r['regressions'])} tasks, better on {len(r['improvements'])}")
    if r.get("decision_id"):
        lines += ["", f"  decision {r['decision_id']}"]
    return "\n".join(lines)


def waste_text(w: dict[str, Any]) -> str:
    m = w["cache_misses"]
    hit = "unknown" if w["cache_hit"] is None else f"{w['cache_hit']:.0%}"
    lines = [
        f"{w['tasks']} tasks, ${w['cost_per_task']:.4f} per task, {w['calls_per_task']:.0f} calls, cache hit {hit}",
        "", f"Reusable text paid for again: {m['share_of_input']:.0%} of input{' (flagged)' if m['flagged'] else ''}",
        *(f"  {c['cause']}: ${c['cost_per_task']:.4f} per task{' (inferred)' if c['inferred'] else ''}" for c in m["causes"]),
        "", "Large tool results", *(
            f"  {x['tool']}: up to {x['largest_tokens']} tokens, ${x['cost_per_task']:.4f} per task; "
            f"bulky fields: {', '.join(x['drop']) or 'none'}" for x in w["large_results"]),
        "", "Old tool results sent again and again", *(
            f"  {x['tool']}: {x['resends']} resends, ${x['cost_per_task']:.4f} per task" for x in w["stale_history"]),
        "", "Steps", *(
            f"  {x['step_type']} on {x['model']}: ${x['cost_per_task']:.4f} per task ({x['share']:.0%})"
            f"{'  <- a cheaper model may do' if x['expensive_routine'] else ''}" for x in w["steps"]),
    ]  # fmt: skip
    return "\n".join(lines)
