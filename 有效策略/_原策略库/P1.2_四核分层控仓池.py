"""P1.2_四核分层控仓池
主核路径与分位箱体。日盈达到2U且风险预算足够时加入模型与折价核，副核最多使用当日已实现盈利扣除0.5U。
"""
import importlib.util
import math
from pathlib import Path

_PE_PATH = Path(__file__).resolve().with_name("_pool_engine.py")
_PE_SPEC = importlib.util.spec_from_file_location("_btc_pool_engine", str(_PE_PATH))
_PE = importlib.util.module_from_spec(_PE_SPEC)
_PE_SPEC.loader.exec_module(_PE)

ENABLED = True

POOL_MEMBERS = [
    {
        "id": "B5.0",
        "file": "B5.0_全天候双体制旗舰.py",
        "enabled": True,
        "tier": 1,
        "weight": 1.00,
        "min_stake": 1.5,
        "max_stake": 3.0,
        "max_stake_res": 3.5,
    },
    {
        "id": "D5.4",
        "file": "D5.4_分位箱体双源突破.py",
        "enabled": True,
        "tier": 1,
        "weight": 1.00,
        "min_stake": 1.5,
        "max_stake": 3.0,
        "max_stake_res": 3.5,
    },
    {
        "id": "F3.4",
        "file": "F3.4_滚动模型分歧控仓.py",
        "enabled": True,
        "tier": 2,
        "weight": 0.75,
        "min_stake": 1.2,
        "max_stake": 2.5,
        "max_stake_res": 3.0,
    },
    {
        "id": "J1.1",
        "file": "J1.1_双源折价回撤压力.py",
        "enabled": True,
        "tier": 2,
        "weight": 0.75,
        "min_stake": 1.5,
        "max_stake": 2.5,
        "max_stake_res": 3.0,
    },
]

POOL_CONFIG = {
    "tag": "P1.2",
    "name": "P1.2_四核分层控仓池",
    "series": "P",
    "version": "1.2",
    "source_family": "Pool_B50_D54_F34_J11_HouseMoney",
    "sat_min_daily_pnl": 2.0,
    "sat_min_remaining_risk": 4.5,
    "consensus_boost": 1.0,
    "daily_safety_buffer": 0.5,
    "members": POOL_MEMBERS,
}

STRATEGY, _choose, should_exit = _PE.build_pool_strategy(POOL_CONFIG)


def decide(context):
    plan = _choose(context)
    if not plan:
        return None
    meta = plan["metadata"]
    owner = meta["pool_owner"]
    member = next(m for m in POOL_MEMBERS if m["id"]==owner)
    cap = min(plan["amount"],meta["pool_raw_amt"])
    if member["tier"]==2:
        cap = min(cap,context["account"]["daily_realized_pnl"]-.5)
    side = plan["side"]
    depth = context.get(side+"_ask_size")
    ask = context.get(side+"_ask")
    cap = min(cap,depth*ask/1.4) if _PE._finite(depth) and _PE._finite(ask) else 0.
    amt = math.floor(cap*100+1e-9)/100
    if amt<member["min_stake"]:
        state = context["state"]
        ns = _PE._member_state_ns(state["session"],owner)
        _PE._rollback_member_sent({"name":Path(member["file"]).stem},ns)
        state["round"].pop("_pool_owner",None)
        return None
    meta["pool_final_amt"] = amt
    plan["amount"] = amt
    plan["reason"] += f"|pool_final={amt:.2f}"
    return plan
