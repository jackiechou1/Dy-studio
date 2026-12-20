"""Remote Colab entry. Embedded by fast_build; no local torch install needed."""
import concurrent.futures as futures
import hashlib,json,os,shutil,subprocess as sp,sys,time
from pathlib import Path

URL='https://github.com/Sanster/models/releases/download/add_big_lama/big-lama.pt'
DIGEST='344c77bbcb158f17dd143070d1e789f38a66c04202311ae3a258ef66667a9ea9'
WEIGHT=Path('/content/dy-lama.pt')

def verified(path):
    if not path.is_file() or path.stat().st_size!=205669692:return False
    with path.open('rb') as f:return hashlib.file_digest(f,'sha256').hexdigest()==DIGEST

def weights(cache):
    if verified(WEIGHT):return 'runtime'
    name='dyclean-v2/lama-'+DIGEST+'.pt'
    if cache:
        try:
            if _rclone_pull_file(name,str(WEIGHT)) and verified(WEIGHT):return 'drive'
        except Exception as e:print('Drive cache miss:',type(e).__name__,flush=True)
    sp.run(['curl','-fLsS','--retry','2','--connect-timeout','15','--max-time','240','-o',WEIGHT,URL],check=True,timeout=510)
    if not verified(WEIGHT):raise ValueError('LaMa download failed integrity check')
    if cache:
        try:_rclone_push_file(str(WEIGHT),name)
        except Exception as e:print('Cache write skipped:',type(e).__name__,flush=True)
    return 'origin'

def install(asr):
    packages=['demucs==4.0.1','soundfile']
    if asr:packages.append('openai-whisper')
    sp.run([sys.executable,'-m','pip','install','--no-input','--disable-pip-version-check',
            '--progress-bar','off','--timeout','45','--retries','2',*packages],check=True,timeout=570)

def separate(src,quality):
    import numpy as np,torch,soundfile as sf
    from demucs.pretrained import get_model
    from demucs.apply import apply_model
    net=get_model('htdemucs').eval()
    rate=net.samplerate
    pcm=sp.check_output(['ffmpeg','-nostdin','-v','error','-i',src,'-map','0:a:0','-vn',
                         '-ar',str(rate),'-ac','2','-f','f32le','-'])
    x=torch.from_numpy(np.frombuffer(pcm,np.float32).reshape(-1,2).T.copy())
    ref=x.mean(0);std=ref.std().clamp_min(1e-6)
    with torch.inference_mode():
        y=apply_model(net,((x-ref.mean())/std)[None],device='cuda',split=True,
                      shifts=1 if quality else 0,overlap=.25 if quality else .12,
                      progress=True,num_workers=0)[0].cpu()*std+ref.mean()
    vocal=y[net.sources.index('vocals')]
    for name,wav in [('background',y.sum(0)-vocal),('english',vocal)]:
        if not torch.isfinite(wav).all():raise ValueError('non-finite separation')
        sf.write('/content/'+name+'.wav',(wav/wav.abs().max().clamp_min(1)).T.numpy(),rate,subtype='PCM_16')

def transcribe(model):
    # Run separately so a failed ASR never invalidates a clean video.
    t=time.monotonic()
    try:
        sp.run([sys.executable,'-c',"""
import json,sys,whisper
m=whisper.load_model(sys.argv[1],device='cuda')
r=m.transcribe('/content/english.wav',language='en',fp16=True,verbose=None)
rows=[{k:v[k] for k in ('start','end','text')} for v in r['segments'] if v['text'].strip()]
if not rows:raise ValueError('no spoken English detected')
with open('/content/transcript.json','w') as f:json.dump(rows,f)
""",model],timeout=480,check=True)
        Path('/content/asr_error.txt').write_text('')
    except Exception as e:
        Path('/content/transcript.json').write_text('[]')
        Path('/content/asr_error.txt').write_text(str(e)[:500])
    return round(time.monotonic()-t,2)

def bootstrap(asr,cache):
    import torch
    if not torch.cuda.is_available():raise RuntimeError('CUDA GPU required')
    if not shutil.which('ffmpeg') or not shutil.which('ffprobe'):
        sp.run(['apt-get','install','-y','ffmpeg'],check=True,timeout=150)
    t=time.monotonic()
    print('DyClean 2.0 | batch bootstrap |',torch.cuda.get_device_name(),flush=True)
    with futures.ThreadPoolExecutor(max_workers=2) as pool:
        deps=pool.submit(install,asr)
        wf=pool.submit(weights,cache)
        deps.result()
        cache_result=wf.result()
    return dict(prep_s=round(time.monotonic()-t,2),weights=cache_result)

