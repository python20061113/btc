# -*- coding: utf-8 -*-
"""P3.0_GB双旗舰正交池

核心架构（方案一·双 Tier-1 同级全天候正交联合池）：
- 将全天候双体制主旗舰 `B5.0_全天候双体制旗舰` 与低重叠折价翻转旗舰 `G2.0_折价翻转极稳旗舰` 同级联合：
  1. [Tier-1] B5.0_全天候双体制旗舰（权重 1.00）：亚欧稳态扩散 + 夜盘 Q1_V2（主轴）；
  2. [Tier-1] G2.0_折价翻转极稳旗舰（权重 0.85）：去噪折价翻转双核 + 0.80~0.88 高胜率冷静折价第三核（正交互补轴）；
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
        "tier": 1,
        "weight": 0.85,
        "min_stake": 1.5,
        "max_stake": 2.6,
        "max_stake_res": 3.3,
    },
]

POOL_CONFIG = {
    "tag": "P3.0",
    "name": "P3.0_GB双旗舰正交池",
    "series": "P",
    "version": "3.0",
    "source_family": "Pool_B50_G20_DualFlagship",
    "family_principle": "B5.0全天候双体制旗舰与G2.0折价翻转高胜率旗舰的同级正交联合",
    "engine_revision": "B5.0(1.0)+G2.0(0.85) + 反向一票否决 + 共振1.10x + 动态ask上下限包络[0.30,0.88]",
    "consensus_boost": 1.10,
    "daily_safety_buffer": 0.5,
    "members": POOL_MEMBERS,
}

STRATEGY, decide, should_exit = _PE.build_pool_strategy(POOL_CONFIG)
