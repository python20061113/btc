# -*- coding: utf-8 -*-
"""F1.0_尾盘八模型融合
训练档案 MLF1.0_尾盘稳向_八模型均值_研究。每局最多一次 1 U。2026-12-11 前不发信号。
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
STRATEGY, _model_decide, should_exit = _env["load_strategy"](_dir / "F/MIX.json", "a20b9aa59ec6f6e04f67ed533d04589429aaa73fcad47f119d9205f02c0b3431")
STRATEGY.update(name="F1.0_尾盘八模型融合", series="F", version="1.0",
                category="趋势/路径", source_family="MLF1.0")


def decide(context):
    signal = _model_decide(context)
    if signal is not None:
        signal["reason"] = STRATEGY["name"]
    return signal
