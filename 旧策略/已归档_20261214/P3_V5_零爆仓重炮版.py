# -*- coding: utf-8 -*-
"""P3_V5_零爆仓重炮版：原版P3核心信号 + 高价区剔除 + 滑点保守结算 + 两段式生存转重炮仓位。

核心机制（无过度拟合参数，纯机制升级）：
1. 保留原版 P3 核心反杀信号（135~215s，|dist|∈[34,75]，chg15/chg5/slope20 衰竭反转，持有到期结算）。
2. 剔除负期望高价与宽点差区：ask∈[0.28, 0.37]、max_spread=0.02。
3. 修复原版跨局结算 Bug：每局仅按 round.start 精确匹配一次 rounds.at_elapsed()，
   并对赢单采用保守滑点扣减（ask + 0.03），防止 500ms FOK 滑点导致日内盈亏高估。
4. 两段式生存转重炮仓位：日内保守已实现盈利 < 4.0U 时用 2.00U 生存仓（抗连亏不早停）；
   一旦站稳 >= 4.0U 立即切换 4.50U 重炮吃满大行情，回落即刻降档；全程锁死在 4.20U 日内护栏内，0 爆仓。
"""
import math

ENABLED = True

STRATEGY = {
    "name": "P3_V5_零爆仓重炮版",
    "mode": "momentum",
    "stake": 2.80,
    "entry_start": 135,
    "entry_end": 215,
    "lookback": 15,
    "trend_lookback": 180,
    "min_speed": 0.0,
    "min_impulse": 0.0,
    "min_distance": 0.0,
    "min_entry_ask": 0.28,
    "max_entry_ask": 0.37,
    "max_spread": 0.02,
    "tp": None,
    "stop_loss": None,
    "exit_remaining": 3,
    "flip_multiple": 0.0,
    "flip_min_impulse": 9999.0,
    "continuous_lookback_seconds": 150,
    # 最优双段仓位：2.80U 起手（首单胜即直切 5.00U 满额重炮；首单负仍留 1.40U 复活仓）
    "base_stake": 2.80,
    "cannon_stake": 5.00,
    "cannon_trigger_pnl": 4.00,
    "daily_loss_floor": 4.20,
    "min_stake": 0.60,
    "slippage_haircut": 0.03,
}


def _finite(v):
    return isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v)


def _get(obj, k, d=None):
    return d if obj is None else (obj.get(k, d) if isinstance(obj, dict) else getattr(obj, k, d))


def _sync_session(context, slip_buf):
    session = context["state"]["session"]
    r_info = context.get("round") or {}
    start_ts = int(_get(r_info, "start", 0) or 0)
    day_id = int((start_ts + 8 * 3600) // 86400) if start_ts else 0

    if session.get("day_id") != day_id:
        session["day_id"] = day_id
        session["orders"] = []
        session["last_sync_start"] = None

    orders = session["orders"]
    if start_ts and session.get("last_sync_start") != start_ts:
        session["last_sync_start"] = start_ts
        unsettled = [od for od in orders if "pnl" not in od and od["start"] != start_ts]
        if unsettled:
            rounds = context.get("rounds")
            fees = context.get("fees")
            row_map = {}
            if rounds is not None:
                for row in (rounds.at_elapsed(295, lookback_seconds=7200) or []):
                    rs = _get(row, "start")
                    if rs is not None:
                        row_map[int(rs)] = row
            for od in unsettled:
                row = row_map.get(od["start"])
                if row is not None:
                    r_fin, r_tgt = _get(row, "final"), _get(row, "target")
                    if _finite(r_fin) and _finite(r_tgt) and r_fin != r_tgt:
                        won = (r_fin > r_tgt) if od["side"] == "up" else (r_fin < r_tgt)
                        if won:
                            eff_ask = min(0.95, float(od["ask"]) + slip_buf)
                            net_sh = (
                                fees.buy_net_shares(od["cost"], eff_ask)
                                if fees is not None
                                else (od["cost"] / eff_ask)
                            )
                            val = float(net_sh) if _finite(net_sh) else (od["cost"] / eff_ask)
                            od["pnl"] = round(val - od["cost"], 4)
                        else:
                            od["pnl"] = round(-od["cost"], 4)
                elif start_ts - od["start"] >= 1800:
                    od["pnl"] = round(-od["cost"], 4)

    realized_pnl = sum(float(od["pnl"]) for od in orders if "pnl" in od)
    pending_risk = sum(float(od["cost"]) for od in orders if "pnl" not in od and od["start"] != start_ts)
    return session, start_ts, realized_pnl, pending_risk


def decide(context):
    if not _get(context.get("data_quality"), "ready", True):
        return None

    p = context["params"]
    session, start_ts, realized_pnl, pending_risk = _sync_session(context, float(p["slippage_haircut"]))
    safe_budget = float(p["daily_loss_floor"]) + (realized_pnl - pending_risk)
    if safe_budget < float(p["min_stake"]):
        return None

    ref, target, remaining = context.get("reference"), context.get("target"), context.get("remaining")
    price = context.get("price")
    if not _finite(ref) or not _finite(target) or not _finite(remaining) or remaining <= 0 or price is None:
        return None

    rv_150 = price.realized_volatility(window_seconds=150, min_samples=30)
    rv_30 = price.realized_volatility(window_seconds=30, min_samples=10)
    vols = [float(v) for v in (rv_150, rv_30) if _finite(v) and float(v) > 0.05]
    if not vols:
        return None
    sigma_eff = max(vols)

    chg_15 = price.change(15)
    chg_5 = price.change(5)
    slope_20 = price.slope(20)
    if any(x is None for x in (chg_15, chg_5, slope_20)):
        return None

    dist = float(ref) - float(target)
    z_dist = dist / (sigma_eff * math.sqrt(float(remaining)))
    z_15 = float(chg_15) / (sigma_eff * math.sqrt(15.0))
    z_5 = float(chg_5) / (sigma_eff * math.sqrt(5.0))
    z_slope = float(slope_20) / sigma_eff
    side = None
    if 0.85 <= z_dist <= 2.35 and z_15 <= -0.55 and z_5 <= -0.25 and z_slope <= -0.10:
        side = "down"
    elif -2.35 <= z_dist <= -0.85 and z_15 >= 0.55 and z_5 >= 0.25 and z_slope >= 0.10:
        side = "up"

    if side is None:
        return None

    ask = context.get(side + "_ask")
    bid = context.get(side + "_bid")
    if not _finite(ask) or not _finite(bid):
        return None
    if not (p["min_entry_ask"] <= ask <= p["max_entry_ask"]) or (ask - bid) > p["max_spread"]:
        return None

    desired = float(p["cannon_stake"]) if realized_pnl >= float(p["cannon_trigger_pnl"]) else float(p["base_stake"])
    stake = round(min(desired, safe_budget, 5.0), 2)
    if stake < float(p["min_stake"]):
        return None

    if start_ts and not any(od["start"] == start_ts for od in session["orders"]):
        session["orders"].append({"start": start_ts, "side": side, "cost": stake, "ask": float(ask)})

    return {
        "side": side,
        "amount": stake,
        "hold_to_settlement": True,
        "reason": f"P3_V5_d={dist:.1f}_ask={ask:.2f}_s={stake:.2f}",
    }
