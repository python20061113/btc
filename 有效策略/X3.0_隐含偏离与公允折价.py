"""一级复合策略 X3.0  隐含偏离与公允折价。同秒同向按成员顺序取第一笔，反向跳过。"""
from importlib.util import module_from_spec, spec_from_file_location
from pathlib import Path

ENABLED = True
POOL_MEMBERS = [
    {"id": "A2.0", "file": "A2.0_双核中的隐含偏离.py"},
    {"id": "H1.0", "file": "H1.0_公允概率折价.py"},
]

POOL_CONFIG = {
    "tag": "X3.0",
    "name": "X3.0_隐含偏离与公允折价",
    "series": "X",
    "version": "3.0",
    "source_family": "X_A2_0_H1_0",
    "family_principle": "A2.0 + H1.0，隐含偏离与公允折价",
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
    max_spread=0.03,
    stake=1.5,
    exit_remaining=0,
)
