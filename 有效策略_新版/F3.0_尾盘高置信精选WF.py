# -*- coding: utf-8 -*-
"""F3.0_尾盘高置信精选WF
8折扩展窗口 Walk-Forward 滚动训练版（自 2026-11-29 起无未来函数逐段评估），纯标准库推理。
"""
from hashlib import sha256
from pathlib import Path

_dir = Path(__file__).resolve().parent / "_ml_wf_20261214"
_src = (_dir / "runtime.py").read_bytes()
if sha256(_src).hexdigest() != '6d41f355a1bc66b93e463ee06590b5745d583808a96b7606a29eb9de081e3d5f':
    raise ValueError("F 系列 WF 运行库校验失败")
_env = {"__name__": "_ml_wf_20261214", "__file__": str(_dir / "runtime.py")}
exec(compile(_src, _env["__file__"], "exec"), _env)
ENABLED = True
STRATEGY, decide, should_exit = _env["setup"](
    _dir, 'F3.0_尾盘高置信精选WF', '3.0', 'F_MIX.json', 'ce8e27fd9b34ca4120c19a843a9580334b8b3c280089061bea2dbbd815d8db5a', {'task': 'F', 'horizon': 0, 'entry_start': 165, 'entry_end': 256, 'min_ask': 0.54, 'max_ask': 0.8, 'threshold': 0.025, 'penalty': 0.25, 'stake': 2.0, 'min_stake': 1.0, 'max_stake': 4.0, 'kelly_fraction': 0.25, 'kelly_bankroll': 40.0, 'dynamic': True, 'daily_safety_buffer': 0.5}
)
if should_exit is None:
    del should_exit
