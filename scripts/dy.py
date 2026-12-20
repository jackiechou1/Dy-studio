"""Dy Studio Skill: project checkpoints, isolated Colab jobs and local rendering."""
import argparse, json, hashlib, re, shutil, subprocess as sp, uuid, zipfile, sys, os, ast
from pathlib import Path
import studio
from cloud import agent, rclone_cache, fast_build
import time
from engines import dy_ass, delivery, colab_guard

R=studio.CODE
read,write,sha=studio.read,studio.write,studio.sha
def check(ok,msg):
    if not ok: raise ValueError(msg)
VIDEO_EXTS=('.mp4','.mov','.avi','.webm','.mkv','.m4v')
def is_chunked_video(remote):
    ext=Path(remote).suffix.lower()
    return ext in VIDEO_EXTS and remote=='/content/dyinput'+ext
def run(*cmd,**kw):
    sp.run(list(map(str,cmd)),check=True,**kw)
def run_exec(*cmd,cwd=None,timeout=3600):
    if cmd and str(cmd[0])=='mock':
        return run(*cmd,cwd=cwd,stdin=sp.DEVNULL,timeout=timeout)
    import threading
    proc=sp.Popen(list(map(str,cmd)),cwd=cwd,stdin=sp.DEVNULL,stdout=sp.PIPE,stderr=sp.STDOUT,text=True,encoding='utf-8',errors='replace',bufsize=1)
    state={'crash_at':None}
    def pump():
        try:
            for line in proc.stdout:
                print(line,end='',flush=True)
                if 'RuntimeError: Connection was lost.' in line and state['crash_at'] is None:
                    state['crash_at']=time.monotonic()
        finally:
            try:proc.stdout.close()
            except Exception:pass
    th=threading.Thread(target=pump,daemon=True)
    th.start()
    start=time.monotonic()
    try:
        while proc.poll() is None:
            now=time.monotonic()
            if state['crash_at'] is not None and now-state['crash_at']>5.0:
                proc.kill()
                proc.wait(timeout=10)
                raise sp.CalledProcessError(1,list(map(str,cmd)))
            if now-start>timeout:
                proc.kill()
                proc.wait(timeout=10)
                raise sp.TimeoutExpired(list(map(str,cmd)),timeout)
            time.sleep(0.5)
    finally:
        th.join(timeout=2)
    if proc.returncode!=0:
        raise sp.CalledProcessError(proc.returncode,list(map(str,cmd)))
def inside(d,f):
    p=(d/f).resolve()
    check(p.is_relative_to(d.resolve()) and p.is_file(),f'Missing or invalid: {f}')
    return p
def cell(code):
    compile(code,'remote','exec')
    return dict(cell_type='code',source=code.splitlines(True),execution_count=None,metadata={},outputs=[])
def segments(rows,total):
    check(isinstance(rows,list) and len(rows)>0,'请先准备中文分镜')
    prev=0
    for i,s in enumerate(rows,1):
        check(prev<=s['start']<s['end']<=total+.05 and s['text'].strip() and 0<=s.get('emo_alpha',.5)<=1,f'分镜 {i} 时间、文字或情绪错误')
        prev=s['end']
    return rows
def cleanup(d,job,cache_mode='none',rclone_remote=rclone_cache.DEFAULT_REMOTE,mode='smart',pipeline='direct',asr=None):
    if pipeline=='direct' and mode!='legacy':
        return fast_build.build(d,cell,mode,asr,cache_mode=='rclone',rclone_remote)
    book=job/'job.ipynb'
    src,remote,p=agent.build(d,book,cache_mode=cache_mode,rclone_remote=rclone_remote)
    cells=read(book)['cells']
    code=''.join(cells[-1]['source'])
    line='bgm_wav, wav_in = separate_bgm_with_demucs(prep_mp4, work_tag)'
    check(code.count(line)==1,'Demucs template changed')
    code=code.replace(line,line+'''
            shutil.copyfile(os.path.join(os.path.dirname(bgm_wav),'vocals.wav'),'/content/english.wav')
            shutil.copyfile(bgm_wav,'/content/background.wav')''')
    cells[-1]=cell(code)
    colab_guard.inject(cells,cell,remote,mode,p['settings']['vsr'].get('area_ratios',[]))
    return cells,[(src,remote)],['dyresult.mp4','english.wav','background.wav']+([] if mode=='legacy' else ['quality.json'])
