# -*- coding: utf-8 -*-
"""F3.2_中尾盘高置信凯利WF

核心逻辑（8折严格滚动 Walk-Forward ML + 统一 0.25x 凯利）：
1. 复用 SHA-256 校验通过的 _ml_wf_20261214/F_MIX.json 严格无未来函数滚动模型（离散刻度 165~255s）；
2. 买价锁定 [0.54, 0.80]（不吃 >255s 尾盘毒流，也不买 >0.80 低赔率单），阈值提高到 3.0% 过滤薄水噪声；
3. 外层拦截原内置过激凯利比例，改用统一 0.25x 分数凯利（锚定 45U）按 1.5~3.0U 下注，消除单日 5U 爆仓锁死风险。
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
    "F3.2_中尾盘高置信凯利WF",
    "3.2",
    "F_MIX.json",
    "ce8e27fd9b34ca4120c19a843a9580334b8b3c280089061bea2dbbd815d8db5a",
    {
        "task": "F",
        "horizon": 0,
        "entry_start": 165,
        "entry_end": 255,
        "min_ask": 0.54,
        "max_ask": 0.80,
        "threshold": 0.030,
        "penalty": 0.25,
        "stake": 1.5,
        "min_stake": 1.5,
        "max_stake": 3.0,
        "dynamic": False,
        "daily_safety_buffer": 0.5,
    },
)
STRATEGY.update(
    kelly_bankroll=45.0,
    kelly_fraction=0.25,
    min_stake=1.5,
    max_stake=3.0,
    stake=1.5,
    depth_multiplier=1.5,
    entry_start=165,
    entry_end=255,
    min_entry_ask=0.54,
    max_entry_ask=0.80,
    source_family="ML_WF_F1",
    engine_revision="F3.0 Walk-Forward三模型融合(thr=0.030) + 统一0.25x凯利(1.5-3.0U, 锚定45U)",
)
if _ml_exit is not None:
    should_exit = _ml_exit


def decide(context):
    plan = _ml_decide(context)
    if plan is None:
        return None
    meta = dict(plan.get("metadata") or {})
    side = plan.get("side")
    ask = context.get(str(side) + "_ask")
    pred = meta.get("pred")
    sd = meta.get("sd", 0.0)
    if not (_KS.finite(ask) and _KS.finite(pred) and _KS.finite(sd)):
        session = (context.get("state") or {}).get("session")
        if session is not None:
            session.pop("_mlwf_sent", None)
        return None

    p_win = float(pred) - 0.25 * float(sd)
    p = context["params"]
    sized = _KS.kelly_stake(
        context,
        side,
        ask,
        p_win,
        params=p,
        depth_multiplier=p.get("depth_multiplier", 1.5),
        require_positive_edge=True,
    )
    if sized is None:
        session = (context.get("state") or {}).get("session")
        if session is not None:
            session.pop("_mlwf_sent", None)
        return None

    amt, be_p, edge, f_star = sized
    plan = dict(plan)
    plan["amount"] = amt
    meta.update(be_prob=round(be_p, 4), unified_edge=round(edge, 4), f_star=round(f_star, 4))
    plan["metadata"] = meta
    plan["reason"] = f"F3.2_WF_edge={edge:+.3f}_ask={float(ask):.2f}_s={amt:.2f}"
    return plan
