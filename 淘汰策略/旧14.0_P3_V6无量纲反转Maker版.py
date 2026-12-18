# -*- coding: utf-8 -*-
"""P3_V6_无量纲反转Maker版（API v3.1 · 复活升级版）：三重反转衰竭 × 币安现货确认 × Maker Post-Only 0%费率。

由原版 P3_V5_零爆仓重炮版 完成 4 项核心复活改造：
1. 彻底移除 rounds.at_elapsed(295) 自猜盈亏与成交前记账，全面接入 API v3 context["account"] 真实风控与 min_stake=1.00U；
2. 增加去偏币安现货 5s/10s 同向反转确认，防止预言机滞后导致逆势接飞刀；
3. 从吃 2% 本金 Taker 费升级为 Maker Post-Only 被动挂单（0% 手续费，挂在卖一价下方 1 跳 + 现货冲击自动撤单），
   并叠加 Student-t(5) 校准概率下限过滤，有效对冲冷门偏差（FLB）；
4. 将 2.8U -> 5.0U 陡峭阶跃仓位改为随日内真实盈利平滑缩放（2.00U ~ 4.20U），控制连亏回吐。
"""
import math
import statistics

ENABLED = True

STRATEGY = {
    "name": "旧14.0_P3_V6无量纲反转Maker版",
    "series": "旧",
    "version": "14.0",
    "mode": "momentum",
    "stake": 2.00,
    "entry_start": 130,
    "entry_end": 225,
    "lookback": 15,
    "trend_lookback": 180,
    "min_speed": 0.0,
    "min_impulse": 0.0,
    "min_distance": 0.0,
    "min_entry_ask": 0.25,
    "max_entry_ask": 0.42,
    "max_spread": 0.02,
    "tp": None,
    "stop_loss": None,
    "exit_remaining": 3,
    "flip_multiple": 0.0,
    "flip_min_impulse": 9999.0,
    "continuous_lookback_seconds": 150,
    "min_clean_rounds": 0,
    # P3_V6 复活参数（修正无漂移 t5 门禁锁死 0 成交冲突：用合理超伸区 + 反 FLB 溢价上限）
    "min_z_dist": 0.60,
    "max_z_dist": 1.85,
    "min_rev_z15": 0.55,
    "min_rev_z5": 0.25,
    "min_rev_slope": 0.10,
    "min_t5_floor": 0.08,
    "max_flb_premium": 0.16,
    "base_stake": 2.00,
    "max_stake": 4.20,
    "profit_ramp_usdt": 6.00,
    "min_stake": 1.00,
    "daily_safety_buffer": 0.50,
    "ttl_seconds": 12.0,
    "cancel_remaining": 25.0,
    "cancel_on_spot_shock_sigma": 1.35,
}

_SQRT_5 = math.sqrt(5.0)
_SCALE_T5 = math.sqrt(5.0 / 3.0)


def _finite(v):
    return isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v)


def _get(obj, k, d=None):
    return d if obj is None else (obj.get(k, d) if isinstance(obj, dict) else getattr(obj, k, d))


def _t5_cdf(x):
    r = math.sqrt(x * x + 5.0)
    s = x / r
    c = _SQRT_5 / r
    return 0.5 + (math.atan2(x, _SQRT_5) + s * c + (2.0 / 3.0) * s * (c ** 3)) / math.pi


def _floor_tick(px, tick=0.01):
    return round(max(tick, min(1.0 - tick, math.floor(float(px) / tick + 1e-9) * tick)), 4)


