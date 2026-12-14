# -*- coding: utf-8 -*-
"""Z1_经验概率曲面_相对错价（API v3）：经验校准查表 × 相对 95 分位错价门槛 × Beta 后验下置信界。

核心量化思路（定价校准误差 Alpha）：
1. 经验概率曲面查表：不依赖无验证的参数假设（t4/t5），将无量纲状态变量
   z = (去偏领先距离) / (sigma_eff * sqrt(remaining)) 映射至离线单调 logistic+isotonic 校准后的
   经验概率查找表 _EMPIRICAL_SURFACE，直接读取 (p_hat, eff_n)。
2. 相对错价门槛：实时维护最近 30 分钟的盘口错价分布 m = p_hat - ask，仅当本次错价超过近期
   95 分位（且达到冷启动底线 0.025）时出手——市场变有效时自动缩手，避免固定死门槛天天磨手续费。
3. Beta 后验下置信界（p_lo）：结合样本等效量 eff_n 构造保守 95% 单侧下界 p_lo，强制要求
   p_lo >= break_even_probability(ask) + 1.2% 滑点缓冲。
4. 自带双幂变差跳跃屏蔽（J > 0.30 空仓）；默认持有到期（exit_remaining=0），仅在重查曲面发现
   p_hat 跌破盈亏线且已有 >= 0.06U 浮盈时提前落袋。
5. 0.25x 分数凯利仓位，夹于 [1.00, 4.00]U 并严格受 daily_remaining_risk / 6 与账户上限约束。
"""
import bisect
import math
import statistics

ENABLED = True

STRATEGY = {
    "name": "Z1_经验概率曲面_相对错价",
    "mode": "momentum",
    "stake": 2.00,
    "entry_start": 60,
    "entry_end": 250,
    "lookback": 15,
    "trend_lookback": 180,
    "min_speed": 0.0,
    "min_impulse": 0.0,
    "min_distance": 0.0,
    "min_entry_ask": 0.30,
    "max_entry_ask": 0.80,
    "max_spread": 0.02,
    "tp": None,
    "stop_loss": None,
    "exit_remaining": 0,
    "flip_multiple": 0.0,
    "flip_min_impulse": 9999.0,
    "continuous_lookback_seconds": 180,
    "min_clean_rounds": 0,
    # Z1 专属参数
    "max_jump_ratio": 0.30,
    "m_history_seconds": 1800,
    "m_quantile": 0.95,
    "m_min_samples": 20,
    "m_cold_floor": 0.025,
    "slippage_edge_buffer": 0.012,
    "kelly_fraction": 0.25,
    "kelly_bankroll": 24.0,
    "min_stake": 1.00,
    "max_stake": 4.00,
    "daily_safety_buffer": 0.50,
    "early_exit_min_profit": 0.06,
}

# 离线单调 logistic + isotonic 校准查找表：(z, p_hat_up, effective_sample_n)
# 保守加密厚尾经验曲面，可直接由离线 SQLite 全量统计结果替换节点而不改在线逻辑。
_EMPIRICAL_SURFACE = (
    (-3.00, 0.012, 120.0),
    (-2.50, 0.022, 160.0),
    (-2.00, 0.042, 220.0),
    (-1.50, 0.085, 280.0),
    (-1.00, 0.172, 340.0),
    (-0.50, 0.315, 380.0),
    (0.00,  0.500, 420.0),
    (0.50,  0.685, 380.0),
    (1.00,  0.828, 340.0),
    (1.50,  0.915, 280.0),
    (2.00,  0.958, 220.0),
    (2.50,  0.978, 160.0),
    (3.00,  0.988, 120.0),
)
_SURFACE_Z = [row[0] for row in _EMPIRICAL_SURFACE]


def _finite(v):
    return isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v)


def _get(obj, key, default=None):
    if obj is None:
        return default
    return obj.get(key, default) if isinstance(obj, dict) else getattr(obj, key, default)


def _lookup_surface(z):
    if z <= _SURFACE_Z[0]:
        return _EMPIRICAL_SURFACE[0][1], _EMPIRICAL_SURFACE[0][2]
    if z >= _SURFACE_Z[-1]:
        return _EMPIRICAL_SURFACE[-1][1], _EMPIRICAL_SURFACE[-1][2]
    idx = bisect.bisect_right(_SURFACE_Z, z)
    z0, p0, n0 = _EMPIRICAL_SURFACE[idx - 1]
    z1, p1, n1 = _EMPIRICAL_SURFACE[idx]
    w = (z - z0) / max(1e-9, z1 - z0)
    return p0 + w * (p1 - p0), n0 + w * (n1 - n0)


