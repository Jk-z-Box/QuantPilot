import json
import time
from collections import Counter

import pytest
from pydantic import ValidationError
from test_logic import mock_review
from test_review_patches import answer, prepare_forward, suggestion

from quantpilot.v2 import ai_client, backtest
from quantpilot.v2.ai_errors import AIError
from quantpilot.v2.logic import LogicEngine, Parameters, ReviewSettings, parse_assessment


def responses(monkeypatch, *options):
    calls = []

    def reply(prefs, vault, payload):
        calls.append(payload)
        choice = options[len(calls) - 1]
        if isinstance(choice, Exception):
            raise choice
        return {
            "status": "completed",
            "output": [{"type": "message", "content": [{"type": "output_text", "text": choice}]}],
        }

    monkeypatch.setattr(ai_client, "response", reply)
    return calls


def test_pending_does_not_block_new_round_or_promotion(workspace, monkeypatch):
    old = prepare_forward(workspace, monkeypatch)
    assert workspace.logic.state()["forward"]["collected"] == 0
    first = answer(suggestion(("weight_macd", 12)), suggestion(("volume_multiplier", 1.01)))
    second = answer(suggestion(("volume_multiplier", 1.25)))
    calls = responses(monkeypatch, first, second)
    result = workspace.logic.review()
    assert len(calls) == 2 and "return empty candidates. The new" not in calls[0]["instructions"]
    feedback = json.loads(calls[1]["input"])["screening_feedback"]
    assert len(feedback) == 1 and feedback[0]["outcomes_changed"] == 0
    assert "final_validation" not in calls[1]["input"]
    assert result["action"] == "optimized" and result["rounds"][1]["passed"] == 1
    assert len(result["candidates"]) == 2 and result["candidates"][-1]["selected"]
    assert result["changes"] == {"volume_multiplier": {"before": 1.0, "after": 1.25}}
    state = workspace.logic.state()
    assert state["forward_queue"] == [] and state["archives"][-1]["version"] == old
    assert state["current"]["parameters"]["weight_macd"] == 9


def test_retry_limit_and_revision_failure_does_not_erase_first_result(workspace, monkeypatch):
    prepare_forward(workspace, monkeypatch)
    engine = workspace.logic
    engine.settings({**engine.state()["settings"], "review_rounds": 3})
    calls = responses(
        monkeypatch,
        answer(suggestion(("volume_multiplier", 1.01))),
        answer(suggestion(("volume_multiplier", 1.02))),
        AIError("timeout"),
    )
    result = engine.review()
    assert len(calls) == 3 and len(result["candidates"]) == 2 and result["revision_error"]
    assert result["action"] == "validation_failed" and engine.state()["forward"]


def test_configured_single_round(workspace, monkeypatch):
    prepare_forward(workspace, monkeypatch)
    w = workspace.logic
    w.settings({**w.state()["settings"], "review_rounds": 1, "forward_trades": 12})
    calls = responses(monkeypatch, answer(suggestion(("volume_multiplier", 1.01))))
    assert w.review()["rounds"][0]["new"] == 1
    assert len(calls) == 1 and LogicEngine(workspace).state()["forward"]["target"] == 12


def test_multiple_observers_persist_and_resample(workspace, monkeypatch):
    prepare_forward(workspace, monkeypatch)
    engine = workspace.logic
    with workspace.store.transaction() as db:
        data = workspace.store.read(db, "v2_logic")
        # Define two separate, already screened entry filters on a single fixed future cohort.
        first = data["forward"]
        first["since"] = time.time() - 1
        extra = json.loads(json.dumps(first))
        extra["candidate"]["parameters"]["weight_macd"] = 9
        extra["candidate"]["parameters"]["volume_multiplier"] = 1.25
        extra["candidate"]["changes"] = {"volume_multiplier": {"before": 1, "after": 1.25}}
        first["others"] = [extra]
        workspace.store.write(db, "v2_logic", data)
        db.execute(
            "UPDATE v2_trade_journal SET opened=?,closed=? WHERE id='0'",
            (time.time() - 0.5, time.time() - 0.2),
        )
    assert [q["collected"] for q in engine.state()["forward_queue"]] == [1, 1]
    engine.settings({**engine.state()["settings"], "forward_trades": 10})
    assert [(q["target"], q["collected"]) for q in LogicEngine(workspace).state()["forward_queue"]] == [
        (10, 0),
        (10, 0),
    ]
    mock_review(monkeypatch, workspace, 85)
    engine.review()
    assert engine.state()["forward_queue"] == []


@pytest.mark.parametrize(
    "opts",
    [
        {"review_rounds": 4},
        {"review_rounds": 0},
        {"forward_trades": 4},
        {"forward_trades": 201},
        {"forward_trades": 5, "validation_min_trades": 6},
    ],
)
def test_settings_guard(opts):
    with pytest.raises(ValidationError):
        ReviewSettings(**opts)


