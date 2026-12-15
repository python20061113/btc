# -*- coding: utf-8 -*-
"""G1.0_折价翻转双体制旗舰

核心逻辑（与 B 系列全天候结构正交的高胜率双体制旗舰，24 小时低重合运行）：
1. 亚欧稳态扩散盘（08:00–21:00 BJT，180~248s）：
   运行升级版 H3.0 亚欧 GBM/t4 稳态折价核，精准剔除 ask < 0.58 的硬币噪音陷阱（原 45.5% 胜率、-14.08U 亏损区），
   锁定 ask ∈ [0.58, 0.80] 高胜率折价区（spread <= 0.025, 折价 >= 0.055, Edge >= 3.0%, vr <= 2.0, 60s 跨线 <= 1）；
2. 欧美高波夜盘（21:00–08:00 BJT，120~245s）：
   完整复用 E1.0 两大夜盘正交翻转核（NT_VRev 现货领先 V 型跨线翻转 ask 0.30~0.62 + NT_Streak3_Flip 三连胜新鲜跨线反转 ask 0.48~0.78）；
3. 全程统一 0.25x 分数凯利（1.5~3.0U，锚定 40U）并持有到期。
"""
import importlib.util
import math
from pathlib import Path

_KS_PATH = Path(__file__).resolve().with_name("_kelly_sizing.py")
_KS_SPEC = importlib.util.spec_from_file_location("_btc_kelly_sizing", str(_KS_PATH))
_KS = importlib.util.module_from_spec(_KS_SPEC)
_KS_SPEC.loader.exec_module(_KS)

_E1_PATH = Path(__file__).resolve().with_name("E1.0_夜盘翻转衰竭旗舰.py")
_E1_SPEC = importlib.util.spec_from_file_location("_btc_e10_g_ref", str(_E1_PATH))
_E1 = importlib.util.module_from_spec(_E1_SPEC)
_E1_SPEC.loader.exec_module(_E1)

_SQRT2 = 1.4142135623730951

ENABLED = True

STRATEGY = {
    "name": "G1.0_折价翻转双体制旗舰",
    "series": "G",
    "version": "1.0",
    "category": "折价/翻转",
    "source_family": "DualRegime_H3_58_E10NT",
    "mode": "momentum",
    "stake": 1.5,
    "min_stake": 1.5,
    "max_stake": 3.0,
    "kelly_bankroll": 40.0,
    "kelly_fraction": 0.25,
    "daily_safety_buffer": 0.5,
    "depth_multiplier": 1.3,
    "entry_start": 120,
    "entry_end": 248,
    "lookback": 15,
    "trend_lookback": 180,
    "continuous_lookback_seconds": 180,
    "history_lookback_seconds": 2400,
    "min_clean_rounds": 0,
    "min_speed": 0.0,
    "min_impulse": 0.0,
    "min_distance": 0.0,
    "min_entry_ask": 0.30,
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
    "family_principle": "亚欧去噪折价定价(ask>=0.58)与欧美夜盘V型/连胜翻转的双体制正交",
    "engine_revision": "08-21 BJT用H3升级核(180-248s, ask 0.58-0.80) + 21-08 BJT用E1.0夜盘双核(VRev+St3Flip)，0.25x凯利",
}


def _gauss_cdf(x):
    return 0.5 * (1.0 + math.erf(x / _SQRT2))


def eval_ae_h3_58(context, p, hour, tag_prefix="G1.0"):
    el = float(context["elapsed"])
    rem = float(context["remaining"])
    if not (180.0 <= el <= 248.0) or rem <= 50.0:
        return None
    ref = float(context["reference"])
    target = float(context["target"])
    if ref <= 0.0 or target <= 0.0:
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
    d_ref = ref - target
    d_sp = float(fair_sp) - target
    if d_ref * d_sp <= 0.0:
        return None

    side = "up" if d_ref > 0.0 else "down"
    direction = 1.0 if side == "up" else -1.0

    # Fast price & spread gate first: eliminate < 0.58 coin-flip zone
    ask = context.get(side + "_ask")
    bid = context.get(side + "_bid")
    if not (_KS.finite(ask) and _KS.finite(bid) and 0.0 < float(bid) <= float(ask) < 1.0):
        return None
    if not (0.58 <= float(ask) <= 0.80) or float(ask) - float(bid) > 0.025 + 1e-9:
        return None

    chg3 = sp.change(3)
    if _KS.finite(chg3) and float(chg3) * direction < -3.0:
        return None

    vr = _KS.vol_ratio(pv, 15, 180)
    if not _KS.finite(vr) or float(vr) > float(p.get("max_vol_ratio", 2.0)):
        return None

    vals60 = [ref] + [pv.at(i, max_age_seconds=4) for i in range(5, 61, 5)]
    if any(not _KS.finite(v) for v in vals60):
        return None
    signed = [direction * (float(v) - target) for v in vals60]
    if sum((x > 0.0) != (y > 0.0) for x, y in zip(signed, signed[1:])) > 1:
        return None

    rv180 = pv.realized_volatility(window_seconds=180, min_samples=20)
    rv60 = pv.realized_volatility(window_seconds=60, min_samples=15)
    if not _KS.finite(rv180) or not _KS.finite(rv60):
        return None
    sigma = max(float(rv180), float(rv60))
    if not (0.15 <= sigma <= 6.0):
        return None

    cons_dist = min(abs(d_ref), abs(d_sp))
    cons_spot = target + direction * cons_dist
    z_log = direction * math.log(cons_spot / target) / ((sigma / target) * math.sqrt(rem))
    z_norm = cons_dist / (sigma * math.sqrt(rem))
    p_cons = min(_gauss_cdf(z_log), _KS.t4_cdf(z_norm * _SQRT2))

    if (p_cons - float(ask)) < float(p.get("min_discount", 0.055)):
        return None
    be = fees.break_even_probability(float(ask))
    if not _KS.finite(be) or (p_cons - float(be)) < float(p.get("min_edge", 0.030)):
        return None

    sized = _KS.kelly_stake(context, side, ask, p_cons, params=p, depth_multiplier=p.get("depth_multiplier", 1.3), require_positive_edge=True)
    if sized is None:
        return None
    amt, be_p, edge, f_star = sized

    return {
        "side": side,
        "amount": amt,
        "hold_to_settlement": True,
        "reason": f"{tag_prefix}_AE_H3_58_d={p_cons-float(ask):+.3f}_a={float(ask):.2f}_s={amt:.2f}",
        "metadata": {
            "regime": "AE",
            "core": "H3_58_GBM",
            "p_cons": round(p_cons, 4),
            "edge": round(edge, 4),
            "vol_ratio": round(float(vr), 3),
            "bjt_hour": hour,
        },
    }


def decide(context):
    if context.get("position") or not (context.get("data_quality") or {}).get("ready", False):
        return None
    hour = _KS.bjt_hour(context)
    if hour is None:
        return None
    p = context["params"]
    el = context.get("elapsed")
    rem = context.get("remaining")
    ref = context.get("reference")
    target = context.get("target")
    pv = context.get("price")
    fees = context.get("fees")
    if pv is None or fees is None or not all(_KS.finite(v) for v in (el, rem, ref, target)):
        return None
    if not (p["entry_start"] <= el <= p["entry_end"]):
        return None
    if 8 <= hour < 21:
        return eval_ae_h3_58(context, p, hour, tag_prefix="G1.0")
    return _E1.eval_night_cores(context, p, hour, tag_prefix="G1.0")
