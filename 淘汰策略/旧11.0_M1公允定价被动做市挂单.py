# -*- coding: utf-8 -*-
"""M1_公允定价被动做市挂单（API v3.1 · Maker Post-Only）：0% 费率被动限价挂单 + 毒流撤单 + 尾盘防护。

核心量化思路（基于预测市场微观结构与学术实证）：
1. 费率与冷门偏差象限优势：Predict.fun 对 Maker 限价单实行 0% 手续费（并享返佣），彻底消除 200bps Taker 摩擦；
   只在中高概率优势区（limit_price ∈ [0.42, 0.85]）挂被动买单，规避散户冷门偏差（Favorite-Longshot Bias）高估区。
2. 三层去偏厚尾公允定价：利用 60s 滚动中位基差去偏币安现货，结合多尺度保守波动率与 BNS 双幂变差跳跃过滤，
   以单位方差校准 Student-t(5) 计算真实胜率 p_fair。
3. 严格 Post-Only 挂单报价：在 min(best_bid, floor_tick(p_fair - min_maker_edge)) 处挂被动限价买单，
   要求严格低于 best_ask（绝不越价吃单），成交即持有至到期结算（零双边摩擦）。
4. 逆向选择与尾盘操纵防护：
   - cancel_on_spot_shock_sigma=1.4：挂单期间若币安现货朝不利方向突发冲击，立即触发撤单保护；
   - ttl_seconds=12s：超时未成交自动撤单重评；
   - entry_end=255s / cancel_remaining=25s：在到期前 25 秒全部撤单停挂，彻底规避尾盘 10 秒现货操纵。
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

STRATEGY = {
    "name": "旧11.0_M1公允定价被动做市挂单",
    "series": "旧",
    "version": "11.0",
    "mode": "momentum",
    "stake": 2.50,
    "entry_start": 45,
    "entry_end": 255,
    "lookback": 15,
    "trend_lookback": 180,
    "min_speed": 0.0,
    "min_impulse": 0.0,
    "min_distance": 0.0,
    "min_entry_ask": 0.42,
    "max_entry_ask": 0.85,
    "max_spread": 0.03,
    "tp": None,
    "stop_loss": None,
    "exit_remaining": 3,
    "flip_multiple": 0.0,
    "flip_min_impulse": 9999.0,
    "continuous_lookback_seconds": 180,
    "min_clean_rounds": 0,
    # Maker 专属参数
    "min_maker_edge": 0.025,
    "max_jump_ratio": 0.30,
    "ttl_seconds": 12.0,
    "cancel_remaining": 25.0,
    "cancel_on_spot_shock_sigma": 1.40,
    "min_ofi_10": -0.35,
    "kelly_fraction": 0.25,
    "kelly_bankroll": 25.0,
    "min_stake": 1.00,
    "max_stake": 4.50,
    "daily_safety_buffer": 0.50,
}

_SQRT_5 = math.sqrt(5.0)
_SCALE_T5 = math.sqrt(5.0 / 3.0)


def _finite(v):
    return isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v)


def _get(obj, key, default=None):
    if obj is None:
        return default
    return obj.get(key, default) if isinstance(obj, dict) else getattr(obj, key, default)


def _t5_cdf(x):
    r = math.sqrt(x * x + 5.0)
    s = x / r
    c = _SQRT_5 / r
    return 0.5 + (math.atan2(x, _SQRT_5) + s * c + (2.0 / 3.0) * s * (c ** 3)) / math.pi


def _floor_tick(px, tick=0.01):
    return round(max(tick, min(1.0 - tick, math.floor(float(px) / tick + 1e-9) * tick)), 4)


def _spot_jump_ratio(spot_view):
    pts = spot_view.points(120)
    if len(pts) < 20:
        return 0.0
    sec_map = {}
    for st, px in pts:
        if _finite(px):
            sec_map[int(st) // 1000] = float(px)
    secs = sorted(sec_map)
    if len(secs) < 15:
        return 0.0
    diffs = []
    for i in range(1, len(secs)):
        dt = secs[i] - secs[i - 1]
        if 0 < dt <= 3:
            diffs.append((sec_map[secs[i]] - sec_map[secs[i - 1]]) / math.sqrt(float(dt)))
    if len(diffs) < 12:
        return 0.0
    rv = sum(d * d for d in diffs) / len(diffs)
    bv = (math.pi / 2.0) * sum(abs(diffs[i]) * abs(diffs[i - 1]) for i in range(1, len(diffs))) / (len(diffs) - 1)
    return max(0.0, min(1.0, (rv - bv) / rv)) if rv > 1e-12 else 0.0


def decide(context):
    if not _get(context.get("data_quality"), "ready", True):
        return None

    p = context["params"]
    acct = context.get("account") or {}
    rem_risk = acct.get("daily_remaining_risk")
    max_order = float(acct.get("max_order_usdt") or 5.0)
    avail_cash = acct.get("available_cash")
    safe_budget = (float(rem_risk) - float(p["daily_safety_buffer"])) if _finite(rem_risk) else float(p["max_stake"])
    if _finite(avail_cash):
        safe_budget = min(safe_budget, float(avail_cash))
    min_stake = float(p["min_stake"])
    if safe_budget + 1e-9 < min_stake:
        return None

    ref = context.get("reference")
    target = context.get("target")
    remaining = context.get("remaining")
    price = context.get("price")
    spot_price = context.get("spot_price")
    spot_view = context.get("spot")
    book = context.get("book")
    if (
        not all(_finite(x) for x in (ref, target, remaining, spot_price))
        or float(remaining) <= float(p["cancel_remaining"]) + 5.0
        or price is None
        or spot_view is None
    ):
        return None

    if not getattr(spot_view, "has_continuous", lambda s: False)(30):
        return None

    jump_ratio = _spot_jump_ratio(spot_view)
    if jump_ratio > float(p["max_jump_ratio"]):
        return None

    pts = spot_view.points(60)
    diffs = []
    for st, sp in pts[::2]:
        if _finite(sp):
            rv = price.value_at_ms(st, max_age_ms=3000)
            if _finite(rv):
                diffs.append(float(sp) - float(rv))
    basis_med = statistics.median(diffs) if len(diffs) >= 5 else context.get("spot_basis")
    if not _finite(basis_med):
        return None

    vols = [
        spot_view.realized_volatility(window_seconds=30, min_samples=8),
        spot_view.realized_volatility(window_seconds=180, min_samples=20),
        price.realized_volatility(window_seconds=180, min_samples=20),
    ]
    valid_vols = [float(v) for v in vols if _finite(v) and v > 0.05]
    if not valid_vols:
        return None
    sigma_eff = max(valid_vols)

    fair_spot = float(spot_price) - float(basis_med)
    denom = sigma_eff * math.sqrt(float(remaining))
    if denom <= 0:
        return None
    p_up = _t5_cdf(((fair_spot - float(target)) / denom) * _SCALE_T5)

    # 短期动量过滤：防止在现货剧烈反向砸盘时挂单接飞刀
    sp_chg5 = spot_view.change(5)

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

    best_quote = None
    min_edge = float(p["min_maker_edge"]) + extra_edge
    for side, p_side, d_sign in (("up", p_up, 1.0), ("down", 1.0 - p_up, -1.0)):
        ask = context.get(side + "_ask")
        bid = context.get(side + "_bid")
        if not _finite(ask) or not _finite(bid) or ask <= bid:
            continue
        if float(ask) - float(bid) > float(p["max_spread"]) + 1e-9:
            continue
        if _finite(sp_chg5) and float(sp_chg5) * d_sign < -0.75 * sigma_eff * math.sqrt(5.0):
            continue
        if book is not None:
            ofi_10 = book.order_flow_imbalance(side, window_seconds=10, normalized=True)
            if _finite(ofi_10) and float(ofi_10) < float(p["min_ofi_10"]):
                continue

        # 严格 Post-Only 挂价：最高不超过当前买一（或卖一减1跳）且留足安全边际
        max_passive = _floor_tick(min(float(bid), float(ask) - 0.01))
        fair_bid = _floor_tick(p_side - min_edge)
        limit_px = min(max_passive, fair_bid)
        if limit_px >= float(ask) - 1e-9:
            continue
        if not (float(p["min_entry_ask"]) <= limit_px <= float(p["max_entry_ask"])):
            continue
        # 若挂价离当前买一过远（> 2 跳），成交率过低不挂无意义远单
        if float(bid) - limit_px > 0.02 + 1e-9:
            continue

        maker_edge = p_side - limit_px  # 0% Maker 手续费
        if maker_edge < min_edge:
            continue

        kelly_f = float(p["kelly_fraction"]) * maker_edge / max(1e-6, 1.0 - limit_px)
        raw_stake = kelly_f * float(p["kelly_bankroll"]) * max(0.6, 1.0 - 0.4 * jump_ratio) * stab_stake_mult
        stake = round(min(float(p["max_stake"]), max_order, safe_budget, raw_stake), 2)
        if stake < min_stake:
            continue

        if best_quote is None or maker_edge > best_quote["edge"]:
            best_quote = {
                "side": side,
                "limit_price": limit_px,
                "amount": stake,
                "edge": maker_edge,
                "p_side": p_side,
            }

    if best_quote is None:
        return None

    return {
        "side": best_quote["side"],
        "amount": best_quote["amount"],
        "order_type": "limit_post_only",
        "limit_price": best_quote["limit_price"],
        "ttl_seconds": float(p["ttl_seconds"]),
        "cancel_remaining": float(p["cancel_remaining"]),
        "cancel_on_spot_shock_sigma": float(p["cancel_on_spot_shock_sigma"]),
        "hold_to_settlement": True,
        "reason": f"M1_maker_lp={best_quote['limit_price']:.2f}_e={best_quote['edge']:+.3f}",
        "metadata": {
            "p_fair": round(best_quote["p_side"], 4),
            "limit_price": best_quote["limit_price"],
            "maker_edge": round(best_quote["edge"], 4),
            "jump_ratio": round(jump_ratio, 4),
        },
    }
