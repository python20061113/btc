# -*- coding: utf-8 -*-
"""A5.0_亚欧热门路径双锁

核心逻辑（A4.0后段热门稳态核 + B6.8/H3.0亚欧扩散筛选 + D5.2趋势方差比护栏 + min(GBM,t4)双保险定价）：
1. 基于 A4.0 实证结果（亚欧 AE +28.82U/9.8% ROI vs 夜盘 NT +1.29U/0.4% ROI），锁定亚欧扩散窗口 08:00-21:00 BJT（180~245s）；
2. 保留 A4.0 热门稳态四重护栏（60s零跨线、斜率与去偏现货同向、vol_ratio<=1.80、OFI>=-0.15），并借鉴 D5.2 增加 VR_120 >= 1.05 排除震荡盘整局；
3. 定价端从单一 t4 升级为 H3.0 的 min(GBM, t4) 保守双保险，买价 [0.50, 0.78]，Edge >= 2.5%，统一 0.25x 凯利（1.5~3.0U，锚定 40U）。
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
    "name": "A5.0_亚欧热门路径双锁",
    "series": "A",
    "version": "5.0",
    "category": "定价/现货",
    "source_family": "A4_AE_VR_DualPricing",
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
    "min_vr_120": 1.05,
    "family_principle": "亚欧扩散体制下热门区间动量延续与双保险公允定价锁定",
    "engine_revision": "A4.0(180-245s) + 仅亚欧(08-21) + VR120>=1.05 + min(GBM,t4)双保险 + 0.25x凯利",
}


def _gauss_cdf(x):
    return 0.5 * (1.0 + math.erf(x / _SQRT2))


def _variance_ratio(pv, window_seconds=120):
    pts = pv.points(window_seconds)
    if not pts or len(pts) < 24:
        return None
    sampled = []
    last_t = None
    for ts, px in pts:
        if not _KS.finite(px):
            continue
        if last_t is None or ts - last_t >= 950:
            sampled.append(float(px))
            last_t = ts
    if len(sampled) < 20:
        return None
    r1 = [sampled[i] - sampled[i - 1] for i in range(1, len(sampled))]
    r5 = [sampled[i] - sampled[i - 5] for i in range(5, len(sampled))]
    if len(r1) < 10 or len(r5) < 6:
        return None
    v1 = sum(x * x for x in r1) / len(r1)
    v5 = sum(x * x for x in r5) / len(r5)
    if v1 <= 1e-9:
        return None
    return v5 / (5.0 * v1)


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
    if not all(_KS.finite(v) for v in (el, rem, ref, target)) or float(rem) <= 54.0 or float(ref) <= 0.0 or float(target) <= 0.0:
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
    if not _KS.finite(fair_sp) or float(fair_sp) <= 0.0:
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
    cons_spot = float(target) + direction * cons_dist
    z_log = direction * math.log(cons_spot / float(target)) / ((sigma / float(target)) * math.sqrt(float(rem)))
    z_norm = cons_dist / (sigma * math.sqrt(float(rem)))
    p_cons = min(_gauss_cdf(z_log), _KS.t4_cdf(z_norm * _KS.SCALE_T4))

    be = fees.break_even_probability(float(ask))
    if not _KS.finite(be) or (p_cons - float(be)) < float(p["min_edge"]):
        return None

    vr120 = _variance_ratio(pv, 120)
    if vr120 is None or vr120 < float(p["min_vr_120"]):
        return None

    sized = _KS.kelly_stake(context, side, ask, p_cons, params=p, depth_multiplier=p["depth_multiplier"], require_positive_edge=True)
    if sized is None:
        return None
    amt, be_p, edge, f_star = sized

    return {
        "side": side,
        "amount": amt,
        "hold_to_settlement": True,
        "reason": f"A5.0_ae_edge={edge:+.3f}_vr120={vr120:.2f}_s={amt:.2f}",
        "metadata": {
            "p_cons": round(p_cons, 4),
            "be_prob": round(be_p, 4),
            "edge": round(edge, 4),
            "vr120": round(vr120, 3),
            "vol_ratio": round(float(vr), 3),
            "f_star": round(f_star, 4),
            "bjt_hour": hour,
        },
    }
