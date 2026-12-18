# -*- coding: utf-8 -*-
"""Q4_Q1V3与无量纲v13双核（API v3.1 · 复活精修版）：先知偏离 × 无量纲前半程稳态双核。

相对旧版 Q4 完成全面复活升级：
1. 引擎 A（Q1_V3，120~265s，ask ∈ [0.55, 0.78]）：增加币安去偏现货同向确认、多尺度波动率、费率+深度门禁及平滑仓位（1.5~3.0U）；
2. 引擎 B（无量纲 v13，175~200s，ask ∈ [0.35, 0.78]）：改用共享无量纲因子 `_path_stability_factor.py`（彻底移除 $8~$30 硬编码美元带宽），
   修复 distance==0 盲买 down 与单秒永久封局 Bug，增加去偏现货同侧 + Student-t(5) 含费正 EV + L1 深度校验；
3. 统一使用 API v3 context["account"]（含 available_cash 与 min_stake=1.00U），全部持有到期结算且避开尾盘最后 35 秒。
"""
import importlib.util
import math
import statistics
from pathlib import Path

_PS_PATH = Path(__file__).resolve().with_name("_path_stability_factor.py")
_PS_SPEC = importlib.util.spec_from_file_location("_btc_path_stability_factor", str(_PS_PATH))
_PS_MOD = importlib.util.module_from_spec(_PS_SPEC)
_PS_SPEC.loader.exec_module(_PS_MOD)

ENABLED = True

_NORM_INV = statistics.NormalDist().inv_cdf
_SQRT_5 = math.sqrt(5.0)
_SCALE_T5 = math.sqrt(5.0 / 3.0)

STRATEGY = {
<<<<<<< HEAD:有效策略/Q4_Q1V2与v13高胜率双核.py
    "name": "Q4_Q1V3与无量纲v13双核",
=======
    "name": "旧1.0_Q4双核高胜率",
    "series": "旧",
    "version": "1.0",
    "source_family": "Q4_Q1V2与v13高胜率双核",
    "category": "定价/现货",
>>>>>>> 29aaaa3 (更新模拟器界面并整理策略归档):淘汰策略/旧1.0_Q4双核高胜率.py
    "mode": "momentum",
    "stake": 2.20,
    "entry_start": 120,
    "entry_end": 265,
    "lookback": 15,
    "trend_lookback": 180,
    "min_speed": 0.0,
    "min_impulse": 0.0,
    "min_distance": 0.0,
    "min_entry_ask": 0.35,
    "max_entry_ask": 0.78,
    "max_spread": 0.02,
    "tp": None,
    "stop_loss": None,
    "exit_remaining": 3,
    "flip_multiple": 0.0,
    "flip_min_impulse": 9999.0,
    "continuous_lookback_seconds": 180,
    "min_clean_rounds": 0,
    # Q1_V3 parameters
    "min_remaining": 35.0,
    "q1_ask_min": 0.55,
    "q1_ask_max": 0.78,
    "q1_max_spread": 0.02,
    "q1_z_diff": 0.80,
    "q1_base_stake": 1.50,
    "q1_max_stake": 3.00,
    # Dimensionless v13 parameters
    "v13_start": 175,
    "v13_end": 200,
    "v13_ask_min": 0.35,
    "v13_ask_max": 0.78,
    "v13_max_spread": 0.02,
    "v13_min_edge": 0.030,
    "v13_base_stake": 1.80,
    "v13_max_stake": 3.20,
    # Unified risk control
    "slippage_buffer": 0.01,
    "daily_safety_buffer": 0.50,
    "min_stake": 1.00,
}


def _finite(v):
    return isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v)


def _get(obj, k, d=None):
    return d if obj is None else (obj.get(k, d) if isinstance(obj, dict) else getattr(obj, k, d))


def _t5_cdf(x):
    r = math.sqrt(x * x + 5.0)
    s = x / r
    c = _SQRT_5 / r
    return 0.5 + (math.atan2(x, _SQRT_5) + s * c + (2.0 / 3.0) * s * (c ** 3)) / math.pi


