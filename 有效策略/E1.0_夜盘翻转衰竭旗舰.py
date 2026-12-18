SOURCE = 'E1.0_夜盘翻转衰竭旗舰.py'
CORES = None
NAME = 'E1.0_夜盘翻转衰竭旗舰'
SERIES = 'E'
VERSION = '1.0'
DESCRIPTION = '反转翻转'
STATUS = '精简代表，见策略精简报告；研究候选不代表通过盈利验证。'
import importlib.util
from pathlib import Path
_path=Path(__file__).resolve().with_name("_core_runtime.py")
_spec=importlib.util.spec_from_file_location("_core_loader_"+Path(__file__).stem,_path)
_runtime=importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(_runtime)
ENABLED=True
STRATEGY,decide,_exit=_runtime.build(SOURCE,CORES,NAME,SERIES,VERSION,DESCRIPTION,STATUS)
if callable(_exit):
    should_exit=_exit
