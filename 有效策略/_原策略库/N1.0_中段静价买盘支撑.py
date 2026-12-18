# -*- coding: utf-8 -*-
"""N1.0_中段静价买盘支撑
合约中间价15秒净变化小于1.5分且近10秒买盘持续偏厚，持有到期。仅依赖盘口。
预热阶段仅记录已到达的报价。独立模拟，单局一次，持有到期。
"""
import math
import statistics

ENABLED = True
STRATEGY = {'name': 'N1.0_中段静价买盘支撑',
 'series': 'N',
 'version': '1.0',
 'category': '盘口/支撑',
 'family_principle': '合约中间价15秒净变化小于1.5分且近10秒买盘持续偏厚，持有到期。仅依赖盘口。',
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
 'entry_start': 125,
 'entry_end': 240,
 'signal_start': 140,
 'signal_end': 239,
 'min_entry_ask': 0.72,
 'max_entry_ask': 0.9,
 'min_support': 0.33,
 'max_move': 0.015}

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

    bid, ask = c.get("up_bid"), c.get("up_ask")
    bsz, asz = c.get("up_bid_size"), c.get("up_ask_size")
    if not all(_ok(v) for v in (bid, ask, bsz, asz)) or not 0 < bid < ask < 1 or min(bsz, asz) <= 0:
        return None
    mid, imbalance = (bid+ask)/2, (bsz-asz)/(bsz+asz)
    tape = c["state"]["round"].setdefault("book_mid", {})
    if second in tape:
        return None
    tape[second] = (mid, imbalance)
    if second < p["signal_start"] or second-15 not in tape:
        return None
    move = mid - tape[second-15][0]
    if abs(move) >= p["max_move"]:
        return None
    side = "up" if mid > .5 else "down"
    sign = 1 if side == "up" else -1
    ask, bid = c.get(side + "_ask"), c.get(side + "_bid")
    if not _ok(ask) or not _ok(bid) or not 0 < bid < ask < 1:
        return None
    if not p["min_entry_ask"] <= ask <= p["max_entry_ask"] or ask-bid > p["max_spread"]:
        return None
    if not _ok(c.get("fee_rate_bps")) or not 0 <= c["fee_rate_bps"] <= 200:
        return None

    series = [tape[i][1]*sign for i in range(second-9, second+1) if i in tape]
    if len(series) < 7:
        return None
    support = sum(series)/len(series)
    if support <= p["min_support"]:
        return None
    return _order(c, side, ask, {"mid_change_15": round(move*sign,4),
                                  "bid_support_10": round(support,4)})
