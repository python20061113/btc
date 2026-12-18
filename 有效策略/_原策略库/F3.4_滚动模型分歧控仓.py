"""F3.4_滚动模型分歧控仓
滚动模型沿用原权重，按模型分歧与成交成本压缩仓位，夜盘加仓要求路径与盘口共同确认。
"""
import importlib.util
import math
from hashlib import sha256
from pathlib import Path

_KS_PATH = Path(__file__).resolve().with_name("_kelly_sizing.py")
_KS_SPEC = importlib.util.spec_from_file_location("_btc_kelly_sizing", str(_KS_PATH))
_KS = importlib.util.module_from_spec(_KS_SPEC)
_KS_SPEC.loader.exec_module(_KS)

_dir = Path(__file__).resolve().parent / "_ml_wf_20261214"
_src = (_dir / "runtime.py").read_bytes()
if sha256(_src).hexdigest() != "d8a82ef08450b921a92a1e0065297bcc4d9c9b61bd2b5471759c05a6b0db4de3":
    raise ValueError("F 系列 WF 运行库校验失败")
_env = {"__name__": "_ml_wf_20261214", "__file__": str(_dir / "runtime.py")}
exec(compile(_src, _env["__file__"], "exec"), _env)

ENABLED = True
STRATEGY, _ml_decide, _ml_exit = _env["setup"](
    _dir,
    "F3.4_滚动模型分歧控仓",
    "3.4",
    "F_MIX.json",
    "ce8e27fd9b34ca4120c19a843a9580334b8b3c280089061bea2dbbd815d8db5a",
    {
        "task": "F",
        "horizon": 0,
        "entry_start": 165,
        "entry_end": 255,
        "min_ask": 0.54,
        "max_ask": 0.80,
        "threshold": 0.022,
        "penalty": 0.25,
        "stake": 1.5,
        "min_stake": 1.2,
        "max_stake": 3.5,
        "dynamic": False,
        "daily_safety_buffer": 0.5,
    },
)
STRATEGY.update(
    kelly_bankroll=45.0,
    kelly_fraction=0.25,
    min_stake=1.2,
    max_stake=3.5,
    stake=1.5,
    depth_multiplier=1.4,
    entry_start=165,
    entry_end=255,
    min_entry_ask=0.54,
    max_entry_ask=0.80,
    source_family="ML_WF_DualRegime_Physics",
)
if _ml_exit is not None:
    should_exit = _ml_exit


def _variance_ratio(pv, window_seconds=120):
    pts = pv.points(window_seconds)
    if not pts or len(pts) < 24:
        return None
    sampled = []
    last_t = None
    for ts, px in pts:
        if not _KS.finite(px):
            continue
        if last_t is None or ts - last_t >= 950:
            sampled.append(float(px))
            last_t = ts
    if len(sampled) < 20:
        return None
    r1 = [sampled[i] - sampled[i - 1] for i in range(1, len(sampled))]
    r5 = [sampled[i] - sampled[i - 5] for i in range(5, len(sampled))]
    if len(r1) < 10 or len(r5) < 6:
        return None
    v1 = sum(x * x for x in r1) / len(r1)
    v5 = sum(x * x for x in r5) / len(r5)
    if v1 <= 1e-9:
        return None
    return v5 / (5.0 * v1)


