# -*- coding: utf-8 -*-
"""F3.1_尾盘ML融合狙击双核WF
把 Walk-Forward 机器学习榜首“F3.0 (+34.38U)”与尾盘狙击“H2.1 (+51.46U)”结合成正交双核：
1. 核心一（F3.0 Walk-Forward 8折三模型融合，165-255s，ask ∈ [0.52, 0.80]）：
   完全复用 _ml_wf_20261214 离线严格滚动模型，并将凯利仓位底档提至 [2.2, 4.8]U；
2. 核心二（H2.1 尾盘高胜率狙击兜底，258-287s，ask ∈ [0.76, 0.91]）：
   ML 未触发开仓时，尾盘高确定性 + OBI/OFI 顺向补强 3.0-4.5U 持有结算。
"""
import math
from hashlib import sha256
from pathlib import Path

_dir = Path(__file__).resolve().parent / "_ml_wf_20261214"
_src = (_dir / "runtime.py").read_bytes()
if sha256(_src).hexdigest() != "d8a82ef08450b921a92a1e0065297bcc4d9c9b61bd2b5471759c05a6b0db4de3":
    raise ValueError("F 系列 WF 运行库校验失败")
_env = {"__name__": "_ml_wf_20261214", "__file__": str(_dir / "runtime.py")}
exec(compile(_src, _env["__file__"], "exec"), _env)

ENABLED = True
STRATEGY, _ml_decide, _ml_exit = _env["setup"](
    _dir,
    "F3.1_尾盘ML融合狙击双核WF",
    "3.1",
    "F_MIX.json",
    "ce8e27fd9b34ca4120c19a843a9580334b8b3c280089061bea2dbbd815d8db5a",
    {
        "task": "F",
        "horizon": 0,
        "entry_start": 165,
        "entry_end": 255,
        "min_ask": 0.52,
        "max_ask": 0.80,
        "threshold": 0.025,
        "penalty": 0.25,
        "stake": 3.0,
        "min_stake": 2.2,
        "max_stake": 4.8,
        "dynamic": True,
        "daily_safety_buffer": 0.5,
    },
)
STRATEGY.update(
    entry_start=165,
    entry_end=287,
    min_entry_ask=0.52,
    max_entry_ask=0.91,
    max_stake=4.8,
    min_stake=2.0,
    stake=3.0,
    source_family="ML_WF_Sniper_3.1",
    engine_revision="F3.0 Walk-Forward三模型融合(2.2-4.8U) + H2.1尾盘狙击(3.0-4.5U)",
)

_SCALE_T4 = math.sqrt(2.0)


def _finite(v):
    return isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v)


def _t4_cdf(x):
    s = x / math.sqrt(x * x + 4.0)
    return 0.5 + 0.75 * (s - (s ** 3) / 3.0)


def decide(context):
    if context.get("position") or not (context.get("data_quality") or {}).get("ready"):
        return None
    el = context.get("elapsed")
    rem = context.get("remaining")
    if not _finite(el) or not _finite(rem) or rem < 12.0:
        return None

    # Core 1: Walk-Forward F3.0 ML (165-255s)
    if 165.0 <= el <= 255.0:
        plan = _ml_decide(context)
        if plan is not None:
            return plan

    # Core 2: Endgame Sniper Fallback (258-287s, ask <= 0.91)
    if not (258.0 <= el <= 287.0):
        return None
    ref = context.get("reference")
    target = context.get("target")
    pv = context.get("price")
    sp = context.get("spot")
    book = context.get("book")
    fees = context.get("fees")
    if not all(_finite(v) for v in (ref, target)) or pv is None or sp is None or book is None or fees is None:
        return None
    if not pv.has_continuous(120) or not sp.has_continuous(60):
        return None

    fair_sp = pv.fair_spot(sp, window_seconds=60, min_samples=12, max_age_ms=2000)
    if not _finite(fair_sp):
        return None
    d_ref = float(ref) - float(target)
    d_sp = float(fair_sp) - float(target)
    if d_ref * d_sp <= 0.0:
        return None
    side = "up" if d_ref > 0.0 else "down"
    direction = 1.0 if side == "up" else -1.0

    chg3 = sp.change(3)
    if _finite(chg3) and float(chg3) * direction < -5.0:
        return None

    ask = context.get(side + "_ask")
    bid = context.get(side + "_bid")
    depth = context.get(side + "_ask_size")
    if not all(_finite(v) for v in (ask, bid, depth)) or not 0 < bid <= ask < 1:
        return None
    if not (0.76 <= ask <= 0.91) or (ask - bid) > 0.03 + 1e-9:
        return None

    obi = book.imbalance(side)
    ofi10 = book.order_flow_imbalance(side, window_seconds=10, normalized=True)
    if not ((_finite(obi) and float(obi) >= 0.15) or (_finite(ofi10) and float(ofi10) >= 0.10)):
        return None

    rv120 = pv.realized_volatility(window_seconds=120, min_samples=15)
    rv30 = pv.realized_volatility(window_seconds=30, min_samples=8)
    if not _finite(rv120) or not _finite(rv30):
        return None
    sigma = max(float(rv120), float(rv30))
    if not (0.10 <= sigma <= 7.0):
        return None

    p_cons = _t4_cdf(min(abs(d_ref), abs(d_sp)) / (sigma * math.sqrt(float(rem))) * _SCALE_T4)
    be = fees.break_even_probability(float(ask))
    if p_cons < 0.91 or not _finite(be) or (p_cons - float(be)) < 0.015:
        return None
    edge = p_cons - float(be)
    kf = 0.25 * edge / max(0.06, 1.0 - float(be))
    desired = 3.0 + (4.5 - 3.0) * min(1.0, kf / 0.14)

    acct = context.get("account") or {}
    limits = [desired, 4.5]
    for k in ("available_cash", "max_order_usdt"):
        if _finite(acct.get(k)):
            limits.append(float(acct[k]))
    if _finite(acct.get("daily_remaining_risk")):
        limits.append(max(0.0, float(acct["daily_remaining_risk"]) - 0.5))
    amt = math.floor((min(limits) + 1e-9) * 100.0) / 100.0
    if amt < 2.0 or float(depth) * float(ask) < 1.2 * amt:
        return None

    return {
        "side": side,
        "amount": amt,
        "hold_to_settlement": True,
        "reason": f"F3.1_C2_snp_p={p_cons:.3f}_u={amt:.2f}",
        "metadata": {"core": "H21", "p_cons": round(p_cons, 4), "edge": round(edge, 4)},
    }
