# -*- coding: utf-8 -*-
"""H3.0_亚欧GBM稳态折价凯利

核心逻辑（H3.2 三大痛点精准升级版：仅亚欧扩散时段 + 后半程 180~248s + 脉冲防刺护栏）：
1. 锁定亚欧稳态扩散窗 08:00-21:00 BJT，剔除夜盘跳跃亏损区（实证夜盘 -22.52U）；
2. 入场窗口由 120~248s 收敛到 180~248s（距结算 >= 52s），聚焦实证 78.9% 胜率 / +18.78% ROI 黄金区间；
3. 保留 min(GBM, t4) 保守双保险定价 + 去偏现货同侧 + 60s 跨线 <= 1 + 折价 >= 0.055 + Edge >= 3.0%，新增 vol_ratio <= 2.0 防脉冲，并统一 0.25x 分数凯利（1.5~3.0U）。
"""
import importlib.util
import math
from pathlib import Path

_KS_PATH = Path(__file__).resolve().with_name("_kelly_sizing.py")
_KS_SPEC = importlib.util.spec_from_file_location("_btc_kelly_sizing", str(_KS_PATH))
_KS = importlib.util.module_from_spec(_KS_SPEC)
_KS_SPEC.loader.exec_module(_KS)

_SQRT2 = 1.4142135623730951

ENABLED = True

STRATEGY = {
    "name": "H3.0_亚欧GBM稳态折价凯利",
    "series": "H",
    "version": "3.0",
    "category": "公允价值",
    "source_family": "H3_AE_FatTail_Fav",
    "mode": "momentum",
    "stake": 1.5,
    "min_stake": 1.5,
    "max_stake": 3.0,
    "kelly_bankroll": 40.0,
    "kelly_fraction": 0.25,
    "daily_safety_buffer": 0.5,
    "depth_multiplier": 1.3,
    "entry_start": 180,
    "entry_end": 248,
    "lookback": 15,
    "trend_lookback": 180,
    "continuous_lookback_seconds": 180,
    "min_clean_rounds": 0,
    "min_speed": 0.0,
    "min_impulse": 0.0,
    "min_distance": 0.0,
    "min_entry_ask": 0.50,
    "max_entry_ask": 0.80,
    "max_spread": 0.025,
    "tp": None,
    "stop_loss": None,
    "exit_remaining": 0,
    "flip_multiple": 0.0,
    "flip_min_impulse": 9999.0,
    "allow_reentry": False,
    "min_discount": 0.055,
    "min_edge": 0.030,
    "max_vol_ratio": 2.0,
    "family_principle": "亚欧扩散窗口后半程的正态与厚尾双保险折价捕捉",
    "engine_revision": "仅亚欧(08-21) + 180~248s + vr<=2.0 + 统一0.25x凯利(1.5-3.0U, 锚定40U)",
}


def _gauss_cdf(x):
    return 0.5 * (1.0 + math.erf(x / _SQRT2))


def decide(context):
    if context.get("position") or not (context.get("data_quality") or {}).get("ready", False):
        return None
    hour = _KS.bjt_hour(context)
    if hour is None or not (8 <= hour < 21):
        return None

    p = context["params"]
    el = context.get("elapsed")
    rem = context.get("remaining")
    ref = context.get("reference")
    target = context.get("target")
    if not all(_KS.finite(v) for v in (el, rem, ref, target)) or float(rem) <= 50.0 or float(ref) <= 0.0 or float(target) <= 0.0:
        return None
    if not (p["entry_start"] <= el <= p["entry_end"]):
        return None

    pv = context.get("price")
    sp = context.get("spot")
    fees = context.get("fees")
    if pv is None or sp is None or fees is None:
        return None
    if not pv.has_continuous(180) or not sp.has_continuous(120):
        return None

    fair_sp = _KS.fair_spot(context, window_seconds=60, min_samples=15, max_age_ms=2000)
    if not _KS.finite(fair_sp) or float(fair_sp) <= 0.0:
        return None
    d_ref = float(ref) - float(target)
    d_sp = float(fair_sp) - float(target)
    if d_ref * d_sp <= 0.0:
        return None

    side = "up" if d_ref > 0.0 else "down"
    direction = 1.0 if side == "up" else -1.0

    chg3 = sp.change(3)
    if _KS.finite(chg3) and float(chg3) * direction < -3.0:
        return None

    vr = _KS.vol_ratio(pv, 15, 180)
    if not _KS.finite(vr) or float(vr) > float(p["max_vol_ratio"]):
        return None

    vals60 = [float(ref)] + [pv.at(i, max_age_seconds=4) for i in range(5, 61, 5)]
    if any(not _KS.finite(v) for v in vals60):
        return None
    signed = [direction * (float(v) - float(target)) for v in vals60]
    if sum((x > 0.0) != (y > 0.0) for x, y in zip(signed, signed[1:])) > 1:
        return None

    rv180 = pv.realized_volatility(window_seconds=180, min_samples=20)
    rv60 = pv.realized_volatility(window_seconds=60, min_samples=15)
    if not _KS.finite(rv180) or not _KS.finite(rv60):
        return None
    sigma = max(float(rv180), float(rv60))
    if not (0.15 <= sigma <= 6.0):
        return None

    ask = context.get(side + "_ask")
    bid = context.get(side + "_bid")
    if not (_KS.finite(ask) and _KS.finite(bid) and 0.0 < float(bid) <= float(ask) < 1.0):
        return None
    if not (p["min_entry_ask"] <= float(ask) <= p["max_entry_ask"]) or float(ask) - float(bid) > float(p["max_spread"]) + 1e-9:
        return None

    cons_dist = min(abs(d_ref), abs(d_sp))
    cons_spot = float(target) + direction * cons_dist
    z_log = direction * math.log(cons_spot / float(target)) / ((sigma / float(target)) * math.sqrt(float(rem)))
    z_norm = cons_dist / (sigma * math.sqrt(float(rem)))
    p_cons = min(_gauss_cdf(z_log), _KS.t4_cdf(z_norm * _SQRT2))

    if (p_cons - float(ask)) < float(p["min_discount"]):
        return None
    be = fees.break_even_probability(float(ask))
    if not _KS.finite(be) or (p_cons - float(be)) < float(p["min_edge"]):
        return None

    sized = _KS.kelly_stake(context, side, ask, p_cons, params=p, depth_multiplier=p["depth_multiplier"], require_positive_edge=True)
    if sized is None:
        return None
    amt, be_p, edge, f_star = sized

    return {
        "side": side,
        "amount": amt,
        "hold_to_settlement": True,
        "reason": f"H3.0_AE_disc={p_cons-float(ask):+.3f}_edge={edge:+.3f}_s={amt:.2f}",
        "metadata": {
            "p_cons": round(p_cons, 4),
            "be_prob": round(be_p, 4),
            "edge": round(edge, 4),
            "vol_ratio": round(float(vr), 3),
            "f_star": round(f_star, 4),
            "bjt_hour": hour,
        },
    }
