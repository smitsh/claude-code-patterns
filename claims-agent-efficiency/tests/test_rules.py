import copy
import json

import pytest
import yaml
from pydantic import ValidationError

from gateway import context, router
from gateway.config import Config, ContextRules, Prices, RoutingRules, load_catalog, load_configs
from gateway.settings import ROOT

RULES = ContextRules(
    section_order=["instructions", "policy"],
    volatile_patterns=["^Current time:"],
    sort_tools=True,
    tool_fields={"get_policy": ["number", "coverage.limit"]},
)
FRONTIER = Prices(input=3, cached=0.3, output=15)


def body(time="10:00", history=()):
    system = (
        f"Current time: {time}\n<policy>\nCurrent time: is when cover starts\n</policy>\n"
        "<instructions>Do it</instructions>\nBe kind."
    )
    tools = [{"type": "function", "function": {"name": n, "parameters": {}}} for n in ("zeta", "alpha")]
    return {"model": "m", "tools": tools, "messages": [{"role": "system", "content": system}, *history]}


def tool_turn(content, call_id="c1", name="get_policy"):
    call = {"id": call_id, "type": "function", "function": {"name": name, "arguments": "{}"}}
    return [
        {"role": "assistant", "tool_calls": [call]},
        {"role": "tool", "tool_call_id": call_id, "content": content},
    ]


def test_stable_prefix_is_identical_across_calls_and_loses_nothing():
    user = [{"role": "user", "content": "hi"}]
    original = body("10:00", user)
    before = copy.deepcopy(original)
    a, b = context.stabilise(original, RULES), context.stabilise(body("10:07", user), RULES)
    assert original == before
    assert a["messages"][0] == b["messages"][0]
    assert a["messages"][0]["content"].startswith("<instructions>Do it</instructions>\n\n<policy>")
    assert "is when cover starts" in a["messages"][0]["content"]  # policy wording is never moved
    assert "Be kind." in a["messages"][0]["content"]
    assert len(a["messages"]) == 2 and "Current time: 10:00" in a["messages"][-1]["content"]
    assert [t["function"]["name"] for t in a["tools"]] == ["alpha", "zeta"]


def test_volatile_text_gets_its_own_message_after_a_tool_result():
    out = context.stabilise(body(history=tool_turn("{}")), RULES)
    assert out["messages"][-1]["role"] == "user" and "10:00" in out["messages"][-1]["content"]


def test_trim_keeps_listed_fields_and_the_original():
    kept = []
    full = json.dumps({"number": 7, "coverage": {"limit": 5, "x": 1}, "audit": "z" * 500})
    out = context.trim_tools(tool_turn(full), RULES, lambda o: kept.append(o) or "ref1")
    cut = json.loads(out[1]["content"])
    assert cut == {"number": 7, "coverage": {"limit": 5}, "_trimmed": {"ref": "ref1", "omitted": ["audit"]}}
    assert kept == [full]


@pytest.mark.parametrize("content", ["not json", "[1, 2]", '{"error": "policy system is down, try later"}'])
def test_trim_leaves_unexpected_output_alone(content):
    turn = tool_turn(content)
    assert context.trim_tools(turn, RULES, lambda o: "r") == turn


def test_compaction_only_when_it_pays():
    # Warm cache: rereading 5,000 tokens at full price costs more than a few cheaper reads save.
    assert not context.compaction_pays(3000, 5000, 1000, warm_tokens=9000, calls_left=5, prices=FRONTIER)
    assert context.compaction_pays(3000, 5000, 1000, warm_tokens=9000, calls_left=40, prices=FRONTIER)
    # Cold cache, as when the claim moves to another model: there is nothing to lose.
    assert context.compaction_pays(3000, 5000, 1000, warm_tokens=0, calls_left=1, prices=FRONTIER)


ROUTING = RoutingRules.model_validate({
    "small_model": "small",
    "subtasks": {"gather": ["lookup", "extract"], "decide": ["recommend"]},
    "small_subtasks": ["gather"],
    "validators": {"extract.policy": {
        "required": ["limit"], "conflicts": [{"field": "limit", "tool": "get_policy", "path": "coverage.limit"}]}},
})  # fmt: skip


def test_routes_by_subtask():
    pick = router.pick_model
    assert pick("extract.policy", ROUTING, [], "big") == "small"
    assert pick("recommend", ROUTING, [], "big") == "big"
    assert pick("something_new", ROUTING, [], "big") == "big"
    assert pick("extractor", ROUTING, [], "big") == "big"
    assert pick("extract.policy", ROUTING, ["gather"], "big") == "big"  # stays escalated


def answer(content=None, finish="stop", calls=None):
    message = {"role": "assistant", "content": content, "tool_calls": calls}
    return {"choices": [{"message": message, "finish_reason": finish}]}


@pytest.mark.parametrize("reply,reason", [
    (answer('{"limit": 5}'), None),
    (answer('```json\n{"limit": 5}\n```'), None),
    (answer('{"limit": 6}'), "conflicting_facts"),
    (answer("{}"), "missing_fields"),
    (answer("the limit is 5"), "schema_failure"),
    (answer('{"limit": 5}', "length"), "schema_failure"),
    (answer(calls=[{"function": {"name": "alpha", "arguments": "{oops"}}]), "schema_failure"),
    (answer(calls=[{"function": {"name": "made_up", "arguments": "{}"}}]), "schema_failure"),
])  # fmt: skip
def test_doubt(reply, reason):
    request = body(history=tool_turn('{"coverage": {"limit": 5}}'))
    got = router.doubt("extract.policy", request, reply, ROUTING)
    assert (got or "None").split(":")[0] == str(reason)


def test_recommendation_cannot_be_routed_away():
    with pytest.raises(ValidationError, match="must stay on the frontier"):
        RoutingRules(small_model="s", subtasks={"all": ["recommend"]}, small_subtasks=["all"])


def test_shipped_configs_load_and_unapproved_models_are_refused():
    catalog = load_catalog(ROOT / "configs")
    assert set(load_configs(ROOT / "configs", catalog)) == {"baseline", "context-v1", "routing-v1"}
    small = catalog.models["small-open-model"].model_copy(update={"approved_for_claims_data": False})
    unapproved = catalog.model_copy(update={"models": {**catalog.models, "small-open-model": small}})
    with pytest.raises(ValueError, match="not approved"):
        load_configs(ROOT / "configs", unapproved)


def test_context_rules_are_the_same_in_both_variants():
    """Otherwise comparing them would not isolate the effect of routing."""
    a, b = (yaml.safe_load((ROOT / f"configs/versions/{v}.yaml").read_text()) for v in ("context-v1", "routing-v1"))
    assert Config.model_validate(a).context == Config.model_validate(b).context
