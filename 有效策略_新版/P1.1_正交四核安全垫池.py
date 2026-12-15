# -*- coding: utf-8 -*-
"""P1.1_正交四核安全垫池

核心架构（方案一·盈利安全垫驱动四核正交策略池）：
- Tier-1 两大纯正交核心：
  1. B5.0_全天候双体制旗舰（权重 1.00）：全天候路径+回撤双体制旗舰；
  2. D5.2_时间加权箱体凯利（权重 1.00）：时间箱体趋势突破，与 B5.0 日收益负相关 (-0.17)、重合仅 3.6%；
- Tier-2 两大低相关卫星（引入 House-Money 盈利安全垫机制）：
  3. F3.3_夜盘ML物理共振WF（权重 0.75）：Walk-Forward 机器学习 + 盘口物理共振；
  4. H3.0_亚欧GBM稳态折价凯利（权重 0.75，仅 08-21 BJT）：亚欧公允价值折价；
- 盈利安全垫机制：仅当当日已实现盈利 `daily_realized_pnl >= +2.0U` 且剩余风险额度 `>= 4.5U` 时才解锁 F3.3 / H3.0，彻底杜绝卫星亏损把 Tier-1 主核锁死在 4.5U 日损线之外。
"""
import importlib.util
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
        "id": "D5.2",
        "file": "D5.2_时间加权箱体凯利.py",
        "enabled": True,
        "tier": 1,
        "weight": 1.00,
        "min_stake": 1.5,
        "max_stake": 3.0,
        "max_stake_res": 3.5,
    },
    {
        "id": "F3.3",
        "file": "F3.3_夜盘ML物理共振WF.py",
        "enabled": True,
        "tier": 2,
        "weight": 0.75,
        "min_stake": 1.2,
        "max_stake": 2.5,
        "max_stake_res": 3.0,
    },
    {
        "id": "H3.0",
        "file": "H3.0_亚欧GBM稳态折价凯利.py",
        "enabled": True,
        "tier": 2,
        "weight": 0.75,
        "min_stake": 1.2,
        "max_stake": 2.5,
        "max_stake_res": 3.0,
        "bjt_hours": (8, 21),
    },
]

POOL_CONFIG = {
    "tag": "P1.1",
    "name": "P1.1_正交四核安全垫池",
    "series": "P",
    "version": "1.1",
    "source_family": "Pool_B50_D52_F33_H30_HouseMoney",
    "family_principle": "路径(B5.0)+箱体(D5.2)为主核，日内赚够+2U后解锁ML共振(F3.3)与亚欧折价(H3.0)",
    "engine_revision": "B5.0(1.0)+D5.2(1.0)+[日盈>=2.0U解锁]F3.3(0.75)+H3.0(0.75) + 反向否决 + 共振1.15x",
    "sat_min_daily_pnl": 2.0,
    "sat_min_remaining_risk": 4.5,
    "consensus_boost": 1.15,
    "daily_safety_buffer": 0.5,
    "members": POOL_MEMBERS,
}

STRATEGY, decide, should_exit = _PE.build_pool_strategy(POOL_CONFIG)
