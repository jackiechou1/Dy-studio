"""Direct localized inference. Also embedded in a Colab notebook beside dyclean.py."""
import time
import tempfile
from pathlib import Path
from fractions import Fraction
import subprocess as sp
import numpy as np
import cv2 as cv
if __name__ != 'dy_direct_remote':
    from engines import dyclean as dc

def timestamps(src,p):
    # Packet PTS avoids a second full video decode. Sort B-frames into presentation order.
    a=sp.check_output(['ffprobe','-v','error','-select_streams','v:0','-show_entries','packet=pts_time','-of','csv=p=0',str(src)])
    times=sorted(float(v.split(b',')[0]) for v in a.splitlines() if v.strip())
    if not times or not p['audio'] or (p['frames'] and len(times)!=p['frames']):
        raise ValueError('需要含音轨、帧数明确的原片')
    if np.max(abs(np.asarray(times)*float(Fraction(p['fps']))-np.arange(len(times))))>.49:
        raise ValueError('需要从 0 起始的恒帧率视频，请先规范化时间轴')
    p['frames']=len(times)

class TorchLama:
    def __init__(self,model,device='cuda'):
        import torch
        self.torch=torch
        self.device=device
        self.net=torch.jit.load(str(model),map_location=device).eval()
        self.limit=4
    def __call__(self,images,masks):
        torch=self.torch
        n=len(images)
        if n<=self.limit:
            try:
                with torch.inference_mode():
                    x=torch.from_numpy(images).to(self.device).permute(0,3,1,2).contiguous().float().div_(255)
                    m=torch.from_numpy(masks).to(self.device).unsqueeze(1).float().div_(255)
                    out=self.net(x,m)
                    if out.shape!=x.shape:raise ValueError('unexpected batch shape')
                    if not torch.isfinite(out).all():raise ValueError('non-finite model output')
                    return out.clamp(0,1).mul(255).round().byte().permute(0,2,3,1).cpu().numpy()
            except (RuntimeError,ValueError):
                if n==1:raise
                self.limit=max(1,n//2)
            if self.device=='cuda':torch.cuda.empty_cache()
        k=n//2
        return np.concatenate([self(images[:k],masks[:k]),self(images[k:],masks[k:])])

def crop_box(m,unit):
    x,y,w,h=cv.boundingRect(m)
    H,W=m.shape
    def axis(start,length,total,step):
        size=min(total,((length+unit*2+step-1)//step)*step)
        a=max(0,min(total-size,(start+(length-size)//2)//2*2))
        return a,a+size
    l,r=axis(x,w,W,128);t,b=axis(y,h,H,64)
    return l,r,t,b

def infer(items,p,model,metrics):
    groups={}
    for it in items:
        it['b']=it['s']
        it['peak']=0
        m=it['m']
        n=cv.countNonZero(m)
        if not n or n>p['width']*p['height']*.065:continue
        l,r,t,b=crop_box(m,p['glyph_height'])
        padded=((b-t+7)//8*8,(r-l+7)//8*8)
        groups.setdefault(padded,[]).append((it,l,r,t,b))
    for (H,W),group in groups.items():
        images=[];masks=[]
        for it,l,r,t,b in group:
            a=[im[t//k:b//k,l//k:r//k] for im,k in zip(it['s'],(1,2,2))]
            flat=np.concatenate([im.ravel() for im in a]).reshape(-1,r-l)
            rgb=cv.cvtColor(flat,cv.COLOR_YUV2RGB_I420)
            pad=(0,H-b+t,0,W-r+l,cv.BORDER_REFLECT)
            images.append(cv.copyMakeBorder(rgb,*pad))
            masks.append(cv.copyMakeBorder(it['m'][t:b,l:r],*pad))
        pred=model(np.stack(images),np.stack(masks))
        if pred.shape!=(len(group),H,W,3) or pred.dtype!=np.uint8:raise ValueError('invalid prediction')
        metrics['model_pixels']+=W*H*len(group)
        metrics['batches']+=1
        metrics['inferred']+=len(group)
        for (it,l,r,t,b),rgb in zip(group,pred):
            raw=cv.cvtColor(rgb[:b-t,:r-l],cv.COLOR_RGB2YUV_I420)
            it['b']=[v.copy() for v in it['s']]
            for dst,src,k in zip(it['b'],dc.planes(raw.ravel(),r-l,b-t),(1,2,2)):
                dst[t//k:b//k,l//k:r//k]=src
            it['peak']=dc.peak(it['s'][0],it['b'][0],it['m'])

def compose(src,out,p,mode,model,masks,metrics):
    w,h=p['width'],p['height']; y0,y1=p['band']
    radius={'fast':3,'smart':9,'quality':14}[mode]
    batch=4;N=p['frames'];buf={};rows=[];scene=0;prev=None
    opts=['-colorspace',p['space']] if p['space'] in ('bt709','bt470bg','smpte170m') else []
    args=['-f','rawvideo','-pix_fmt','yuv420p','-s',f'{w}x{h}','-r',p['fps'],'-i','-',
          '-an','-c:v','libx264','-threads','3','-preset','veryfast','-crf','16',*opts,out]
    read=ready=0
    with dc.reader(src) as f,dc.pipe(args,True) as enc:
        for i in range(N):
            while ready<min(i+radius+1,N):
                end=min(N,ready+batch)
                while read<min(end+2,N):
                    data=f.read(w*h*3//2)
                    if len(data)!=w*h*3//2:raise ValueError('early EOF')
                    frame=np.frombuffer(data,np.uint8).copy()
                    band=[v[y0//k:y1//k].copy() for v,k in zip(dc.planes(frame,w,h),(1,2,2))]
                    thumb=cv.resize(frame[:w*h].reshape(h,w),(72,96),interpolation=cv.INTER_AREA)
                    if prev is not None and (cv.absdiff(prev,thumb).mean()>29 or cv.absdiff(band[0][::4,::4],buf[read-1]['s'][0][::4,::4]).mean()>47):scene+=1
                    prev=thumb
                    m=dc.glyph(band[0],p) if p['supported'] else np.zeros_like(band[0])
                    buf[read]=dict(i=read,s=band,scene=scene,frame=frame,m=m,raw=m)
                    read+=1
                todo=[buf[k] for k in range(ready,end)]
                for a in todo:
                    near=[dict(i=d['i'],s=d['s'],m=d['raw']) for d in buf.values()
                          if 0<abs(d['i']-a['i'])<=2 and d['scene']==a['scene']]
                    a['m']=dc.lock(a,near)
                    a['locked']=True
                infer(todo,p,model,metrics)
                ready=end
            cur=buf[i]
            patch,m,info=dc.route(cur,[v for k,v in buf.items() if abs(k-i)<=radius and k<ready],p,mode)
            frame=cur.pop('frame')
            feather=max(1,round(w/540));k=6*feather+1
            alpha=np.maximum(m,cv.GaussianBlur(m,(k,k),feather)).astype('float32')/255
            for v,s,a,div in zip(dc.planes(frame,w,h),cur['s'],patch,(1,2,2)):
                weight=alpha if div==1 else cv.resize(alpha,s.shape[::-1],interpolation=cv.INTER_AREA)
                dest=v[y0//div:y1//div]
                dest[:]=dc.blend(s,a,weight)
                if np.any((weight==0)&(dest!=s)):raise ValueError('outside-mask modification')
            enc.write(memoryview(frame))
            masks.write(np.packbits(m).tobytes())
            rows.append(info);buf.pop(i-radius,None)
            if i%200==0:print('DyClean direct',i,'/',N,flush=True)
        if f.read(1):raise ValueError('extra frames')
    return rows

def process(src,out,quality,p,mode,model):
    out=Path(out);quality=Path(quality)
    if out.exists() or quality.exists():raise FileExistsError(out)
    timestamps(src,p)
    metrics=dict(model_pixels=0,batches=0,inferred=0)
    start=time.monotonic()
    with tempfile.TemporaryFile() as masks:
        rows=compose(src,out,p,mode,model,masks,metrics)
        enc=time.monotonic()
        if dc.probe(out)['frames']!=len(rows):raise ValueError('encoded frame count mismatch')
        dc.audit(src,out,p,rows,masks)
    metrics.update(compose_s=round(enc-start,2),audit_s=round(time.monotonic()-enc,2),
                   full_pixels=p['frames']*p['width']*p['height'])
    print('DyClean metrics',metrics,flush=True)
    return dc.summarize(p,rows,mode,quality,engine='direct',metrics=metrics)
