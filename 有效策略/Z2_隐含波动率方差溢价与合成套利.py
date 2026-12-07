# -*- coding: utf-8 -*-
"""Z2_隐含波动率_方差溢价套利（API v3）：隐含波动率反解 × 方差风险溢价（VRP）× 合成平价套利。

核心量化思路（波动率定价误差 Alpha，独立闭环）：
1. 腿 B（合成平价低频套利）：监控 up_ask + down_ask <= 0.975（存在双边卖一折价，且剩余 >= 20s）；
   说明：当前 API v3 引擎每局持有单一方向仓位，因此腿 B 买入相对模型更低估的一侧（<= 2.25U，
   对应双边总预算 <= 4.50U），并在双边平价回归（sum >= 0.992）或达到利润时提前平仓。
2. 腿 A（方差风险溢价 VRP，100~240s，剩余 >= 60s）：
   - 将 up_ask 与 1 - down_ask 分别通过标准正态逆 CDF 反解隐含波动率 sigma_imp_up / sigma_imp_down；
   - 单因子一致性闸门：若两侧反解相差 > 30%，说明盘口非单因子结构（有人扫单/挂墙），直接弃权。
   - VRP = sigma_imp / sigma_rv > 1.25 且领先明确（|z_rv| >= 0.65）：盘口把波动定贵，买入领先侧
     持有到期（卖波动率收溢价），仓位随 VRP 从 2.0U 升至 3.5U。
   - VRP < 0.80 且 30 秒箱体压缩：盘口把波动定便宜，沿 10 秒现货斜率小仓买扩张（1.2~1.5U）；
     若价格缩回原箱体立即认输平仓。
3. 严守最后 20 秒硬性回避（pin risk）与 API v3 账户日内风控约束。
"""
import math
import statistics

ENABLED = True

STRATEGY = {
    "name": "Z2_隐含波动率_方差溢价套利",
    "mode": "momentum",
    "stake": 2.00,
    "entry_start": 60,
    "entry_end": 240,
    "lookback": 15,
    "trend_lookback": 180,
    "min_speed": 0.0,
    "min_impulse": 0.0,
    "min_distance": 0.0,
    "min_entry_ask": 0.15,
    "max_entry_ask": 0.85,
    "max_spread": 0.03,
    "tp": None,
    "stop_loss": None,
    "exit_remaining": 0,
    "flip_multiple": 0.0,
    "flip_min_impulse": 9999.0,
    "continuous_lookback_seconds": 180,
    "min_clean_rounds": 0,
    # Z2 专属参数
    "parity_sum_max": 0.975,
    "parity_exit_sum": 0.992,
    "parity_leg_max_stake": 2.25,
    "leg_a_start": 100,
    "leg_a_min_remaining": 60.0,
    "max_iv_mismatch": 0.30,
    "short_vrp_min": 1.25,
    "long_vrp_max": 0.80,
    "min_lead_z": 0.65,
    "leg_a_ask_min": 0.55,
    "leg_a_ask_max": 0.85,
    "leg_a_max_spread": 0.02,
    "long_vol_ask_min": 0.35,
    "long_vol_ask_max": 0.72,
    "box_compress_ratio": 0.75,
    "min_stake": 1.00,
    "base_vrp_stake": 2.00,
    "max_vrp_stake": 3.50,
    "daily_safety_buffer": 0.50,
}

_NORM_INV = statistics.NormalDist().inv_cdf
_SQRT_5 = math.sqrt(5.0)
_SCALE_T5 = math.sqrt(5.0 / 3.0)


def _finite(v):
    return isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v)


def _get(obj, key, default=None):
    if obj is None:
        return default
    return obj.get(key, default) if isinstance(obj, dict) else getattr(obj, key, default)


def _t5_cdf(x):
    r = math.sqrt(x * x + 5.0)
    s = x / r
    c = _SQRT_5 / r
    return 0.5 + (math.atan2(x, _SQRT_5) + s * c + (2.0 / 3.0) * s * (c ** 3)) / math.pi


def _lead_px(context):
    ref = context.get("reference")
    sp = context.get("spot_price")
    sv = context.get("spot")
    pv = context.get("price")
    if _finite(sp) and sv is not None and pv is not None:
        pts = sv.points(60)
        diffs = []
        for st, val in pts[::2]:
            if _finite(val):
                rv = pv.value_at_ms(st, max_age_ms=3000)
                if _finite(rv):
                    diffs.append(float(val) - float(rv))
        basis = statistics.median(diffs) if len(diffs) >= 5 else context.get("spot_basis")
        if _finite(basis):
            return float(sp) - float(basis)
    return float(ref) if _finite(ref) else None