def decide(context):
    if not _get(context.get("data_quality"), "ready", True):
        return None

    p = context["params"]
    acct = context.get("account") or {}
    rem_risk = acct.get("daily_remaining_risk")
    daily_pnl = float(acct.get("daily_realized_pnl") or 0.0)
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
    spot_view = context.get("spot")
    spot_price = context.get("spot_price")
    if (
        not all(_finite(x) for x in (ref, target, remaining))
        or float(remaining) <= float(p["cancel_remaining"]) + 5.0
        or price is None
    ):
        return None

    vols = [
        price.realized_volatility(window_seconds=150, min_samples=25),
        price.realized_volatility(window_seconds=30, min_samples=8),
    ]
    if spot_view is not None:
        vols.append(spot_view.realized_volatility(window_seconds=150, min_samples=20))
        vols.append(spot_view.realized_volatility(window_seconds=30, min_samples=8))
    valid_vols = [float(v) for v in vols if _finite(v) and float(v) > 0.05]
    if not valid_vols:
        return None
    sigma_eff = max(valid_vols)

    # 60s 滚动中位基差去偏
    fair_px = float(ref)
    if _finite(spot_price) and spot_view is not None:
        pts_b = spot_view.points(60)
        diffs = []
        for st, sp in pts_b[::2]:
            if _finite(sp):
                rv = price.value_at_ms(st, max_age_ms=3000)
                if _finite(rv):
                    diffs.append(float(sp) - float(rv))
        basis_med = statistics.median(diffs) if len(diffs) >= 5 else context.get("spot_basis")
        if _finite(basis_med):
            fair_px = float(spot_price) - float(basis_med)

    chg_15 = price.change(15)
    chg_5 = price.change(5)
    slope_20 = price.slope(20)
    if any(not _finite(x) for x in (chg_15, chg_5, slope_20)):
        return None

    denom = sigma_eff * math.sqrt(float(remaining))
    if denom <= 0:
        return None
    z_dist = (fair_px - float(target)) / denom
    z_15 = float(chg_15) / (sigma_eff * math.sqrt(15.0))
    z_5 = float(chg_5) / (sigma_eff * math.sqrt(5.0))
    z_slope = float(slope_20) / sigma_eff

    side = None
    direction = 0.0
    if (
        float(p["min_z_dist"]) <= z_dist <= float(p["max_z_dist"])
        and z_15 <= -float(p["min_rev_z15"])
        and z_5 <= -float(p["min_rev_z5"])
        and z_slope <= -float(p["min_rev_slope"])
    ):
        side = "down"
        direction = -1.0
    elif (
        -float(p["max_z_dist"]) <= z_dist <= -float(p["min_z_dist"])
        and z_15 >= float(p["min_rev_z15"])
        and z_5 >= float(p["min_rev_z5"])
        and z_slope >= float(p["min_rev_slope"])
    ):
        side = "up"
        direction = 1.0

    if side is None:
        return None

    # 币安现货 5s/10s 同向反转确认（杜绝预言机滞后接飞刀）
    if spot_view is not None:
        sp5 = spot_view.change(5)
        sp10 = spot_view.change(10)
        if _finite(sp5) and float(sp5) * direction <= 0.0:
            return None
        if _finite(sp10) and float(sp10) * direction < -0.15 * sigma_eff * math.sqrt(10.0):
            return None

    ask = context.get(side + "_ask")
    bid = context.get(side + "_bid")
    if not _finite(ask) or not _finite(bid) or float(ask) <= float(bid):
        return None
    if float(ask) - float(bid) > float(p["max_spread"]) + 1e-9:
        return None

    # Maker Post-Only 被动挂单（0% 费率）：挂在 min(bid, ask - 0.01)
    limit_px = _floor_tick(min(float(bid), float(ask) - 0.01))
    if limit_px >= float(ask) - 1e-9:
        return None
    if not (float(p["min_entry_ask"]) <= limit_px <= float(p["max_entry_ask"])):
        return None

    # 校准概率下限 + 反向冷门偏差（FLB）溢价上限过滤：
    # 剔除深度尾部彩票（p_t5 < 0.08）和严重高估溢价（limit_px - p_t5 > 0.16），同时允许真实反转衰竭触发 0% 费 Maker 挂单
    p_up_t5 = _t5_cdf(z_dist * _SCALE_T5)
    p_side_t5 = p_up_t5 if side == "up" else (1.0 - p_up_t5)
    if p_side_t5 < float(p["min_t5_floor"]):
        return None
    flb_premium = limit_px - p_side_t5
    if flb_premium > float(p["max_flb_premium"]):
        return None
    maker_ev = -flb_premium

    # 平滑盈利缓冲仓位（2.00U -> 4.20U，杜绝陡峭阶跃重炮）
    ramp = max(0.0, min(1.0, daily_pnl / max(1.0, float(p["profit_ramp_usdt"]))))
    desired = float(p["base_stake"]) + (float(p["max_stake"]) - float(p["base_stake"])) * ramp
    stake = round(min(desired, max_order, safe_budget), 2)
    if stake < min_stake:
        return None

    return {
        "side": side,
        "amount": stake,
        "order_type": "limit_post_only",
        "limit_price": limit_px,
        "ttl_seconds": float(p["ttl_seconds"]),
        "cancel_remaining": float(p["cancel_remaining"]),
        "cancel_on_spot_shock_sigma": float(p["cancel_on_spot_shock_sigma"]),
        "hold_to_settlement": True,
        "reason": f"P3V6_maker_z={z_dist:+.2f}_lp={limit_px:.2f}_s={stake:.2f}",
        "metadata": {
            "z_dist": round(z_dist, 3),
            "p_side_t5": round(p_side_t5, 4),
            "maker_ev": round(maker_ev, 4),
            "limit_price": limit_px,
            "daily_pnl": round(daily_pnl, 2),
        },
    }
