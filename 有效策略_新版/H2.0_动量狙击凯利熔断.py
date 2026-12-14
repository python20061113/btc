# -*- coding: utf-8 -*-
"""H2.0_动量狙击凯利熔断
源自“动量狙击 (Momentum into Close)”完整框架：
1. 到期前 120-260s 入场，要求 BTC 已移动 >= 50U（或 z >= 1.25）、去偏现货与预言机双源同向；
2. 市场盘口倾向支持动量方向（OBI >= 0 或 10s OFI >= 0），零漂移胜率 > 65% 且期待净边际 > +4%；
3. 1/4 凯利公式动态分配仓位 [1.0, 2.5]U，并内置严格因果的连续亏损 3 次休眠 3 局熔断器。
"""
import math

ENABLED = True

STRATEGY = {
    "name": "H2.0_动量狙击凯利熔断",
    "mode": "momentum",
    "stake": 2.0,
    "entry_start": 120,
    "entry_end": 260,
    "lookback": 15,
    "trend_lookback": 180,
    "min_speed": 0.0,
    "min_impulse": 0.0,
    "min_distance": 0.0,
    "min_entry_ask": 0.50,
    "max_entry_ask": 0.84,
    "max_spread": 0.025,
    "tp": None,
    "stop_loss": None,
    "exit_remaining": 0,
    "flip_multiple": 0.0,
    "flip_min_impulse": 9999.0,
    "continuous_lookback_seconds": 180,
    "min_clean_rounds": 0,
    "series": "H",
    "category": "动量狙击",
    "version": "2.0",
    "source_family": "H2_MomentumKelly",
    "min_stake": 1.0,
    "max_stake": 4.0,
    "daily_safety_buffer": 0.5,
    "allow_reentry": False,
    "slippage_buffer": 0.02,
    "depth_multiplier": 1.3,
    "family_principle": "中尾盘强动量+凯利调仓与连亏熔断",
    "engine_revision": "距线>=50U/z>=1.25+盘口顺向+1/4凯利+因果连亏3次冷却3局",
    "kelly_fraction": 0.25,
    "kelly_bankroll": 40.0,
}

_SQRT2 = 1.4142135623730951


def _finite(v):
    return isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v)


def _gauss_cdf(x):
    return 0.5 * (1.0 + math.erf(x / _SQRT2))


def _update_loss_streak(session, cur_start, total_pnl):
    if session is None:
        return 0, 0.0
    last = session.get("_h20_last_entry")
    streak = int(session.get("_h20_streak", 0))
    cooldown_until = float(session.get("_h20_cooldown_until", 0.0))
    if last and cur_start >= float(last["end_ts"]):
        session["_h20_last_entry"] = None
        base_pnl = last.get("base_pnl")
        if _finite(total_pnl) and _finite(base_pnl):
            delta = float(total_pnl) - float(base_pnl)
            if abs(delta) > 1e-6:
                if delta > 0.0:
                    streak = 0
                else:
                    streak += 1
                    if streak >= 3:
                        cooldown_until = float(last["end_ts"]) + 3 * 300.0
                        streak = 0
                session["_h20_streak"] = streak
                session["_h20_cooldown_until"] = cooldown_until
    return streak, cooldown_until