@pytest.mark.parametrize("side", ["long", "short"])
def test_trail_first_partial_take_and_breakeven(side):
    sign = 1 if side == "long" else -1

    def bar(i, up, down, close):
        hi, lo = sorted((100 + sign * up, 100 + sign * down), reverse=True)
        return [300000 * i, 100, hi, lo, 100 + sign * close, 1]

    plan = {
        "entry": 100,
        "stop": 100 - sign * 5,
        "targets": [{"price": 100 + sign * 2, "ratio": 0.5}, {"price": 100 + sign * 8, "ratio": 0.5}],
    }
    rows = [bar(1, 3, -0.2, 2.5), bar(2, 1, -1, -0.2)]
    actions = Counter()
    result = backtest.simulate(
        plan,
        side,
        rows,
        trade={"management": {"trailing_take_profit": {}}},
        parameters=Parameters().model_dump(),
        actions=actions,
    )
    assert actions["target"] == actions["breakeven"] == actions["stop"] == 1 and result > 0
    actions.clear()
    cfg = {
        "trailing_take_profit": {"enabled": True, "activation_pct": 1, "distance_pct": 0.5, "exit_ratio": 1}
    }
    plan["targets"] = []
    rows[1][1] = 100 + sign * 1
    backtest.simulate(
        plan, side, rows, trade={"management": cfg}, parameters=Parameters().model_dump(), actions=actions
    )
    assert actions["trailing"] == 1 and not actions["stop"]


def test_only_attested_adds_and_reductions_with_costs():
    plan = {"entry": 100, "stop": 95, "targets": []}
    rows = [[300000, 100, 105, 99, 104, 10], [600000, 104, 105, 96, 97, 10]]
    p = Parameters(
        price_reduce_enabled=True, reduce_trigger_r=0.5, risk_reduce_ratio=0.5, add_trigger_r=0.5
    ).model_dump()
    t = {
        "management": {"custom_ratios": False},
        "signal": {"min_score": 60},
        "risk_and_sizing": {"qty": 10},
        "events": [],
    }
    actions = Counter()
    backtest.simulate(plan, "long", rows, trade=t, parameters=p, actions=actions)
    assert not actions["add"] and actions["reduce"] == 1
    t["events"] = [
        {
            "at": 420,
            "action": "add",
            "detail": {"sizing": {"qty": 2, "price": 104}, "quote": {"mid": 104}, "score": 80},
        }
    ]
    t["final_position"] = {"adds": 1}
    actions.clear()
    normal = backtest.simulate(plan, "long", rows, trade=t, parameters=p, actions=actions)
    assert actions["add"] == actions["reduce"] == 1
    trimmed = backtest.simulate(plan, "long", rows, trade=t, parameters={**p, "add_default_ratio": 0.1})
    assert trimmed > normal
    t["events"][0]["at"] = 20
    with pytest.raises(ValueError, match="边界"):
        backtest.simulate(plan, "long", rows, trade=t, parameters=p)


@pytest.mark.parametrize(
    "key,v",
    [
        ("add_default_ratio", 0.75),
        ("add_trigger_r", 0.2),
        ("add_score_bonus", 0),
        ("risk_reduce_ratio", 0.2),
        ("breakeven_enabled", False),
    ],
)
def test_dynamic_patches_cannot_increase_risk(key, v):
    _, valid, bad = parse_assessment(answer(suggestion((key, v))), Parameters().model_dump())
    assert not valid and bad == [1]


def test_no_first_idea_gets_bounded_revision_without_prior_results(workspace, monkeypatch):
    prepare_forward(workspace, monkeypatch)
    calls = responses(monkeypatch, answer(), answer(suggestion(("volume_multiplier", 1.25))))
    result = workspace.logic.review()
    assert len(calls) == 2 and result["action"] == "optimized"
    assert "previous patches" in calls[0]["instructions"]
    assert "final_validation" not in calls[0]["instructions"]
    assert result["rounds"][0]["new"] == 0 and result["rounds"][1]["passed"] == 1
    assert workspace.logic.current()["note"] == result["candidates"][0]["hypothesis"]


def test_tighter_atr_cannot_displace_new_candidate_on_same_zero_entry_period(workspace, monkeypatch):
    prepare_forward(workspace, monkeypatch)
    engine = workspace.logic
    engine.settings({**engine.state()["settings"], "review_rounds": 1})
    responses(monkeypatch, answer(suggestion(("max_atr_pct", 0.01)), suggestion(("volume_multiplier", 1.25))))
    outcome = engine.review()
    blocked, alternative = outcome["candidates"]
    assert blocked["exhausted_filter"] and "final_validation" not in blocked
    assert alternative["selected"] and outcome["action"] == "optimized"


