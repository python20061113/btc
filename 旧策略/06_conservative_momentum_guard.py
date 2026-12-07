# -*- coding: utf-8 -*-
"""06_稳健动量风控：由全自动抢单策略收缩而来，优先控制回撤。"""
ENABLED = True


STRATEGY = {
    "name": "06_稳健动量风控",
    "mode": "momentum",
    "stake": 1.0,
    "entry_start": 12,
    "entry_end": 90,
    "lookback": 15,
    "min_speed": 0.0,
    "min_impulse": 0.0,
    "min_distance": 0.0,
    "trend_lookback": 120,
    "min_entry_ask": 0.12,
    "max_entry_ask": 0.72,
    "max_spread": 0.08,
    "tp": None,
    "stop_loss": None,
    "exit_remaining": 75,
    # 稳健版不换边；避免原策略3U首仓再买3U对家造成单局风险翻倍。
    "flip_multiple": 0.0,
    "flip_min_impulse": 999999.0,
    "take_profit": 0.20,
    "hard_stop": 0.30,
    "trail_start": 0.12,
    "trail_drawdown": 0.08,
    "max_entries_per_day": 4,
}


def _sign(value):
    return 1 if value > 0 else -1 if value < 0 else 0


def _finite(value):
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def decide(context):
    """只在短、中周期方向一致且没有逆着目标价追单时入场。"""
    params = context["params"]
    # 北京时间自然日最多4笔；1U且不换边，四笔全损也低于5U日风控线。
    day_key = int((float(context["round"]["start"]) + 8 * 3600) // 86400)
    session = context["state"]["session"]
    if session.get("guard_day") != day_key:
        session["guard_day"] = day_key
        session["guard_entries"] = 0
    if session.get("guard_entries", 0) >= params["max_entries_per_day"]:
        return None

    price = context["price"]
    r5 = _finite(price.change(5))
    r15 = _finite(price.change(15))
    r30 = _finite(price.change(30))
    distance = _finite(context.get("distance"))
    trend = _finite(context.get("trend"))
    if None in (r5, r15, r30, distance):
        return None

    directions = [_sign(r5), _sign(r15), _sign(r30)]
    up_votes = directions.count(1)
    down_votes = directions.count(-1)
    direction = 1 if up_votes >= 2 else -1 if down_votes >= 2 else 0
    if direction == 0:
        return None

    # 过滤第一分钟附近的随机抖动和幅度过小的伪趋势。
    weighted_impulse = r5 * 1.6 + r15 + r30 * 0.45
    if _sign(weighted_impulse) != direction or abs(r15) < 3.0 or abs(weighted_impulse) < 8.0:
        return None

    # 不逆着当前目标价优势入场；长期趋势明显反向时也放弃。
    if _sign(distance) != direction or abs(distance) < 8.0:
        return None
    if trend is not None and abs(trend) >= 12.0 and _sign(trend) != direction:
        return None

    side = "up" if direction > 0 else "down"
    ask = _finite(context.get(side + "_ask"))
    bid = _finite(context.get(side + "_bid"))
    if ask is None or bid is None:
        return None
    if not params["min_entry_ask"] <= ask <= params["max_entry_ask"]:
        return None
    if ask - bid > params["max_spread"]:
        return None

    # 有盘口不平衡数据时，拒绝明显压向对家的盘口；缺失时不伪造。
    imbalance = context["book"].imbalance(side)
    if imbalance is not None and imbalance < -0.35:
        return None

    session["guard_entries"] = session.get("guard_entries", 0) + 1
    return {
        "side": side,
        "amount": params["stake"],
        "hold_to_settlement": False,
        "reason": "multi_horizon_consensus",
        "metadata": {
            "weighted_impulse": weighted_impulse,
            "distance": distance,
            "votes": up_votes - down_votes,
        },
    }


def should_exit(context):
    """止盈、硬止损、盈利回撤和尾盘退出均按可成交净值判断。"""
    params = context["params"]
    profit = float(context["net_profit"])
    peak = float(context.get("peak_net_profit") or profit)

    if profit >= params["take_profit"]:
        return "guard_take_profit"
    if profit <= -params["hard_stop"]:
        return "guard_hard_stop"
    if peak >= params["trail_start"] and peak - profit >= params["trail_drawdown"]:
        return "guard_trailing_exit"
    if context["remaining"] <= params["exit_remaining"]:
        return "guard_time_exit"
    return None
