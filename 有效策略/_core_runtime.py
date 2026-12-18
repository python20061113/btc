"""Load an archived source or isolate literal metadata.core entry branches.
The helper never edits the archived code. Parameters and state semantics remain in the original module."""
from pathlib import Path
import ast,types,copy
class CoreFilter(ast.NodeTransformer):
    def __init__(self,allowed):self.allowed=set(allowed);self.seen=[]
    def visit_Return(self,node):
        value=node.value
        if not isinstance(value,ast.Dict):return node
        pairs={k.value:v for k,v in zip(value.keys,value.values) if isinstance(k,ast.Constant)}
        metadata=pairs.get('metadata')
        if not isinstance(metadata,ast.Dict):return node
        core=next((v.value for k,v in zip(metadata.keys,metadata.values)
                   if isinstance(k,ast.Constant) and k.value=='core' and isinstance(v,ast.Constant)),None)
        if core is None:return node
        self.seen.append(core)
        if core in self.allowed:return node
        # Keep evaluating later cores rather than returning from the whole evaluator.
        return ast.copy_location(ast.Pass(),node)
def load_profile(filename,allowed=None):
    folder=Path(__file__).resolve().parent/'_原策略库'
    p=folder/filename
    source=p.read_text('utf-8-sig')
    module=types.ModuleType('_private_core_'+p.stem)
    module.__file__=str(p)
    if allowed is not None:
        tree=ast.parse(source);f=CoreFilter(allowed);tree=f.visit(tree);ast.fix_missing_locations(tree)
        assert f.seen and (set(allowed)<=set(f.seen) or allowed==['__ML__'])
        compiled=compile(tree,str(p),'exec')
    else:compiled=compile(source,str(p),'exec')
    exec(compiled,module.__dict__)
    return module
def build(filename,allowed,name,series,version,description,status):
    m=load_profile(filename,allowed)
    p=copy.deepcopy(m.STRATEGY)
    p.update(name=name,series=series,version=version,category=description,
             validation_status=status,original_source=filename,isolated_cores=allowed)
    decide=m.decide
    exit=getattr(m,'should_exit',None)
    return p,decide,exit
