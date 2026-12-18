# -*- coding: utf-8 -*-
"""F3.0_尾盘二层提升树
训练档案 MLF3.0_尾盘稳向_LightGBM1_对照。每局最多一次 1 U。2026-12-11 前不发信号。
同批运行库与模型放在 _ml_20261213，不联网、不训练、不改安全参数。
"""
from pathlib import Path
from hashlib import sha256
_dir = Path(__file__).resolve().parent / "_ml_20261213"
_path = _dir / "runtime.py"
_source = _path.read_bytes()
if sha256(_source).hexdigest() != "8ca8a34a52b8149b3d5f79bf1ac711336ce622992df196750252721db649fcb1":
    raise ValueError("配套推理文件校验失败，请恢复同批原件")
_env = {"__file__": str(_path), "__name__": "_btc5m_ml_runtime"}
exec(compile(_source, str(_path), "exec"), _env)
ENABLED = True
STRATEGY, _model_decide, should_exit = _env["load_strategy"](_dir / "F/LGB1.json", "a7bb48740e81ca67d39f07bc629a28fa92a6afaa03ac7457cb9dba9dc0af8f60")
STRATEGY.update(name="F3.0_尾盘二层提升树", series="F", version="3.0",
                category="趋势/路径", source_family="MLF3.0")


def decide(context):
    signal = _model_decide(context)
    if signal is not None:
        signal["reason"] = STRATEGY["name"]
    return signal
