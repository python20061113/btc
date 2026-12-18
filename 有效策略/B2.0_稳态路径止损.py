SOURCE = 'B7.3_双体制终极融合旗舰.py'
CORES = ['B1.2_v13', 'v13']
NAME = 'B2.0_稳态路径止损'
SERIES = 'B'
VERSION = '2.0'
DESCRIPTION = '趋势路径'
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
