"""Build the VSR notebook without starting a session."""
import argparse,ast,hashlib,json,os,re,subprocess,uuid,sys,shutil
from pathlib import Path
try:
    from . import rclone_cache
except ImportError:
    import rclone_cache
root=Path(__file__).resolve().parents[1]

def read(p):return json.loads(p.read_text('utf-8-sig'))
def put(p,obj):p.write_text(json.dumps(obj,ensure_ascii=False,indent=2),'utf8')
def build(d,out,cache_mode='none',rclone_remote=rclone_cache.DEFAULT_REMOTE):
    p=read(d/'project.json')
    src=(d/p['source']).resolve()
    if not src.is_relative_to((d/'source').resolve()) or not src.is_file() or src.suffix.lower() not in ('.mp4','.mov','.mkv','.webm','.avi','.m4v'):raise ValueError('Invalid input')
    nb=read(root/'cloud/VSR.template.ipynb')
    cells=[c for c in nb['cells'] if c['cell_type']=='code']
    setup,params,run=[''.join(c['source']) for c in cells]
    cfg=p['settings']['vsr']
    area=cfg.get('area_ratios',[])
    if area and not (len(area)==4 and 0<=area[0]<area[1]<=1 and 0<=area[2]<area[3]<=1):raise ValueError('area_ratios')
    if cfg['mode'] not in ('lama','sttn-auto','sttn-det','propainter','opencv') or not 0<=int(cfg['mask_expand'])<=100:raise ValueError('vsr config')
    def assign(code,key,value):
        new,n=re.subn('^'+key+r' = .*$',lambda m:key+' = '+repr(value),code,flags=re.M)
        if n!=1:raise ValueError(key)
        return new
    setup=assign(setup,'USE_DRIVE_ENV_CACHE',False)
    if cache_mode=='rclone':
        setup=rclone_cache.patch_vsr_setup(setup,rclone_remote)
    setup='import subprocess\nsubprocess.run(["nvidia-smi","-L"],check=True)\n'+setup
    for k,v in dict(INPAINT_MODE=cfg['mode'],MASK_EXPAND_PX=int(cfg['mask_expand']),CUSTOM_AREA_RATIOS=','.join(map(str,area)),SEPARATE_VOCALS=True,ALSO_SAVE_ORIG_AUDIO=False,USE_GOOGLE_DRIVE=False).items():params=assign(params,k,v)
    remote='/content/dyinput'+src.suffix.lower()
    params=params[:params.index('INPUT_FILES = []')]+f"INPUT_FILES = [{remote!r}]\nOUTPUT_DIR = '/content/vsr_output'\nos.chdir(REPO_DIR)\n"
    run=run[:run.index('if not USE_GOOGLE_DRIVE and DONE_FILES:')]+'''
if FAILED_FILES or len(DONE_FILES)!=1 or not DONE_FILES[0].endswith('_nosub_bgm.mp4'):
    raise RuntimeError(str(FAILED_FILES))
import hashlib, shutil
shutil.copyfile(DONE_FILES[0],'/content/dyresult.mp4')
with open('/content/dyresult.mp4','rb') as stream, open('/content/dyresult.sha256','w') as f:
    f.write(hashlib.file_digest(stream,'sha256').hexdigest())
'''
    for cell,code in zip(cells,[setup,params,run]):
        compile(code,'remote','exec')
        cell.update(source=code.splitlines(True),outputs=[],execution_count=None,metadata={})
    put(out,dict(nbformat=4,nbformat_minor=4,metadata={},cells=cells))
    return src,remote,p