def _box_width(series, start_ms, end_ms):
    vals = [float(px) for st, px in series.points(185) if start_ms <= st <= end_ms and _finite(px)]
    if len(vals) < 6:
        return None
    return min(vals), max(vals), max(vals) - min(vals)


def _implied_vol(dist, rem, prob):
    if not (0.04 < prob < 0.96) or rem <= 0:
        return None
    z = _NORM_INV(prob)
    if not _finite(z) or abs(z) < 0.10 or dist * z <= 0.0:
        return None
    sig = dist / (math.sqrt(rem) * z)
    return sig if _finite(sig) and sig > 0 else None


def decide(context):
    if not _get(context.get("data_quality"), "ready", True):
        return None

    p = context["params"]
    acct = context.get("account") or {}
    rem_risk = acct.get("daily_remaining_risk")
    max_order = float(acct.get("max_order_usdt") or 5.0)
    avail_cash = acct.get("available_cash")
    safe_budget = (float(rem_risk) - float(p["daily_safety_buffer"])) if _finite(rem_risk) else 5.0
    if _finite(avail_cash):
        safe_budget = min(safe_budget, float(avail_cash))
    min_stake = float(p["min_stake"])
    if safe_budget + 1e-9 < min_stake:
        return None

    elapsed = context.get("elapsed")
    remaining = context.get("remaining")
    target = context.get("target")
    price = context.get("price")
    fees = context.get("fees")
    if not all(_finite(x) for x in (elapsed, remaining, target)) or float(remaining) <= 20.0 or price is None or fees is None:
        return None

    lead_px = _lead_px(context)
    if not _finite(lead_px):
        return None

    spot_view = context.get("spot")
    vols = [
        price.realized_volatility(window_seconds=30, min_samples=8),
        price.realized_volatility(window_seconds=180, min_samples=20),
    ]
    if spot_view is not None:
        vols.append(spot_view.realized_volatility(window_seconds=30, min_samples=8))
    valid_v = [float(v) for v in vols if _finite(v) and v > 0.05]
    if not valid_v:
        return None
    sigma_rv = max(valid_v)

    ua = context.get("up_ask")
    ub = context.get("up_bid")
    da = context.get("down_ask")
    db = context.get("down_bid")
    if not all(_finite(x) for x in (ua, ub, da, db)) or ua < ub or da < db:
        return None

    # 腿 B：合成平价折价套利（低频优先检测）
    pair_sum = float(ua) + float(da)
    if pair_sum <= float(p["parity_sum_max"]):
        uas = context.get("up_ask_size")
        das = context.get("down_ask_size")
        stake_b = round(min(float(p["parity_leg_max_stake"]), max_order, safe_budget), 2)
        if stake_b >= min_stake:
            if (not _finite(uas) or float(uas) * float(ua) >= stake_b) and (not _finite(das) or float(das) * float(da) >= stake_b):
                z_rv = (float(lead_px) - float(target)) / (sigma_rv * math.sqrt(float(remaining)))
                p_up = _t5_cdf(z_rv * _SCALE_T5)
                side_b = "up" if (p_up - float(ua)) >= ((1.0 - p_up) - float(da)) else "down"
                ask_b = float(ua) if side_b == "up" else float(da)
                be_b = fees.break_even_probability(ask_b)
                if _finite(be_b) and be_b < 1.0:
                    return {
                        "side": side_b,
                        "amount": stake_b,
                        "hold_to_settlement": False,
                        "reason": f"Z2_legB_sum={pair_sum:.3f}_ask={ask_b:.2f}",
                        "metadata": {"leg": "B_parity", "pair_sum": round(pair_sum, 4)},
                    }

    # 腿 A：隐含波动率 VRP 主力（100~240s，剩余 >= 60s）
    if float(elapsed) < float(p["leg_a_start"]) or float(remaining) < float(p["leg_a_min_remaining"]):
        return None

    dist = float(lead_px) - float(target)
    if abs(dist) <= 1e-6:
        return None

    sig_imp_up = _implied_vol(dist, float(remaining), float(ua))
    sig_imp_dn = _implied_vol(dist, float(remaining), 1.0 - float(da))
    if sig_imp_up is None or sig_imp_dn is None:
        return None

    sig_imp_mid = 0.5 * (sig_imp_up + sig_imp_dn)
    mismatch = abs(sig_imp_up - sig_imp_dn) / max(1e-9, sig_imp_mid)
    if mismatch > float(p["max_iv_mismatch"]):
        return None

    vrp = sig_imp_mid / sigma_rv
    z_rv = dist / (sigma_rv * math.sqrt(float(remaining)))

    # 分支 A1：VRP > 1.25（盘口定贵波动 -> 买领先侧持有到期收溢价）
    if vrp > float(p["short_vrp_min"]) and abs(z_rv) >= float(p["min_lead_z"]):
        side = "up" if z_rv > 0 else "down"
        ask = float(ua) if side == "up" else float(da)
        bid = float(ub) if side == "up" else float(db)
        if not (p["leg_a_ask_min"] <= ask <= p["leg_a_ask_max"]) or (ask - bid) > float(p["leg_a_max_spread"]) + 1e-9:
            return None
        be = fees.break_even_probability(ask)
        if not _finite(be) or be >= 1.0:
            return None
        desired = float(p["base_vrp_stake"]) + min(1.50, max(0.0, vrp - float(p["short_vrp_min"])) * 1.50)
        stake = round(min(float(p["max_vrp_stake"]), max_order, safe_budget, desired), 2)
        if stake < min_stake:
            return None
        return {
            "side": side,
            "amount": stake,
            "hold_to_settlement": True,
            "reason": f"Z2_short_vrp={vrp:.2f}_ask={ask:.2f}",
            "metadata": {"leg": "A1_short_vrp", "vrp": round(vrp, 3), "mismatch": round(mismatch, 3)},
        }

    # 分支 A2：VRP < 0.80（盘口定便宜波动）+ 30s 压缩箱体 -> 小仓买扩展
    if vrp < float(p["long_vrp_max"]):
        src = spot_view if spot_view is not None else price
        now_ms = src.now_ms
        cur_box = _box_width(src, now_ms - 30000, now_ms)
        if cur_box is None:
            return None
        box_lo, box_hi, w_cur = cur_box
        priors = []
        for k in range(1, 5):
            bw = _box_width(src, now_ms - (k + 1) * 30000, now_ms - k * 30000)
            if bw is not None and bw[2] > 0:
                priors.append(bw[2])
        if len(priors) < 2 or w_cur > float(p["box_compress_ratio"]) * statistics.median(priors):
            return None

        slope_10 = src.slope(10)
        if not _finite(slope_10) or slope_10 == 0:
            return None
        side = "up" if slope_10 > 0 else "down"
        ask = float(ua) if side == "up" else float(da)
        bid = float(ub) if side == "up" else float(db)
        if not (p["long_vol_ask_min"] <= ask <= p["long_vol_ask_max"]) or (ask - bid) > float(p["max_spread"]) + 1e-9:
            return None
        be = fees.break_even_probability(ask)
        if not _finite(be) or be >= 1.0:
            return None
        stake = round(min(1.50, max_order, safe_budget), 2)
        if stake < min_stake:
            return None
        return {
            "side": side,
            "amount": stake,
            "hold_to_settlement": False,
            "reason": f"Z2_long_vrp={vrp:.2f}_ask={ask:.2f}",
            "metadata": {
                "leg": "A2_long_vol",
                "vrp": round(vrp, 3),
                "box_lo": round(box_lo, 2),
                "box_hi": round(box_hi, 2),
            },
        }

    return None


