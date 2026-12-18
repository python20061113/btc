"""G3.0_波幅分布决策树 逐秒决策，1–5 U 模拟研究。12 月 2 日起按日期使用此前训练的权重。"""
from pathlib import Path
from hashlib import sha256
_root=Path(__file__).resolve().parent/'_g_trees_20261214'
_src=(_root/'runtime.py').read_bytes()
if sha256(_src).hexdigest()!='9fba8424e8a784e2dbcbf376823a274c8a64217dc7d3153abc3ca5f109bf37ec':
    raise ValueError('G 模型运行文件校验失败')
_env={'__name__':'_g_trees_20261214', '__file__':str(_root/'runtime.py')}
exec(compile(_src, _env['__file__'], 'exec'), _env)
ENABLED=True
STRATEGY,decide,should_exit=_env['setup'](_root,'G3.0_波幅分布决策树','G3','6bc7f0e5353fce44705e907754cd773fd532861176d3b605e082f8cb6d81b2b1')
