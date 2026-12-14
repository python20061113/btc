# -*- coding: utf-8 -*-
"""G2.1_波幅决策树全天候稳健WF
8折扩展窗口残差波幅树 Walk-Forward 滚动训练版（自 2026-11-29 起严格隔离评估），纯标准库推理。
"""
from hashlib import sha256
from pathlib import Path

_dir = Path(__file__).resolve().parent / "_g_trees_wf_20261214"
_src = (_dir / "runtime.py").read_bytes()
if sha256(_src).hexdigest() != '950583af8cf24128da6140558f2911f9d1e63d14cadc540721822cdc7075c426':
    raise ValueError("G 系列 WF 运行库校验失败")
_env = {"__name__": "_g_trees_wf_20261214", "__file__": str(_dir / "runtime.py")}
exec(compile(_src, _env["__file__"], "exec"), _env)
ENABLED = True
STRATEGY, decide = _env["setup"](
    _dir, 'G2.1_波幅决策树全天候稳健WF', '2.1', "G_WF.json", 'f0a709c730d59760f5f385bf7b83440c8d83c7eda853207f667df2dcbeb1df4c', {'ae_only': False, 'ae_thr': 0.02, 'us_thr': 0.035, 'ae_stake': 4.0, 'us_stake': 3.0, 'kelly_fraction': 0.25, 'kelly_bankroll': 40.0, 'us_max_vr': 1.6, 'min_fill': 0.5, 'penalty': 0.25, 'min_ask': 0.6, 'max_ask': 0.8, 'entry_start': 150, 'entry_end': 256, 'daily_safety_buffer': 0.5}
)
