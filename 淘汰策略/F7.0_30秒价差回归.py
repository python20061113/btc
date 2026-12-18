# -*- coding: utf-8 -*-
"""F7.0_30秒价差回归
训练档案 MLS2.0_30秒定时价差_岭回归1_研究。每局最多一次 1 U。2026-12-11 前不发信号。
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
STRATEGY, _model_decide, should_exit = _env["load_strategy"](_dir / "S30/LIN1.json", "1ba0a24461f156b14efc584179b1aa2fe0eb8763ad51ee0c06ce7c96bd0249f7")
STRATEGY.update(name="F7.0_30秒价差回归", series="F", version="7.0",
                category="盘口/短线", source_family="MLS2.0")


def decide(context):
    signal = _model_decide(context)
    if signal is not None:
        signal["reason"] = STRATEGY["name"]
    return signal
