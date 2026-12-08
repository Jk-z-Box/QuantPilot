"""Paired 5m trade paths. No account access and no inferred permission to add risk."""

import math
from collections import Counter, defaultdict

from .position_automation import trail_state
from .rules import active, effective

FRAME_MS = 300_000
FEE = 0.0007
ADD_FIELDS = {"add_default_ratio", "add_score_bonus", "add_trigger_r"}
REDUCE_FIELDS = {"reduce_trigger_r", "risk_reduce_ratio"}


def simulate(plan, direction, rows, *, trade=None, parameters=None, actions=None):
    """Normalize to one unit at entry. Stop first, trailing decisions at completed bar closes."""
    if direction not in ("short", "long") or not rows:
        raise ValueError("无有效方向或完整行情")
    entry, stop = float(plan["entry"]), float(plan["stop"])
    sign = 1 if direction == "long" else -1
    if not all(math.isfinite(x) and x > 0 for x in (entry, stop)) or (entry - stop) * sign <= 0:
        raise ValueError("invalid stop")
    targets = sorted(
        [(float(x["price"]), float(x["ratio"])) for x in plan["targets"] if x.get("enabled", True)],
        key=lambda x: sign * x[0],
    )
    if (
        any(
            not math.isfinite(price + ratio) or price <= 0 or (price - entry) * sign <= 0 or ratio <= 0
            for price, ratio in targets
        )
        or sum(r for _, r in targets) > 1.0000001
    ):
        raise ValueError("invalid targets")
    p = effective(parameters) if parameters else {}
    trade = trade or {}
    cfg = trade.get("management") or {}
    trail = cfg.get("trailing_take_profit") or {}
    actions = actions if actions is not None else Counter()
    if not cfg:
        actions["legacy_without_settings"] += 1
    events = defaultdict(list)
    for e in trade.get("events", []):
        if e["action"] == "add" or (e["action"] == "close" and e["detail"].get("reason") == "risk_reduce"):
            bucket = int(e["at"] * 1000) // FRAME_MS * FRAME_MS
            if bucket < rows[0][0] or bucket > rows[-1][0]:
                raise ValueError("加减仓发生在不完整行情边界")
            events[bucket].append(e)
    if (trade.get("final_position") or {}).get("adds", 0) != sum(
        e["action"] == "add" for es in events.values() for e in es
    ):
        raise ValueError("加仓成交记录缺失")
    remaining = basis = 1.0
    average = entry
    net = -entry * FEE
    hits = set()
    reduced = False
    trailing = {}

    def exit_at(price, qty, reason):
        nonlocal remaining, net
        if not math.isfinite(price + qty) or price <= 0 or qty <= 0:
            raise ValueError("无效的平仓价格或数量")
        qty = min(remaining, qty)
        net += qty * (sign * (price - average) - FEE * price)
        remaining -= qty
        actions[reason] += 1

    for ts, opened, high, low, close, *_ in rows:
        if remaining < 1e-9:
            break
        adverse, favorable = (low, high) if sign == 1 else (high, low)
        if (adverse - stop) * sign <= 0:
            exit_at(min(opened, stop) if sign == 1 else max(opened, stop), remaining, "stop")
            break
        if (
            trail.get("enabled")
            and trailing.get("stop")
            and not trailing.get("done")
            and (adverse - trailing["stop"]) * sign <= 0
        ):
            price = min(opened, trailing["stop"]) if sign == 1 else max(opened, trailing["stop"])
            exit_at(price, remaining * trail["exit_ratio"], "trailing")
            trailing["done"] = True
        if remaining < 1e-9:
            break
        if p.get("price_reduce_enabled") and cfg and not cfg.get("position_review_enabled") and not reduced:
            trigger = average - sign * abs(average - stop) * p["reduce_trigger_r"]
            if (adverse - trigger) * sign <= 0:
                exit_at(
                    min(trigger, opened) if sign == 1 else max(trigger, opened),
                    remaining * p["risk_reduce_ratio"],
                    "reduce",
                )
                reduced = True
        for i, (price, ratio) in enumerate(targets):
            if remaining > 1e-9 and i not in hits and (favorable - price) * sign >= 0:
                exit_at(price, basis * ratio, "target")
                hits.add(i)
                if p.get("breakeven_enabled") and (average - stop) * sign > 0:
                    stop = average
                    actions["breakeven"] += 1
        if remaining < 1e-9:
            break
        for event in events.get(ts, []):
            detail = event["detail"]
            if event["action"] == "close":
                if not reduced:
                    qty = float(detail["qty"]) / float(trade["risk_and_sizing"]["qty"])
                    if detail.get("strategy_reduction") and p.get("invalid_signal_reduce_enabled"):
                        qty = remaining * p["risk_reduce_ratio"]
                    exit_at(float(detail["price"]), qty, "recorded_reduce")
                    reduced = True
                continue
            if hits or not p.get("add_enabled") or reduced:
                continue
            size = detail["sizing"]
            price = float(size["price"])
            qty = float(size["qty"]) / float(trade["risk_and_sizing"]["qty"])
            if not math.isfinite(qty + price) or min(qty, price) <= 0:
                raise ValueError("加仓快照不完整")
            if cfg and not cfg.get("position_review_enabled"):
                if active(p, "add_score_bonus") and detail["score"] < min(
                    100, trade["signal"]["min_score"] + p["add_score_bonus"]
                ):
                    continue
                if not cfg.get("custom_ratios"):
                    qty = min(qty, p["add_default_ratio"])
                if (
                    not cfg.get("loss_add_enabled")
                    and (float(detail["quote"]["mid"]) - average) * sign
                    < abs(average - stop) * p["add_trigger_r"]
                ):
                    continue
            average = (average * remaining + qty * price) / (remaining + qty)
            remaining += qty
            basis += qty
            net -= price * qty * FEE
            actions["add"] += 1
        if remaining > 1e-9 and trail.get("enabled") and not trailing.get("done"):
            atr = ((trade.get("signal", {}).get("indicators") or {}).get("1h") or {}).get("atr")
            if trail.get("distance_mode") == "atr" and not atr:
                raise ValueError("缺少移动止盈 ATR")
            trailing, hit = trail_state(
                {"side": direction, "entry": average, "trailing": trailing},
                {"bid": close, "ask": close},
                trail,
                {"expires_at": math.inf, "indicators": {"1h": {"atr": atr}}},
            )
            if hit:
                exit_at(close, remaining * trail["exit_ratio"], "trailing")
                trailing["done"] = True
    if remaining > 1e-9:
        exit_at(float(rows[-1][4]), remaining, "end")
    if not math.isfinite(net):
        raise ValueError("回放盈亏无效")
    return net / entry
