"""一级复合策略 X7.0  开局追价与后段短持。同秒同向按成员顺序取第一笔，反向跳过。"""
from importlib.util import module_from_spec, spec_from_file_location
from pathlib import Path

ENABLED = True
POOL_MEMBERS = [
    {"id": "I1.0", "file": "I1.0_开局追价研究.py"},
    {"id": "R2.0", "file": "R2.0_短持统计因子.py"},
]

POOL_CONFIG = {
    "tag": "X7.0",
    "name": "X7.0_开局追价与后段短持",
    "series": "X",
    "version": "7.0",
    "source_family": "X_I1_0_R2_0",
    "family_principle": "I1.0 + R2.0，开局追价与后段短持",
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
    lookback=1,
    trend_lookback=120,
    continuous_lookback_seconds=120,
    max_spread=0.0300001,
    stake=1.0,
    exit_remaining=3,
)
