"""Make a clickable copy of the console from a demo folder, for a static host. Simulated data only.

python -m console.preview.build DEMO_FOLDER OUT_FOLDER
"""

from __future__ import annotations

import itertools
import json
import shutil
import sys
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path
from typing import Any

from fastapi.testclient import TestClient

from console.app import STATIC, _digest, create_console
from console.demo import make_settings
from core.platform import Platform
from core.store import Refused
from optimize import whatif

TASKS = 20  # read for each estimate, to keep the build short
SCREENS = (
    "modelday",
    "overview",
    "waste",
    "models",
    "reliability",
    "releases",
    "holds",
    "audit",
    "whatif",
    "rubrics",
    "today",
    "business",
    "worth",
    "edges",
    "rulebook",
    "connectors",
    "hints",
    "specialists",
    "moves",
    "feeds",
    "changes",
)
# The host page may ask for light or dark, whatever the system setting is.
THEMES = '\n:root[data-theme="light"] { color-scheme: light; }\n:root[data-theme="dark"] { color-scheme: dark; }\n'
KEY = ("drop", "move_changing_text", "fixed_order", "compact_after", "model", "small_steps")


def main(folder: Path, out: Path) -> None:
    settings, _ = make_settings(folder)
    p = Platform(settings)
    if not p.simulated:
        raise SystemExit("this is not a demo; customer data is never put into a preview")
    app = create_console(p, [{"name": "Demo admin", "role": "admin", "token_sha256": _digest("x")}], secure=False)
    http = TestClient(app, headers={"x-console": "1"})
    http.post("/api/login", json={"token": "x"}).raise_for_status()

    def read(path: str) -> Any:
        r = http.get("/api/" + path)
        r.raise_for_status()
        return r.json()

    got = {name: read(name) for name in SCREENS}
    got["reliability"]["outages"] = []
    cases = {d["id"]: read(f"modelday/{d['id']}/cases") for d in got["modelday"]["days"] if d.get("evidence")}
    steps = [s["step"] for s in got["specialists"]["steps"]]
    offers = {"|".join(sorted(c)): http.post("/api/specialists/offers", json={"steps": list(c)}).json()
              for n in range(1, len(steps) + 1) for c in itertools.combinations(steps, n)}  # fmt: skip
    rows: dict[str, dict[str, Any]] = {}
    for only in ("all", "failed", "severe", "failover", "stopped"):
        for r in read(f"traces?only={only}")["rows"][: 25 if only == "all" else 8]:
            rows.setdefault(r["run_id"], {**r, "failover": False, "stopped": False})
            if only in ("failover", "stopped"):
                rows[r["run_id"]][only] = True
    got["traces"] = {"rows": sorted(rows.values(), key=lambda r: r["at"], reverse=True)}

    # Actions that were waiting earlier, waiting once more.
    held = [h for h in got["holds"]["past"] if h["status"] in ("approved", "expired")][:3]
    got["holds"]["past"] = [h for h in got["holds"]["past"] if h not in held]
    got["feeds"]["waiting"] = len(held)
    got["today"] = [x for x in got["today"] if x["screen"] != "review"]
    if held:
        got["today"].insert(0, {"level": "urgent", "title": f"{len(held)} actions waiting for a person", "screen": "review",
                                "detail": "The agent is on hold until someone decides.", "action": "Allow or refuse."})  # fmt: skip
    got["holds"]["waiting"] = [{**h, "status": "pending", "by": None} for h in held]
    revealed = {h["id"]: http.post(f"/api/holds/{h['id']}/reveal", json={}).json()["arguments"] for h in held}
    cited = {t["run_id"] for t in got["rubrics"]["tasks"].values()}
    first = {r["tasks"][got_t]["run_id"] for r in [got["rubrics"]] for x in r["rubrics"] for c in x["criteria"]
             for got_t in c["tasks"][:3] if got_t in r["tasks"]}  # fmt: skip
    wanted = list(rows) + [h["run_id"] for h in held if h["run_id"]] + sorted(cited & first)
    wanted += [t["run_id"] for t in got["hints"]["tasks"] if t["run_id"]]
    traces = {r: read("traces/" + r) for r in dict.fromkeys(wanted)}
    draft = next((r for r in got["rubrics"]["rubrics"] if r["status"] == "draft"), None)
    if draft is None:
        raise SystemExit("draft a rubric in the demo first")
    got["rubrics"]["rubrics"] = [draft]
    got["audit"] = [a for a in got["audit"] if a["who"] != "Demo admin"][:40]

    out.mkdir(parents=True, exist_ok=True)
    record = {"get": got, "traces": traces, "revealed": revealed, "draft": draft, "key": KEY, "offers": offers, "cases": cases,
              "estimates": estimates(folder, [s["step_type"] for s in got["whatif"]["steps"]])}  # fmt: skip
    (out / "recorded.json").write_text(json.dumps(_short(record), ensure_ascii=False, separators=(",", ":")))
    page = (STATIC / "index.html").read_text().replace("/static/", "").replace("Agent console", "Agent console preview")
    about = ("Clickable preview of a console for AI agents, with simulated data. It shows cost savings, what-if analysis "
             "of the context, one page per change from finding to live, own models, failover, held actions, rules and connections.")  # fmt: skip
    page = page.replace("</title>", f'</title>\n  <meta name="claude:search" content="{about}">')
    page = page.replace('<script type="module"', '<script src="mock.js"></script>\n  <script type="module"')
    (out / "index.html").write_text(page)
    shutil.copy(STATIC / "ui.js", out / "ui.js")
    script = (STATIC / "app.js").read_text()
    banner = "Simulated models and made-up tasks. No figure here predicts what a real agent would save."
    assert banner in script
    (out / "app.js").write_text(script.replace(banner, "Preview with simulated data. " + banner[banner.index("No ") :]
                                               + " What you change here is undone when you reload."))  # fmt: skip
    (out / "style.css").write_text((STATIC / "style.css").read_text() + THEMES)
    shutil.copy(Path(__file__).parent / "mock.js", out / "mock.js")
    print({f.name: f.stat().st_size for f in sorted(out.iterdir())})


