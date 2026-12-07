# -*- coding: utf-8 -*-
"""Y4_卖一耗竭_扫档前置（API v3）：同价位卖一数量递减 × 补单不足 × 买一托单确认。

核心量化思路：
1. 严格在同一卖价上测耗竭：从最新盘口快照向回扫描，仅统计连续位于同一 ask 档位（误差 < 1e-6）的深度变化；
   一旦发生跳档即停止计数，绝不将不同价位的深度拼接。
2. 耗竭条件：同一价位至少连续 3 帧、当前卖一量 <= 该段峰值 45%、且期间补单增量 <= 净消耗量的 25%。
3. 用买一分辨方向：卖一变薄同时买一未撤退（bid >= 起点 bid 且 bid_size >= 起点 65%）、现货未明显逆行，
   排除买卖双边同步抽空的流动性枯竭假象；并确保剩余卖一量足以全额成交本单（不追下一档）。
4. 退出规则：只盯紧买一抬高且费后净利 >= 0.06U 兑现；若旧卖价被大幅补回、买一撤退或 12 秒无跟价即平仓。
"""
import math

ENABLED = True

STRATEGY = {
    "name": "Y4_卖一耗竭_扫档前置",
    "mode": "momentum",
    "stake": 1.50,
    "entry_start": 30,
    "entry_end": 265,
    "lookback": 10,
    "trend_lookback": 120,
    "min_speed": 0.0,
    "min_impulse": 0.0,
    "min_distance": 0.0,
    "min_entry_ask": 0.25,
    "max_entry_ask": 0.78,
    "max_spread": 0.02,
    "tp": None,
    "stop_loss": None,
    "exit_remaining": 12,
    "flip_multiple": 0.0,
    "flip_min_impulse": 9999.0,
    "continuous_lookback_seconds": 120,
    "min_clean_rounds": 0,
    # Y4 专属参数
    "scan_window_seconds": 15,
    "min_same_price_frames": 4,
    "min_depletion_seconds": 2.5,
    "min_spot_impulse_sigma": 0.80,
    "max_rem_peak_ratio": 0.35,
    "max_replenish_ratio": 0.25,
    "min_bid_size_ratio": 0.65,
    "depth_multiplier": 1.25,
    "fixed_stake": 1.50,
    "daily_safety_buffer": 0.50,
    "tp_net_usdt": 0.15,
    "trail_arm_usdt": 0.10,
    "trail_dd_usdt": 0.025,
    "replenish_abort_mult": 2.2,
    "bid_retreat_tol": 0.02,
    "max_hold_seconds": 12.0,
}


def _finite(v):
    return isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v)


def _get(obj, key, default=None):
    if obj is None:
        return default
    return obj.get(key, default) if isinstance(obj, dict) else getattr(obj, key, default)


def _depletion_score(snaps, side, p):
    """Inspect contiguous same-ask run ending at the latest snapshot."""
    if len(snaps) < int(p["min_same_price_frames"]):
        return None
    latest = snaps[-1][1]
    ask0 = latest.get(side + "_ask")
    bid0 = latest.get(side + "_bid")
    asz0 = latest.get(side + "_ask_size")
    bsz0 = latest.get(side + "_bid_size")
    if not all(_finite(x) for x in (ask0, bid0, asz0, bsz0)) or ask0 <= 0 or asz0 <= 0:
        return None

    run = []
    for ts, feat in reversed(snaps):
        a = feat.get(side + "_ask")
        b = feat.get(side + "_bid")
        az = feat.get(side + "_ask_size")
        bz = feat.get(side + "_bid_size")
        if not all(_finite(x) for x in (a, b, az, bz)):
            break
        if abs(float(a) - float(ask0)) >= 1e-6:
            break
        run.append((int(ts), float(az), float(b), float(bz)))

    if len(run) < int(p["min_same_price_frames"]):
        return None
    run.reverse()  # chronological order on identical ask0
    if (run[-1][0] - run[0][0]) / 1000.0 < float(p["min_depletion_seconds"]):
        return None

    peak_sz = max(item[1] for item in run)
    if peak_sz <= 0 or float(asz0) > float(p["max_rem_peak_ratio"]) * peak_sz:
        return None
    net_drop = peak_sz - float(asz0)
    if net_drop <= 0:
        return None

    replenish = 0.0
    for i in range(1, len(run)):
        delta = run[i][1] - run[i - 1][1]
        if delta > 0:
            replenish += delta
    if replenish > float(p["max_replenish_ratio"]) * net_drop:
        return None

    start_bid, start_bsz = run[0][2], run[0][3]
    if float(bid0) < start_bid - 1e-6:
        return None
    if start_bsz > 0 and float(bsz0) < float(p["min_bid_size_ratio"]) * start_bsz:
        return None

    depletion_ratio = 1.0 - float(asz0) / peak_sz
    return {
        "ask": float(ask0),
        "bid": float(bid0),
        "ask_sz": float(asz0),
        "peak_sz": peak_sz,
        "frames": len(run),
        "depletion_ratio": depletion_ratio,
    }