def tts(p,rows,voice,preview,cache_mode='none',rclone_remote=rclone_cache.DEFAULT_REMOTE):
    setup,_,ref,_,batch=[''.join(c['source']) for c in read(R/'cloud/Index.template.ipynb')['cells'] if c['cell_type']=='code']
    setup=setup.replace('USE_DRIVE_CACHE = True','USE_DRIVE_CACHE = False')
    check('USE_DRIVE_CACHE = False' in setup,'Index template changed')
    if cache_mode=='rclone':
        setup=rclone_cache.patch_index_setup(setup,rclone_remote)
    remote='/content/reference'+voice.suffix.lower()
    ref=ref[ref.index('import os, subprocess'):ref.index('if LOAD_VOICE_FROM_DRIVE:')]+f'raw_voice={remote!r}\n'+ref[ref.index('subprocess.run(['):ref.index('if MIX_WITH_VIDEO:')]
    cfg=p['settings']['tts']
    rate=float(cfg['duration_factor'])
    check(.7<=rate<=1.3,'rate range 0.7..1.3')
    batch=batch[:batch.index("print(f'\\n🎉 全部完成")]
    batch=re.sub('^DURATION_FACTOR = .*#@param.*$',f'DURATION_FACTOR = {rate}',batch,flags=re.M)
    batch=re.sub('^USE_EMOTION_CONTROL = .*#@param.*$',f"USE_EMOTION_CONTROL = {bool(cfg['emotion_control'])}",batch,flags=re.M)
    for n in ast.parse(batch).body:
        if isinstance(n,ast.Assign) and getattr(n.targets[0],'id','')=='runner_code':compile(ast.literal_eval(n.value),'runner','exec')
    if preview:
        rows=[dict(rows[0],start=0,end=rows[0]['end']-rows[0]['start'])]
    script="import json\nSCRIPT_JSON='/content/dub_work/segments.json'\nwith open(SCRIPT_JSON,'w',encoding='utf8') as f: json.dump("+repr(rows)+",f,ensure_ascii=False)\n"
    return [cell(c) for c in (setup,ref,script,batch)],[(voice,remote)],['indextts_dub_bundle.zip']
ASR="""
import sys,subprocess,json,os
subprocess.run([sys.executable,'-m','pip','install','-q','openai-whisper'],check=True)
import whisper
result=whisper.load_model('small.en',device='cuda').transcribe('/content/english.wav',language='en',verbose=False)
rows=[{k:s[k] for k in ('start','end','text')} for s in result['segments']]
if not rows: raise ValueError('No English transcript')
with open('/content/transcript.json','w') as f:json.dump(rows,f)
"""
def prepare(job,cells,outputs):
    cells.append(cell("import hashlib,json\nfiles="+repr(outputs)+"\nhashes={}\nfor name in files:\n    with open('/content/'+name,'rb') as f: hashes[name]=hashlib.file_digest(f,'sha256').hexdigest()\nwith open('/content/checks.json','w') as f:json.dump(hashes,f)\n"))
    if 'dyresult.mp4' in outputs:
        cells[-1]['source'] += """
parts=[]
with open('/content/dyresult.mp4','rb') as stream:
    while block:=stream.read(16*1024*1024):
        with open('/content/part%04d.bin'%len(parts),'wb') as out: out.write(block)
        parts.append(hashlib.sha256(block).hexdigest())
hashes['video_parts']=parts
with open('/content/checks.json','w') as f:json.dump(hashes,f)
""".splitlines(True)
    for i,c in enumerate(cells,1):
        c['id']=f'dy-stage-{i}'
        if i<len(cells):
            c['source']=fast_build.with_progress(''.join(c['source']),i).splitlines(True)
    write(job/'job.ipynb',dict(nbformat=4,nbformat_minor=5,metadata={},cells=cells))
