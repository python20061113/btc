# -*- coding: utf-8 -*-
"""A3.1_亚欧防毒流凯利校准

核心逻辑（去尾盘毒流 + 统一 0.25x 凯利）：
1. 仅跑北京时间 08:00-21:00 亚欧盘，入场窗 185~248s（距结算 >= 52s，完全切除 >248s 负期望尾盘）；
2. 要求预言机与去偏现货双源同向领先，min(|dist_ref|, |dist_spot|) / (sigma * sqrt(rem)) >= 1.10；
3. 叠加短长波比 <= 1.85、3s 现货不反向、OFI_10 >= -0.15，且 t4 净期望 Edge >= 3.5%；
4. 买价锁定 [0.55, 0.78]，统一 0.25x 分数凯利（锚定 40U）按 1.5~3.0U 下注并持有到期。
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
    "name": "A3.1_亚欧防毒流凯利校准",
    "series": "A",
    "version": "3.1",
    "category": "定价/现货",
    "source_family": "A3.0_AE",
    "mode": "momentum",
    "stake": 1.5,
    "min_stake": 1.5,
    "max_stake": 3.0,
    "kelly_bankroll": 40.0,
    "kelly_fraction": 0.25,
    "daily_safety_buffer": 0.5,
    "depth_multiplier": 1.2,
    "entry_start": 185,
    "entry_end": 248,
    "lookback": 15,
    "trend_lookback": 180,
    "continuous_lookback_seconds": 180,
    "min_clean_rounds": 0,
    "min_speed": 0.0,
    "min_impulse": 0.0,
    "min_distance": 0.0,
    "min_entry_ask": 0.55,
    "max_entry_ask": 0.78,
    "max_spread": 0.02,
    "tp": None,
    "stop_loss": None,
    "exit_remaining": 0,
    "flip_multiple": 0.0,
    "flip_min_impulse": 9999.0,
    "allow_reentry": False,
    "min_z_lead": 1.10,
    "min_edge": 0.035,
    "min_sigma": 0.12,
    "max_sigma": 5.50,
    "max_vol_ratio": 1.85,
    "min_ofi_10": -0.15,
    "family_principle": "终值概率与盘口定价锚",
    "engine_revision": "亚欧盘(08-21)截止248s去尾盘毒流 + 双源z>=1.10 + 统一0.25x凯利(1.5-3.0U, 锚定40U)",
}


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
    if not all(_KS.finite(x) for x in (el, rem, ref, target)):
        return None
    if not (p["entry_start"] <= el <= p["entry_end"]) or rem <= 50.0:
        return None

    sp = context.get("spot")
    pv = context.get("price")
    book = context.get("book")
    fees = context.get("fees")
    if sp is None or pv is None or fees is None:
        return None
    if not sp.has_continuous(p["continuous_lookback_seconds"]) or not _KS.finite(sp.at(0, max_age_seconds=3)):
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

    sp_chg3 = sp.change(3)
    if not _KS.finite(sp_chg3) or float(sp_chg3) * direction < 0.0:
        return None
    vr = _KS.vol_ratio(pv, 15, 180)
    if not _KS.finite(vr) or float(vr) > float(p["max_vol_ratio"]):
        return None
    if book is not None:
        ofi = book.order_flow_imbalance(side, window_seconds=10, normalized=True)
        if _KS.finite(ofi) and float(ofi) < float(p["min_ofi_10"]):
            return None

    ask = context.get(side + "_ask")
    bid = context.get(side + "_bid")
    if not (_KS.finite(ask) and _KS.finite(bid) and 0.0 < bid <= ask < 1.0):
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
    if z < float(p["min_z_lead"]):
        return None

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
        "reason": f"A3.1_z={z:.2f}_edge={edge:+.3f}_ask={ask:.2f}_s={amt:.2f}",
        "metadata": {
            "p_t4": round(p_t4, 4),
            "be_prob": round(be_p, 4),
            "edge": round(edge, 4),
            "z": round(z, 3),
            "sigma": round(sigma, 3),
            "vol_ratio": round(float(vr), 3),
            "bjt_hour": hour,
            "f_star": round(f_star, 4),
        },
    }
