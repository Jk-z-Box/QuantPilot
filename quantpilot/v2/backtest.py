"""Bounded, conservative counterfactual replay; never an exchange fill guarantee."""

from __future__ import annotations

import json
import math
from collections import Counter

from . import entry_replay
from .contracts import settlement
from .rules import FLAGS, NUMERIC
from .signals import evaluate

FRAME_MS = 300_000
FEE = 0.0007  # per side, includes estimated fee and slippage


REPLAYABLE = (
    {k for k, value in NUMERIC.items() if value[3] in ("指标", "权重与周期")}
    | {k for k, value in FLAGS.items() if value[0] in ("指标", "权重与周期")}
    | {
        "entry_enabled",
        "atr_stop",
        "atr_stop_enabled",
        "fixed_stop_pct",
        "fixed_stop_enabled",
        "stop_floor_pct",
        "target_1",
        "target_2",
        "target_1_ratio",
        "target_1_enabled",
        "target_2_enabled",
        "min_rr_override",
    }
)


def split_history(trades):
    """Chronological generation/selection/final split, excluding boundary overlaps."""
    rows = sorted((t for t in trades if t.get("opened") and t.get("closed")), key=lambda x: x["closed"])
    if len(rows) < 3:
        return rows, [], [], len(trades) - len(rows)
    first = rows[max(1, int(len(rows) * 0.6)) - 1]["closed"]
    second = rows[max(2, int(len(rows) * 0.8)) - 1]["closed"]
    train = [t for t in rows if t["closed"] <= first]
    selection = [t for t in rows if t["opened"] > first and t["closed"] <= second]
    final = [t for t in rows if t["opened"] > second]
    return train, selection, final, len(trades) - len(train) - len(selection) - len(final)


def simulate(plan, direction, rows):
    """Static stop and targets; adverse ordering whenever a candle hits both."""
    entry, stop = float(plan["entry"]), float(plan["stop"])
    sign = 1 if direction == "long" else -1
    if not all(math.isfinite(v) and v > 0 for v in (entry, stop)) or (entry - stop) * sign <= 0:
        raise ValueError("invalid stop")
    targets = sorted(
        [(float(t["price"]), float(t["ratio"])) for t in plan["targets"] if t.get("enabled", True)],
        key=lambda t: sign * t[0],
    )
    if any((price - entry) * sign <= 0 or ratio <= 0 for price, ratio in targets):
        raise ValueError("invalid target")
    if sum(ratio for _, ratio in targets) > 1.0000001:
        raise ValueError("invalid target ratios")
    remaining, gross, exit_fees, hits = 1.0, 0.0, 0.0, set()
    for candle in rows:
        _, _, high, low, close, *_ = candle
        if low <= stop if sign == 1 else high >= stop:
            gross += remaining * sign * (stop / entry - 1)
            exit_fees += remaining * FEE * stop / entry
            remaining = 0
            break
        for i, (price, ratio) in enumerate(targets):
            if i not in hits and (high >= price if sign == 1 else low <= price):
                qty = min(remaining, ratio)
                gross += qty * sign * (price / entry - 1)
                exit_fees += qty * FEE * price / entry
                remaining -= qty
                hits.add(i)
        if remaining <= 1e-9:
            break
    if remaining:
        close = float(rows[-1][4])
        gross += remaining * sign * (close / entry - 1)
        exit_fees += remaining * FEE * close / entry
    return gross - FEE - exit_fees


