import json
import threading

import pytest

from quantpilot.v2 import backtest
from quantpilot.v2.rules import Parameters


def test_split_does_not_leak_overlapping_trades():
    rows = [{"opened": i * 100 + 1, "closed": i * 100 + 50} for i in range(30)]
    rows.append({"opened": 100, "closed": 2500})
    train, selection, final, omitted = backtest.split_history(rows)
    assert max(x["closed"] for x in train) < min(x["opened"] for x in selection)
    assert max(x["closed"] for x in selection) < min(x["opened"] for x in final)
    assert len(train) + len(selection) + len(final) + omitted == len(rows)
    assert omitted >= 1


@pytest.mark.parametrize("direction", ["long", "short"])
def test_same_candle_stop_wins_over_take_profit(direction):
    plan = {
        "entry": 100,
        "stop": 95 if direction == "long" else 105,
        "targets": [{"price": 105 if direction == "long" else 95, "ratio": 1, "enabled": True}],
    }
    result = backtest.simulate(plan, direction, [[0, 100, 106, 94, 100, 10]])
    assert result < -0.05


def test_public_paths_reject_missing_candles_and_bound_requests():
    class Client:
        def fetch_ohlcv(self, symbol, frame, since, limit):
            return [[since, 100, 101, 99, 100, 10]]

    class Market:
        locks = {"gate": threading.RLock()}

        def client(self, *args):
            return Client()

        def instrument(self, *args):
            return {}

    paths = backtest.PublicPaths(Market(), max_requests=1)
    trade = {"opened": 1, "closed": 1201, "signal": {"symbol": "BTC/USDT:USDT", "exchange": "gate"}}
    with pytest.raises(ValueError, match="不完整"):
        paths.get(trade)
    trade["opened"] = 2
    trade["closed"] = 1501
    with pytest.raises(ValueError, match="上限"):
        paths.get(trade)


def test_assess_requires_independent_coverage_and_improvement(monkeypatch, workspace):
    base = Parameters().model_dump()
    proposed = {**base, "ema_fast": base["ema_fast"] + 1}
    rows = []
    with workspace.store.transaction() as db:
        for i in range(12):
            tid = f"sample-{i}"
            sig = {
                "id": tid,
                "symbol": "BTC/USDT:USDT",
                "exchange": "gate",
                "profile": "balanced",
                "min_score": 80,
                "direction": "long",
                "parameters": base,
            }
            detail = {
                "signal": sig,
                "entry_quote": {"timestamp": 1},
                "bars": {"1h": [1]},
                "versions": ["v1"],
                "missing": [],
                "demo": False,
            }
            db.execute(
                "INSERT INTO v2_trade_journal VALUES (?,?,?,?,?,?,?,?)",
                (tid, "a", "btc", "v1", "paper", i * 100 + 1, i * 100 + 50, json.dumps(detail)),
            )
            rows.append({"trade_id": tid, "opened": i * 100 + 1, "closed": i * 100 + 50})

    def evaluate(item, bars, quote, evidence, profile, now, threshold, params):
        stop = 95 if params["ema_fast"] == base["ema_fast"] else 99
        return {
            "valid": True,
            "direction": "long",
            "plan": {"entry": 100, "stop": stop, "targets": [{"price": 110, "ratio": 1, "enabled": True}]},
        }

    class Paths:
        requests = 0

        def get(self, trade):
            return [[0, 100, 100, 100, 100, 1], [1, 100, 100, 94, 95, 1], [2, 100, 100, 100, 100, 1]]

    monkeypatch.setattr(backtest, "evaluate", evaluate)
    result = backtest.assess(workspace.store, None, proposed, base, rows[:6], rows[6:], paths=Paths())
    assert result["passed"] and result["groups"]["holdout"]["samples"] == 6
    rejected = backtest.assess(workspace.store, None, base, base, rows[:6], rows[6:], paths=Paths())
    assert not rejected["passed"] and "样本外模拟净收益未改善" in rejected["reasons"]
    unsupported = {**proposed, "trend_exit_enabled": not base["trend_exit_enabled"]}
    rejected = backtest.assess(workspace.store, None, unsupported, base, rows[:6], rows[6:], paths=Paths())
    assert not rejected["passed"] and any("trend_exit_enabled" in r for r in rejected["reasons"])
