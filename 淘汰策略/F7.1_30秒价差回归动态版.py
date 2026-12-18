# -*- coding: utf-8 -*-
"""F7.1_30秒价差回归动态版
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
STRATEGY, decide, should_exit = _env["setup"](_dir, "F7.1", ['37ca1f35ac1404aa8cb13f169fd9f1a6051117ee6a87a3f88a33ab3f00c68256', '862cee68b7949f5d3bf5d1f3550faff1e15a652753a9b60059c09db7e2e939a1', 'dad2911c0033062085f23053b3c476ce454783bc2898edc2f86c82c1fd676783'])
