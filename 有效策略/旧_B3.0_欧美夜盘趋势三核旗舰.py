"""旧系列，加载归档的完整原版 B3.0_欧美夜盘趋势三核旗舰。"""
from importlib.util import module_from_spec, spec_from_file_location
from pathlib import Path

SOURCE = "B3.0_欧美夜盘趋势三核旗舰.py"
SERIES = "旧"
ENABLED = True

_spec = spec_from_file_location("_legacy_loader", Path(__file__).with_name("_core_runtime.py"))
_runtime = module_from_spec(_spec)
_spec.loader.exec_module(_runtime)
_original = _runtime.load_profile(SOURCE)
STRATEGY = dict(_original.STRATEGY, name="旧_" + _original.STRATEGY["name"], series=SERIES, original_source=SOURCE, isolated_cores=None)
decide = _original.decide
if callable(getattr(_original, "should_exit", None)):
    should_exit = _original.should_exit
if callable(getattr(_original, "position_size", None)):
    position_size = _original.position_size
