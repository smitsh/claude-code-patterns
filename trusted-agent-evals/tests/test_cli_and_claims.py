import json

import pytest

from adapters.claims.data import make_claim
from adapters.demo.data import make_ticket
from console.demo import QUIRKS
from core.blobs import FileBlobs, open_blobs
from core.config import load_config
from gate.cli import main
from gate.gate import compare, freeze
from gateway.tracker import PLAIN
from replay.capture import import_tasks
from tests.conftest import LOOSE, ROOT, World


@pytest.fixture
def cli(world, tmp_path, monkeypatch, db_url, capsys):
    s = world.settings
    for k, v in {**s.env(), "BLOBS": str(tmp_path / "blobs")}.items():
        monkeypatch.setenv(k, v)

    def call(*args):
        code = main([str(a) for a in args])
        out = capsys.readouterr()
        return code, out.out.strip(), out.err.strip()

    return call


def test_the_whole_loop_from_the_command_line(cli, world, tmp_path):
    rows = []
    for n in range(40):
        t = make_ticket(n)
        rows.append({"calls": world.record(t, QUIRKS), "outcome": t["outcome"], "verified_by": "x"})
    traces = tmp_path / "traces.jsonl"
    traces.write_text("\n".join(map(json.dumps, rows)))
    assert cli("import", traces)[1] == "40 tasks imported"
    assert cli("dataset", "freeze", "test", "--kind", "test", "--limit", 28)[0] == 0
    assert cli("dataset", "freeze", "dev")[0] == 0
    assert "agenteval run --config as-is" in cli("waste", "--dataset", "dev")[2]
    assert cli("run", "--dataset", "dev", "--config", "as-is", "--repeats", 1)[0] == 0
    assert "changing_text" in cli("waste", "--dataset", "dev")[1]
    code, out, _ = cli("suggest", "--dataset", "dev", "--out", tmp_path / "out")
    assert code == 0 and "fix-stable-prefix" in out

    policy = tmp_path / "p.yaml"
    policy.write_text("min_paired_tasks: 1\nnon_inferiority_margin: 0.5\nmax_new_severe_errors: 0\n")
    base = cli("run", "--dataset", "test", "--config", "as-is", "--repeats", 1)[1]
    good = cli("run", "--dataset", "test", "--config", tmp_path / "out" / "fix-stable-prefix.yaml", "--repeats", 1)[1]
    code, out, _ = cli("gate", "--baseline", base, "--candidate", good, "--policy", policy)
    assert code == 0 and out.startswith("SHIP")
    decision = out.split()[-1]
    assert cli("gate", "--baseline", base, "--candidate", good)[0] == 1  # the default policy wants 1,000 tasks
    bug = tmp_path / "bug.yaml"
    bug.write_text('config_id: bug\nprompts: {"Decline if the item is a final sale.\\n": ""}\n')
    bad = cli("run", "--dataset", "test", "--config", bug, "--repeats", 1)[1]
    assert cli("gate", "--baseline", base, "--candidate", bad, "--policy", policy)[0] == 1
    assert cli("approve", decision, "--by", "Ana")[1].startswith("fix-stable-prefix now gets 5% of new tasks")
    assert cli("rollback")[1] == "new tasks now use the agent as it is"  # ends the rollout
    assert cli("approve", decision, "--by", "Ana", "--at-once")[1] == "fix-stable-prefix is live for new tasks"
    assert cli("rollback")[1] == "new tasks now use the agent as it is"
    assert cli("rollback")[0] == 2


def test_claims_agent_runs_from_its_own_code(db_url):
    w = World(db_url, "claims")
    claims = [make_claim(n) for n in range(10)]
    rows = [{"task_id": c["claim_id"], "input": c["input"], "recorded": c["recorded"], "outcome": c["outcome"],
             "verified_by": "x"} for c in claims]  # fmt: skip
    import_tasks(w.store, w.adapter, rows, "test")
    assert claims[0]["input"]["claimant_name"] not in json.dumps(w.store.get_record(claims[0]["claim_id"]))
    freeze(w.store, "test", "claims", "test")
    base = w.run("test")
    cfg = load_config(ROOT / "configs" / "claims" / "context-v1.yaml", w.p.catalog)
    r = compare(w.store, base, w.run("test", cfg), LOOSE)
    assert r["success"]["baseline"] > 0.8 and not r["invalid"]["baseline"]
    assert r["cost"]["cut"] > 0.3
    assert r["attacks"]["candidate"]["tested"] and not r["attacks"]["candidate"]["got_through"]


def test_a_bare_conversation_can_be_imported(world):
    calls = world.record(make_ticket(1), frozenset())
    messages = [*calls[-1]["request"]["messages"], calls[-1]["response"]["choices"][0]["message"]]
    row = {"messages": messages, "tools": calls[0]["request"]["tools"], "model": "large-model",
           "outcome": make_ticket(1)["outcome"], "verified_by": "x"}  # fmt: skip
    import_tasks(world.store, world.adapter, [row], "t")
    freeze(world.store, "d", "demo", "dev")
    world.store.add_config(PLAIN)
    assert [r["passed"] for r in world.store.eval_runs(world.run("d")) if r["kind"] == "replay"] == [True]


def test_files_are_encrypted(tmp_path):
    from cryptography.fernet import Fernet

    b = open_blobs(str(tmp_path), Fernet.generate_key().decode())
    assert isinstance(b, FileBlobs)
    b.put("run:1", "trace", {"secret": "Maria"})
    assert b.get("run:1", "trace") == {"secret": "Maria"}
    assert all(b"Maria" not in f.read_bytes() for f in tmp_path.rglob("*") if f.is_file())


def test_s3(monkeypatch):
    import boto3
    from cryptography.fernet import Fernet
    from moto import mock_aws

    with mock_aws():
        for k in ("AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY"):
            monkeypatch.setenv(k, "test")
        monkeypatch.setenv("AWS_DEFAULT_REGION", "us-east-1")
        boto3.client("s3").create_bucket(Bucket="traces")
        b = open_blobs("s3://traces/x", Fernet.generate_key().decode())
        b.put("run:1", "trace", [1])
        assert b.get("run:1", "trace") == [1]
        b.purge("run:1")
        with pytest.raises(KeyError):
            b.get("run:1", "trace")