def _debiased_spot(context):
    ref = context.get("reference")
    sp = context.get("spot_price")
    sv = context.get("spot")
    pv = context.get("price")
    if _finite(sp) and sv is not None and pv is not None:
        pts_b = sv.points(60)
        diffs = []
        for st, val in pts_b[::2]:
            if _finite(val):
                rv = pv.value_at_ms(st, max_age_ms=3000)
                if _finite(rv):
                    diffs.append(float(val) - float(rv))
        basis = statistics.median(diffs) if len(diffs) >= 5 else context.get("spot_basis")
        if _finite(basis):
            return float(sp) - float(basis)
    return float(ref) if _finite(ref) else None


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
    ref = context.get("reference")
    target = context.get("target")
    price = context.get("price")
    fees = context.get("fees")
    if (
        not all(_finite(x) for x in (elapsed, remaining, ref, target))
        or float(remaining) < float(p["min_remaining"])
        or price is None
        or fees is None
    ):
        return None

    spot_view = context.get("spot")
    fair_spot = _debiased_spot(context)
    vols = [
        price.realized_volatility(window_seconds=180, min_samples=20),
        price.realized_volatility(window_seconds=30, min_samples=8),
    ]
    if spot_view is not None:
        vols.append(spot_view.realized_volatility(window_seconds=180, min_samples=20))
        vols.append(spot_view.realized_volatility(window_seconds=30, min_samples=8))
    valid_vols = [float(v) for v in vols if _finite(v) and float(v) > 0.05]
    if not valid_vols:
        return None
    sigma_eff = max(valid_vols)
    denom = sigma_eff * math.sqrt(float(remaining))
    if denom <= 0:
        return None

    # 引擎 B：无量纲 v13 前半程稳态单边（175~200s）
    if float(p["v13_start"]) <= float(elapsed) <= float(p["v13_end"]):
        ps = _PS_MOD.compute_path_stability(context, window_seconds=150.0, band_sigma_mult=0.35)
        dist = float(ref) - float(target)
        if ps is not None and ps["is_stable"] and dist != 0.0:
            side = "up" if dist > 0 else "down"
            direction = 1.0 if side == "up" else -1.0
            slope_60 = price.slope(60)
            spot_ok = (fair_spot is None) or ((fair_spot - float(target)) * direction > 0.0)
            slope_ok = (not _finite(slope_60)) or (float(slope_60) * direction >= 0.0)
            if spot_ok and slope_ok:
                ask = context.get(side + "_ask")
                bid = context.get(side + "_bid")
                if (
                    _finite(ask) and _finite(bid) and ask >= bid
                    and float(p["v13_ask_min"]) <= float(ask) <= float(p["v13_ask_max"])
                    and (float(ask) - float(bid)) <= float(p["v13_max_spread"]) + 1e-9
                ):
                    z_eff = ((fair_spot if fair_spot is not None else float(ref)) - float(target)) / denom
                    p_up = _t5_cdf(z_eff * _SCALE_T5)
                    p_side = p_up if side == "up" else (1.0 - p_up)
                    be_eff = fees.break_even_probability(min(0.99, float(ask) + float(p["slippage_buffer"])))
                    if _finite(be_eff) and be_eff < 1.0 and (p_side - float(be_eff)) >= float(p["v13_min_edge"]):
                        desired = float(p["v13_base_stake"]) + (float(p["v13_max_stake"]) - float(p["v13_base_stake"])) * ps["stability_score"]
                        stake = round(min(desired, safe_budget, max_order), 2)
                        ask_sz = context.get(side + "_ask_size")
                        if stake >= min_stake and (not _finite(ask_sz) or float(ask_sz) * float(ask) >= 1.5 * stake):
                            return {
                                "side": side,
                                "amount": stake,
                                "hold_to_settlement": True,
                                "reason": f"Q4_v13_st={ps['stability_score']:.2f}_e={p_side - float(be_eff):+.3f}",
                                "metadata": {"engine": "v13_dimless", "stability": round(ps["stability_score"], 3), "crossings": ps["crossings"]},
                            }

    # 引擎 A：Q1_V3 期权隐含偏离（120~265s，ask ∈ [0.55, 0.78]）
    ua = context.get("up_ask")
    ub = context.get("up_bid")
    if _finite(ua) and _finite(ub) and ua >= ub and (float(ua) - float(ub)) <= float(p["q1_max_spread"]) + 1e-9:
        mid_up = 0.5 * (float(ua) + float(ub))
        if 0.05 < mid_up < 0.95:
            z_chain = (float(ref) - float(target)) / denom
            z_opt = _NORM_INV(mid_up)
            z_diff = z_opt - z_chain
            if abs(z_diff) >= float(p["q1_z_diff"]):
                side = "up" if z_diff > 0 else "down"
                direction = 1.0 if side == "up" else -1.0
                # 币安去偏现货同向确认
                spot_confirmed = True
                if fair_spot is not None:
                    z_spot = (fair_spot - float(target)) / denom
                    if (z_spot - z_chain) * direction <= 0.05 and z_spot * direction < 0.35:
                        spot_confirmed = False
                if spot_confirmed:
                    ask = context.get(side + "_ask")
                    bid = context.get(side + "_bid")
                    if (
                        _finite(ask) and _finite(bid) and ask >= bid
                        and float(p["q1_ask_min"]) <= float(ask) <= float(p["q1_ask_max"])
                        and (float(ask) - float(bid)) <= float(p["q1_max_spread"]) + 1e-9
                    ):
                        be_eff = fees.break_even_probability(min(0.99, float(ask) + float(p["slippage_buffer"])))
                        mid_side = mid_up if side == "up" else (1.0 - mid_up)
                        if _finite(be_eff) and be_eff < 1.0 and mid_side >= float(be_eff) - 0.025:
                            strength = max(0.0, min(1.0, (abs(z_diff) - float(p["q1_z_diff"])) / 0.80))
                            desired = float(p["q1_base_stake"]) + (float(p["q1_max_stake"]) - float(p["q1_base_stake"])) * strength
                            stake = round(min(desired, safe_budget, max_order), 2)
                            ask_sz = context.get(side + "_ask_size")
                            if stake >= min_stake and (not _finite(ask_sz) or float(ask_sz) * float(ask) >= 1.5 * stake):
                                return {
                                    "side": side,
                                    "amount": stake,
                                    "hold_to_settlement": True,
                                    "reason": f"Q4_Q1V3_zd={z_diff:+.2f}_ask={ask:.2f}_s={stake:.2f}",
                                    "metadata": {"engine": "Q1_V3", "z_diff": round(z_diff, 3)},
                                }

    return None
