"""一级复合策略 X2.0  稳态持有与箱体突破。同秒同向按成员顺序取第一笔，反向跳过。"""
from importlib.util import module_from_spec, spec_from_file_location
from pathlib import Path

ENABLED = True
POOL_MEMBERS = [
    {"id": "B1.0", "file": "B1.0_稳态路径持有.py"},
    {"id": "D1.0", "file": "D1.0_纯箱体突破.py"},
]

POOL_CONFIG = {
    "tag": "X2.0",
    "name": "X2.0_稳态持有与箱体突破",
    "series": "X",
    "version": "2.0",
    "source_family": "X_B1_0_D1_0",
    "family_principle": "B1.0 + D1.0，稳态持有与箱体突破",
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
