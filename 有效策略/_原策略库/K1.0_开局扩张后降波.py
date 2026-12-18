# -*- coding: utf-8 -*-
"""K1.0_开局扩张后降波
开局先拉开价差，近20秒波动低于局内基线且双源仍领先时才入场。
预热阶段仅记录已到达的报价。独立模拟，单局一次，持有到期。
"""
import math
import statistics

ENABLED = True
STRATEGY = {'name': 'K1.0_开局扩张后降波',
 'series': 'K',
 'version': '1.0',
 'category': '开局/降波',
 'family_principle': '开局先拉开价差，近20秒波动低于局内基线且双源仍领先时才入场。',
 'validation_status': '离线研究候选，窗口口径，缺口未排除',
 'mode': 'momentum',
 'stake': 2.0,
 'min_stake': 1.0,
 'max_stake': 2.0,
 'daily_safety_buffer': 0.5,
 'depth_multiplier': 1.5,
 'lookback': 5,
 'trend_lookback': 20,
 'continuous_lookback_seconds': 20,
 'history_lookback_seconds': 300,
 'min_clean_rounds': 0,
 'min_speed': 0.0,
 'min_impulse': 0.0,
 'min_distance': 0.0,
 'max_spread': 0.020000001,
 'tp': None,
 'stop_loss': None,
 'exit_remaining': 0,
 'flip_multiple': 0.0,
 'flip_min_impulse': 9999.0,
 'allow_reentry': False,
 'entry_start': 5,
 'entry_end': 125,
 'signal_start': 50,
 'signal_end': 124,
 'min_entry_ask': 0.8,
 'max_entry_ask': 0.93,
 'min_gap': 0.025}

def _ok(x):
    return isinstance(x, (int, float)) and math.isfinite(x)


def _order(c, side, ask, features):
    p = c["params"]
    account = c.get("account") or {}
    cash = account.get("available_cash")
    depth = c.get(side + "_ask_size")
    if not _ok(cash) or not _ok(depth) or depth <= 0:
        return None
    limits = [cash, p["stake"], p["max_stake"]]
    if _ok(account.get("max_order_usdt")):
        limits.append(account["max_order_usdt"])
    if _ok(account.get("daily_remaining_risk")):
        limits.append(account["daily_remaining_risk"] - p["daily_safety_buffer"])
    amount = math.floor(min(limits) * 100 + 1e-8) / 100
    if amount < p["min_stake"] or depth * ask < p["depth_multiplier"] * amount:
        return None
    return {"side": side, "amount": amount, "hold_to_settlement": True,
            "reason": p["name"], "metadata": features}


def decide(context):
    c = context
    if c.get("position") or not (c.get("data_quality") or {}).get("ready"):
        return None
    p = c["params"]
    second = int(c["elapsed"])
    if not p["entry_start"] <= second <= p["signal_end"]:
        return None
    spot, price = c.get("spot"), c.get("price")
    if spot is None or price is None:
        return None
    # 每秒只保存决策当时可见的值。漏采不补点，不把跨缺口的跳变计为一秒波动。
    r = price.at(0, max_age_seconds=6)
    s = spot.at(0, max_age_seconds=3)
    state = c["state"]["round"]
    if state.get("segment") != price.segment_id:
        state.clear()
        state["segment"] = price.segment_id
    tape = state.setdefault("ticks", {})
    if second in tape:
        return None
    tape[second] = (r, s)
    if second < p["signal_start"] or not _ok(r) or not _ok(s) or not _ok(c.get("target")):
        return None
    side = "up" if r > c["target"] else "down"
    sign = 1 if side == "up" else -1
    ask, bid = c.get(side + "_ask"), c.get(side + "_bid")
    if not _ok(ask) or not _ok(bid) or not 0 < bid < ask < 1:
        return None
    if not p["min_entry_ask"] <= ask <= p["max_entry_ask"] or ask - bid > p["max_spread"]:
        return None
    fee = c.get("fee_rate_bps")
    if not _ok(fee) or not 0 <= fee <= 200:
        return None
    changes, basis = [], []
    for t in range(second, max(0, second-120), -1):
        now, spot_now = tape.get(t, (None, None))
        prev = tape.get(t-1, (None, None))[0]
        if _ok(now) and _ok(prev):
            changes.append((t, (now-prev)**2))
        if t > second - 50 and _ok(now) and _ok(spot_now):
            basis.append(spot_now-now)
    if len(changes) < 25 or len(basis) < 25:
        return None
    ref_gap = sign * (r - c["target"])
    spot_gap = sign * (s - statistics.median(basis) - c["target"])
    if min(ref_gap, spot_gap) <= 0:
        return None
    variance = sum(x for t,x in changes) / len(changes)
    scale = max(1., math.sqrt(variance)) * math.sqrt(300-second)

    z = (ref_gap + spot_gap) / (2 * scale)
    probability = 0.5 * math.erfc(-z / math.sqrt(2.))
    edge = probability - (ask+bid)*0.5
    if edge <= p["min_gap"] or probability <= c["fees"].break_even_probability(ask):
        return None
    features = {"z": round(z, 4), "mid_gap": round(edge, 4)}

    recent = [x for t,x in changes if t > second-20]
    if len(recent) < 15 or sum(recent)/len(recent) >= max(1., variance):
        return None
    features["short_variance"] = round(sum(recent)/len(recent), 4)
    return _order(c, side, ask, features)
