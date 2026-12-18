# -*- coding: utf-8 -*-
"""H3.2_GBM厚尾折价凯利版

核心逻辑（H3.1 修正过激凯利与去尾盘毒流升级版）：
1. 完整保留 H3.1 的 min(GBM, t4) 保守双保险定价 + 去偏现货同侧 + 60s 跨线 <= 1 + 折价 >= 0.055 + Edge >= 3.0%；
2. 硬性修掉原版三大隐患：入场窗由 260s 提前截止至 248s（距结算 >= 52s）、买价封顶由 0.82 降为 0.80；
3. 移除原版满仓倍增凯利与 4.5U 误设，接入统一 0.25x 分数凯利（锚定 40U）按 1.5~3.0U 下注并持有到期。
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
    "name": "H3.2_GBM厚尾折价凯利版",
    "series": "H",
    "version": "3.2",
    "category": "公允价值",
    "source_family": "H3_FatTail_Fav",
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
    "family_principle": "正态与厚尾双保险公允定价折价捕捉",
    "engine_revision": "H3.1双保险折价内核 + 截止248s/ask<=0.80去尾盘 + 统一0.25x凯利(1.5-3.0U, 锚定40U)",
}


def _gauss_cdf(x):
    return 0.5 * (1.0 + math.erf(x / _SQRT2))


def decide(context):
    if context.get("position") or not (context.get("data_quality") or {}).get("ready", False):
        return None
    p = context["params"]
    el = context.get("elapsed")
    rem = context.get("remaining")
    ref = context.get("reference")
    target = context.get("target")
    if not all(_KS.finite(v) for v in (el, rem, ref, target)) or rem <= 50.0 or ref <= 0 or target <= 0:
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
    if not _KS.finite(fair_sp) or fair_sp <= 0:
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
    if not (_KS.finite(ask) and _KS.finite(bid) and 0.0 < bid <= ask < 1.0):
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
        "reason": f"H3.2_disc={p_cons-float(ask):+.3f}_edge={edge:+.3f}_s={amt:.2f}",
        "metadata": {
            "p_cons": round(p_cons, 4),
            "be_prob": round(be_p, 4),
            "edge": round(edge, 4),
            "f_star": round(f_star, 4),
        },
    }