def decide(context):
    if not _get(context.get("data_quality"), "ready", True):
        return None

    p = context["params"]
    stake = float(p["fixed_stake"])
    acct = context.get("account") or {}
    rem_risk = acct.get("daily_remaining_risk")
    max_order = float(acct.get("max_order_usdt") or 5.0)
    avail_cash = acct.get("available_cash")
    if _finite(rem_risk) and float(rem_risk) - float(p["daily_safety_buffer"]) + 1e-9 < stake:
        return None
    if _finite(avail_cash) and float(avail_cash) + 1e-9 < stake:
        return None
    if stake > max_order + 1e-9:
        return None

    remaining = context.get("remaining")
    price = context.get("price")
    book = context.get("book")
    fees = context.get("fees")
    if (
        not _finite(remaining)
        or remaining <= float(p["exit_remaining"]) + 8.0
        or price is None
        or book is None
        or fees is None
    ):
        return None

    snaps = book.snapshots(int(p["scan_window_seconds"]))
    if len(snaps) < int(p["min_same_price_frames"]):
        return None

    sigma = price.realized_volatility(window_seconds=60, min_samples=10)
    if not _finite(sigma) or sigma <= 0.05:
        return None

    spot_view = context.get("spot")
    chg_5 = spot_view.change(5) if spot_view is not None else None
    if not _finite(chg_5):
        chg_5 = price.change(5)

    best_pick = None
    for side, direction in (("up", 1.0), ("down", -1.0)):
        if not _finite(chg_5) or float(chg_5) * direction < float(p["min_spot_impulse_sigma"]) * float(sigma) * math.sqrt(5.0):
            continue

        dep = _depletion_score(snaps, side, p)
        if dep is None:
            continue

        ask, bid, ask_sz = dep["ask"], dep["bid"], dep["ask_sz"]
        if not (p["min_entry_ask"] <= ask <= p["max_entry_ask"]) or (ask - bid) > float(p["max_spread"]):
            continue
        if ask_sz * ask < float(p["depth_multiplier"]) * stake:
            continue

        be_prob = fees.break_even_probability(ask)
        if not _finite(be_prob) or be_prob >= 1.0:
            continue

        if best_pick is None or dep["depletion_ratio"] > best_pick["depletion_ratio"]:
            dep["side"] = side
            best_pick = dep

    if best_pick is None:
        return None

    return {
        "side": best_pick["side"],
        "amount": stake,
        "hold_to_settlement": False,
        "reason": f"Y4_depl={best_pick['depletion_ratio']:.2f}_n={best_pick['frames']}_ask={best_pick['ask']:.2f}",
        "metadata": {
            "entry_ask": best_pick["ask"],
            "entry_bid": best_pick["bid"],
            "entry_ask_sz": best_pick["ask_sz"],
            "frames": best_pick["frames"],
        },
    }


def should_exit(context):
    p = context["params"]
    position = context.get("position") or {}
    side = position.get("side")
    if side not in ("up", "down"):
        return None

    net_profit = context.get("net_profit")
    peak_profit = context.get("peak_net_profit")
    dd = position.get("drawdown_from_peak")
    age = position.get("age_seconds")
    remaining = context.get("remaining")
    meta = position.get("metadata") or {}

    if _finite(net_profit) and float(net_profit) >= float(p["tp_net_usdt"]):
        return "Y4_bid_step_take_profit"

    if (
        _finite(peak_profit)
        and float(peak_profit) >= float(p["trail_arm_usdt"])
        and _finite(dd)
        and float(dd) >= float(p["trail_dd_usdt"])
    ):
        return "Y4_depl_trailing_lock"

    cur_ask = context.get(side + "_ask")
    cur_ask_sz = context.get(side + "_ask_size")
    entry_ask = meta.get("entry_ask")
    entry_ask_sz = meta.get("entry_ask_sz")
    if (
        _finite(cur_ask)
        and _finite(cur_ask_sz)
        and _finite(entry_ask)
        and _finite(entry_ask_sz)
        and abs(float(cur_ask) - float(entry_ask)) < 1e-6
        and float(cur_ask_sz) >= float(p["replenish_abort_mult"]) * float(entry_ask_sz)
    ):
        return "Y4_ask_replenished_abort"

    cur_bid = context.get(side + "_bid")
    entry_bid = meta.get("entry_bid")
    if _finite(cur_bid) and _finite(entry_bid) and float(cur_bid) <= float(entry_bid) - float(p["bid_retreat_tol"]):
        return "Y4_bid_retreat_abort"

    if _finite(age) and float(age) >= float(p["max_hold_seconds"]) and _finite(net_profit) and float(net_profit) <= 0.01:
        return "Y4_no_bid_follow_timeout"

    if _finite(remaining) and float(remaining) <= float(p["exit_remaining"]):
        return "Y4_pre_expiry_exit"

    return None
