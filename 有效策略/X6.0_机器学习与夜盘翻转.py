"""一级复合策略 X6.0  机器学习与夜盘翻转。同秒同向按成员顺序取第一笔，反向跳过。"""
from importlib.util import module_from_spec, spec_from_file_location
from pathlib import Path

ENABLED = True
POOL_MEMBERS = [
    {"id": "F1.0", "file": "F1.0_滚动机器学习.py"},
    {"id": "E1.0", "file": "E1.0_夜盘翻转衰竭旗舰.py"},
]

POOL_CONFIG = {
    "tag": "X6.0",
    "name": "X6.0_机器学习与夜盘翻转",
    "series": "X",
    "version": "6.0",
    "source_family": "X_F1_0_E1_0",
    "family_principle": "F1.0 + E1.0，机器学习与夜盘翻转",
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
    max_spread=0.03000001,
    stake=1.5,
    exit_remaining=0,
)
