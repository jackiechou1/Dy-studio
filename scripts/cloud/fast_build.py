"""Assemble minimal self-contained cells for the direct pipeline."""
from pathlib import Path
import hashlib,json
from . import rclone_cache
root=Path(__file__).resolve().parents[1]

def modules():
    return [(root/f).read_text('utf-8-sig') for f in ('engines/dyclean.py','engines/direct.py','cloud/fast_job.py')]

def fingerprint():
    return hashlib.sha256('\n'.join(modules()).encode()).hexdigest()

def build(d,cell,mode,asr,cache,remote):
    p=json.loads((d/'project.json').read_text('utf-8-sig'))
    src=(d/p['source']).resolve()
    if not src.is_relative_to((d/'source').resolve()) or not src.is_file() or src.suffix.lower() not in ('.mp4','.mov','.mkv','.webm','.avi','.m4v'):
        raise ValueError('invalid source')
    area=p['settings']['vsr'].get('area_ratios',[])
    if area and not(len(area)==4 and 0<=area[0]<area[1]<=1 and 0<=area[2]<.5<area[3]<=1):
        raise ValueError('invalid area')
    path='/content/dyinput'+src.suffix.lower()
    guard,direct,job=modules()
    for data in (guard,direct,job):compile(data,'dyclean','exec')
    helpers=rclone_cache._rclone_helpers_code(remote) if cache else ''
    program=f"""import types
_dc=types.ModuleType('dy_guard')
exec(compile({guard!r},'dyclean.py','exec'),vars(_dc))
_direct=types.ModuleType('dy_direct_remote')
_direct.dc=_dc
exec(compile({direct!r},'direct.py','exec'),vars(_direct))
_dyjob=types.ModuleType('dy_job')
exec(compile({(helpers+job)!r},'fast_job.py','exec'),vars(_dyjob))
try:
    _dyjob.execute(_dc,_direct,{path!r},{area!r},{mode!r},{asr!r},{cache!r})
finally:
    if {cache!r}:_dyjob._cleanup_rclone_conf()
"""
    return [cell(program)],[(src,path)],['quality.json']+(['transcript.json','asr_error.txt'] if asr else [])+['dyresult.mp4']

def with_progress(source,i):
    # Preserve module-level scoping (including future imports) for existing notebooks.
    return f"""import threading as _threading, time as _clock
_dy_event=_threading.Event()
def _dy_progress(stop,begin):
    while not stop.wait(30):
        print('DyStudio stage {i}:',round(_clock.monotonic()-begin),'s',flush=True)
_threading.Thread(target=_dy_progress,args=(_dy_event,_clock.monotonic()),daemon=True).start()
try:
    exec(compile({source!r},'dy-stage-{i}','exec'),globals())
finally:
    _dy_event.set()
"""