def test_migrate_unused_managed_alternative_once_and_load_new_events(workspace, monkeypatch):
    from quantpilot.v2.logic import forward_rows

    old = prepare_forward(workspace, monkeypatch)
    with workspace.store.transaction() as db:
        data = workspace.store.read(db, "v2_logic")
        data.pop("managed_forward_migrated")
        c = json.loads(json.dumps(data["forward"]["candidate"]))
        c["parameters"] = {**old["parameters"], "target_1_ratio": 0.6}
        c["changes"] = {"target_1_ratio": {"before": 0.5, "after": 0.6}}
        c["validation"]["kind"] = "5m_managed_equal_notional"
        data["reviews"][-1]["candidates"].append(c)
        workspace.store.write(db, "v2_logic", data)
    engine = LogicEngine(workspace)
    q = engine.state()["forward_queue"]
    assert len(q) == 2 and q[1]["candidate"]["changes"] == c["changes"]
    assert q[1]["since"] > q[0]["since"]
    assert LogicEngine(workspace).state()["forward_queue"] == q
    with workspace.store.transaction() as db:
        db.execute(
            "UPDATE v2_trade_journal SET opened=?,closed=? WHERE id='0'",
            (q[1]["since"] + 1, q[1]["since"] + 2),
        )
        db.execute(
            "INSERT INTO v2_trade_events(trade_id,account_id,instrument_id,at,action,detail) VALUES ('0','a','i',?,'close','{}')",
            (q[1]["since"] + 2,),
        )
        rows = forward_rows(db, q[1], q[1]["since"] + 3, details=True)
        assert rows[0]["trade_id"] == "0" and rows[0]["events"][0]["action"] == "close"
    engine.settings({**engine.state()["settings"], "auto_optimize": False})
    assert not LogicEngine(workspace).state()["forward_queue"]


def test_exhausted_filter_requires_matching_family_and_complete_history():
    from quantpilot.v2.logic import exhausted_filter

    v = {
        "kind": "paper_entry_filter",
        "groups": {"holdout": {"samples": 19, "candidate_entries": 0}},
        "selected": {"holdout": 20},
    }
    prior = [{"changes": {"volume_multiplier": {"after": 1.5}}, "final_validation": v}]
    assert not exhausted_filter({"volume_multiplier": {"after": 2}}, prior)
    v["groups"]["holdout"]["samples"] = 20
    assert exhausted_filter({"volume_multiplier": {"after": 2}}, prior)
    assert not exhausted_filter({"volume_multiplier": {"after": 1.25}}, prior)
    assert not exhausted_filter({"max_atr_pct": {"after": 0.01}}, prior)
    assert not exhausted_filter({"volume_multiplier": {"after": 2}, "weight_macd": {"after": 18}}, prior)


def test_mature_exit_validates_new_paths_and_activates(workspace, monkeypatch):
    from test_review_patches import sample

    old = prepare_forward(workspace, monkeypatch)
    engine = workspace.logic
    with workspace.store.transaction() as db:
        data = workspace.store.read(db, "v2_logic")
        pending = data["forward"]
        pending["since"] = start = time.time() - 1000
        c = pending["candidate"]
        c["parameters"] = {**old["parameters"], "target_1_ratio": 0.6}
        c["changes"] = {"target_1_ratio": {"before": 0.5, "after": 0.6}}
        c["validation"]["kind"] = "5m_managed_equal_notional"
        workspace.store.write(db, "v2_logic", data)
        for i in range(120):
            t = sample(i)
            t.update(versions=[old["id"]], bars={"1h": [1]}, entry_quote={"timestamp": 1})
            t["signal"].update(parameters=old["parameters"], exchange="gate")
            if i < 100:
                db.execute("UPDATE v2_trade_journal SET detail=? WHERE id=?", (json.dumps(t), str(i)))
            else:
                tid = f"forward-{i}"
                db.execute(
                    "INSERT INTO logic_trades VALUES (?,?,?,?,?,?)",
                    (tid, old["id"], start + i + 1, 1, False, json.dumps(pending["policy"], sort_keys=True)),
                )
                db.execute(
                    "INSERT INTO v2_trade_journal VALUES(?,?,?,?,?,?,?,?)",
                    (tid, "a", "i", old["id"], "paper", start + i, start + i + 1, json.dumps(t)),
                )

    def evaluate(item, bars, quote, evidence, profile, now, threshold, params):
        r = params["target_1_ratio"]
        return {
            "valid": True,
            "direction": "short",
            "plan": {
                "entry": 100,
                "stop": 104,
                "targets": [{"price": 98, "ratio": r}, {"price": 96, "ratio": 1 - r}],
            },
        }

    def get(self, trade):
        return [[0, 100, 100, 100, 100, 1], [300000, 100, 100, 97, 99, 1], [600000, 100, 100, 100, 100, 1]]

    monkeypatch.setattr(backtest, "evaluate", evaluate)
    monkeypatch.setattr(backtest.PublicPaths, "get", get)
    mock_review(monkeypatch, workspace, 55)
    assert engine.state()["forward"]["collected"] == 20
    result = engine.review()
    assert result["action"] == "optimized" and result["stage"] == "forward_passed"
    assert result["candidates"][0]["final_validation"]["groups"]["holdout"]["samples"] == 10
    assert engine.current()["parameters"]["target_1_ratio"] == 0.6 and not engine.state()["forward_queue"]
