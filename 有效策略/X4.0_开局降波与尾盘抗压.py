"""一级复合策略 X4.0  开局降波与尾盘抗压。同秒同向按成员顺序取第一笔，反向跳过。"""
from importlib.util import module_from_spec, spec_from_file_location
from pathlib import Path

ENABLED = True
POOL_MEMBERS = [
    {"id": "K1.0", "file": "K1.0_开局扩张后降波.py"},
    {"id": "O1.0", "file": "O1.0_尾盘卖墙抗压.py"},
]

POOL_CONFIG = {
    "tag": "X4.0",
    "name": "X4.0_开局降波与尾盘抗压",
    "series": "X",
    "version": "4.0",
    "source_family": "X_K1_0_O1_0",
    "family_principle": "K1.0 + O1.0，开局降波与尾盘抗压",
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
    trend_lookback=20,
    continuous_lookback_seconds=20,
    max_spread=0.020000001,
    stake=2.0,
    exit_remaining=0,
)