def _short(x: Any) -> Any:
    if isinstance(x, float):
        return float(f"{x:.6g}")
    if isinstance(x, dict):
        return {k: _short(v) for k, v in x.items()}
    return [_short(v) for v in x] if isinstance(x, list | tuple) else x


def estimates(folder: Path, steps: list[str]) -> dict[str, Any]:
    some = [list(c) for n in range(1, len(steps) + 1) for c in itertools.combinations(sorted(steps), n)]
    where = [(None, []), ("large-model", []), ("large-model-b", []), ("small-model", []), *((None, s) for s in some)]
    grid = [(d, m, o, c, model, small) for d, m, o in itertools.product((False, True), repeat=3)
            for c in (None, 3, 5) for model, small in where]  # fmt: skip
    with ProcessPoolExecutor(4, initializer=_open, initargs=(folder,)) as pool:
        return dict(pool.map(_one, grid, chunksize=8))


_state: dict[str, Any] = {}


def _open(folder: Path) -> None:
    p = Platform(make_settings(folder)[0])
    traces = whatif.sample(p, whatif.default_dataset(p))
    _state.update(p=p, options=whatif.options(p, traces), traces=traces[:TASKS])


def _one(choice: tuple) -> tuple[str, Any]:
    drop, move, order, compact, model, small = choice
    key = "|".join(json.dumps(x, separators=(",", ":")) for x in choice)
    change = whatif.Change(drop_fields={"get_order": ["tracking"]} if drop else {}, move_changing_text=move,
                           fixed_order=order, compact_after=compact, model=model, small_steps=small,
                           small_model="small-model" if small else None)  # fmt: skip
    p = _state["p"]
    try:
        cfg = whatif.to_config(p, change, _state["options"])
    except Refused:
        return key, None
    return key, whatif.estimate(_state["traces"], cfg, p.catalog)


if __name__ == "__main__":
    main(Path(sys.argv[1]), Path(sys.argv[2]))
