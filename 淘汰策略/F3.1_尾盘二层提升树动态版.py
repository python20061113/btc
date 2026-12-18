# -*- coding: utf-8 -*-
"""F3.1_尾盘二层提升树动态版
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
STRATEGY, decide, should_exit = _env["setup"](_dir, "F3.1", ['9b5a98265e75b3ef4332046ce558b6575794c38835f5159ca734add57f3a6d5b', '479a8782658cb9b8fa9b2a287bd64d1d155d8ced46a923362df6fcb145a60214', 'dad2911c0033062085f23053b3c476ce454783bc2898edc2f86c82c1fd676783'])