def process_one(dc,direct,src,area,mode,asr,cache,boot=None):
    import torch
    if not torch.cuda.is_available():raise RuntimeError('CUDA GPU required')
    t=time.monotonic()
    p=dc.profile(src,area)
    print('Profile',p,flush=True)
    cache_result=weights(cache) if p['supported'] else 'skipped'
    if boot and boot.get('weights') and cache_result=='runtime':cache_result=boot['weights']
    prep=time.monotonic()
    print('Demucs',flush=True)
    separate(src,mode=='quality')
    torch.cuda.empty_cache()
    audio=time.monotonic()
    parallel=bool(asr and torch.cuda.mem_get_info()[0]>9*1024**3)
    with futures.ThreadPoolExecutor(max_workers=1) as pool:
        transcript=pool.submit(transcribe,asr) if parallel else None
        video=Path('/content/dy-visual.mp4');quality=Path('/content/quality.json')
        model=direct.TorchLama(WEIGHT) if p['supported'] else None
        start=time.monotonic()
        q=direct.process(src,video,quality,p,mode,model)
        del model
        torch.cuda.empty_cache()
        final=Path('/content/dyresult.mp4')
        sp.run(['ffmpeg','-nostdin','-v','error','-i',video,'-i','/content/background.wav',
                '-map','0:v:0','-map','1:a:0','-c:v','copy','-c:a','aac','-b:a','192k',
                '-t',str(p['frames']/float(direct.Fraction(p['fps']))),'-movflags','+faststart',final],check=True)
        asr_seconds=transcript.result() if parallel else (transcribe(asr) if asr else 0)
    q['metrics'].update(prep_s=round((boot['prep_s'] if boot else 0)+(prep-t),2),separation_s=round(audio-prep,2),
                        model_wait_s=round(start-audio,2),weights=cache_result,asr_parallel=parallel,
                        asr_s=asr_seconds,total_s=round(time.monotonic()-t,2))
    quality.write_text(json.dumps(q,ensure_ascii=False),encoding='utf8')
    print('DyClean timings (overlapping):',q['metrics'],flush=True)
    return q

def execute(dc,direct,src,area,mode,asr,cache):
    import torch
    if not torch.cuda.is_available():raise RuntimeError('CUDA GPU required')
    if not shutil.which('ffmpeg') or not shutil.which('ffprobe'):
        sp.run(['apt-get','install','-y','ffmpeg'],check=True,timeout=150)
    t=time.monotonic()
    print('DyClean 2.0 | parallel preparation |',torch.cuda.get_device_name(),flush=True)
    with futures.ThreadPoolExecutor(max_workers=3) as pool:
        deps=pool.submit(install,asr)
        meta=pool.submit(dc.profile,src,area)
        p=meta.result()
        print('Profile',p,flush=True)
        weights_future=pool.submit(weights,cache) if p['supported'] else None
        deps.result()
        prep=time.monotonic()
        print('Demucs',flush=True)
        separate(src,mode=='quality')
        torch.cuda.empty_cache()
        audio=time.monotonic()
        parallel=bool(asr and torch.cuda.mem_get_info()[0]>9*1024**3)
        transcript=pool.submit(transcribe,asr) if parallel else None
        cache_result=weights_future.result() if weights_future else 'skipped'
        video=Path('/content/dy-visual.mp4');quality=Path('/content/quality.json')
        model=direct.TorchLama(WEIGHT) if p['supported'] else None
        start=time.monotonic()
        q=direct.process(src,video,quality,p,mode,model)
        del model
        torch.cuda.empty_cache()
        final=Path('/content/dyresult.mp4')
        sp.run(['ffmpeg','-nostdin','-v','error','-i',video,'-i','/content/background.wav',
                '-map','0:v:0','-map','1:a:0','-c:v','copy','-c:a','aac','-b:a','192k',
                '-t',str(p['frames']/float(direct.Fraction(p['fps']))),'-movflags','+faststart',final],check=True)
        asr_seconds=transcript.result() if parallel else (transcribe(asr) if asr else 0)
        q['metrics'].update(prep_s=round(prep-t,2),separation_s=round(audio-prep,2),model_wait_s=round(start-audio,2),
                            weights=cache_result,asr_parallel=parallel,asr_s=asr_seconds,total_s=round(time.monotonic()-t,2))
        quality.write_text(json.dumps(q,ensure_ascii=False),encoding='utf8')
        print('DyClean timings (overlapping):',q['metrics'],flush=True)
