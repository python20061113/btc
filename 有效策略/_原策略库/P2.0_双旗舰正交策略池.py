# -*- coding: utf-8 -*-
"""P2.0_双旗舰正交策略池

核心架构（方案一·同级高 ROI 全天候双旗舰正交联合池）：
- 用新打造的“反转/箱体/偏离”正交旗舰 `R2.0_全天候翻转箱体旗舰` 替换掉此前低 ROI 卫星（F3.3/H3.0），
  实现两位同样具备高胜率、高 ROI 质量的互补旗舰强强联合：
  1. [Tier-1] B5.0_全天候双体制旗舰（权重 1.00）：顺势稳态路径 + 亚欧 t4 + 夜盘 Q1_V2（主轴）；
  2. [Tier-1] R2.0_全天候翻转箱体旗舰（权重 0.90）：亚欧箱体突破/隐含偏离 + 夜盘 V 型跨线翻转/三连胜衰竭反转（纯正交互补轴）；
- 内置三层状态隔离、反向冲突一票否决、同向共振 1.10x 稳健放大及归属路由止损。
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
        "id": "E2.0",
        "file": "E2.0_全天候翻转箱体旗舰.py",
        "enabled": True,
        "tier": 1,
        "weight": 0.90,
        "min_stake": 1.5,
        "max_stake": 2.8,
        "max_stake_res": 3.3,
    },
]

POOL_CONFIG = {
    "tag": "P2.0",
    "name": "P2.0_双旗舰正交策略池",
    "series": "P",
    "version": "2.0",
    "source_family": "Pool_B50_E20_DualFlagship",
    "family_principle": "顺势稳态双体制旗舰(B5.0)与反转箱体正交旗舰(E2.0)的同级强强联合",
    "engine_revision": "B5.0(1.0)+E2.0(0.90) + 反向一票否决 + 共振1.10x + 动态ask下限包络",
    "consensus_boost": 1.10,
    "daily_safety_buffer": 0.5,
    "members": POOL_MEMBERS,
}

STRATEGY, decide, should_exit = _PE.build_pool_strategy(POOL_CONFIG)
