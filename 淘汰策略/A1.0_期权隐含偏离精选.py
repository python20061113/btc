# -*- coding: utf-8 -*-
"""A1.0_期权隐含偏离精选

核心逻辑（去尾盘毒流 + 统一 0.25x 凯利）：
1. 入场窗口 120~245s（距结算 >= 55s，彻底回避 250s 后尾盘毒流）；
2. 计算期权盘口隐含 z_opt 与预言机已实现波动率推算 z_chain 的偏离，|z_opt - z_chain| >= 0.82 触发；
3. 叠加去偏现货不剧烈反向（sp.change(3) * dir >= -3.0）护栏，防止追击陈旧预言机；
4. 买价锁定 [0.55, 0.80]（价差 <= 0.02），统一 0.25x 分数凯利按 1.5~3.0U（锚定 40U）按偏离梯度下注并持有到期。
"""
import importlib.util
import math
import statistics
from pathlib import Path

_KS_PATH = Path(__file__).resolve().with_name("_kelly_sizing.py")
_KS_SPEC = importlib.util.spec_from_file_location("_btc_kelly_sizing", str(_KS_PATH))
_KS = importlib.util.module_from_spec(_KS_SPEC)
_KS_SPEC.loader.exec_module(_KS)

_NORM_INV = statistics.NormalDist().inv_cdf

ENABLED = True

STRATEGY = {
    "name": "A1.0_期权隐含偏离精选",
    "series": "A",
    "version": "1.0",
    "category": "定价/现货",
    "source_family": "Q1_V2",
    "mode": "momentum",
    "stake": 1.5,
    "min_stake": 1.5,
    "max_stake": 3.0,
    "kelly_bankroll": 40.0,
    "kelly_fraction": 0.25,
    "daily_safety_buffer": 0.5,
    "depth_multiplier": 1.2,
    "entry_start": 120,
    "entry_end": 245,
    "lookback": 15,
    "trend_lookback": 180,
    "continuous_lookback_seconds": 180,
    "min_clean_rounds": 0,
    "min_speed": 0.0,
    "min_impulse": 0.0,
    "min_distance": 0.0,
    "min_entry_ask": 0.55,
    "max_entry_ask": 0.80,
    "max_spread": 0.02,
    "tp": None,
    "stop_loss": None,
    "exit_remaining": 0,
    "flip_multiple": 0.0,
    "flip_min_impulse": 9999.0,
    "allow_reentry": False,
    "z_diff_min": 0.82,
    "vol_window": 180,
    "min_sigma": 0.20,
    "max_sigma": 7.0,
    "family_principle": "期权隐含概率与预言机动力学偏离定价",
    "engine_revision": "去尾盘(<=245s) + 去偏现货防滞后 + 比例0.25x凯利(1.5-3.0U, 锚定40U)",
}


def decide(context):
    if context.get("position") or not (context.get("data_quality") or {}).get("ready", False):
        return None
    p = context["params"]
    el = context.get("elapsed")
    rem = context.get("remaining")
    ref = context.get("reference")
    target = context.get("target")
    if not all(_KS.finite(v) for v in (el, rem, ref, target)):
        return None
    if not (p["entry_start"] <= el <= p["entry_end"]) or rem <= 54.0:
        return None

    pv = context.get("price")
    sp = context.get("spot")
    fees = context.get("fees")
    if pv is None or fees is None or not pv.has_continuous(p["continuous_lookback_seconds"]):
        return None

    ua = context.get("up_ask")
    ub = context.get("up_bid")
    if not (_KS.finite(ua) and _KS.finite(ub) and 0.0 < ub <= ua < 1.0):
        return None
    if ua - ub > p["max_spread"] + 1e-9:
        return None
    mid_up = 0.5 * (float(ua) + float(ub))
    if not (0.04 < mid_up < 0.96):
        return None

    sig = pv.realized_volatility(window_seconds=int(p["vol_window"]), min_samples=20)
    if not _KS.finite(sig) or not (p["min_sigma"] <= float(sig) <= p["max_sigma"]):
        return None

    z_chain = (float(ref) - float(target)) / (float(sig) * math.sqrt(float(rem)))
    z_opt = _NORM_INV(mid_up)
    z_diff = z_opt - z_chain
    if abs(z_diff) < float(p["z_diff_min"]):
        return None

    side = "up" if z_diff > 0.0 else "down"
    direction = 1.0 if side == "up" else -1.0

    # 现货防滞后护栏（现货缺失时不崩溃，若存在则检查 3s 不剧烈反向）
    if sp is not None and sp.has_continuous(60):
        fair_sp = _KS.fair_spot(context, window_seconds=60, min_samples=15, max_age_ms=2000)
        if _KS.finite(fair_sp):
            sp_chg3 = sp.change(3)
            if _KS.finite(sp_chg3) and float(sp_chg3) * direction < -3.0:
                return None

    ask = context.get(side + "_ask")
    bid = context.get(side + "_bid")
    if not (_KS.finite(ask) and _KS.finite(bid) and 0.0 < bid <= ask < 1.0):
        return None
    if not (p["min_entry_ask"] <= float(ask) <= p["max_entry_ask"]):
        return None
    if float(ask) - float(bid) > float(p["max_spread"]) + 1e-9:
        return None

    alpha = min(0.32, 0.17 + 0.18 * max(0.0, abs(z_diff) - float(p["z_diff_min"])))
    sized = _KS.proportional_kelly_stake(context, side, ask, alpha, params=p, depth_multiplier=p["depth_multiplier"])
    if sized is None:
        return None
    amt, be_p, edge, eff_alpha = sized
    p_win = min(0.95, be_p + eff_alpha * (1.0 - be_p))

    return {
        "side": side,
        "amount": amt,
        "hold_to_settlement": True,
        "reason": f"A1.0_zdiff={z_diff:+.2f}_ask={ask:.2f}_s={amt:.2f}",
        "metadata": {
            "z_diff": round(z_diff, 4),
            "p_win": round(p_win, 4),
            "be_prob": round(be_p, 4),
            "edge": round(edge, 4),
            "f_star": round(eff_alpha, 4),
        },
    }