def decide(context):
    if not (context.get("data_quality") or {}).get("ready", False) or context.get("position"):
        return None
    p = context["params"]
    el = context.get("elapsed")
    rem = context.get("remaining")
    ref = context.get("reference")
    target = context.get("target")
    cur_start = (context.get("round") or {}).get("start")
    if not all(_finite(v) for v in (el, rem, ref, target, cur_start)) or rem < 35.0:
        return None
    if not p["entry_start"] <= el <= p["entry_end"]:
        return None

    pv = context.get("price")
    sp = context.get("spot")
    book = context.get("book")
    fees = context.get("fees")
    if pv is None or sp is None or book is None or fees is None:
        return None
    if not pv.has_continuous(180) or not sp.has_continuous(120):
        return None

    session = (context.get("state") or {}).get("session")
    acct_pre = context.get("account") or {}
    _, cooldown_until = _update_loss_streak(session, float(cur_start), acct_pre.get("total_realized_pnl"))
    if float(cur_start) < cooldown_until:
        return None

    fair_sp = pv.fair_spot(sp, window_seconds=60, min_samples=15, max_age_ms=2000)
    if not _finite(fair_sp):
        return None
    d_ref = float(ref) - float(target)
    d_sp = float(fair_sp) - float(target)
    if d_ref * d_sp <= 0.0:
        return None

    rv180 = pv.realized_volatility(window_seconds=180, min_samples=20)
    rv60 = pv.realized_volatility(window_seconds=60, min_samples=15)
    if not _finite(rv180) or not _finite(rv60):
        return None
    sigma = max(float(rv180), float(rv60))
    if not (0.15 <= sigma <= 6.5):
        return None

    cons_dist = min(abs(d_ref), abs(d_sp))
    z = cons_dist / (sigma * math.sqrt(float(rem)))
    if cons_dist < 50.0 and z < 1.25:
        return None

    side = "up" if d_ref > 0.0 else "down"
    direction = 1.0 if side == "up" else -1.0

    ask = context.get(side + "_ask")
    bid = context.get(side + "_bid")
    depth = context.get(side + "_ask_size")
    if not all(_finite(v) for v in (ask, bid, depth)) or not 0 < bid <= ask < 1:
        return None
    if not (p["min_entry_ask"] <= ask <= p["max_entry_ask"]) or ask - bid > p["max_spread"] + 1e-9:
        return None

    obi = book.imbalance(side)
    ofi10 = book.order_flow_imbalance(side, window_seconds=10, normalized=True)
    if (_finite(obi) and float(obi) < 0.0) and (_finite(ofi10) and float(ofi10) < 0.0):
        return None

    # Zero-drift lognormal / Gaussian digital option probability
    sigma_log = sigma / max(1.0, float(target))
    ratio_log = math.log(max(1e-6, (float(target) + direction * cons_dist) / float(target)))
    z_log = direction * ratio_log / (sigma_log * math.sqrt(float(rem)))
    pi_t = _gauss_cdf(z_log)
    if pi_t <= 0.65:
        return None

    be = fees.break_even_probability(float(ask))
    if not _finite(be) or be >= 0.99:
        return None
    ev = pi_t - float(be)
    if ev <= 0.040:
        return None

    kelly_f = 0.25 * ev / max(0.08, 1.0 - float(be))
    desired = float(p["min_stake"]) + (float(p["max_stake"]) - float(p["min_stake"])) * min(1.0, kelly_f / 0.16)

    acct = context.get("account") or {}
    limits = [desired, float(p["max_stake"])]
    for k in ("available_cash", "max_order_usdt"):
        if _finite(acct.get(k)):
            limits.append(float(acct[k]))
    if _finite(acct.get("daily_remaining_risk")):
        limits.append(max(0.0, float(acct["daily_remaining_risk"]) - float(p["daily_safety_buffer"])))
    amount = math.floor((min(limits) + 1e-9) * 100.0) / 100.0
    if amount < float(p["min_stake"]) or float(depth) * float(ask) < float(p["depth_multiplier"]) * amount:
        return None

    if session is not None:
        session["_h20_last_entry"] = {
            "round_start": float(cur_start),
            "end_ts": float(cur_start) + 300.0,
            "base_pnl": float(acct.get("total_realized_pnl")) if _finite(acct.get("total_realized_pnl")) else None,
            "side": side,
        }

    return {
        "side": side,
        "amount": amount,
        "hold_to_settlement": True,
        "reason": f"H2.0_mom_pi={pi_t:.3f}_ev={ev:+.3f}_amt={amount:.2f}",
        "metadata": {"pi_t": round(pi_t, 4), "ev": round(ev, 4), "kelly_f": round(kelly_f, 4)},
    }

# [UNIFIED_FAIR_KELLY_HOOK]
def _attach_unified_fair_kelly():
    import importlib.util as _ilu, sys as _sys
    from pathlib import Path as _Path
    _fk_path = _Path(__file__).resolve().with_name("_fair_kelly.py")
    _mod = _sys.modules.get("_btc_new_fair_kelly")
    if _mod is None or getattr(_mod, "__file__", None) != str(_fk_path):
        _spec = _ilu.spec_from_file_location("_btc_new_fair_kelly", str(_fk_path))
        _mod = _ilu.module_from_spec(_spec)
        _sys.modules["_btc_new_fair_kelly"] = _mod
        _spec.loader.exec_module(_mod)
    return _mod.wrap_fair_strategy(decide, STRATEGY)


decide = _attach_unified_fair_kelly()