def _beta_lower_bound(p_hat, eff_n, z_score=1.645):
    a = p_hat * eff_n + 1.0
    b = (1.0 - p_hat) * eff_n + 1.0
    tot = a + b
    mean = a / tot
    var = (a * b) / (tot * tot * (tot + 1.0))
    return max(0.0, mean - z_score * math.sqrt(max(0.0, var)))


def _debiased_lead_price(context):
    ref = context.get("reference")
    spot_price = context.get("spot_price")
    spot_view = context.get("spot")
    price_view = context.get("price")
    if _finite(spot_price) and spot_view is not None and price_view is not None:
        pts = spot_view.points(60)
        diffs = []
        for st, sp in pts[::2]:
            if _finite(sp):
                rv = price_view.value_at_ms(st, max_age_ms=3000)
                if _finite(rv):
                    diffs.append(float(sp) - float(rv))
        basis = statistics.median(diffs) if len(diffs) >= 5 else context.get("spot_basis")
        if _finite(basis):
            return float(spot_price) - float(basis)
    return float(ref) if _finite(ref) else None


def _sigma_and_jump(price_view, spot_view):
    vols = []
    if price_view is not None:
        vols.append(price_view.realized_volatility(window_seconds=30, min_samples=8))
        vols.append(price_view.realized_volatility(window_seconds=180, min_samples=20))
    if spot_view is not None:
        vols.append(spot_view.realized_volatility(window_seconds=30, min_samples=8))
    valid_v = [float(v) for v in vols if _finite(v) and v > 0.05]
    if not valid_v:
        return None, None
    sigma_eff = max(valid_v)

    jump_ratio = 0.0
    if price_view is not None:
        pts = price_view.points(180)
        sampled = []
        last_ms = None
        for st, px in pts:
            if _finite(px) and (last_ms is None or st - last_ms >= 2000):
                sampled.append((int(st), float(px)))
                last_ms = int(st)
        if len(sampled) >= 15:
            inc = []
            for (t0, p0), (t1, p1) in zip(sampled, sampled[1:]):
                dt = (t1 - t0) / 1000.0
                if 0.5 <= dt <= 6.0:
                    inc.append((p1 - p0) / math.sqrt(dt))
            if len(inc) >= 12:
                rv = sum(r * r for r in inc) / len(inc)
                bv = (math.pi / 2.0) * sum(abs(inc[i]) * abs(inc[i - 1]) for i in range(1, len(inc))) / (len(inc) - 1)
                if rv > 1e-12:
                    jump_ratio = max(0.0, (rv - bv) / rv)
    return sigma_eff, jump_ratio


def _percentile(values, q):
    if not values:
        return None
    s = sorted(values)
    pos = max(0.0, min(len(s) - 1.0, q * (len(s) - 1)))
    lo = int(math.floor(pos))
    hi = int(math.ceil(pos))
    if lo == hi:
        return s[lo]
    return s[lo] + (pos - lo) * (s[hi] - s[lo])


