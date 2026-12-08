"""Replay entry filters against immutable paper fills, without estimating exits from bars."""

from __future__ import annotations

import math

from .models import PROFILES
from .rules import active, resolved

WEIGHTS = {"weight_macd": "MACD 动量", "weight_rsi": "RSI 动量"}


def eligible_keys(current):
    p = resolved(current)
    keys = {k for k in WEIGHTS if p[k.removeprefix("weight_") + "_enabled"] and p[k] > 0}
    if p["volume_confirm_enabled"]:
        keys.add("volume_multiplier")
    if p["volatility_enabled"] and active(p, "max_atr_pct"):
        keys.add("max_atr_pct")
    return keys


def paired(trade, current, proposed):
    """The only alternative to a recorded fill here is abstention, worth zero."""
    sig = trade["signal"]
    if (
        trade.get("schema") != 1
        or trade.get("kind") != "paper"
        or trade.get("demo")
        or trade.get("missing")
        or len(trade.get("versions", [])) != 1
        or trade.get("settlement_currency") != "USDT"
        or not sig["symbol"].endswith("/USDT:USDT")
        or trade["risk_and_sizing"].get("inverse")
        or sig.get("ai")
        or sig.get("blockers")
        or trade["final_position"].get("adds") != 0
    ):
        raise ValueError("仅支持未加仓、未修分且证据完整的单版本 USDT 模拟交易")
    notional = float(trade["risk_and_sizing"]["notional"])
    pnl = float(trade["outcome"]["trade_net_pnl"])
    if (
        not math.isfinite(notional)
        or notional <= 0
        or not math.isfinite(pnl)
        or not math.isfinite(pnl / notional)
    ):
        raise ValueError("开仓名义价值或净盈亏不可用")
    b = sig["breakdown"]
    if not b or not all(0 <= x["points"] <= x["max"] and 0 < x["max"] <= 100 for x in b):
        raise ValueError("入场评分明细不完整")
    points, total = sum(x["points"] for x in b), sum(x["max"] for x in b)
    if round(100 * points / total) != sig["score"] or sig["score"] < sig["min_score"]:
        raise ValueError("原始入场评分无法重现")
    for k, label in WEIGHTS.items():
        if proposed[k] == current[k]:
            continue
        items = [x for x in b if x["name"] == label]
        if (
            len(items) != 1
            or items[0]["max"] != current[k]
            or items[0]["points"] not in (0, round(current[k], 1))
        ):
            raise ValueError("入场动量分项缺失或权重不一致")
        if items[0]["points"]:
            points += round(proposed[k], 1) - items[0]["points"]
        total += proposed[k] - current[k]
    accepted = round(100 * points / total) >= sig["min_score"]
    if any(proposed[k] != current[k] for k in ("volume_multiplier", "max_atr_pct")):
        p = resolved(current)
        frame = next(f for f in ("1h", "4h", "1d", "1w") if p["frame_" + f + "_enabled"])
        bar = sig["indicators"][frame]
        if proposed["volume_multiplier"] != current["volume_multiplier"]:
            ratio = bar["volume_ratio"]
            floor = PROFILES[sig["profile"]]["volume"]
            if not math.isfinite(ratio) or ratio < floor * current["volume_multiplier"]:
                raise ValueError("原始成交量条件无法重现")
            accepted &= ratio >= floor * proposed["volume_multiplier"]
        if proposed["max_atr_pct"] != current["max_atr_pct"]:
            ratio = bar["atr"] / bar["close"]
            if not 0 <= ratio <= current["max_atr_pct"]:
                raise ValueError("原始波动条件无法重现")
            accepted &= ratio <= proposed["max_atr_pct"]
    net = pnl / notional
    return {"before": net, "after": net if accepted else 0.0, "accepted": accepted}


def replay(rows, current, proposed, missing):
    pairs = []
    for trade in rows:
        try:
            pairs.append(paired(trade, current, proposed))
        except (KeyError, TypeError, ValueError, ZeroDivisionError, StopIteration, OverflowError):
            missing["入场快照、成本或净盈亏无法可靠复算"] += 1
    return pairs


def experiments(train, current):
    """A small predeclared grid, never fit or selected using later trades."""
    from collections import Counter

    experiments = []
    for name in sorted(eligible_keys(current)):
        values = (
            [current[name] + n for n in (3, 9)]
            if name in WEIGHTS
            else [round(current[name] * x, 6) for x in (1.1, 1.25, 1.5)]
            if name == "volume_multiplier"
            else [0.01, 0.015, 0.02]
        )
        for value in values:
            if (
                name == "max_atr_pct"
                and value >= current[name]
                or value > (5 if name == "volume_multiplier" else 100)
            ):
                continue
            pairs = replay(train, current, {**current, name: value}, Counter())
            if not pairs:
                continue
            removed = [r["before"] for r in pairs if not r["accepted"]]
            experiments.append(
                {
                    "parameter": name,
                    "value": value,
                    "pairs": len(pairs),
                    "filtered": len(removed),
                    "filtered_wins": sum(v > 0 for v in removed),
                    "filtered_losses": sum(v < 0 for v in removed),
                    "delta_pct_points": round(-sum(removed) * 100, 4),
                }
            )
    return experiments


def table(train):
    rows = []
    for t in train[-200:]:
        s = t.get("signal") or {}
        o = t.get("outcome") or {}
        base = next(
            (s["indicators"][k] for k in ("1h", "4h", "1d", "1w") if k in (s.get("indicators") or {})), {}
        )
        rows.append(
            [
                s.get("symbol"),
                s.get("direction"),
                s.get("score"),
                base.get("rsi"),
                base.get("macd_hist"),
                base.get("volume_ratio"),
                o.get("reason"),
                (t.get("risk_and_sizing") or {}).get("notional"),
                o.get("trade_net_pnl"),
                t.get("settlement_currency"),
            ]
        )
    return {
        "columns": [
            "symbol",
            "side",
            "score",
            "rsi",
            "macd_hist",
            "volume_ratio",
            "exit",
            "notional",
            "net",
            "currency",
        ],
        "rows": rows,
        "earlier_omitted": len(train) - len(rows),
    }
