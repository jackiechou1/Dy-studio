"""Assemble an isolated guard in the same Colab kernel as VSR; no extra upload."""
from pathlib import Path

def inject(cells,cell,remote,mode,area):
    if mode=='legacy':return
    if mode not in ('fast','smart','quality'):raise ValueError(mode)
    engine=(Path(__file__).parent/'dyclean.py').read_text('utf-8-sig')
    compile(engine,'dyclean.py','exec')
    run=''.join(cells[-1]['source'])
    start=run.index('        # Step B:')
    end=run.index('        # Step C:',start)
    pre=f"""import os, json
_dc={{'__name__':'dyclean'}}
exec(compile({engine!r},'dyclean.py','exec'),_dc)
_dcsrc={remote!r}
_dcprof=_dc['profile'](_dcsrc,{area!r})
if _dcprof['supported']:
    CUSTOM_AREA_RATIOS=','.join(map(str,_dcprof['area']))
print('DyClean analysis:', _dcprof)
"""
    # A single ambiguous band must not become a full-picture OCR erase.
    guarded="""        if not _dcprof['supported']:
            print('Unconfirmed subtitle style; keeping source pixels for review.')
            shutil.copyfile(prep_mp4,vsr_tmp_mp4)
        else:
"""
    import textwrap
    cells[-1]=cell(run[:start]+guarded+textwrap.indent(run[start:end],'    ')+run[end:])
    cells.insert(len(cells)-1,cell(pre))
    cells.append(cell(f"""from pathlib import Path
import os, hashlib
_dcraw=Path('/content/dyresult.mp4')
_dcout=Path('/content/dyclean_guarded.mp4')
_dcqa=Path('/content/quality.json')
for _tmp in (_dcout,_dcqa):
    _tmp.unlink(missing_ok=True)
_dc['process'](_dcsrc,_dcraw,_dcout,_dcqa,mode={mode!r},prof=_dcprof)
os.replace(_dcout,_dcraw)
with _dcraw.open('rb') as _f:
    Path('/content/dyresult.sha256').write_text(hashlib.file_digest(_f,'sha256').hexdigest())
"""))
