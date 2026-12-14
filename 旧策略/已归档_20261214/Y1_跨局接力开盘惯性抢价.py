# -*- coding: utf-8 -*-
"""Y1_跨局接力_开盘惯性抢价（API v3）：上一局末段动量 × 新局目标价重置 × 开盘赔率滞后。

核心量化思路：
1. 统一去偏口径：S* = spot_price - median_60s(spot - reference)，用 S* 与新局目标价 K 比较。
2. 提取上一局尾速：从换局前 20 秒（[start-20s, start]）去偏现货路径计算净位移、最后 5 秒速度与
   路径效率 = |净位移| / 逐秒绝对位移之和；要求效率 > 0.65、最后 5 秒未减速反向且动量显著。
3. 新局抢第一口（2~15s）：若 S* 沿原方向离开新目标价 K、近期未逆转，且对应合约卖一仍处于
   0.45~0.58（尚未被开盘盘口直接抬到高价），则固定小仓 1.50U 抢入。
4. 短线退出：持仓 5~20 秒观察可成交买一跟价兑现；若 S* 退回目标线或 20 秒内未跟价即主动平仓。
"""
import math
import statistics

ENABLED = True

STRATEGY = {
    "name": "Y1_跨局接力_开盘惯性抢价",
    "mode": "momentum",
    "stake": 1.50,
    "entry_start": 2,
    "entry_end": 15,
    "lookback": 10,
    "trend_lookback": 60,
    "min_speed": 0.0,
    "min_impulse": 0.0,
    "min_distance": 0.0,
    "min_entry_ask": 0.45,
    "max_entry_ask": 0.58,
    "max_spread": 0.03,
    "tp": None,
    "stop_loss": None,
    "exit_remaining": 10,
    "flip_multiple": 0.0,
    "flip_min_impulse": 9999.0,
    "continuous_lookback_seconds": 60,
    "min_clean_rounds": 0,
    # Y1 专属参数
    "min_efficiency": 0.65,
    "min_tail_sigma": 0.80,
    "decel_ratio": 0.75,
    "depth_multiplier": 1.5,
    "fixed_stake": 1.50,
    "daily_safety_buffer": 0.50,
    "tp_net_usdt": 0.08,
    "tp_bid_gain": 0.06,
    "trail_arm_usdt": 0.06,
    "trail_dd_usdt": 0.03,
    "max_hold_seconds": 20.0,
}


def _finite(v):
    return isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v)


def _get(obj, key, default=None):
    if obj is None:
        return default
    return obj.get(key, default) if isinstance(obj, dict) else getattr(obj, key, default)


def _estimate_basis_median(spot_view, price_view, window_seconds, fallback_basis):
    if spot_view is None or price_view is None:
        return float(fallback_basis) if _finite(fallback_basis) else None
    pts = spot_view.points(window_seconds)
    diffs = []
    for st, sp in pts[::2]:
        if not _finite(sp):
            continue
        rv = price_view.value_at_ms(st, max_age_ms=3000)
        if _finite(rv):
            diffs.append(float(sp) - float(rv))
    if len(diffs) >= 5:
        return statistics.median(diffs)
    return float(fallback_basis) if _finite(fallback_basis) else None


def _compute_s_star(context):
    spot_price = context.get("spot_price")
    if not _finite(spot_price):
        return None, None
    basis_med = _estimate_basis_median(
        context.get("spot"), context.get("price"), 60, context.get("spot_basis")
    )
    if not _finite(basis_med):
        return None, None
    return float(spot_price) - float(basis_med), float(basis_med)


def _sigma_eff(price_view, spot_view):
    vols = []
    if price_view is not None:
        vols.append(price_view.realized_volatility(window_seconds=20, min_samples=6))
        vols.append(price_view.realized_volatility(window_seconds=60, min_samples=15))
    if spot_view is not None:
        vols.append(spot_view.realized_volatility(window_seconds=20, min_samples=6))
        vols.append(spot_view.realized_volatility(window_seconds=60, min_samples=15))
    valid = [float(v) for v in vols if _finite(v) and v > 0.05]
    return max(valid) if valid else None


