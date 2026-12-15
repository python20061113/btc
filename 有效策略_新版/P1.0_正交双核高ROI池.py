# -*- coding: utf-8 -*-
"""P1.0_正交双核高ROI池

核心架构（方案一·高 ROI 零延迟双核正交策略池）：
- 避开同源高相关（B5.0 与 B7.3/B6.8/B3.0 日收益相关高达 +0.78~+0.85），选取全天纯物理高 ROI 互补双核：
  1. [Tier-1 核心] B5.0_全天候双体制旗舰（权重 1.00）：全天候路径稳态 + 亚欧 t4 校准 + 夜盘 Q1_V2 双体制旗舰（持有到期）；
  2. [Tier-1 核心] D5.3_趋势箱体隐含双核（权重 1.00）：时间箱体趋势突破（附反转塌陷止损）+ 期权隐含偏离（VR120>=0.95 过滤震荡），与 B5.0 日相关仅 +0.25、Jaccard 重合仅 14.0%；
- 零 ML 推断开销（实时延迟最小），且不让低 ROI 卫星消耗单策略 4.5U 日损预算，内置状态隔离、反向一票否决与同向共振 1.15x 增厚。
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
        "id": "D5.3",
        "file": "D5.3_趋势箱体隐含双核.py",
        "enabled": True,
        "tier": 1,
        "weight": 1.00,
        "min_stake": 1.5,
        "max_stake": 3.0,
        "max_stake_res": 3.5,
    },
]

POOL_CONFIG = {
    "tag": "P1.0",
    "name": "P1.0_正交双核高ROI池",
    "series": "P",
    "version": "1.0",
    "source_family": "Pool_B50_D53_PurePhysics",
    "family_principle": "全天候路径稳态(B5.0)与时间箱体/隐含偏离(D5.3)高ROI正交双核",
    "engine_revision": "B5.0(1.0)+D5.3(1.0) + 状态隔离 + 反向否决 + 同向共振1.15x + 归属路由止损",
    "consensus_boost": 1.15,
    "daily_safety_buffer": 0.5,
    "members": POOL_MEMBERS,
}

STRATEGY, decide, should_exit = _PE.build_pool_strategy(POOL_CONFIG)
