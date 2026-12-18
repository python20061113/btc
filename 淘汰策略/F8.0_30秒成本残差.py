# -*- coding: utf-8 -*-
"""F8.0_30秒成本残差
训练档案 MLK1.0_30秒成本残差_极端随机树2_对照。每局最多一次 1 U。2026-12-11 前不发信号。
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
STRATEGY, _model_decide, should_exit = _env["load_strategy"](_dir / "K30/EXT2.json", "9bbb912b6f92f239101dfbfafbec5b81b1ba5788e2562302486489aabcdcbc35")
STRATEGY.update(name="F8.0_30秒成本残差", series="F", version="8.0",
                category="盘口/短线", source_family="MLK1.0")


def decide(context):
    signal = _model_decide(context)
    if signal is not None:
        signal["reason"] = STRATEGY["name"]
    return signal
