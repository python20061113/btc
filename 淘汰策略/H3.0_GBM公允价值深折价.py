# -*- coding: utf-8 -*-
"""H3.0_GBM公允价值深折价
源自图二“公允价值模型 (Fair Value Model)”：
1. 使用零漂移数字期权公式 pi_t = Phi(ln(S_t / K) / (sigma_log * sqrt(tau))) 计算理论胜率；
2. 仅当市场卖一价相对理论胜率出现 >= 0.08（8 美分以上）显著折价、且扣除双边滑点与动态手续费后边际 >= +5% 时买入；
3. 严防溢价追高，[0.35, 0.82] 区间全天候运行并持有到期。
"""
import math

ENABLED = True

STRATEGY = {
    "name": "H3.0_GBM公允价值深折价",
    "mode": "momentum",
    "stake": 1.5,
    "entry_start": 90,
    "entry_end": 265,
    "lookback": 15,
    "trend_lookback": 180,
    "min_speed": 0.0,
    "min_impulse": 0.0,
    "min_distance": 0.0,
    "min_entry_ask": 0.35,
    "max_entry_ask": 0.82,
    "max_spread": 0.03,
    "tp": None,
    "stop_loss": None,
    "exit_remaining": 0,
    "flip_multiple": 0.0,
    "flip_min_impulse": 9999.0,
    "continuous_lookback_seconds": 180,
    "min_clean_rounds": 0,
    "series": "H",
    "category": "公允价值",
    "version": "3.0",
    "source_family": "H3_GBM_Discount",
    "min_stake": 1.0,
    "max_stake": 1.5,
    "daily_safety_buffer": 0.5,
    "allow_reentry": False,
    "slippage_buffer": 0.02,
    "depth_multiplier": 1.3,
    "family_principle": "零漂移BS数字期权公允定价折价捕捉",
    "engine_revision": "对数波动率零漂移Phi定价+相对卖一折价>=0.08且含费EV>=5%",
}

_SQRT2 = 1.4142135623730951


def _finite(v):
    return isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v)


def _gauss_cdf(x):
    return 0.5 * (1.0 + math.erf(x / _SQRT2))


def decide(context):
    if not (context.get("data_quality") or {}).get("ready", False) or context.get("position"):
        return None
    p = context["params"]
    el = context.get("elapsed")
    rem = context.get("remaining")
    ref = context.get("reference")
    target = context.get("target")
    if not all(_finite(v) for v in (el, rem, ref, target)) or rem <= 15.0 or ref <= 0 or target <= 0:
        return None
    if not p["entry_start"] <= el <= p["entry_end"]:
        return None

    pv = context.get("price")
    sp = context.get("spot")
    fees = context.get("fees")
    if pv is None or sp is None or fees is None:
        return None
    if not pv.has_continuous(180) or not sp.has_continuous(120):
        return None

    fair_sp = pv.fair_spot(sp, window_seconds=60, min_samples=15, max_age_ms=2000)
    if not _finite(fair_sp) or fair_sp <= 0:
        return None

    d_ref = float(ref) - float(target)
    d_sp = float(fair_sp) - float(target)
    if d_ref * d_sp <= 0.0:
        return None
    side = "up" if d_ref > 0.0 else "down"
    direction = 1.0 if side == "up" else -1.0

    rv180 = pv.realized_volatility(window_seconds=180, min_samples=20)
    rv60 = pv.realized_volatility(window_seconds=60, min_samples=15)
    if not _finite(rv180) or not _finite(rv60):
        return None
    sigma = max(float(rv180), float(rv60))
    if not (0.15 <= sigma <= 6.5):
        return None

    ask = context.get(side + "_ask")
    bid = context.get(side + "_bid")
    depth = context.get(side + "_ask_size")
    if not all(_finite(v) for v in (ask, bid, depth)) or not 0 < bid <= ask < 1:
        return None
    if not (p["min_entry_ask"] <= ask <= p["max_entry_ask"]) or ask - bid > p["max_spread"] + 1e-9:
        return None

    cons_spot = float(target) + direction * min(abs(d_ref), abs(d_sp))
    sigma_log = sigma / float(target)
    z_log = direction * math.log(cons_spot / float(target)) / (sigma_log * math.sqrt(float(rem)))
    pi_t = _gauss_cdf(z_log)

    discount = pi_t - float(ask)
    if discount < 0.080:
        return None

    be = fees.break_even_probability(float(ask))
    if not _finite(be):
        return None
    ev = pi_t - float(be)
    if ev < 0.050:
        return None

    acct = context.get("account") or {}
    limits = [float(p["stake"])]
    for k in ("available_cash", "max_order_usdt"):
        if _finite(acct.get(k)):
            limits.append(float(acct[k]))
    if _finite(acct.get("daily_remaining_risk")):
        limits.append(max(0.0, float(acct["daily_remaining_risk"]) - float(p["daily_safety_buffer"])))
    amount = math.floor((min(limits) + 1e-9) * 100.0) / 100.0
    if amount < float(p["min_stake"]) or float(depth) * float(ask) < float(p["depth_multiplier"]) * amount:
        return None

    return {
        "side": side,
        "amount": amount,
        "hold_to_settlement": True,
        "reason": f"H3.0_gbm_disc={discount:+.3f}_ev={ev:+.3f}_ask={ask:.2f}",
        "metadata": {"pi_t": round(pi_t, 4), "discount": round(discount, 4), "ev": round(ev, 4)},
    }