def decide(context):
    plan = _ml_decide(context)
    if plan is None:
        return None

    session = (context.get("state") or {}).get("session")

    def reject():
        if session is not None:
            session.pop("_mlwf_sent", None)
        return None

    hour = _KS.bjt_hour(context)
    pv = context.get("price")
    sp = context.get("spot")
    book = context.get("book")
    fees = context.get("fees")
    ref = context.get("reference")
    target = context.get("target")
    if hour is None or pv is None or sp is None or fees is None or not (_KS.finite(ref) and _KS.finite(target)):
        return reject()

    meta = dict(plan.get("metadata") or {})
    side = plan.get("side")
    if side not in ("up", "down"):
        return reject()
    direction = 1.0 if side == "up" else -1.0

    ask = context.get(side + "_ask")
    pred = meta.get("pred")
    sd = meta.get("sd")
    if not (_KS.finite(ask) and _KS.finite(pred) and _KS.finite(sd)):
        return reject()

    depth = context.get(side+"_ask_size")
    if not (_KS.finite(depth) and depth>0 and 0<ask<.99 and 0<=pred<=1 and sd>=0):
        return reject()
    stressed_be = fees.break_even_probability(ask*1.01)
    if not _KS.finite(stressed_be):
        return reject()
    p_win = float(pred) - .50*float(sd)
    be = fees.break_even_probability(float(ask))
    if not _KS.finite(be):
        return reject()
    p_win -= max(0., stressed_be-be)
    ml_edge = p_win - float(be)

    # Anti-lag spot confirmation across both regimes
    if not sp.has_continuous(60):
        return reject()
    fair_sp = _KS.fair_spot(context, window_seconds=60, min_samples=15, max_age_ms=2000)
    if not _KS.finite(fair_sp):
        return reject()
    if (float(ref) - float(target)) * direction <= 0.0 or (float(fair_sp) - float(target)) * direction <= 0.0:
        return reject()
    chg3 = sp.change(3)
    if _KS.finite(chg3) and float(chg3) * direction < -3.0:
        return reject()

    vr = _KS.vol_ratio(pv, 15, 180)
    if not _KS.finite(vr):
        return reject()

    p = context["params"]
    if hour < 8 or hour >= 21:
        # US / Night regime
        if ml_edge < 0.022 or float(vr) > 2.2:
            return reject()
        res_obi = book is not None and _KS.finite(book.imbalance(side)) and float(book.imbalance(side)) >= 0.10
        ofi10 = book.order_flow_imbalance(side, window_seconds=10, normalized=True) if book is not None else None
        res_ofi = _KS.finite(ofi10) and float(ofi10) >= 0.05
        vr120 = _variance_ratio(pv, 120)
        res_vr = vr120 is not None and vr120 >= 1.05
        resonance = res_vr and (res_obi or res_ofi)
        if resonance:
            p_sz = dict(p, max_stake=3.5, min_stake=1.5, kelly_bankroll=45.0)
        else:
            p_sz = dict(p, max_stake=2.8, min_stake=1.2, kelly_bankroll=40.0)
        tag = "NT_RES" if resonance else "NT_BASE"
    else:
        # Asia-Europe strict consensus regime
        if ml_edge < 0.032 or float(vr) > 1.85:
            return reject()
        if book is not None:
            ofi10 = book.order_flow_imbalance(side, window_seconds=10, normalized=True)
            if _KS.finite(ofi10) and float(ofi10) < 0.0:
                return reject()
        p_sz = dict(p, max_stake=2.2, min_stake=1.2, kelly_bankroll=35.0)
        tag = "AE_STRICT"

    sized = _KS.kelly_stake(
        context,
        side,
        ask,
        p_win,
        params=p_sz,
        depth_multiplier=p.get("depth_multiplier", 1.4),
        require_positive_edge=True,
    )
    if sized is None:
        return reject()

    amt, be_p, edge, f_star = sized
    plan = dict(plan)
    confidence = ml_edge/(ml_edge+sd+.01)
    cap = p_sz["min_stake"]+(p_sz["max_stake"]-p_sz["min_stake"])*confidence
    amt = math.floor(min(amt,cap)*100+1e-9)/100
    if amt<p_sz["min_stake"]:
        return reject()
    meta.update(stress_be=round(stressed_be,5), confidence_cap=round(cap,3),final_amount=amt)
    plan["amount"] = amt
    meta.update(regime_tag=tag, vol_ratio=round(float(vr), 3), be_prob=round(be_p, 4), unified_edge=round(edge, 4), f_star=round(f_star, 4), bjt_hour=hour)
    plan["metadata"] = meta
    plan["reason"] = f"F3.4_{tag}_edge={edge:+.3f}_ask={float(ask):.2f}_s={amt:.2f}"
    return plan
