# -*- coding: utf-8 -*-
"""F5.0_双向概率定价
训练档案 MLQ1.0_双向定价_CatBoost2_研究。每局最多一次 1 U。2026-12-11 前不发信号。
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
STRATEGY, _model_decide, should_exit = _env["load_strategy"](_dir / "Q/CAT2.json", "65754b8fbb79bab5fcfbcd9bbf2fe1d1a3c4c514fc66c4330ceebc9f8c870dba")
STRATEGY.update(name="F5.0_双向概率定价", series="F", version="5.0",
                category="定价/现货", source_family="MLQ1.0")


def decide(context):
    signal = _model_decide(context)
    if signal is not None:
        signal["reason"] = STRATEGY["name"]
    return signal
