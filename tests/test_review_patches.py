import json
import time

import pytest
from test_logic import add_history, mock_review

from quantpilot.v2 import ai_client, backtest, entry_replay
from quantpilot.v2.ai_errors import AIError
from quantpilot.v2.logic import Parameters, Restore, ReviewSettings, parse_assessment


def suggestion(*changes):
    return {
        "hypothesis": "调整入场",
        "limitation": "仅模拟",
        "changes": [{"parameter": k, "value": v} for k, v in changes],
    }


def answer(*candidates):
    return json.dumps({"score": 55, "summary": "测试", "weaknesses": [], "candidates": list(candidates)})


def test_only_named_change_preserves_all_switches():
    p = Parameters(
        overrides={"add_default_ratio": False, "sentiment_low": False}, add_enabled=False
    ).model_dump()
    _, options, invalid = parse_assessment(
        answer(
            suggestion(("weight_macd", 12)),
            suggestion(("add_default_ratio", 0.2)),
            suggestion(("weight_macd", 10), ("weight_macd", 13)),
        ),
        p,
    )
    assert invalid == [2, 3]
    assert options[0]["parameters"] == {**p, "weight_macd": 12}
    assert len(options) == 1


@pytest.mark.parametrize(
    "key,value",
    [
        ("overrides", True),
        ("entry_enabled", True),
        ("weight_macd", True),
        ("volume_confirm_enabled", False),
        ("volume_multiplier", 0.8),
        ("weight_macd", 110),
        ("atr_stop", 4),
        ("ema_fast", 5.5),
        ("target_1", "1"),
    ],
)
def test_reject_whole_patch_on_illegal_edit(key, value):
    _, options, invalid = parse_assessment(
        answer(suggestion(("target_2", 4), (key, value))), Parameters().model_dump()
    )
    assert not options and invalid == [1]


def sample(i, loss=True):
    weak = i % 5 == 0
    return {
        "schema": 1,
        "versions": ["v"],
        "kind": "paper",
        "settlement_currency": "USDT",
        "missing": [],
        "opened": i * 100 + 1,
        "closed": i * 100 + 90,
        "signal": {
            "symbol": "SOL/USDT:USDT",
            "score": 80 if weak else 89,
            "min_score": 80,
            "profile": "balanced",
            "direction": "short",
            "breakdown": [
                {"name": "MACD 动量", "points": 0 if weak else 9, "max": 9},
                {"name": "其他", "points": 80, "max": 91},
            ],
            "indicators": {
                "1h": {"atr": 1.8 if weak else 0.5, "close": 100, "volume_ratio": 1.05 if weak else 2}
            },
        },
        "risk_and_sizing": {"notional": "1000"},
        "outcome": {"trade_net_pnl": -10 if weak and loss else 5},
        "final_position": {"adds": 0},
    }


@pytest.mark.parametrize(
    "field,val", [("weight_macd", 12), ("volume_multiplier", 1.25), ("max_atr_pct", 0.015)]
)
def test_paired_all_rows_and_reject_worse_holdout(field, val):
    p = Parameters().model_dump()
    rows = [sample(i) for i in range(60)]
    v = backtest.assess(None, None, {**p, field: val}, p, rows[:40], rows[40:])
    assert v["passed"] and v["kind"] == "paper_entry_filter" and not v["requests"]
    assert v["groups"]["holdout"]["samples"] == 20 and v["groups"]["holdout"]["changed_outcomes"] == 4
    bad = backtest.assess(None, None, {**p, field: val}, p, rows[:40], [sample(i, False) for i in range(20)])
    assert not bad["passed"] and "样本外模拟净收益未改善" in bad["reasons"]


def test_bad_fills_cannot_create_apparent_gain():
    p = Parameters().model_dump()
    rows = [sample(i) for i in range(20)]
    for t in rows[:7]:
        t["risk_and_sizing"]["notional"] = "NaN"
    rows[7]["signal"]["ai"] = {"score_delta": 1}
    rows[8]["final_position"]["adds"] = 1
    rows[9]["signal"]["score"] = 1
    v = backtest.assess(None, None, {**p, "weight_macd": 12}, p, rows, rows)
    assert v["groups"]["holdout"]["samples"] == 10
    assert not v["passed"] and "样本外回放覆盖率不足70%" in v["reasons"]
    assert "weight_macd" not in entry_replay.eligible_keys(Parameters(macd_enabled=False).model_dump())


def test_real_journal_to_archive_and_restore_without_mocking_validation(workspace, monkeypatch):
    old = workspace.logic.current()
    workspace.logic.settings({**ReviewSettings().model_dump(), "auto_optimize": True})
    add_history(workspace, 120)
    now = time.time() - 50000
    with workspace.store.transaction() as db:
        for i in range(120):
            t = sample(i)
            t["versions"] = [old["id"]]
            t["signal"]["parameters"] = old["parameters"]
            if i >= 72:
                t["outcome"]["reason"] = "HOLDOUT_PRIVATE"
            db.execute(
                "INSERT INTO v2_trade_journal VALUES(?,?,?,?,?,?,?,?)",
                (str(i), "a", "i", old["id"], "paper", now + t["opened"], now + t["closed"], json.dumps(t)),
            )
    calls = mock_review(monkeypatch, workspace, 55, {**old["parameters"], "weight_macd": 12})
    result = workspace.logic.review()
    assert result["split"]["train"] == 72
    assert "HOLDOUT_PRIVATE" not in calls[0]["input"]
    assert result["table_rows"] == 72 and result["filter_trials"][0]["pairs"] == 72
    assert result["action"] == "optimized" and result["stage"] == "final_passed"
    assert result["candidates"][0]["final_validation"]["groups"]["holdout"]["samples"] == 24
    assert workspace.logic.current()["parameters"] == {**old["parameters"], "weight_macd": 12}
    workspace.logic.restore(Restore(archive_id=old["id"], expected_version=workspace.logic.current()["id"]))
    assert workspace.logic.current()["parameters"] == old["parameters"]


@pytest.mark.parametrize("fails", [True, False])
def test_codex_timeout_one_compact_retry_and_durable_failure(workspace, monkeypatch, fails):
    old = workspace.logic.current()
    add_history(workspace)
    mock_review(monkeypatch, workspace)
    with workspace.store.transaction() as db:
        prefs = workspace.store.read(db, "v2_preferences")
        workspace.store.write(db, "v2_preferences", {**prefs, "ai_provider": "codex"})
    monkeypatch.setattr(ai_client, "fingerprint", lambda *a: ("codex", "ok"))
    calls = []

    def respond(prefs, vault, payload):
        calls.append(json.loads(payload["input"]))
        if len(calls) == 1 or fails:
            raise AIError("timeout")
        return {
            "status": "completed",
            "output": [{"type": "message", "content": [{"type": "output_text", "text": answer()}]}],
        }

    monkeypatch.setattr(ai_client, "response", respond)
    workspace.logic.run()
    r = workspace.logic.state()["reviews"][-1]
    assert len(calls) == 2 and "entry_table" not in calls[-1]["trade_evidence"]
    assert workspace.logic.current() == old and not workspace.logic.running
    if fails:
        assert r["action"] == "review_failed" and r["error_kind"] == "timeout" and r["score"] is None
    else:
        assert r["attempts"] == 2 and r["action"] == "below"
