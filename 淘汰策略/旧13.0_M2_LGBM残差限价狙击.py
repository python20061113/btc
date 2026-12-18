# -*- coding: utf-8 -*-
"""M2_LGBM残差限价狙击（API v3.1 · Maker Post-Only）：LGBM 校准残差下界 LCB × 0% 费率被动挂单。

核心量化思路：
1. 使用共享核心 `_x9_x12_core.py` 提取 9 维严格因果特征，通过 Platt-Tau 校准后的残差集成预测
   保守概率下界 p_lcb（避免高估边际优势）。
2. 将原本用于 Taker FOK 吃单的 LGBM 信号升级为 Post-Only 被动限价挂单（0% 费率）：
   把 200bps Taker 费与 1¢ 买一卖一价差从“成本”转化为“安全垫”，大幅降低所需错价门槛。
3. 内置币安现货冲击自动撤单（cancel_on_spot_shock_sigma=1.40）、14s TTL 与最后 25s 强制撤单。
"""
import importlib.util
import math
from pathlib import Path

_CORE_PATH = Path(__file__).resolve().with_name("_x9_x12_core.py")
_SPEC = importlib.util.spec_from_file_location("_btc_x9_x12_core", str(_CORE_PATH))
_CORE = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(_CORE)

_PS_PATH = Path(__file__).resolve().with_name("_path_stability_factor.py")
_PS_SPEC = importlib.util.spec_from_file_location("_btc_path_stability_factor", str(_PS_PATH))
_PS_MOD = importlib.util.module_from_spec(_PS_SPEC)
_PS_SPEC.loader.exec_module(_PS_MOD)

ENABLED = True

STRATEGY = {
    "name": "旧13.0_M2_LGBM残差限价狙击",
    "series": "旧",
    "version": "13.0",
    "mode": "momentum",
    "stake": 2.50,
    "entry_start": 45,
    "entry_end": 255,
    "lookback": 15,
    "trend_lookback": 180,
    "min_speed": 0.0,
    "min_impulse": 0.0,
    "min_distance": 0.0,
    "min_entry_ask": 0.40,
    "max_entry_ask": 0.85,
    "max_spread": 0.03,
    "tp": None,
    "stop_loss": None,
    "exit_remaining": 3,
    "flip_multiple": 0.0,
    "flip_min_impulse": 9999.0,
    "continuous_lookback_seconds": 180,
    "min_clean_rounds": 0,
    # M2 专属参数
    "min_maker_edge": 0.025,
    "lcb_kappa": 0.50,
    "ttl_seconds": 14.0,
    "cancel_remaining": 25.0,
    "cancel_on_spot_shock_sigma": 1.40,
    "kelly_fraction": 0.25,
    "kelly_bankroll": 25.0,
    "min_stake": 1.00,
    "max_stake": 4.50,
    "daily_safety_buffer": 0.50,
}


def _floor_tick(px, tick=0.01):
    return round(max(tick, min(1.0 - tick, math.floor(float(px) / tick + 1e-9) * tick)), 4)


def decide(context):
    if not context.get("data_quality", {}).get("ready", True):
        return None
    p = context["params"]
    remaining = context.get("remaining")
    if not _CORE.finite(remaining) or float(remaining) <= float(p["cancel_remaining"]) + 5.0:
        return None

    model = _CORE.get_ensemble_model(p.get("artifact_name"))
    feats, bundle = _CORE.extract_features(context, prior_df=model.prior_df)
    if feats is None:
        return None
    if bundle["spread"] > float(p["max_spread"]) + 1e-9:
        return None
    if float(feats.get("jump_share", 0.0)) > 0.35:
        return None

    acct = context.get("account") or {}
    rem_risk = acct.get("daily_remaining_risk")
    max_order = float(acct.get("max_order_usdt") or 5.0)
    avail_cash = acct.get("available_cash")
    safe_cap = min(max_order, float(avail_cash)) if _CORE.finite(avail_cash) else max_order
    if _CORE.finite(rem_risk):
        safe_cap = min(safe_cap, max(0.0, float(rem_risk) - float(p["daily_safety_buffer"])))
    min_stake = float(p["min_stake"])
    if safe_cap + 1e-9 < min_stake:
        return None

    pred = model.predict(feats, bundle["p_prior"], bundle["tau"], kappa=float(p["lcb_kappa"]), p_mid=bundle["p_mid"])
    # 融合 v13 无量纲路径稳定度因子：锯齿局收紧挂单边际并降仓，稳态局适度加权
    ps = _PS_MOD.compute_path_stability(context, window_seconds=150.0, band_sigma_mult=0.35)
    extra_edge = 0.0
    stab_stake_mult = 1.0
    if ps is not None:
        if ps["is_choppy"]:
            extra_edge = 0.015
            stab_stake_mult = 0.70
        elif ps["is_stable"]:
            stab_stake_mult = 1.15

    min_edge = float(p["min_maker_edge"]) + extra_edge
    best = None
    for side, p_lcb, d_sign in (("up", pred["p_lcb_up"], 1.0), ("down", pred["p_lcb_down"], -1.0)):
        ask = context.get(side + "_ask")
        bid = context.get(side + "_bid")
        if not _CORE.finite(ask) or not _CORE.finite(bid) or float(ask) <= float(bid):
            continue
        if float(ask) - float(bid) > float(p["max_spread"]) + 1e-9:
            continue
        # 防接飞刀：10s 现货动量不过度逆向
        if float(feats.get("mom_10", 0.0)) * d_sign < -0.60:
            continue
        max_passive = _floor_tick(min(float(bid), float(ask) - 0.01))
        fair_bid = _floor_tick(float(p_lcb) - min_edge)
        limit_px = min(max_passive, fair_bid)
        if limit_px >= float(ask) - 1e-9:
            continue
        if not (float(p["min_entry_ask"]) <= limit_px <= float(p["max_entry_ask"])):
            continue
        if float(bid) - limit_px > 0.02 + 1e-9:
            continue
        edge = float(p_lcb) - limit_px
        if edge < min_edge:
            continue
        kelly_f = float(p["kelly_fraction"]) * edge / max(1e-6, 1.0 - limit_px)
        raw_stake = kelly_f * float(p["kelly_bankroll"]) * stab_stake_mult
        stake = round(_CORE.clamp(raw_stake, min_stake, min(float(p["max_stake"]), safe_cap)), 2)
        if stake < min_stake:
            continue
        if best is None or edge > best["edge"]:
            best = {"side": side, "limit_price": limit_px, "amount": stake, "edge": edge, "p_lcb": float(p_lcb)}

    if best is None:
        return None

    return {
        "side": best["side"],
        "amount": best["amount"],
        "order_type": "limit_post_only",
        "limit_price": best["limit_price"],
        "ttl_seconds": float(p["ttl_seconds"]),
        "cancel_remaining": float(p["cancel_remaining"]),
        "cancel_on_spot_shock_sigma": float(p["cancel_on_spot_shock_sigma"]),
        "hold_to_settlement": True,
        "reason": f"M2_lgbm_maker_lp={best['limit_price']:.2f}_e={best['edge']:+.3f}",
        "metadata": {
            "p_lcb": round(best["p_lcb"], 4),
            "limit_price": best["limit_price"],
            "maker_edge": round(best["edge"], 4),
            "p_std": round(pred["p_std"], 4),
        },
    }
