# -*- coding: utf-8 -*-
"""Y6_冲击接力_跳跃第二脚（API v3）：第一跳建立新价区 × 短暂停顿不回吐 × 第二脚先于盘口。

核心量化思路：
1. 识别独立第一跳：用跳跃发生之前的现货波动（strictly prior to [t-3s, t]）作为基线 sigma_pre，
   当 3 秒现货净位移 >= 3.0 * sigma_pre * sqrt(3) 时标记第一跳，不拿跳后暴增的波动率倒算。
2. 观察是否留下新价区（停顿期 2~10 秒）：第一跳后的回撤不超过第一跳幅度的 50%，同时 Chainlink
   开始向同侧挪动（确认并非单点坏价）。
3. 第二脚触发：当去偏现货 S* 再次越过第一跳极值（创新极值），且对应合约卖一仍停留在停顿期报价
   附近（ask <= pause_ask + 0.03）时，固定小仓 1.50U 买同方向。
4. 退出：卖给第二波补价（止盈或移动锁利）；若 S* 跌回停顿回撤极值另一侧则立即认定第二脚失败。
"""
import math
import statistics

ENABLED = True

STRATEGY = {
    "name": "Y6_冲击接力_跳跃第二脚",
    "mode": "momentum",
    "stake": 1.50,
    "entry_start": 40,
    "entry_end": 260,
    "lookback": 10,
    "trend_lookback": 180,
    "min_speed": 0.0,
    "min_impulse": 0.0,
    "min_distance": 0.0,
    "min_entry_ask": 0.35,
    "max_entry_ask": 0.78,
    "max_spread": 0.03,
    "tp": None,
    "stop_loss": None,
    "exit_remaining": 12,
    "flip_multiple": 0.0,
    "flip_min_impulse": 9999.0,
    "continuous_lookback_seconds": 180,
    "min_clean_rounds": 0,
    # Y6 专属参数
    "pre_jump_vol_window": 120,
    "jump_sigma_mult": 3.0,
    "pause_min_seconds": 2.0,
    "pause_max_seconds": 10.0,
    "pause_expire_seconds": 12.0,
    "max_retrace_ratio": 0.50,
    "max_pause_ask_drift": 0.03,
    "depth_multiplier": 1.5,
    "fixed_stake": 1.50,
    "daily_safety_buffer": 0.50,
    "tp_net_usdt": 0.12,
    "trail_arm_usdt": 0.08,
    "trail_dd_usdt": 0.04,
    "max_hold_seconds": 25.0,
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


def _pre_jump_sigma(spot_view, now_ms, window_seconds):
    cutoff_ms = now_ms - 3000
    pts = [(st, px) for st, px in spot_view.points(window_seconds + 4) if st <= cutoff_ms and _finite(px)]
    if len(pts) < 15:
        return None
    sq = el = 0.0
    steps = 0
    for (t0, p0), (t1, p1) in zip(pts, pts[1:]):
        dt = (t1 - t0) / 1000.0
        if 0 < dt <= 5.0:
            sq += (p1 - p0) ** 2
            el += dt
            steps += 1
    if steps < 10 or el <= 0:
        return None
    sigma = math.sqrt(sq / el)
    return sigma if sigma > 0.05 else None


def decide(context):
    if not _get(context.get("data_quality"), "ready", True):
        return None

    p = context["params"]
    ref = context.get("reference")
    remaining = context.get("remaining")
    price = context.get("price")
    spot_view = context.get("spot")
    fees = context.get("fees")
    if not all(_finite(x) for x in (ref, remaining)) or price is None or spot_view is None or fees is None:
        return None

    s_star, _ = _compute_s_star(context)
    if not _finite(s_star):
        return None

    now_ms = spot_view.now_ms
    rstate = context["state"]["round"]
    if rstate.get("y6_fired"):
        return None

    jump = rstate.get("y6_jump")
    if jump is None:
        chg_3 = spot_view.change(3)
        if not _finite(chg_3) or chg_3 == 0:
            return None
        sigma_pre = _pre_jump_sigma(spot_view, now_ms, int(p["pre_jump_vol_window"]))
        if not _finite(sigma_pre):
            return None
        if abs(float(chg_3)) >= float(p["jump_sigma_mult"]) * sigma_pre * math.sqrt(3.0):
            direction = 1.0 if chg_3 > 0 else -1.0
            side = "up" if direction > 0 else "down"
            rstate["y6_jump"] = {
                "t_ms": now_ms,
                "dir": direction,
                "side": side,
                "extreme_px": s_star,
                "retrace_extreme": s_star,
                "jump_size": abs(float(chg_3)),
                "ref_at_jump": float(ref),
                "pause_ask": context.get(side + "_ask"),
            }
        return None

    pause_age = (now_ms - jump["t_ms"]) / 1000.0
    direction = jump["dir"]
    side = jump["side"]

    # 更新回撤极值，检验是否回吐超过 50%
    if direction > 0:
        jump["retrace_extreme"] = min(jump["retrace_extreme"], s_star)
        retrace = jump["extreme_px"] - jump["retrace_extreme"]
    else:
        jump["retrace_extreme"] = max(jump["retrace_extreme"], s_star)
        retrace = jump["retrace_extreme"] - jump["extreme_px"]

    if pause_age > float(p["pause_expire_seconds"]) or retrace > float(p["max_retrace_ratio"]) * jump["jump_size"]:
        rstate.pop("y6_jump", None)
        return None

    if pause_age < float(p["pause_min_seconds"]) or pause_age > float(p["pause_max_seconds"]):
        return None

    # 更新停顿期基准卖一（仅当未创新极值时取停顿低点/稳态报价）
    cur_ask = context.get(side + "_ask")
    if jump.get("pause_ask") is None and _finite(cur_ask):
        jump["pause_ask"] = float(cur_ask)

    # 第二脚触发：现货再次越过第一跳极值 + Chainlink 开始朝同侧挪动
    if (s_star - jump["extreme_px"]) * direction <= 0.0:
        return None
    if (float(ref) - jump["ref_at_jump"]) * direction <= 0.0:
        return None

    if remaining <= float(p["exit_remaining"]) + 10.0:
        return None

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

    ask = cur_ask
    bid = context.get(side + "_bid")
    if not _finite(ask) or not _finite(bid) or ask < bid:
        return None
    if not (p["min_entry_ask"] <= float(ask) <= p["max_entry_ask"]) or (float(ask) - float(bid)) > float(p["max_spread"]):
        return None
    pause_ask = jump.get("pause_ask")
    if _finite(pause_ask) and (float(ask) - float(pause_ask)) > float(p["max_pause_ask_drift"]):
        return None

    be_prob = fees.break_even_probability(float(ask))
    if not _finite(be_prob) or be_prob >= 1.0:
        return None

    ask_size = context.get(side + "_ask_size")
    if _finite(ask_size) and float(ask_size) * float(ask) < float(p["depth_multiplier"]) * stake:
        return None

    rstate["y6_fired"] = True
    rstate.pop("y6_jump", None)
    return {
        "side": side,
        "amount": stake,
        "hold_to_settlement": False,
        "reason": f"Y6_leg2_j={jump['jump_size']:.1f}_ask={ask:.2f}",
        "metadata": {
            "retrace_extreme": round(jump["retrace_extreme"], 2),
            "jump_extreme": round(jump["extreme_px"], 2),
            "jump_size": round(jump["jump_size"], 2),
            "entry_ask": float(ask),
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
    meta = position.get("metadata") or {}

    s_star, _ = _compute_s_star(context)
    retrace_ext = meta.get("retrace_extreme")
    if _finite(s_star) and _finite(retrace_ext):
        if (s_star - float(retrace_ext)) * direction < 0.0:
            return "Y6_leg2_retrace_fail"

    if _finite(net_profit) and float(net_profit) >= float(p["tp_net_usdt"]):
        return "Y6_leg2_take_profit"

    if (
        _finite(peak_profit)
        and float(peak_profit) >= float(p["trail_arm_usdt"])
        and _finite(dd)
        and float(dd) >= float(p["trail_dd_usdt"])
    ):
        return "Y6_leg2_trailing_lock"

    if _finite(age) and float(age) >= float(p["max_hold_seconds"]):
        return "Y6_leg2_timeout"

    if _finite(remaining) and float(remaining) <= float(p["exit_remaining"]):
        return "Y6_pre_expiry_exit"

    return None
