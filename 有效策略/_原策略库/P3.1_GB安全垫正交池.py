# -*- coding: utf-8 -*-
"""P3.1_GB安全垫正交池

核心架构（方案一·Tier-1 主旗舰 + Tier-2 日内风险防火墙安全垫池）：
- 主旗舰与安全垫分层协作，便于与 P3.0 直接对比 MDD 与单日锁仓表现：
  1. [Tier-1] B5.0_全天候双体制旗舰（权重 1.00）：全天候主核，不受日内卫星阈值拦截；
  2. [Tier-2] G2.0_折价翻转极稳旗舰（权重 0.85）：仅当当日已实现盈亏 >= 0 且日内剩余风险预算 >= 4.0U 时放行，避免回撤日挤占 B5.0 额度；
- 内置三层状态隔离、反向冲突一票否决、同向共振 1.10x 稳健放大及动态 ask 上下限包络。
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
        "max_stake_res": 3.3,
    },
    {
        "id": "G2.0",
        "file": "G2.0_折价翻转极稳旗舰.py",
        "enabled": True,
        "tier": 2,
        "weight": 0.85,
        "min_stake": 1.2,
        "max_stake": 2.6,
        "max_stake_res": 3.3,
    },
]

POOL_CONFIG = {
    "tag": "P3.1",
    "name": "P3.1_GB安全垫正交池",
    "series": "P",
    "version": "3.1",
    "source_family": "Pool_B50_G20_RiskShield",
    "family_principle": "B5.0全天候双体制主核 + G2.0折价翻转日内安全垫正交协同",
    "engine_revision": "T1:B5.0(1.0) + T2:G2.0(0.85, daily>=0且余预算>=4U放行) + 反向一票否决 + 共振1.10x",
    "sat_min_daily_pnl": 0.0,
    "sat_min_remaining_risk": 4.0,
    "consensus_boost": 1.10,
    "daily_safety_buffer": 0.5,
    "members": POOL_MEMBERS,
}

STRATEGY, decide, should_exit = _PE.build_pool_strategy(POOL_CONFIG)