def _sample_1s(points, start_ms, end_ms):
    out = []
    cur_sec = None
    for st, px in points:
        if not _finite(px) or st < start_ms or st > end_ms:
            continue
        sec = int(st // 1000)
        if cur_sec != sec:
            out.append((int(st), float(px)))
            cur_sec = sec
        else:
            out[-1] = (int(st), float(px))
    return out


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

    elapsed = context.get("elapsed")
    remaining = context.get("remaining")
    target = context.get("target")
    price = context.get("price")
    spot_view = context.get("spot")
    fees = context.get("fees")
    r_info = context.get("round") or {}
    start_s = _get(r_info, "start")
    if (
        not all(_finite(x) for x in (elapsed, remaining, target, start_s))
        or remaining <= float(p["exit_remaining"]) + 10.0
        or price is None
        or spot_view is None
        or fees is None
    ):
        return None

    s_star, basis_med = _compute_s_star(context)
    if not _finite(s_star):
        return None

    sigma = _sigma_eff(price, spot_view)
    if not _finite(sigma):
        return None

    start_ms = int(float(start_s) * 1000)
    pts_20 = _sample_1s(spot_view.points(float(elapsed) + 25.0), start_ms - 20000, start_ms)
    if len(pts_20) < 12:
        return None
    net_20 = pts_20[-1][1] - pts_20[0][1]
    path_20 = sum(abs(pts_20[i][1] - pts_20[i - 1][1]) for i in range(1, len(pts_20)))
    if path_20 <= 1e-9:
        return None
    eff = abs(net_20) / path_20
    if eff <= float(p["min_efficiency"]):
        return None
    if abs(net_20) < float(p["min_tail_sigma"]) * sigma * math.sqrt(20.0):
        return None

    pts_5 = [pt for pt in pts_20 if pt[0] >= start_ms - 5500]
    if len(pts_5) < 3:
        return None
    net_5 = pts_5[-1][1] - pts_5[0][1]
    if net_5 * net_20 <= 0.0:
        return None
    dt20 = max(1.0, (pts_20[-1][0] - pts_20[0][0]) / 1000.0)
    dt5 = max(1.0, (pts_5[-1][0] - pts_5[0][0]) / 1000.0)
    if abs(net_5) / dt5 < float(p["decel_ratio"]) * (abs(net_20) / dt20):
        return None

    direction = 1.0 if net_20 > 0 else -1.0
    side = "up" if direction > 0 else "down"

    if (s_star - float(target)) * direction <= 0.0:
        return None
    chg_3 = spot_view.change(3)
    if _finite(chg_3) and float(chg_3) * direction < 0.0:
        return None

    ask = context.get(side + "_ask")
    bid = context.get(side + "_bid")
    if not _finite(ask) or not _finite(bid) or ask < bid:
        return None
    if not (p["min_entry_ask"] <= float(ask) <= p["max_entry_ask"]) or (float(ask) - float(bid)) > float(p["max_spread"]):
        return None

    be_prob = fees.break_even_probability(float(ask))
    if not _finite(be_prob) or be_prob >= 1.0:
        return None

    ask_size = context.get(side + "_ask_size")
    if _finite(ask_size) and float(ask_size) * float(ask) < float(p["depth_multiplier"]) * stake:
        return None

    return {
        "side": side,
        "amount": stake,
        "hold_to_settlement": False,
        "reason": f"Y1_relay_eff={eff:.2f}_ask={ask:.2f}",
        "metadata": {
            "efficiency": round(eff, 4),
            "net_20": round(net_20, 2),
            "net_5": round(net_5, 2),
            "entry_ask": float(ask),
            "basis_med": round(basis_med, 2),
        },
    }


def should_exit(context):
    p = context["params"]
    position = context.get("position") or {}
    side = position.get("side")
    if side not in ("up", "down"):
        return None
    direction = 1.0 if side == "up" else -1.0

    net_profit = context.get("net_profit")
    peak_profit = context.get("peak_net_profit")
    dd = position.get("drawdown_from_peak")
    age = position.get("age_seconds")
    remaining = context.get("remaining")
    target = context.get("target")
    meta = position.get("metadata") or {}

    s_star, _ = _compute_s_star(context)
    if _finite(s_star) and _finite(target) and (s_star - float(target)) * direction <= 0.0:
        return "Y1_spot_crossed_back"

    if _finite(net_profit) and float(net_profit) >= float(p["tp_net_usdt"]):
        return "Y1_relay_take_profit"

    bid = context.get(side + "_bid")
    entry_ask = meta.get("entry_ask")
    if _finite(bid) and _finite(entry_ask) and float(bid) >= float(entry_ask) + float(p["tp_bid_gain"]):
        if _finite(net_profit) and float(net_profit) > 0.03:
            return "Y1_relay_bid_follow_tp"

    if (
        _finite(peak_profit)
        and float(peak_profit) >= float(p["trail_arm_usdt"])
        and _finite(dd)
        and float(dd) >= float(p["trail_dd_usdt"])
    ):
        return "Y1_relay_trailing_lock"

    if _finite(age) and float(age) >= float(p["max_hold_seconds"]):
        return "Y1_relay_20s_timeout"

    if _finite(remaining) and float(remaining) <= float(p["exit_remaining"]):
        return "Y1_pre_expiry_exit"

    return None