def should_exit(context):
    p = context["params"]
    position = context.get("position") or {}
    side = position.get("side")
    meta = position.get("metadata") or {}
    leg = meta.get("leg")
    if side not in ("up", "down"):
        return None

    net_profit = context.get("net_profit")
    age = position.get("age_seconds")
    remaining = context.get("remaining")

    if leg == "B_parity":
        ua, da = context.get("up_ask"), context.get("down_ask")
        if _finite(ua) and _finite(da) and (float(ua) + float(da)) >= float(p["parity_exit_sum"]):
            if _finite(net_profit) and float(net_profit) > 0.02:
                return "Z2_legB_parity_converged"
        if _finite(net_profit) and float(net_profit) >= 0.06:
            return "Z2_legB_take_profit"
        if _finite(age) and float(age) >= 20.0:
            return "Z2_legB_timeout"
        if _finite(remaining) and float(remaining) <= 15.0:
            return "Z2_legB_pre_expiry"
        return None

    if leg == "A2_long_vol":
        px = context.get("spot_price")
        if not _finite(px):
            px = context.get("reference")
        box_lo, box_hi = meta.get("box_lo"), meta.get("box_hi")
        if _finite(px) and _finite(box_lo) and _finite(box_hi) and _finite(age) and float(age) >= 4.0:
            if float(box_lo) <= float(px) <= float(box_hi):
                return "Z2_vol_expand_box_reentry_stop"
        if _finite(net_profit) and float(net_profit) >= 0.14:
            return "Z2_long_vol_take_profit"
        if _finite(remaining) and float(remaining) <= 20.0:
            return "Z2_long_vol_pre_expiry"
        return None

    return None
