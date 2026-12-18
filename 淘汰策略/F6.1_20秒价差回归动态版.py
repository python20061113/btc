# -*- coding: utf-8 -*-
"""F6.1_20秒价差回归动态版
每局至多一次，按校准优势和模型分歧在 1 至 5 U 内调仓，日风险额预留 0.5 U。
模型与规则在 _ml_20261214，只用标准库推理。从 2026-12-11 起允许模拟评估。
"""
from pathlib import Path
from hashlib import sha256
_dir = Path(__file__).resolve().parent / "_ml_20261214"
_runtime = _dir / "runtime.py"
_src = _runtime.read_bytes()
if sha256(_src).hexdigest() != "872d81e8d8275c9eccf167b6f8af3410ed72ef42859de7d4ee48764da899a8f9":
    raise ValueError("F 系列动态版推理代码校验失败")
_env = {"__name__":"_ml_dynamic_20261214", "__file__":str(_runtime)}
exec(compile(_src, str(_runtime), "exec"), _env)
ENABLED = True
STRATEGY, decide, should_exit = _env["setup"](_dir, "F6.1", ['f3c22ef999ceae298cf194001429291a3e3a0d3286b4d3567aab12b0fc8bdd6c', 'a024252f55ed2a5377b4a0b07cd44bf0678aeb4765fbcd37effe18b32ac10443', 'dad2911c0033062085f23053b3c476ce454783bc2898edc2f86c82c1fd676783'])
