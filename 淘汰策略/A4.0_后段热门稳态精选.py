# -*- coding: utf-8 -*-
"""A4.0_后段热门稳态精选

核心逻辑（A6.3 去 <180s 早段锯齿出血 + 180~245s 稳态后移 + 0.25x 凯利）：
1. 基于 A6.3 20天实测诊断（<180s 亏损 -20.89U vs 180~248s 盈利 +19.05U / 82.5% WR），将入场窗后移至 180~245s（rem > 54s）；
2. 保留三重稳态护栏：60s 零跨线 + 60s 斜率与去偏现货同向 + 短长波比 <= 1.80 + 可选 OFI >= -0.15 防毒流；
3. 买价锁定 [0.50, 0.78]（价差 <= 0.02），t4 净期望 Edge >= 2.5%，统一 0.25x 分数凯利（锚定 40U）1.5~3.0U 下注。
"""
import importlib.util
import math
from pathlib import Path

_KS_PATH = Path(__file__).resolve().with_name("_kelly_sizing.py")
_KS_SPEC = importlib.util.spec_from_file_location("_btc_kelly_sizing", str(_KS_PATH))
_KS = importlib.util.module_from_spec(_KS_SPEC)
_KS_SPEC.loader.exec_module(_KS)

ENABLED = True

STRATEGY = {
    "name": "A4.0_后段热门稳态精选",
    "series": "A",
    "version": "4.0",
    "category": "定价/现货",
    "source_family": "A6_LateMid_FavGuard",
    "mode": "momentum",
    "stake": 1.5,
    "min_stake": 1.5,
    "max_stake": 3.0,
    "kelly_bankroll": 40.0,
    "kelly_fraction": 0.25,
    "daily_safety_buffer": 0.5,
    "depth_multiplier": 1.3,
    "entry_start": 180,
    "entry_end": 245,
    "lookback": 15,
    "trend_lookback": 180,
    "continuous_lookback_seconds": 180,
    "history_lookback_seconds": 3600,
    "min_clean_rounds": 0,
    "min_speed": 0.0,
    "min_impulse": 0.0,
    "min_distance": 0.0,
    "min_entry_ask": 0.50,
    "max_entry_ask": 0.78,
    "max_spread": 0.02,
    "tp": None,
    "stop_loss": None,
    "exit_remaining": 0,
    "flip_multiple": 0.0,
    "flip_min_impulse": 9999.0,
    "allow_reentry": False,
    "min_edge": 0.025,
    "min_sigma": 0.12,
    "max_sigma": 5.00,
    "max_vol_ratio": 1.80,
    "family_principle": "后半程终值概率与低波稳态护栏协同锚定",
    "engine_revision": "A6.3剔除<180s噪声后移至180~245s + OFI>=-0.15 + 统一0.25x凯利(1.5-3.0U, 锚定40U)",
}


def decide(context):
    if context.get("position") or not (context.get("data_quality") or {}).get("ready", False):
        return None
    p = context["params"]
    el = context.get("elapsed")
    rem = context.get("remaining")
    ref = context.get("reference")
    target = context.get("target")
    if not all(_KS.finite(v) for v in (el, rem, ref, target)) or float(rem) <= 54.0:
        return None
    if not (p["entry_start"] <= el <= p["entry_end"]):
        return None

    sp = context.get("spot")
    pv = context.get("price")
    book = context.get("book")
    fees = context.get("fees")
    if sp is None or pv is None or fees is None:
        return None
    if not pv.has_continuous(p["continuous_lookback_seconds"]) or not sp.has_continuous(p["continuous_lookback_seconds"]):
        return None
    if not _KS.finite(sp.at(0, max_age_seconds=3)):
        return None

    fair_sp = _KS.fair_spot(context, window_seconds=60, min_samples=15, max_age_ms=2000)
    if not _KS.finite(fair_sp):
        return None

    dist_ref = float(ref) - float(target)
    dist_spot = float(fair_sp) - float(target)
    if dist_ref * dist_spot <= 0.0:
        return None

    side = "up" if dist_ref > 0.0 else "down"
    direction = 1.0 if side == "up" else -1.0

    slope_60 = pv.slope(60)
    if not _KS.finite(slope_60) or float(slope_60) * direction <= 0.0:
        return None
    sp_chg3 = sp.change(3)
    if not _KS.finite(sp_chg3) or float(sp_chg3) * direction < 0.0:
        return None
    vr = _KS.vol_ratio(pv, 15, 180)
    if not _KS.finite(vr) or float(vr) > float(p["max_vol_ratio"]):
        return None
    if book is not None:
        ofi10 = book.order_flow_imbalance(side, window_seconds=10, normalized=True)
        if _KS.finite(ofi10) and float(ofi10) < -0.15:
            return None

    vals60 = [float(ref)] + [pv.at(i, max_age_seconds=4) for i in range(5, 61, 5)]
    if any(not _KS.finite(v) for v in vals60):
        return None
    signed60 = [direction * (float(v) - float(target)) for v in vals60]
    if any(x <= 0.0 for x in signed60):
        return None

    ask = context.get(side + "_ask")
    bid = context.get(side + "_bid")
    if not (_KS.finite(ask) and _KS.finite(bid) and 0.0 < float(bid) <= float(ask) < 1.0):
        return None
    if not (p["min_entry_ask"] <= float(ask) <= p["max_entry_ask"]) or float(ask) - float(bid) > float(p["max_spread"]) + 1e-9:
        return None

    rv180 = pv.realized_volatility(window_seconds=180, min_samples=20)
    rv60 = pv.realized_volatility(window_seconds=60, min_samples=15)
    if not _KS.finite(rv180) or not _KS.finite(rv60):
        return None
    sigma = max(float(rv180), float(rv60))
    if not (float(p["min_sigma"]) <= sigma <= float(p["max_sigma"])):
        return None

    cons_dist = min(abs(dist_ref), abs(dist_spot))
    z = cons_dist / (sigma * math.sqrt(float(rem)))
    p_t4 = _KS.t4_cdf(z * _KS.SCALE_T4)
    be = fees.break_even_probability(float(ask))
    if not _KS.finite(be) or (p_t4 - float(be)) < float(p["min_edge"]):
        return None

    sized = _KS.kelly_stake(context, side, ask, p_t4, params=p, depth_multiplier=p["depth_multiplier"], require_positive_edge=True)
    if sized is None:
        return None
    amt, be_p, edge, f_star = sized

    return {
        "side": side,
        "amount": amt,
        "hold_to_settlement": True,
        "reason": f"A4.0_late_edge={edge:+.3f}_ask={float(ask):.2f}_s={amt:.2f}",
        "metadata": {
            "p_t4": round(p_t4, 4),
            "be_prob": round(be_p, 4),
            "edge": round(edge, 4),
            "sigma": round(sigma, 3),
            "vol_ratio": round(float(vr), 3),
            "f_star": round(f_star, 4),
        },
    }