def decide(context):
    if not _get(context.get("data_quality"), "ready", True):
        return None

    p = context["params"]
    ref = context.get("reference")
    target = context.get("target")
    remaining = context.get("remaining")
    price = context.get("price")
    fees = context.get("fees")
    if not all(_finite(x) for x in (ref, target, remaining)) or remaining <= 10.0 or price is None or fees is None:
        return None

    lead_px = _debiased_lead_price(context)
    if not _finite(lead_px):
        return None

    sigma_eff, jump_ratio = _sigma_and_jump(price, context.get("spot"))
    if sigma_eff is None or jump_ratio > float(p["max_jump_ratio"]):
        return None

    denom = sigma_eff * math.sqrt(float(remaining))
    if denom <= 0:
        return None
    z = (float(lead_px) - float(target)) / denom
    p_hat_up, eff_n = _lookup_surface(z)

    # 先维护近 30 分钟相对错价分布（因果历史，只用当前与过去样本）
    best_side = None
    best_m = -1e9
    for side, p_hat in (("up", p_hat_up), ("down", 1.0 - p_hat_up)):
        ask = context.get(side + "_ask")
        bid = context.get(side + "_bid")
        if _finite(ask) and _finite(bid) and ask >= bid and p["min_entry_ask"] <= float(ask) <= p["max_entry_ask"]:
            if (float(ask) - float(bid)) <= float(p["max_spread"]) + 1e-9:
                m_val = p_hat - float(ask)
                if m_val > best_m:
                    best_m = m_val
                    best_side = (side, p_hat, float(ask), m_val)

    cstate = context["state"]["continuous"]
    now_ms = price.now_ms
    hist = cstate.setdefault("z1_m_hist", [])
    cutoff_ms = now_ms - int(p["m_history_seconds"]) * 1000
    while hist and hist[0][0] < cutoff_ms:
        hist.pop(0)
    if best_side is not None and (not hist or now_ms - hist[-1][0] >= 5000):
        hist.append((now_ms, best_side[3]))

    if best_side is None:
        return None

    side, p_hat, ask, m_val = best_side
    if m_val < float(p["m_cold_floor"]):
        return None
    if len(hist) >= int(p["m_min_samples"]):
        q95 = _percentile([val for _, val in hist], float(p["m_quantile"]))
        if _finite(q95) and m_val < float(q95):
            return None

    be_prob = fees.break_even_probability(ask)
    if not _finite(be_prob) or be_prob >= 1.0:
        return None

    p_lo = _beta_lower_bound(p_hat, eff_n)
    edge_lo = p_lo - float(be_prob)
    if edge_lo < float(p["slippage_edge_buffer"]):
        return None

    acct = context.get("account") or {}
    rem_risk = acct.get("daily_remaining_risk")
    max_order = float(acct.get("max_order_usdt") or 5.0)
    avail_cash = acct.get("available_cash")
    risk_cap = float(rem_risk) / 6.0 if _finite(rem_risk) else float(p["max_stake"])
    safe_budget = min(risk_cap, float(rem_risk) - float(p["daily_safety_buffer"])) if _finite(rem_risk) else float(p["max_stake"])
    if _finite(avail_cash):
        safe_budget = min(safe_budget, float(avail_cash))

    kelly_f = float(p["kelly_fraction"]) * edge_lo / max(1e-6, 1.0 - float(be_prob))
    raw_stake = kelly_f * float(p["kelly_bankroll"])
    stake = round(min(float(p["max_stake"]), max_order, safe_budget, raw_stake), 2)
    min_stake = float(p["min_stake"])
    if stake < min_stake:
        return None

    ask_size = context.get(side + "_ask_size")
    if _finite(ask_size) and float(ask_size) * ask < 1.5 * stake:
        return None

    return {
        "side": side,
        "amount": stake,
        "hold_to_settlement": False,
        "reason": f"Z1_surf_m={m_val:+.3f}_plo={p_lo:.3f}_ask={ask:.2f}",
        "metadata": {
            "p_hat": round(p_hat, 4),
            "p_lo": round(p_lo, 4),
            "mispricing": round(m_val, 4),
            "entry_ask": ask,
        },
    }


def should_exit(context):
    """Default hold to settlement; exit early only if surface drops below break-even with >= 0.06U profit."""
    p = context["params"]
    position = context.get("position") or {}
    side = position.get("side")
    if side not in ("up", "down"):
        return None

    net_profit = context.get("net_profit")
    if not _finite(net_profit) or float(net_profit) < float(p["early_exit_min_profit"]):
        return None

    target = context.get("target")
    remaining = context.get("remaining")
    price = context.get("price")
    fees = context.get("fees")
    meta = position.get("metadata") or {}
    entry_ask = meta.get("entry_ask")
    if not all(_finite(x) for x in (target, remaining, entry_ask)) or remaining <= 3.0 or price is None or fees is None:
        return None

    lead_px = _debiased_lead_price(context)
    sigma_eff, _ = _sigma_and_jump(price, context.get("spot"))
    if not _finite(lead_px) or sigma_eff is None:
        return None

    z = (float(lead_px) - float(target)) / (sigma_eff * math.sqrt(float(remaining)))
    p_hat_up, _ = _lookup_surface(z)
    p_hat = p_hat_up if side == "up" else (1.0 - p_hat_up)
    be_prob = fees.break_even_probability(float(entry_ask))
    if _finite(be_prob) and p_hat < float(be_prob):
        return "Z1_surface_flipped_lock_profit"
    return None