def reassembly_cell(remote_name,file_size,source_sha256):
    return cell("""import hashlib, json
from pathlib import Path
base=Path('/content')
groups=json.loads((base/'pieces.json').read_text())
target=base/REMOTENAME
with target.open('wb') as out:
    for i in range(PARTCOUNT):
        for n in groups[i]:
            out.write((base/n).read_bytes())
with target.open('rb') as inp:
    if hashlib.file_digest(inp,'sha256').hexdigest()!='INPUTHASH':raise ValueError('input hash')
""".replace('REMOTENAME',repr(remote_name)).replace('PARTCOUNT',str((file_size+4194303)//4194304)).replace('INPUTHASH',source_sha256))

def upload_chunked(cli,job,local_name,staged):
    pieces=[]
    def send(n,block):
        tmp=job/n
        staged.append(tmp)
        tmp.write_bytes(block)
        for attempt in range(4 if len(block)<=262144 else 1):
            try:
                cli('upload',n,'/content/'+n,timeout=150)
                return [n]
            except sp.SubprocessError:
                if len(block)>262144:
                    mid=len(block)//2
                    return send(n+'.0',block[:mid])+send(n+'.1',block[mid:])
                if attempt==3:raise
                time.sleep(2**attempt)
    with (job/local_name).open('rb') as inp:
        while block:=inp.read(4194304):
            pieces.append(send('in%04d.bin'%len(pieces),block))
            print('Uploaded group',len(pieces),flush=True)
    write(job/'pieces.json',pieces)
    for attempt in range(3):
        try:
            cli('upload','pieces.json','/content/pieces.json',timeout=120)
            break
        except sp.SubprocessError:
            if attempt==2:raise
            time.sleep(2)

def fetch_file(cli,job,name,expected=None,optional=False,outputs=(),missing=None,remote_name=None):
    target=job/name
    rname=remote_name or name
    for attempt in range(1,4):
        try:
            cli('download','/content/'+rname,name,timeout=420 if name.endswith(('.mp4','.zip')) else 180)
            if expected is None:
                manifest=read(target)
                check(all(re.fullmatch('[a-f0-9]{64}',manifest.get(n,'')) for n in outputs),'invalid manifest')
                return manifest
            check(sha(target)==expected,'SHA256 failed: '+name)
            return True
        except (OSError,ValueError,sp.SubprocessError) as exc:
            print('download',name,attempt,type(exc).__name__,flush=True)
            if target.is_file():target.replace(job/(name+'.partial'))
            if attempt==3:
                if not optional:raise
                if missing is not None:missing.append(name)
                return False
            time.sleep(attempt)

def fetch_bundle(cli,job,outputs,manifest_name='checks.json'):
    missing=[]
    manifest=fetch_file(cli,job,manifest_name,expected=None,outputs=outputs,missing=missing)
    for name in outputs:
        if name=='dyresult.mp4' and 'video_parts' in manifest:
            parts=manifest['video_parts']
            check(0<len(parts)<1000 and all(re.fullmatch('[a-f0-9]{64}',x) for x in parts),'parts')
            with (job/name).open('xb') as out:
                for i,h in enumerate(parts):
                    n='part%04d.bin'%i
                    fetch_file(cli,job,n,h,missing=missing)
                    with (job/n).open('rb') as stream:shutil.copyfileobj(stream,out)
                    (job/n).unlink()
                    print('Verified part',i+1,len(parts),flush=True)
            check(sha(job/name)==manifest[name],'assembled sha')
            continue
        optional=name in ('background.wav','english.wav','asr_error.txt') or (name=='transcript.json' and 'dyresult.mp4' in outputs)
        fetch_file(cli,job,name,manifest[name],optional=optional,missing=missing)
    return missing

def release_session(prefix,cli,sid,folder,times):
    released=False;stop_attempts=0;release_meta=dict(session=sid)
    stop_err=None
    try:
        for attempt in range(1,4):
            stop_attempts=attempt
            try:
                cli('stop',timeout=120)
                released=True
                break
            except Exception as exc:
                stop_err=exc
                if attempt<3:time.sleep(attempt*2)
        if not released:
            try:
                chk=sp.run([*prefix,'sessions'],capture_output=True,text=True,encoding='utf-8',errors='replace',cwd=folder,stdin=sp.DEVNULL,timeout=90)
                out=(chk.stdout or '')+('\n'+chk.stderr if chk.stderr else '')
                out=out.strip()
                release_meta['server_check']=out[:500]
                if chk.returncode==0 and (
                    'no active sessions found' in out.lower()
                    or (not re.search(r'\b'+re.escape(sid)+r'\b',out) and re.search(r'\bdy[0-9a-f]{12}\b',out))
                ):
                    released=True
                    release_meta['verified_via']='sessions'
            except Exception as chk_exc:
                release_meta['server_check_error']=type(chk_exc).__name__
    finally:
        release_meta.update(released=released,stop_attempts=stop_attempts)
        write(folder/'release.json',release_meta)
    if not released:
        print(f'请检查 Colab 会话 {sid}：先运行 dy.cmd sessions，若仍存活再运行 dy.cmd stop {sid}',flush=True)
        # Do not discard verified files when the stop endpoint is unavailable.
        if 'download_s' not in times and stop_err is not None:raise stop_err
    return released

def cloud(job,uploads,outputs,minutes):
    from portable import cloud_prefix
    prefix=cloud_prefix()
    sid=job.name
    def cli(*cmd,timeout=180):
        run(*prefix,cmd[0],'-s',sid,*cmd[1:],cwd=job,stdin=sp.DEVNULL,timeout=timeout)
    staged=[]
    times={}
    missing=[]
    try:
        for path,remote in uploads:
            tmp=job/Path(remote).name
            if tmp.exists():raise FileExistsError(tmp)
            staged.append(tmp)
            shutil.copyfile(path,tmp)
        try:
            t=time.monotonic()
            cli('new','--gpu','T4',timeout=240)
            times['allocated']=True
            for _,remote in uploads:
                if not is_chunked_video(remote):
                    cli('upload',Path(remote).name,remote,timeout=600)
                    continue
                upload_chunked(cli,job,Path(remote).name,staged)
            times['allocate_upload_s']=round(time.monotonic()-t,2)
            t=time.monotonic()
            run_exec(*prefix,'exec','-s',sid,'--timeout','0','-f','job.ipynb',cwd=job,timeout=minutes*60)
            times['exec_s']=round(time.monotonic()-t,2)
            t=time.monotonic()
            missing=fetch_bundle(cli,job,outputs)
            times['download_s']=round(time.monotonic()-t,2)
        finally:
            release_session(prefix,cli,sid,job,times)
    finally:
        for path in staged:path.unlink(missing_ok=True)
        write(job/'transfer.json',dict(times=times,missing=missing))
    return missing
def unpack(job,count,zip_name='indextts_dub_bundle.zip'):
    with zipfile.ZipFile(job/zip_name) as z:
        for n in ['dub_cn_full.wav','dub_cn_subtitles.srt']+[f'segments/seg_{i:02d}.wav' for i in range(1,count+1)]:
            check(0<z.getinfo(n).file_size<1024**3,'Invalid bundle')
            z.extract(n,job)
    check(' --> ' in (job/'dub_cn_subtitles.srt').read_text('utf8'),'Invalid subtitles')
def verify_video(f,p):
    v=studio.probe(f)
    check(v['audio'] and abs(v['duration']-p['video']['duration'])<1,'音轨或时长不符')
    return v
def render(job,p,video,wav,srt,y):
    v=verify_video(video,p)
    cfg=p['settings']
    check(0<y<1,'0 < y < 1')
    ass=job/'subtitle.ass'
    sub_cfg=cfg['subtitle']
    size=int(sub_cfg.get('size',68))
    check(1<=size<=300,'font size')
    font=str(sub_cfg.get('font') or 'Microsoft YaHei').strip()
    check(font and ',' not in font and '\n' not in font and '\r' not in font,'font name')
    highlight=bool(sub_cfg.get('highlight',True))
    highlight_words=sub_cfg.get('highlight_words')
    if highlight_words is not None:
        check(isinstance(highlight_words,list) and all(isinstance(w,str) for w in highlight_words),'highlight_words')
    dy_ass.build_ass(str(srt),str(ass),v['width'],v['height'],y,font_name=font,font_size=size,highlight=highlight,highlight_words=highlight_words)
    db=float(cfg['render']['bgm_db'])
    check(-60<=db<=0,'BGM dB')
    run('ffmpeg','-nostdin','-v','error','-i',video,'-i',wav,'-filter_complex',
        f'[0:a]volume={db}dB[b];[b][1:a]amix=inputs=2:duration=first:normalize=0,alimiter=limit=0.95:level=false:latency=1[a];[0:v:0]ass=subtitle.ass[v]',
        '-map','[v]','-map','[a]','-c:v','libx264','-threads','4','-preset','veryfast','-crf',int(cfg['render']['crf']),'-pix_fmt','yuv420p',
        '-c:a','aac','-b:a','192k','-movflags','+faststart','final.mp4',cwd=job)
    f=job/'final.mp4'
    out=verify_video(f,p)
    run('ffmpeg','-v','error','-xerror','-i',f,'-f','null','-')
    write(job/'quality.json',dict(video=out,sha256=sha(f),decode='ok',y=y))

def publish(d,p,stage,job,render_inputs=None):
    root=Path.home()/'Desktop'/'tests'
    root.mkdir(parents=True,exist_ok=True)
    cfg=d/'desktop-export.json'
    info=read(cfg) if cfg.exists() else {}
    if not info:
        title=re.sub(r'\s*\[[\w-]{11}\]$','',Path(p['source']).stem).strip()[:72].rstrip(' .') or d.name
        base='DyStudio_'+title
        for i in range(1,10000):
            dest=root/(base if i==1 else base+'_'+str(i))
            try:dest.mkdir()
            except FileExistsError:continue
            info={'name':dest.name,'files':{}}
            write(cfg,info)
            break
    name=info['name']
    check(name.startswith('DyStudio_') and Path(name).name==name,'invalid export folder')
    dest=root/name
    dest.mkdir(exist_ok=True)
    check(dest.resolve().parent==root.resolve(),'invalid export location')
    qa=dest/'质检报告';media=dest/'素材'
    for sub in (qa,media):
        sub.mkdir(exist_ok=True)
        check(sub.resolve().parent==dest.resolve(),'invalid export subfolder')
    def put(src,target):
        if not src.is_file():return
        key=str(target.relative_to(dest))
        digest=sha(src)
        if target.exists():
            check(not target.is_symlink() and target.is_file(),'invalid destination')
            prev=sha(target)
            if prev==digest:
                info['files'][key]=digest
                return
            check(info['files'].get(key)==prev,'目标已有手动修改，请先另存：'+str(target))
        tmp=target.with_name('.'+uuid.uuid4().hex)
        try:
            if src.suffix.lower() in ('.mp4','.wav'):delivery.link(src,tmp)
            else:shutil.copyfile(src,tmp)
            check(sha(tmp)==digest,'交付校验失败')
            tmp.replace(target)
        finally:tmp.unlink(missing_ok=True)
        info['files'][key]=digest
        write(cfg,info)
    if stage in ('clean','refine','activate'):
        video=job/'dyresult.mp4'
        put(video,dest/'01_去字幕无旁白底片.mp4')
        for n in ('report.html','quality.json','异常片段对比.mp4','review-pairs.jpg','detail.jpg'):
            put(job/n,qa/n)
        bg=job/'background.wav'
        if not bg.exists():
            tmp=job/('bg-'+uuid.uuid4().hex+'.wav')
            try:
                run('ffmpeg','-nostdin','-v','error','-i',video,'-vn','-c:a','pcm_s16le',tmp)
                tmp.replace(bg)
            finally:tmp.unlink(missing_ok=True)
        put(bg,media/'背景音.wav')
    if stage in ('clean','transcribe'):
        put(job/'transcript.json',media/'英文转写.json')
        en=d/'script/en.srt'
        if en.is_file() and not (job/'transcript.json').exists() and not (media/'英文转写.json').exists():
            def seconds(t):
                h,m,s=t.replace(',','.').split(':')
                return round(int(h)*3600+int(m)*60+float(s),3)
            cues=[]
            for block in re.split(r'\n\s*\n',en.read_text(encoding='utf-8-sig').strip()):
                match=re.search(r'(\d+:\d+:\d+[,.]\d+) --> (\d+:\d+:\d+[,.]\d+).*?\n(.+)',block,re.S)
                if match:cues.append(dict(start=seconds(match[1]),end=seconds(match[2]),text=' '.join(match[3].split())))
            if cues:
                write(job/'from_subtitles.json',cues)
                put(job/'from_subtitles.json',media/'英文转写.json')
    if stage in ('script','clean','render'):
        active=d/p['script']
        if active.is_file():
            rows=read(active)
            if rows:
                body='# 中文解说稿\n\n'+'\n\n'.join(f"**{s['start']:.2f}–{s['end']:.2f} 秒**　{s['text']}" for s in rows)
                draft=job/'中文解说稿.md'
                draft.write_text(body,encoding='utf8')
                put(draft,dest/'02_中文解说稿.md')
    if stage=='dub':
        put(job/'dub_cn_full.wav',dest/'02_中文配音.wav')
        put(job/'dub_cn_subtitles.srt',dest/'04_中文字幕.srt')
    if stage=='render':
        for src,n in zip(render_inputs,('01_去字幕无旁白底片.mp4','02_中文配音.wav','04_中文字幕.srt')):put(src,dest/n)
        put(job/'final.mp4',dest/'03_最终成片.mp4')
        put(job/'quality.json',qa/'成片检测.json')
        run('ffmpeg','-nostdin','-v','error','-y','-i',job/'final.mp4','-vf',f"fps=1/{max(.05,p['video']['duration']/12)},scale=240:-2,tile=4x3",'-frames:v','1',job/'成片抽查.jpg')
        put(job/'成片抽查.jpg',qa/'成片抽查.jpg')
    write(cfg,info)
    print('项目交付:',dest)
    return dest

def main(retried=False):
    a=argparse.ArgumentParser()
    a.add_argument('stage',choices=['list','import','status','clean','refine','activate','transcribe','script','preview','dub','render','frames','batch-new','batch-list','batch-status','batch-clean','batch-dub','batch-render'])
    a.add_argument('--clean-mode',choices=['fast','smart','quality','legacy'],default=None)
    a.add_argument('--activate',action='store_true',help='use the local refine result for future renders')
    a.add_argument('--accept-review',action='store_true',help='only after reviewing this exact clean result')
    a.add_argument('id',nargs='?',default=None)
    a.add_argument('--file',type=Path,action='append',default=None)
    a.add_argument('--dir',type=Path,default=None)
    a.add_argument('--name',type=str,default=None)
    a.add_argument('--session-minutes',type=int,default=60)
    a.add_argument('--only',action='append',default=None)
    a.add_argument('--voice',type=Path)
    a.add_argument('--rate',type=float)
    a.add_argument('--y',type=float)
    a.add_argument('--minutes',type=int,default=60)
    a.add_argument('--approve-upload-t4',action='store_true')
    a.add_argument('--with-asr',action='store_true')
    a.add_argument('--pipeline',choices=['direct','vsr'],default=None)
    a.add_argument('--stems',action='store_true',help='Also download the two standalone WAVs')
    a.add_argument('--asr-model',choices=['small.en','base.en'],default='small.en')
    a.add_argument('--reuse',action='store_true',help='Use matching verified local clean checkpoint')
    a.add_argument('--archived',action='store_true')
    a.add_argument('--cache-mode',choices=['none','rclone'],default='none')
    a.add_argument('--rclone-remote',default=os.environ.get('DY_RCLONE_REMOTE',rclone_cache.DEFAULT_REMOTE))
    a.add_argument('--rclone-conf',type=Path,default=None)
    a.add_argument('--plan-only',action='store_true',help='仅生成计划，不申请 GPU')
    args=a.parse_args()
    policy=studio.ROOT/'colab-auto.json'
    auto=policy.exists() and read(policy).get('enabled') is True
    if args.plan_only:args.approve_upload_t4=False
    elif auto and args.stage in ('clean','transcribe','dub','preview') and args.cache_mode=='none':
        args.approve_upload_t4=True
        args.minutes=min(60,args.minutes)
    studio.init()
    if args.stage.startswith('batch-'):
        import batch
        return batch.dispatch(args,auto)
    if args.file is not None:
        check(len(args.file)==1,'请只传一个 --file')
        args.file=args.file[0]
    if args.stage=='list':
        for i in studio.listing():print(i,read(studio.W/i/'project.json')['name'])
        return
    if args.stage=='import':
        check(args.file and args.file.is_file() and args.file.suffix.lower() in ['.mp4','.mov','.avi','.webm','.mkv','.m4v'],'请输入原视频路径')
        print(studio.create(args.file.stem,args.file.resolve())['id'])
        return
    check(args.id in studio.listing(),'工程不存在')
    d=studio.W/args.id
    p=read(d/'project.json')
    state=d/'skill-state.json'
    st=read(state) if state.exists() else {}
    if args.stage=='status':
        print(json.dumps(dict(project=p['name'],script=p['script'],checkpoints=st,available_clean=[x.name for x in (d/'cleaned').glob('*.mp4')],reference=[x.name for x in (d/'voices/reference').glob('*') if x.is_file()]),ensure_ascii=False,indent=2))
        return
    action=args.stage
    check(action=='clean' or not (args.stems or args.pipeline or args.reuse),'--stems/--pipeline/--reuse only for clean')
    mode=args.clean_mode or p['settings'].get('dyclean',{}).get('mode','smart')
    check(not args.activate or action=='refine','--activate 只用于 refine')
    check(not args.accept_review or action=='render','--accept-review 只用于 render')
    check(not args.clean_mode or action in ('refine','clean'),'--clean-mode 只用于 clean/refine')
    if action=='activate':
        record=st.get('refine')
        check(record,'请先运行 refine')
        folder=inside(d,Path(record['path'])/'quality.json').parent
        check(sha(folder/'quality.json')==record['quality_sha256'],'返修报告已变化')
        q=read(folder/'quality.json')
        check(sha(inside(d,p['source']))==q['source_sha256'] and sha(folder/'dyresult.mp4')==q['output_sha256'],'返修输入或结果已变化')
        st['visual']=dict(record,activated=True)
        write(state,st)
        publish(d,p,'activate',folder)
        print('已选择返修底片，仍需通过合成验收：',folder)
        return
    base='output' if action=='render' else 'reports'
    job=d/base/('dy'+uuid.uuid4().hex[:12])
    if action!='render':
        job.mkdir(parents=True)
        print(job,flush=True)
    def done(**kw):
        st[action]=dict(path=job.relative_to(d).as_posix(),**kw)
        write(state,st)
        write(job/'result.json',st[action])
        if action in ('clean','script','dub','transcribe') or (action=='refine' and args.activate):publish(d,p,action,job)
    def prior(stage,file):return inside(d,Path(st[stage]['path'])/file)
    def reviewed(video,checkpoint):
        if not checkpoint or not checkpoint.get('quality_sha256'):
            check(args.accept_review,'历史底片未经视觉质检。建议先 refine；确认后可用 --accept-review')
            return None
        folder=video.parent
        check(sha(folder/'quality.json')==checkpoint['quality_sha256'],'质检文件已变化，请重新复核')
        q=read(folder/'quality.json')
        check(q['output_sha256']==sha(video) and q['source_sha256']==sha(inside(d,p['source'])),'底片或原片已变化，请重新质检')
        check(q['status']=='AUTO_CHECKED' or args.accept_review,'有待复核片段，查看 '+str(folder/'report.html')+'，确认后才可 --accept-review')
        return folder
    if action=='refine':
        check(mode in ('smart','fast','quality'),'refine 需使用智能、极速或高质量模式')
        from engines import dyclean
        src=inside(d,p['source'])
        candidate=inside(d,args.file) if args.file else prior('clean','dyresult.mp4')
        check(src!=candidate,'需要已有的无旁白候选底片')
        verify_video(candidate,p)
        dyclean.process(src,candidate,job/'dyresult.mp4',job/'quality.json',mode,p['settings']['vsr'].get('area_ratios',[]))
        verify_video(job/'dyresult.mp4',p)
        q=delivery.report(job,src,job/'dyresult.mp4')
        print(q['status'],job/'report.html')
        done(activated=args.activate,mode=mode,quality_sha256=sha(job/'quality.json'),status=q['status'],candidate=str(candidate))
        if args.activate:
            st['visual']=st['refine'].copy()
            write(state,st)
        return
    if action=='frames':
        interval=max(1,p['video']['duration']/24)
        run('ffmpeg','-v','error','-i',inside(d,p['source']),'-vf',f'fps=1/{interval},scale=200:-2,tile=6x4','-frames:v','1',job/'frames.jpg')
        done(interval=interval)
        return
    if action=='script':
        rows=segments(read(args.file),p['video']['duration'])
        path='script/'+job.name+'.json'
        write(d/path,rows)
        p.update(script=path,revision=p['revision']+1,updated=studio.datetime.datetime.now().isoformat())
        write(d/'project.json',p)
        studio.index(p)
        done(script=path,count=len(rows))
        return
    if action=='render':
        if args.archived:
            videos=list((d/'cleaned').glob('*_nosub_bgm.mp4'))
            check(len(videos)==1,'需唯一存档底片')
            video,wav,srt=videos[0],d/'audio/dub_cn_full.wav',d/'subtitles/dub_cn_subtitles.srt'
            checkpoint=None
            script=read(inside(d,'script/segments.json'))
        else:
            check('dub' in st and st['dub']['script_hash']==sha(inside(d,p['script'])),'需先按当前文案配音')
            stage='visual' if st.get('visual',{}).get('activated') else 'clean'
            video=prior(stage,'dyresult.mp4') if stage in st else inside(d,args.file or 'missing')
            checkpoint=st.get(stage)
            script=read(inside(d,p['script']))
            wav,srt=prior('dub','dub_cn_full.wav'),prior('dub','dub_cn_subtitles.srt')
        qa=reviewed(video,checkpoint)
        job.mkdir(parents=True)
        print(job,flush=True)
        render(job,p,video,wav,srt,args.y if args.y is not None else p['settings']['subtitle']['position_y'])
        if qa:publish(d,p,'clean',qa)
        dest=publish(d,p,'render',job,(video,wav,srt))
        done(archived=args.archived,video=str(video),wav=str(wav),srt=str(srt),delivery=str(dest))
        print('精简交付:',dest)
        return
    check(1<=args.minutes<=180,'minutes')
    extra={}
    if action=='clean':
        pipeline=args.pipeline or ('direct' if p['settings']['vsr']['mode']=='lama' else 'vsr')
        if mode=='legacy':pipeline='vsr'
        check(mode in ('fast','smart','quality','legacy'),'invalid mode')
        model=args.asr_model if args.with_asr else None
        cells,uploads,outputs=cleanup(d,job,cache_mode=args.cache_mode,rclone_remote=args.rclone_remote,mode=mode,pipeline=pipeline,asr=model)
        extra.update(mode=mode,pipeline=pipeline,source_sha256=sha(uploads[0][0]),asr_model=model,stems=args.stems)
        if pipeline=='direct':
            extra['direct_sha256']=fast_build.fingerprint()
            extra['search_area']=p['settings']['vsr'].get('area_ratios',[])
            if args.reuse and 'clean' in st:
                old=st['clean']
                if all(old.get(k)==v for k,v in extra.items()) and not old.get('missing') and (not model or old.get('asr_ok')):
                    try:
                        folder=prior('clean','quality.json').parent
                        hashes=read(folder/'checks.json')
                        for n in outputs+(['english.wav','background.wav'] if args.stems else []):
                            check(sha(inside(folder,n))==(old['quality_sha256'] if n=='quality.json' else hashes[n]),'checkpoint changed')
                        check((folder/'report.html').is_file(),'missing report')
                    except (ValueError,OSError,KeyError):print('缓存校验失败，不复用')
                    else:
                        job.rmdir()
                        publish(d,p,'clean',folder)
                        print('REUSED / 未上传、未分配 GPU',old['status'],folder)
                        return
        if mode!='legacy':extra['engine_sha256']=sha(R/'engines/dyclean.py')
        if args.with_asr and pipeline=='vsr':
            import textwrap
            code="from pathlib import Path\nPath('/content/asr_error.txt').write_text('')\ntry:\n"+textwrap.indent(ASR,'    ')+"""
except Exception as e:
    Path('/content/asr_error.txt').write_text(str(e))
    Path('/content/transcript.json').write_text('[]')
"""
            cells.append(cell(code.replace('small.en',args.asr_model)))
            outputs+=['transcript.json','asr_error.txt']
        outputs=[n for n in ('quality.json','transcript.json','asr_error.txt','dyresult.mp4') if n in outputs]
        if args.stems:outputs+=['background.wav','english.wav']
    elif action=='transcribe':
        audio=inside(d,p['source'])
        if 'clean' in st and (d/st['clean']['path']/'english.wav').is_file():audio=prior('clean','english.wav')
        if audio.suffix.lower()!='.wav':
            run('ffmpeg','-v','error','-i',audio,'-vn','-ac','1','-ar','16000',job/'source.wav')
            audio=job/'source.wav'
        cells,uploads,outputs=[cell(ASR.replace('small.en',args.asr_model))],[(audio,'/content/english.wav')],['transcript.json']
    else:
        rows=segments(read(inside(d,p['script'])),p['video']['duration'])
        cfg=p['settings']['tts']
        voice=args.voice or (inside(d,cfg['voice']) if cfg['voice'] else None)
        check(voice and voice.is_file() and voice.suffix.lower() in ['.wav','.m4a','.flac','.mp3'],'请用 --voice 指定本人的参考音频')
        if args.rate is not None:cfg['duration_factor']=args.rate
        cells,uploads,outputs=tts(p,rows,voice,action=='preview',cache_mode=args.cache_mode,rclone_remote=args.rclone_remote)
        extra=dict(voice=str(voice),voice_hash=sha(voice),rate=cfg['duration_factor'],script_hash=sha(d/p['script']))
    if action in ('clean','preview','dub') and args.cache_mode=='rclone':
        conf=rclone_cache.resolve_rclone_conf(args.rclone_conf,required=args.approve_upload_t4)
        extra.update(cache_mode='rclone',rclone_remote=rclone_cache.validate_remote(args.rclone_remote),rclone_conf_ready=bool(conf))
        if conf:
            uploads.append((conf,rclone_cache.REMOTE_CONF_PATH))
    else:
        extra.update(cache_mode='none')
    if action=='clean' and is_chunked_video(uploads[0][1]):
        cells.insert(0,reassembly_cell(Path(uploads[0][1]).name,uploads[0][0].stat().st_size,extra['source_sha256']))
    prepare(job,cells,outputs)
    write(job/'plan.json',dict(stage=action,upload=[str(f) for f,_ in uploads],outputs=outputs,**extra))
    if not args.approve_upload_t4:
        print('PREPARED ONLY / 未上传、未分配 GPU')
        return
    try:
        missing=cloud(job,uploads,outputs,args.minutes)
    except sp.SubprocessError:
        if not auto or retried or args.cache_mode!='none':raise
        if not (job/'release.json').exists() or not (job/'transfer.json').exists():raise
        times=read(job/'transfer.json')['times']
        if not read(job/'release.json').get('released') or not times.get('allocated') or 'allocate_upload_s' in times:raise
        print('上传失败，已确认释放；自动重新申请一次 T4',flush=True)
        time.sleep(5)
        return main(retried=True)
    if missing:
        print('可选文件未回传：',missing)
        extra.update(missing=missing)
    if action=='clean':
        verify_video(job/'dyresult.mp4',p)
        check(sha(inside(d,p['source']))==extra['source_sha256'],'处理期间原片已变化')
        if mode!='legacy':
            begin=time.monotonic()
            q=delivery.report(job,inside(d,p['source']),job/'dyresult.mp4')
            extra['report_s']=round(time.monotonic()-begin,2)
            extra.update(quality_sha256=sha(job/'quality.json'),status=q['status'])
            print(q['status'],job/'report.html')
        else:extra.update(status='UNCHECKED')
        st.pop('visual',None)
        if args.with_asr:
            extra['asr_ok']=(job/'transcript.json').is_file() and bool(read(job/'transcript.json'))
            if not extra['asr_ok']:print('ASR failed: see asr_error.txt')
    if action in ('preview','dub'):unpack(job,1 if action=='preview' else len(rows))
    done(**extra)
if __name__=='__main__':main()
