# -*- coding: utf-8 -*-
"""C1.0_单边回撤二次确认

核心逻辑（回撤二次拐头 + 去尾盘 + 统一 0.25x 凯利）：
1. 入场窗口 150~248s（距结算 >= 52s），过去 120s 同侧效率 >= 0.35、同侧率 >= 75%，近 60s 零跨线；
2. 期间出现 >= 0.25 sigma 回撤后，去偏现货 5s 动量恢复同向、10s OFI >= 0、t4 净期望 Edge >= 1.5%；
3. 买价锁定 [0.54, 0.80]，修复旧版过激凯利与上限误设，统一 0.25x 分数凯利（锚定 40U）按 1.5~3.0U 下注并持有到期。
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
    "name": "C1.0_单边回撤二次确认",
    "series": "C",
    "version": "1.0",
    "category": "反转/回归",
    "source_family": "C7_Pullback_Resume",
    "mode": "momentum",
    "stake": 1.5,
    "min_stake": 1.5,
    "max_stake": 3.0,
    "kelly_bankroll": 40.0,
    "kelly_fraction": 0.25,
    "daily_safety_buffer": 0.5,
    "depth_multiplier": 1.3,
    "entry_start": 150,
    "entry_end": 248,
    "lookback": 15,
    "trend_lookback": 180,
    "continuous_lookback_seconds": 180,
    "min_clean_rounds": 0,
    "min_speed": 0.0,
    "min_impulse": 0.0,
    "min_distance": 0.0,
    "min_entry_ask": 0.54,
    "max_entry_ask": 0.80,
    "max_spread": 0.025,
    "tp": None,
    "stop_loss": None,
    "exit_remaining": 0,
    "flip_multiple": 0.0,
    "flip_min_impulse": 9999.0,
    "allow_reentry": False,
    "min_eff_120": 0.35,
    "min_above_120": 0.75,
    "min_retrace_60": 0.25,
    "min_edge": 0.015,
    "family_principle": "强势单边中盘回撤不破线后的顺势恢复",
    "engine_revision": "截止248s去尾盘毒流 + 统一0.25x凯利(1.5-3.0U, 锚定40U)",
}


def decide(context):
    if context.get("position") or not (context.get("data_quality") or {}).get("ready", False):
        return None
    p = context["params"]
    el = context.get("elapsed")
    rem = context.get("remaining")
    ref = context.get("reference")
    target = context.get("target")
    if not all(_KS.finite(v) for v in (el, rem, ref, target)) or rem <= 50.0:
        return None
    if not (p["entry_start"] <= el <= p["entry_end"]):
        return None

    pv = context.get("price")
    sp = context.get("spot")
    book = context.get("book")
    fees = context.get("fees")
    if pv is None or sp is None or book is None or fees is None:
        return None
    if not pv.has_continuous(180) or not sp.has_continuous(120):
        return None

    fair_sp = _KS.fair_spot(context, window_seconds=60, min_samples=15, max_age_ms=2000)
    if not _KS.finite(fair_sp):
        return None
    d_ref = float(ref) - float(target)
    d_sp = float(fair_sp) - float(target)
    if d_ref * d_sp <= 0.0:
        return None
    side = "up" if d_ref > 0.0 else "down"
    direction = 1.0 if side == "up" else -1.0

    ask = context.get(side + "_ask")
    bid = context.get(side + "_bid")
    if not (_KS.finite(ask) and _KS.finite(bid) and 0.0 < bid <= ask < 1.0):
        return None
    if not (p["min_entry_ask"] <= float(ask) <= p["max_entry_ask"]) or float(ask) - float(bid) > float(p["max_spread"]) + 1e-9:
        return None

    vals120 = [float(ref)] + [pv.at(i, max_age_seconds=4) for i in range(5, 121, 5)]
    if any(not _KS.finite(v) for v in vals120):
        return None
    signed120 = [direction * (float(v) - float(target)) for v in vals120]
    deltas = [direction * (float(x) - float(y)) for x, y in zip(vals120, vals120[1:])]
    vol120 = math.sqrt(sum(d * d for d in deltas) / 120.0)
    if vol120 <= 0.05:
        return None

    eff120 = (signed120[0] - signed120[-1]) / max(0.01, sum(abs(d) for d in deltas))
    above120 = sum(x > 0.0 for x in signed120) / len(signed120)
    cross60 = sum((x > 0.0) != (y > 0.0) for x, y in zip(signed120[:13], signed120[1:13]))
    retrace60 = (max(signed120[:13]) - signed120[0]) / (vol120 * math.sqrt(60.0))
    if (
        eff120 < float(p["min_eff_120"])
        or above120 < float(p["min_above_120"])
        or cross60 > 0
        or retrace60 < float(p["min_retrace_60"])
    ):
        return None

    sp5 = sp.change(5)
    ofi10 = book.order_flow_imbalance(side, window_seconds=10, normalized=True)
    if not _KS.finite(sp5) or float(sp5) * direction <= 0.0:
        return None
    if _KS.finite(ofi10) and float(ofi10) < 0.0:
        return None

    cons_dist = min(abs(d_ref), abs(d_sp))
    p_t4 = _KS.t4_cdf(cons_dist / (vol120 * math.sqrt(float(rem))) * _KS.SCALE_T4)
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
        "reason": f"C1.0_ret={retrace60:.2f}_edge={edge:+.3f}_ask={ask:.2f}_s={amt:.2f}",
        "metadata": {
            "eff120": round(eff120, 3),
            "retrace60": round(retrace60, 3),
            "p_t4": round(p_t4, 4),
            "be_prob": round(be_p, 4),
            "edge": round(edge, 4),
            "f_star": round(f_star, 4),
        },
    }
