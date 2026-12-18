"""一级复合策略 X8.0  稳态翻转突破抗压四核。同秒同向按成员顺序取第一笔，反向跳过。"""
from importlib.util import module_from_spec, spec_from_file_location
from pathlib import Path

ENABLED = True
POOL_MEMBERS = [
    {"id": "B2.0", "file": "B2.0_稳态路径止损.py"},
    {"id": "E1.0", "file": "E1.0_夜盘翻转衰竭旗舰.py"},
    {"id": "D1.0", "file": "D1.0_纯箱体突破.py"},
    {"id": "O1.0", "file": "O1.0_尾盘卖墙抗压.py"},
]

POOL_CONFIG = {
    "tag": "X8.0",
    "name": "X8.0_稳态翻转突破抗压四核",
    "series": "X",
    "version": "8.0",
    "source_family": "X_B2_0_E1_0_D1_0_O1_0",
    "family_principle": "B2.0 + E1.0 + D1.0 + O1.0，稳态翻转突破抗压四核",
    "engine_revision": "一级复合，共享预算，同向单笔，反向否决，原成员退出",
    "consensus_boost": 1.0,
    "daily_safety_buffer": 0.5,
    "members": POOL_MEMBERS,
}

_spec = spec_from_file_location("_x_pool_engine", Path(__file__).with_name("_pool_engine.py"))
_engine = module_from_spec(_spec)
_spec.loader.exec_module(_engine)
STRATEGY, decide, should_exit = _engine.build_pool_strategy(POOL_CONFIG)
STRATEGY.update(
    category="一级复合",
    lookback=15,
    trend_lookback=180,
    continuous_lookback_seconds=180,
    max_spread=0.04,
    stake=1.5,
    exit_remaining=0,
)
