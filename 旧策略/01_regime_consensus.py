# -*- coding: utf-8 -*-
"""状态共识自适应：区分趋势延续与极端过冲回归，不把两种行情混为一种。"""
ENABLED = True

STRATEGY = {
    "name": "01_状态共识自适应", "mode": "momentum", "stake": 1.0,
    "entry_start": 12, "entry_end": 155, "lookback": 15,
    "min_speed": 0.0, "min_impulse": 0.0, "min_distance": 0.0,
    "trend_lookback": 180, "max_entry_ask": 0.66, "min_entry_ask": 0.08,
    "max_spread": 0.05, "tp": None, "exit_remaining": 105,
    "stop_loss": None, "flip_multiple": 0, "flip_min_impulse": 9999,
    "trend_votes": 4, "reversion_z": 2.00,
}


def _sign(value):
    return 1 if value is not None and value > 0 else -1 if value is not None and value < 0 else 0


def _quote_ok(context, side):
    p = context["params"]
    ask, bid = context.get(side + "_ask"), context.get(side + "_bid")
    return ask is not None and bid is not None and p["min_entry_ask"] <= ask <= p["max_entry_ask"] and ask - bid <= p["max_spread"]


def decide(context):
    p, price = context["params"], context["price"]
    r5, r15, r30, r60 = (price.change(n) for n in (5, 15, 30, 60))
    if None in (r5, r15, r30, r60) or context.get("distance") is None:
        return None

    # 趋势模型：短中周期、局内长趋势和开局前趋势投票；至少三票同向。
    votes = [_sign(r15), _sign(r30), _sign(r60), _sign(context.get("trend")), _sign(context.get("prior_trend"))]
    score = sum(votes)
    if abs(score) >= p["trend_votes"]:
        direction = 1 if score > 0 else -1
        sigma = context.get("volatility_per_s")
        if sigma is not None and abs(r30) < 0.60 * sigma * (30 ** 0.5):
            return None
        # 不追瞬时尖峰：5秒应是轻微回撤或刚恢复，而不是再次猛烈加速。
        if r5 * direction <= max(1.0, abs(r15) * 0.35) and context["distance"] * direction > 0:
            side = "up" if direction > 0 else "down"
            if _quote_ok(context, side) and context["book"].imbalance(side) >= -0.30:
                return {"side": side, "reason": "regime_trend_consensus",
                        "metadata": {"regime": "trend", "vote_score": score}}

    # 回归模型：只有达到统计极端且5秒已经向均值方向转折才买对侧。
    z = price.zscore(90)
    if z is None or abs(z) < p["reversion_z"]:
        return None
    extreme = 1 if z > 0 else -1
    short_slope = price.slope(15)
    if _sign(context["distance"]) != extreme or r5 * extreme >= 0 or short_slope is None or short_slope * extreme >= 0:
        return None
    side = "down" if extreme > 0 else "up"
    if not _quote_ok(context, side):
        return None
    return {"side": side, "reason": "regime_extreme_reversion",
            "metadata": {"regime": "reversion", "entry_z": z}}


def position_size(context):
    depth = min(context.get("ask_depth") or 0.0, context.get("bid_depth") or 0.0)
    return 2.0 if context["spread"] <= 0.025 and context["ask"] <= 0.60 and depth >= 4 else 1.0


def should_exit(context):
    cost, profit, peak = context["gross_cost"], context["net_profit"], context.get("peak_net_profit")
    regime = ((context.get("position") or {}).get("metadata") or {}).get("regime")
    target = max(0.06, cost * (0.08 if regime == "trend" else 0.065))
    stop = max(0.12, cost * 0.13)
    if profit >= target:
        return "regime_take_profit"
    if peak is not None and peak >= target * 0.75 and profit <= peak - max(0.04, cost * 0.04):
        return "regime_trailing_exit"
    if profit <= -stop:
        return "regime_risk_exit"
    return None
