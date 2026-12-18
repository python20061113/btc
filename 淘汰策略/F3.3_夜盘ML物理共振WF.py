# -*- coding: utf-8 -*-
"""F3.3_夜盘ML物理共振WF

核心逻辑（F3.0 Walk-Forward ML + B5.0双体制门控 + A4/H3去偏现货防滞后 + D5.2方差比 + F3.1盘口OBI/OFI共振）：
1. 复用 SHA-256 校验通过的 _ml_wf_20261214/F_MIX.json 严格无未来函数滚动预测（165~255s，彻底去掉 F3.1 的 258s 尾盘吃刀）；
2. 全时段强制预言机与去偏现货同侧、3s 现货无急反（>=-3.0）防陈旧预言机假信号；
3. 体制分层过滤与共振加仓：
   - 欧美夜盘（21-08 BJT，F3.0近7天核心盈利区）：ml_edge >= 2.2% 且 vol_ratio <= 2.2，若 OBI >= 0.10 / OFI10 >= 0.05 / VR120 >= 1.05 物理共振成立，按 1.5~3.5U 放大凯利，否则 1.2~2.8U；
   - 亚欧盘（08-21 BJT，F3.0近7天薄利区）：从严精选 ml_edge >= 3.2% 且 vr <= 1.85 且 OFI10 >= 0，轻仓 1.2~2.2U。
"""
import importlib.util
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
    "F3.3_夜盘ML物理共振WF",
    "3.3",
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
    engine_revision="F3.0滚动WF(165-255s去尾盘) + 亚欧/夜盘分层门控 + 去偏现货/VR120/OBI共振凯利",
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
    sd = meta.get("sd", 0.0)
    if not (_KS.finite(ask) and _KS.finite(pred) and _KS.finite(sd)):
        return reject()

    p_win = float(pred) - 0.25 * float(sd)
    be = fees.break_even_probability(float(ask))
    if not _KS.finite(be):
        return reject()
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
        resonance = res_obi or res_ofi or res_vr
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
    plan["amount"] = amt
    meta.update(regime_tag=tag, vol_ratio=round(float(vr), 3), be_prob=round(be_p, 4), unified_edge=round(edge, 4), f_star=round(f_star, 4), bjt_hour=hour)
    plan["metadata"] = meta
    plan["reason"] = f"F3.3_{tag}_edge={edge:+.3f}_ask={float(ask):.2f}_s={amt:.2f}"
    return plan