class PublicPaths:
    """Cached public 5-minute candles, bounded request budget per review."""

    def __init__(self, market, max_requests=32):
        self.market, self.max_requests = market, max_requests
        self.requests = 0
        self.cache = {}

    def get(self, trade):
        sig = trade["signal"]
        start = int(trade["opened"] * 1000) // FRAME_MS * FRAME_MS
        end = (int(trade["closed"] * 1000) // FRAME_MS + 1) * FRAME_MS
        count = (end - start) // FRAME_MS
        if count < 3 or count > 300:
            raise ValueError("持仓路径太短或超过单次回放范围")
        symbol, exchange = sig["symbol"], sig["exchange"]
        key = (exchange, symbol, start, count)
        if key not in self.cache:
            if self.requests >= self.max_requests:
                raise ValueError("历史行情请求已达本次上限")
            self.requests += 1
            with self.market.locks[exchange]:
                client = self.market.client(exchange, settlement(symbol))
                self.market.instrument(client, symbol)
                rows = client.fetch_ohlcv(symbol, "5m", since=start, limit=int(count))
            self.cache[key] = rows
        else:
            rows = self.cache[key]
        selected = [r for r in rows if start <= r[0] < end]
        if len(selected) != count or any(
            len(r) < 6
            or int(r[0]) != start + i * FRAME_MS
            or any(not math.isfinite(float(x)) for x in r[:6])
            or min(map(float, r[1:5])) <= 0
            or not float(r[3])
            <= min(float(r[1]), float(r[4]))
            <= max(float(r[1]), float(r[4]))
            <= float(r[2])
            for i, r in enumerate(selected)
        ):
            raise ValueError("历史 K 线不完整或时间不连续")
        return selected


def assess(
    store,
    market,
    parameters,
    current,
    train,
    holdout,
    minimum=5,
    paths=None,
    coverage_pct=70,
    improvement_pct=0,
    max_drawdown_increase_pct=0,
):
    """Replay known filled entries only. Missing/rejected opportunities cannot be inferred."""
    reasons, missing = Counter(), Counter()
    # Dynamic position interventions cannot be faithfully replayed from OHLC.
    changes = [k for k in parameters if parameters[k] != current.get(k) and k != "overrides"]
    override_changes = {
        k
        for k in set(parameters.get("overrides", {})) | set(current.get("overrides", {}))
        if parameters.get("overrides", {}).get(k, True) != current.get("overrides", {}).get(k, True)
    }
    unsupported = sorted(set(changes + list(override_changes)) - REPLAYABLE)
    if unsupported:
        reasons["这些参数的历史回放尚不支持：" + ", ".join(unsupported)] += 1
    paths = paths or PublicPaths(market)
    outcomes = {"train": [], "holdout": []}

    def even_sample(rows, limit=10):
        if len(rows) <= limit:
            return rows
        return [rows[(i * (len(rows) - 1)) // (limit - 1)] for i in range(limit)]

    matched = (
        bool(changes)
        and not override_changes
        and set(changes) <= entry_replay.eligible_keys(current)
        and all(t.get("kind") == "paper" for t in train + holdout)
    )
    sampled = (
        {"train": train, "holdout": holdout}
        if matched
        else {"train": even_sample(train), "holdout": even_sample(holdout)}
    )
    for group, trades in (("holdout", sampled["holdout"]), ("train", sampled["train"])):
        if matched:
            outcomes[group] = entry_replay.replay(trades, current, parameters, missing)
            continue
        for t in trades:
            try:
                with store.connect() as db:
                    row = db.execute(
                        "SELECT detail FROM v2_trade_journal WHERE id=?", (t["trade_id"],)
                    ).fetchone()
                if not row:
                    raise ValueError("原始交易证据不存在")
                t = {**t, **json.loads(row[0])}
                sig, quote, bars = t["signal"], t["entry_quote"], t["bars"]
                if t.get("demo") or t.get("missing") or len(t.get("versions") or []) != 1:
                    raise ValueError("缺少完整或单版本入场证据")
                if settlement(sig["symbol"]) != "USDT":
                    raise ValueError("币本位历史收益模拟尚未验证")
                now = quote.get("received_at") or quote["timestamp"]
                item = {"id": sig.get("id", "replay"), "symbol": sig["symbol"], "exchange": sig["exchange"]}
                if sig.get("group") or any(
                    x.get("name") == "BTC 市场情绪参考" for x in sig.get("breakdown") or []
                ):
                    item["group"] = sig.get("group") or "crypto"
                old = evaluate(
                    item,
                    bars,
                    quote,
                    sig.get("evidence") or [],
                    sig["profile"],
                    now,
                    sig.get("min_score") or 80,
                    sig["parameters"],
                )
                new = evaluate(
                    item,
                    bars,
                    quote,
                    sig.get("evidence") or [],
                    sig["profile"],
                    now,
                    sig.get("min_score") or 80,
                    parameters,
                )
                if not old["valid"] or old["direction"] != sig["direction"]:
                    raise ValueError("原始信号不能可靠重现")
                candles = paths.get(t)

                def boundary_ambiguous(plan, direction, row):
                    sign = 1 if direction == "long" else -1
                    stop = float(plan["stop"])
                    if row[3] <= stop if sign == 1 else row[2] >= stop:
                        return True
                    return any(
                        (row[2] >= t["price"] if sign == 1 else row[3] <= t["price"])
                        for t in plan["targets"]
                        if t.get("enabled", True)
                    )

                if any(
                    boundary_ambiguous(p["plan"], p["direction"], row)
                    for p in (old, new)
                    if p["valid"]
                    for row in (candles[0], candles[-1])
                ):
                    raise ValueError("首尾不完整K线可能触发止损或止盈")
                baseline = simulate(old["plan"], old["direction"], candles[1:-1])
                candidate = simulate(new["plan"], new["direction"], candles[1:-1]) if new["valid"] else 0.0
                outcomes[group].append(
                    {"before": baseline, "after": candidate, "accepted": bool(new["valid"])}
                )
            except Exception as exc:
                missing[str(exc) if isinstance(exc, ValueError) else "历史数据或信号复算失败"] += 1

    def stats(rows):
        def metrics(key):
            net = peak = drawdown = 0.0
            for r in rows:
                net += r[key]
                peak = max(peak, net)
                drawdown = max(drawdown, peak - net)
            return {"net_return_pct": round(net * 100, 4), "max_drawdown_pct": round(drawdown * 100, 4)}

        return {
            "samples": len(rows),
            "changed_outcomes": sum(abs(r["before"] - r["after"]) > 1e-10 for r in rows),
            "candidate_entries": sum(r["accepted"] for r in rows),
            "before": metrics("before"),
            "after": metrics("after"),
        }

    groups = {k: stats(v) for k, v in outcomes.items()}
    h = groups["holdout"]
    if groups["train"]["samples"] < minimum or h["samples"] < minimum:
        reasons["生成集或样本外集有效回放少于最小数量"] += 1
    if not sampled["train"] or groups["train"]["samples"] / len(sampled["train"]) * 100 < coverage_pct:
        reasons[f"前段回放覆盖率不足{coverage_pct}%"] += 1
    if not sampled["holdout"] or h["samples"] / len(sampled["holdout"]) * 100 < coverage_pct:
        reasons[f"样本外回放覆盖率不足{coverage_pct}%"] += 1
    if h["candidate_entries"] < minimum:
        reasons["样本外候选有效入场数量不足"] += 1
    if h["samples"] and not h["changed_outcomes"]:
        reasons["候选未改变任何一笔回放盈亏"] += 1
    if h["after"]["net_return_pct"] - h["before"]["net_return_pct"] <= improvement_pct:
        reasons["样本外模拟净收益未改善"] += 1
    if h["after"]["max_drawdown_pct"] - h["before"]["max_drawdown_pct"] > max_drawdown_increase_pct:
        reasons["样本外模拟回撤增加"] += 1
    return {
        "passed": not reasons,
        "groups": groups,
        "reasons": dict(reasons),
        "missing": dict(missing),
        "eligible": {"train": len(train), "holdout": len(holdout)},
        "selected": {k: len(v) for k, v in sampled.items()},
        "requests": paths.requests,
        "kind": "paper_entry_filter" if matched else "5m_static_equal_notional",
        "not_actual_pnl": True,
        "assumptions": "逐笔重算已成交模拟单的入场条件。保留时沿用原有退出及扣费净盈亏，按首次开仓名义价值归一；过滤时计零。未模拟新增机会、仓位联动、后续信号变化或资金复用。"
        if matched
        else "仅历史已成交入场；入场后第一个完整5分钟K线至平仓前最后完整K线，固定等名义金额、固定止损和分批止盈；同K线止损优先；每侧0.07%估算成本；未模拟首尾不完整K线、资金费、动态干预、错过的信号及真实成交。",
    }
