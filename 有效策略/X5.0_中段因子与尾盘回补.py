"""一级复合策略 X5.0  中段因子与尾盘回补。同秒同向按成员顺序取第一笔，反向跳过。"""
from importlib.util import module_from_spec, spec_from_file_location
from pathlib import Path

ENABLED = True
POOL_MEMBERS = [
    {"id": "R1.0", "file": "R1.0_中段统计因子.py"},
    {"id": "O2.0", "file": "O2.0_尾盘持续卖压回补.py"},
]

POOL_CONFIG = {
    "tag": "X5.0",
    "name": "X5.0_中段因子与尾盘回补",
    "series": "X",
    "version": "5.0",
    "source_family": "X_R1_0_O2_0",
    "family_principle": "R1.0 + O2.0，中段因子与尾盘回补",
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
    lookback=5,
    trend_lookback=45,
    continuous_lookback_seconds=45,
    max_spread=0.0300001,
    stake=1.0,
    exit_remaining=0,
)
