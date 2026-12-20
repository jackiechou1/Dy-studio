"""DyClean: portable, offline/Colab, bounded-window visual guard for a VSR candidate."""
from pathlib import Path
from fractions import Fraction
from contextlib import contextmanager
import base64, collections, hashlib, html, json, math, os, subprocess as sp, sys, tempfile
import numpy as np
import cv2 as cv

VERSION = '2.0.0'
cv.setNumThreads(1)

def probe(path):
    raw=sp.check_output(['ffprobe','-v','error','-show_streams','-of','json',str(path)])
    streams=json.loads(raw)['streams']
    v=next(s for s in streams if s['codec_type']=='video' and not s.get('disposition',{}).get('attached_pic'))
    fps=Fraction(v['avg_frame_rate'])
    if fps<=0 or abs(float(fps-Fraction(v['r_frame_rate'])))>.01:
        raise ValueError('VFR 或未知帧率：请先将原片转为恒定帧率再处理')
    if any(s.get('rotation',0) for s in v.get('side_data_list',[])):
        raise ValueError('请先将旋转信息烘焙到像素')
    if v.get('color_transfer') in ('smpte2084','arib-std-b67') or v.get('color_range')=='pc':
        raise ValueError('请先转换为 SDR limited range')
    if v['width']%2 or v['height']%2:raise ValueError('需要偶数宽高')
    return dict(width=v['width'],height=v['height'],fps=str(fps),frames=int(v.get('nb_frames',0) or 0),
                audio=any(s['codec_type']=='audio' for s in streams),soft=any(s['codec_type']=='subtitle' for s in streams),
                space=v.get('color_space','unknown'),duration=float(v.get('duration',0)))

@contextmanager
def pipe(args,writing=False):
    p=sp.Popen(['ffmpeg','-nostdin','-v','error','-xerror','-threads','3',*map(str,args)],
               **({'stdin':sp.PIPE} if writing else {'stdout':sp.PIPE}))
    f=p.stdin if writing else p.stdout
    try:
        yield f
        f.close()
        if p.wait():raise RuntimeError('ffmpeg failed: '+str(args[-1]))
    finally:
        if p.poll() is None:p.kill()
        p.wait()
        if not f.closed:f.close()

def reader(path,vf='null',fmt='yuv420p'):
    return pipe(['-i',path,'-map','0:v:0','-an','-sn','-vf',vf,'-pix_fmt',fmt,'-f','rawvideo','-'])

def profile(path,area=None):
    meta=probe(path)
    w,h=meta['width'],meta['height']
    a,b,l,r=area or [.10,.96,.035,.965]
    if not (0<=a<b<=1 and 0<=l<.5<r<=1):raise ValueError('需要包含画面中央的有效区域')
    sw=480;sh=max(8,round(h*sw/w/2)*2)
    sample=max(.3,meta['duration']/100)
    hist=np.zeros(sh);hits=[];n=0;signatures=[]
    with reader(path,f'fps=1/{sample:.6f}:round=up,scale={sw}:{sh}:flags=area','gray') as f:
        while True:
            data=f.read(sw*sh)
            if not data:break
            y=np.frombuffer(data,np.uint8).reshape(sh,sw)
            z=y[:,int(sw*max(l,.16)):int(sw*min(r,.84))]
            edge=(z>196)&(cv.erode(z,np.ones((7,7),np.uint8))<88)
            signal=edge.sum(1).astype(float)
            signal[:int(a*sh)]=0;signal[int(b*sh):]=0
            hist+=np.minimum(signal,24)
            signatures.append(np.packbits(edge,axis=1));hits.append(signal);n+=1
    if not n:raise ValueError('原片没有可解码帧')
    smooth=np.convolve(hist,np.ones(9)/9,'same')
    row=int(smooth.argmax())
    top=bottom=row
    while top>0 and smooth[top-1]>smooth[row]*.30:top-=1
    while bottom+1<sh and smooth[bottom+1]>smooth[row]*.30:bottom+=1
    cy=(top+bottom+1)/2/sh
    ch=max(12,min(60,bottom-top+1))
    freq=sum(float(s[max(0,row-6):row+7].mean())>=7 for s in hits)/n
    other=smooth.copy();other[max(0,row-ch*2):row+ch*2+1]=0
    ambiguous=bool(other.max()>max(3*n,.60*smooth[row]))
    ok=bool(freq>=.28 and 8<=bottom-top+1<=62 and not ambiguous)
    seq=[np.unpackbits(f[top:bottom+1]).astype(bool) for f in signatures]
    changes=sum(np.count_nonzero(u^v)>.35*max(1,np.count_nonzero(u|v)) for u,v in zip(seq,seq[1:]))
    if n>=4 and changes<2:ok=False
    if not ok:cy=(a+b)/2 if area else .68
    half=max(.052*h,1.75*ch*w/sw)
    y0=max(0,int(cy*h-half)//2*2);y1=min(h,int(cy*h+half+2)//2*2)
    return dict(**meta,samples=n,center=round(cy,5),glyph_height=round(ch*w/sw*.80),
                detection_rate=round(freq,4),multiple_bands=ambiguous,supported=ok,
                sample_changes=int(changes),style='center_bright_dark_outline' if ok else 'unconfirmed',
                band=[y0,y1],area=[max(a,y0/h),min(b,y1/h),l,r] if ok else [a,b,l,r])

def expand(m,r):
    if r>=6:return cv.dilate(m,np.ones((2*r+1,2*r+1),np.uint8))
    return cv.dilate(m,cv.getStructuringElement(cv.MORPH_ELLIPSE,(2*r+1,2*r+1)))

def extract(y,p):
    h,w=y.shape;unit=max(8,p['glyph_height']);mid=p['center']*p['height']-p['band'][0]
    _,_,lo,hi=p['area'];pad=max(1,round(unit*.08))
    _,labels,boxes,_=cv.connectedComponentsWithStats((y>202).astype('uint8'))
    parts=[]
    for i,(x,t,cw,ch,n) in enumerate(boxes[1:].tolist(),1):
        if not (lo*w<x and x+cw<hi*w and unit*.055<=cw<=unit*2.2 and unit*.08<=ch<=unit*1.65
                and n>unit*unit*.009 and abs(t+ch/2-mid)<unit*.69):continue
        if min(x,t,w-x-cw,h-t-ch)<pad:continue
        sl=np.s_[t-pad:t+ch+pad,x-pad:x+cw+pad]
        part=(labels[sl]==i).astype('uint8')
        ring=(cv.dilate(part,np.ones((pad*2+1,)*2,np.uint8))>part)
        if ring.any() and (y[sl][ring]<100).mean()>.51:parts.append((x,x+cw,i,ch))
    groups=[]
    for item in sorted(parts):
        x,end,i,ch=item
        if not groups or x-groups[-1][1]>unit*.91:groups.append([x,end,[item],ch])
        else:
            g=groups[-1];g[1]=max(g[1],end);g[2].append(item);g[3]=max(g[3],ch)
    m=np.zeros_like(y)
    if not groups:return m
    limit=min(w*.11,unit*1.65)
    # Trim asymmetric edge outliers (e.g. bright scene props adjacent to centered subtitles).
    def center_fit(items):
        cur=list(items)
        trimmed=False
        tight=min(limit,w*.045)
        while cur:
            L=min(it[0] for it in cur);R=max(it[1] for it in cur);mh=max(it[3] for it in cur)
            off=abs(L+R-w)
            if off<=(tight if trimmed else limit):
                return L,R,[it[2] for it in cur],mh
            if len(cur)<=1:
                return L,R,[it[2] for it in cur],mh
            drop_idx=max(range(len(cur)),key=lambda k:cur[k][1]) if (L+R)>w else min(range(len(cur)),key=lambda k:cur[k][0])
            cand=cur[:drop_idx]+cur[drop_idx+1:]
            cL=min(it[0] for it in cand);cR=max(it[1] for it in cand)
            if abs(cL+cR-w)>=off:
                return L,R,[it[2] for it in cur],mh
            cur=cand;trimmed=True
        return 0,0,[],0
    L,R,ids,mh=min((center_fit(g[2]) for g in groups),key=lambda g:abs(g[0]+g[1]-w))
    if not ids or abs(L+R-w)>limit or mh<unit*.40 or R-L<unit*.28:return m
    lut=np.zeros(len(boxes),np.uint8);lut[ids]=255
    core=lut[labels]
    eff_unit=max(unit,mh)
    radius=max(2,round(eff_unit*.235))
    m=cv.dilate(core,cv.getStructuringElement(cv.MORPH_ELLIPSE,(2*radius+1,)*2))
    # Absorb connected dark outline/drop-shadow pixels within a bounded collar to prevent LaMa stroke bleed.
    max_r=max(radius+4,round(eff_unit*.36))
    collar=cv.dilate(core,cv.getStructuringElement(cv.MORPH_ELLIPSE,(2*max_r+1,)*2))
    dark=((y<58)&(collar>0)).astype('uint8')
    if cv.countNonZero(dark):
        ncc,dlab=cv.connectedComponents(cv.bitwise_or((m>0).astype('uint8'),dark))
        seed_ids=np.unique(dlab[core>0])
        seed_ids=seed_ids[seed_ids>0]
        if len(seed_ids):
            dlut=np.zeros(ncc,np.uint8);dlut[seed_ids]=255
            halo=max(2,round(w/360))
            absorbed=cv.dilate(dlut[dlab],cv.getStructuringElement(cv.MORPH_ELLIPSE,(2*halo+1,)*2))
            m=cv.bitwise_or(m,cv.bitwise_and(absorbed,collar))
    drop=max(1,round(eff_unit*.11));m[drop:]=np.maximum(m[drop:],m[:-drop])
    return m

def glyph(y,p):
    m=extract(y,p)
    if cv.countNonZero(m):return m
    for scale in (.83,1.18,.72):
        alt=extract(y,{**p,'glyph_height':round(p['glyph_height']*scale)})
        if cv.countNonZero(alt):return expand(alt,max(1,round(p['glyph_height']*.035)))
    return m

def peak(src,out,m):
    w=src.shape[1];d=max(1,round(4*w/1080));s=max(8,round(28*w/1080))
    bright=(src>=206)&(out>=184)&(m>0)
    pair=((src<69)&(out<90)).astype('uint8')
    k=np.zeros((2*d+1,)*2,np.uint8)
    k[d,0]=k[d,-1]=k[0,d]=k[-1,d]=1
    cnt=cv.boxFilter((bright&(cv.dilate(pair,k)>0)).astype('float32'),-1,(s,s),normalize=False)
    return int(round(float(cnt.max())*(28/s)**2))

def planes(buf,w,h):
    n=w*h
    return (buf[:n].reshape(h,w),buf[n:n+n//4].reshape(h//2,w//2),buf[n+n//4:].reshape(h//2,w//2))

def blend(a,b,weight):
    if np.ndim(weight)==0:return cv.addWeighted(a,1-float(weight),b,float(weight),0)
    return np.clip(a+(b.astype('float32')-a)*weight+.5,0,255).astype('uint8')

def detect_clip(p,solo,job):
    """Frame geometry must agree. Check timestamps rather than silently shifting a mask."""
    def stamps(path):
        b=sp.check_output(['ffprobe','-v','error','-select_streams','v:0','-show_entries','frame=best_effort_timestamp_time','-of','csv=p=0',str(path)])
        return np.array([float(v.split(',')[0]) for v in b.decode().splitlines() if v.strip() and v[0] in '-0123456789'])
    x=stamps(solo);y=stamps(job)
    if not len(x) or len(x)!=len(y) or max(abs(x-y))>.49/float(Fraction(p['fps'])) or max(abs(x-x[0]-np.arange(len(x))/float(Fraction(p['fps']))))>.49/float(Fraction(p['fps'])):
        raise ValueError('源片与候选帧数或时间轴不一致，拒绝错帧贴回')
    return len(x)

def register(a,b,m,other):
    # Track only features that stay off both captions. Reject bad transforms and cuts.
    h,w=a.shape
    pts=cv.goodFeaturesToTrack(a,230,.006,max(4,w//145),mask=255-expand(m,max(5,w//80)))
    if pts is None or len(pts)<12:return None
    dest,good,err=cv.calcOpticalFlowPyrLK(a,b,pts,None,winSize=(21,21),maxLevel=3)
    x,y=np.rint(dest.reshape(-1,2)).astype(int).T
    ok=(good[:,0]>0)&(err[:,0]<26)&(x>=0)&(x<w)&(y>=0)&(y<h)
    ok&=expand(other,6)[np.clip(y,0,h-1),np.clip(x,0,w-1)]==0
    if ok.sum()<10:return None
    pts=pts[ok];dest=dest[ok]
    back,status,_=cv.calcOpticalFlowPyrLK(b,a,dest,None,winSize=(21,21),maxLevel=3)
    ok=(status.ravel()>0)&(np.linalg.norm(back-pts,axis=2).ravel()<2)
    if ok.sum()<9:return None
    u=pts[ok].reshape(-1,2);v=dest[ok].reshape(-1,2)
    central=abs(u[:,0]-w/2)<w*.30
    if central.sum()>14:u=u[central];v=v[central]
    t,inliers=cv.estimateAffinePartial2D(u,v,ransacReprojThreshold=max(2,w/360),maxIters=400)
    if t is None or inliers.sum()<8 or inliers.mean()<.30:return None
    if np.ptp(u[inliers.ravel()>0],axis=0)[0]<w*.09 or not .65<np.linalg.norm(t[0,:2])<1.5 or abs(t[0,1])>.36:return None
    return t

def warp(a,t):
    return cv.warpAffine(a,t,(a.shape[1],a.shape[0]),flags=cv.INTER_LINEAR|cv.WARP_INVERSE_MAP,borderMode=cv.BORDER_CONSTANT)

def fit(a,b):
    for item in (a,b):
        if 'des' not in item:
            k,v=cv.SIFT_create(nfeatures=460,contrastThreshold=.021).detectAndCompute(item['s'][0],255-expand(item['m'],7))
            item['des']=np.float32([p.pt for p in k]),v
    (x,v),(y,u)=a['des'],b['des']
    if min(len(x),len(y))<9:return
    matches=[p for p,q in cv.BFMatcher().knnMatch(v,u,k=2) if p.distance<.78*q.distance]
    if len(matches)<8:return
    l=np.float32([x[k.queryIdx] for k in matches]);r=np.float32([y[k.trainIdx] for k in matches])
    t,ok=cv.estimateAffinePartial2D(l,r,ransacReprojThreshold=3.1,maxIters=450)
    if t is None or ok.sum()<8 or not .55<np.linalg.norm(t[0,:2])<1.8 or abs(t[0,1])>.45:return
    if np.ptp(l[ok.ravel()>0],axis=0)[0]<.08*a['s'][0].shape[1]:return
    return t

def transfer(cur,mask,donors,base,margin):
    y=cur['s'][0];h,w=y.shape
    ctx=cv.subtract(expand(mask,margin),mask)
    context=cv.countNonZero(ctx);size=cv.countNonZero(mask)
    options=[]
    for d in donors:
        if cur.get('quick_match'):
            # Smart: bounded sparse tracking instead of extracting SIFT on the whole band.
            t=register(y,d['s'][0],mask,d['m'])
        else:
            t=fit(cur,d)
            if t is None and abs(cur['i']-d['i'])<=4:t=register(y,d['s'][0],mask,d['m'])
        if t is None:continue
        good=cv.threshold(warp(255-expand(d['m'],3),t),253,255,cv.THRESH_BINARY)[1]
        sel=cv.bitwise_and(ctx,good)
        if cv.countNonZero(sel)<context*.35:continue
        fraction=cv.countNonZero(cv.bitwise_and(good,mask))/max(1,size)
        if fraction<.13:continue
        donor=warp(d['s'][0],t)
        diff=cv.absdiff(donor,y)
        error=cv.mean(np.minimum(diff,60),mask=sel)[0]
        if error>21:continue
        cost=error+12*(1-fraction)+.13*abs(d['i']-cur['i'])
        options.append((cost,t,d,good))
    if not options:return base,None
    options.sort(key=lambda r:r[0])
    left=np.ones_like(y,dtype='float32');out=list(base);used=[]
    for score,t,d,good in options[:4]:
        if score>options[0][0]+11:break
        # Borrow only exposed pixels. Fill remaining holes with the next accepted reference.
        weight=np.minimum(cv.distanceTransform(good,cv.DIST_L2,3)/4,1)*left
        if cv.mean(weight,mask=mask)[0]<.025:continue
        used.append(d['i'])
        for k,img in enumerate(out):
            tr=t.copy()
            if k:tr[:,2]/=2
            out[k]=blend(img,warp(d['s'][k],tr),cv.resize(weight,img.shape[::-1],interpolation=cv.INTER_AREA))
        left-=weight
        if cv.mean(left,mask=mask)[0]<.03:break
    if not used:return base,None
    return out,dict(donors=used,coverage=round(1-cv.mean(left,mask=mask)[0],3),cost=round(options[0][0],2))
def interpolate(before,after,i):
    if before is None or after is None:return None
    t=(i-before['i'])/(after['i']-before['i'])
    y=before['b'][0];h,w=y.shape
    xy=np.stack(np.meshgrid(np.arange(w,dtype='float32'),np.arange(h,dtype='float32')),axis=2)
    def shift(a,b,k):
        flow=cv.DISOpticalFlow_create(cv.DISOPTICAL_FLOW_PRESET_MEDIUM).calc(a['b'][0],b['b'][0],None)
        return [cv.remap(z,cv.resize(xy-flow*k,z.shape[::-1])/(2 if n else 1),None,cv.INTER_LINEAR,borderMode=cv.BORDER_REPLICATE) for n,z in enumerate(a['b'])]
    return [blend(x,y,t) for x,y in zip(shift(before,after,t),shift(after,before,1-t))]

def lock(cur,neighbors):
    m=cur['m'];y=cur['s'][0]
    same=[]
    for d in neighbors:
        if abs(d['i']-cur['i'])>2:continue
        union=cv.bitwise_or(d['m'],m)
        area=cv.countNonZero(union)
        if not area:continue
        changed=cv.bitwise_and(cv.absdiff(y,d['s'][0]),union)
        if cv.countNonZero(cv.threshold(changed,125,255,cv.THRESH_BINARY)[1])<.105*area:same.append(d['m'])
    if len(same)>=2:
        vote=np.sum([m,*same],axis=0,dtype=np.uint16)
        return np.where(vote>=255*((len(same)+2)//2),255,0).astype('uint8')
    return m

def route(cur,window,p,mode):
    near=[d for d in window if d['scene']==cur['scene'] and d['i']!=cur['i']]
    i=cur['i'];y=cur['s'][0];base=cur['b'];m=cur['m'] if cur.get('locked') else lock(cur,near)
    n=cv.countNonZero(m);w=p['width']
    meta={'frame':i,'area':n,'scene':cur['scene'],'route':'masked','flags':[]}
    if not n or n>.065*w*p['height'] or not p['supported']:
        meta['route']='preserve'
        meta['flags'].append('no_mask' if not n else 'unsafe_mask')
        return cur['s'],np.zeros_like(m),meta
    ini=cur['peak'] if np.array_equal(m,cur['m']) else peak(y,base[0],m);meta['initial_peak']=ini
    if ini>=80:
        clean=[d for d in near if cv.countNonZero(d['m']) and d['peak']<60]
        bef=max((d for d in clean if d['i']<i),key=lambda d:d['i'],default=None)
        aft=min((d for d in clean if d['i']>i),key=lambda d:d['i'],default=None)
        fix=interpolate(bef,aft,i)
        if fix is not None and peak(y,fix[0],m)<ini:
            base=fix;meta.update(route='flow',references=[bef['i'],aft['i']])
        else:meta['flags'].append('retry_failed')
    ring=cv.subtract(expand(m,max(4,w//60)),m)
    edges=cv.Canny(y,60,140)
    detail=cv.mean(edges,mask=ring)[0]
    direct=cur.get('locked',False)
    risk=ini>=80 or detail>(11 if direct else 6) or n>w*p['height']*(.017 if direct else .011)
    if mode!='fast' and (mode=='quality' or risk):
        offsets=[-3,3,-6,6,-9,9] if mode=='smart' else [-3,3,-6,6,-10,10,-14,14]
        donors=[d for d in near if d['i']-i in offsets and d['peak']<80 and cv.countNonZero(d['m'])]
        if direct and mode=='smart':
            cur['quick_match']=True
            # Prefer references revealing the current glyphs; bound expensive SIFT work.
            donors.sort(key=lambda d:cv.countNonZero(cv.bitwise_and(d['m'],m)))
            donors=[d for d in donors[:2] if cv.countNonZero(cv.bitwise_and(d['m'],m))<.94*n or abs(i-d['i'])<=3]
        fix,record=transfer(cur,m,donors,base,max(9,w//35))
        weak=bool(record and record['coverage']<.68 and record['cost']>13)
        if record and peak(y,fix[0],m)<80 and not (direct and ini<80 and weak):
            base=fix;meta.update(route='registered',alignment=record)
    if detail>12 and cv.mean(cv.Canny(base[0],60,140),mask=m)[0]<.23*detail:
        meta['flags'].append('detail_loss')
    meta['outside_candidate']=cv.countNonZero(cv.bitwise_and(cv.threshold(cv.absdiff(y,cur['b'][0]),40,255,cv.THRESH_BINARY)[1],255-expand(m,max(3,w//80))))
    if meta['outside_candidate']>max(.38*n,.0025*w*p['height']) and meta.get('alignment',{}).get('coverage',0)<.88:
        meta['flags'].append('complex_overlap')
    if 'alignment' in meta and meta['alignment']['coverage']<.68 and meta['alignment']['cost']>13:
        meta['flags'].append('weak_alignment')
    return base,m,meta

def compose(src,raw,out,p,mode,masks):
    w,h=p['width'],p['height'];y0,y1=p['band'];z=y1-y0
    crop=f'crop={w}:{z}:0:{y0}'
    radius={'fast':3,'smart':9,'quality':14}[mode]
    options=[]
    if p['space'] in ('bt709','bt470bg','smpte170m'):options=['-colorspace',p['space']]
    args=['-f','rawvideo','-pix_fmt','yuv420p','-s',f'{w}x{h}','-r',p['fps'],'-i','-','-i',raw,'-map','0:v:0','-map','1:a:0','-c:a','copy','-c:v','libx264','-threads','4','-preset','veryfast','-crf','15',*options,'-movflags','+faststart','-y',out]
    buf={};rows=[];prev=None;scene=0
    with reader(src) as a,reader(raw,crop) as b,pipe(args,True) as dst:
        for j in range(p['frames']+radius):
            if j<p['frames']:
                frame=np.frombuffer(a.read(w*h*3//2),np.uint8).copy()
                source=[v[y0//k:y1//k].copy() for v,k in zip(planes(frame,w,h),(1,2,2))]
                cand=planes(np.frombuffer(b.read(w*z*3//2),np.uint8),w,z)
                m=glyph(source[0],p) if p['supported'] else np.zeros_like(source[0])
                thumb=cv.resize(frame[:w*h].reshape(h,w),(72,96),interpolation=cv.INTER_AREA)
                if prev is not None and (cv.absdiff(prev,thumb).mean()>29 or cv.absdiff(source[0][::4,::4],buf[j-1]['s'][0][::4,::4]).mean()>47):scene+=1
                prev=thumb
                buf[j]=dict(i=j,frame=frame,s=source,b=cand,m=m,scene=scene,peak=peak(source[0],cand[0],m))
            i=j-radius
            if i<0:continue
            cur=buf[i];patch,m,info=route(cur,buf.values(),p,mode)
            feather=max(1,round(w/540));k=6*feather+1
            alpha=np.maximum(m,cv.GaussianBlur(m,(k,k),feather)).astype('float32')/255
            full=cur.pop('frame')
            for index,(v,s,f) in enumerate(zip(planes(full,w,h),cur['s'],patch)):
                div=2 if index else 1
                u=v[y0//div:y1//div]
                weight=cv.resize(alpha,s.shape[::-1],interpolation=cv.INTER_AREA) if index else alpha
                u[:]=blend(s,f,weight)
                if np.any((weight==0)&(u!=s)):raise ValueError('outside-mask modification')
            dst.write(full.tobytes())
            masks.write(np.packbits(m).tobytes())
            rows.append(info);buf.pop(i-radius,None)
            if i%300==0:print('DyClean',i,'/',p['frames'],flush=True)
        if a.read(1) or b.read(1):raise ValueError('Unexpected extra frames')
    return rows

def audit(src,out,p,rows,masks):
    w=p['width'];y0,y1=p['band'];z=y1-y0
    crop=f'crop={w}:{z}:0:{y0}'
    masks.seek(0)
    prev=None
    with reader(src,crop) as a,reader(out,crop) as b:
        for row in rows:
            def get(f):return np.frombuffer(f.read(w*z*3//2),np.uint8,count=w*z).reshape(z,w)
            y=get(a);o=get(b)
            m=np.unpackbits(np.frombuffer(masks.read((w*z+7)//8),np.uint8),count=w*z).reshape(z,w)*255
            diff=cv.absdiff(y,o)
            # Do not let a blank/partial detector mask hide a residual.
            check=m.copy()
            mid=round(p['center']*p['height'])-y0
            spread=round(p['glyph_height']*.66)
            check[max(0,mid-spread):mid+spread,int(.25*w):int(.75*w)]=255
            # All points contributing to the mask score are also in the band.
            row['band_peak']=peak(y,o,check)
            row['peak']=peak(y,o,m) if row['band_peak'] and cv.countNonZero(m) else 0
            if row['band_peak']>=80 and row['peak']<80:row['flags'].append('outside_edge')
            safe=255-expand(m,max(5,w//90))
            row['outer_mae']=round(cv.mean(diff,mask=safe)[0],3)
            if row['peak']>=80:row['flags'].append('residual')
            if row['outer_mae']>9:row['flags'].append('outer_change')
            if prev is not None and row['scene']==prev[0] and row['area']:
                _,yp,op,mp=prev
                if cv.countNonZero(cv.absdiff(m,mp))<.10*row['area']:
                    # Only screen stationary contexts. Never equate changes due to motion with a failed frame.
                    ctx=cv.subtract(expand(m,max(8,w//35)),m)
                    motion=cv.mean(cv.absdiff(y,yp),mask=ctx)[0]
                    jump=cv.mean(cv.absdiff(o,op),mask=m)[0]
                    if motion<4.5 and jump>max(16,4*motion):row['flags'].append('static_jump')
            prev=(row['scene'],y,o,m)
        if a.read(1) or b.read(1):raise ValueError('output length changed')
    return rows

def process(src,raw,out,quality,mode='smart',area=None,prof=None):
    src,raw,out,quality=map(Path,(src,raw,out,quality))
    if out.exists() or quality.exists():raise FileExistsError('Choose a fresh run directory')
    p=prof or profile(src,area)
    r=probe(raw)
    if (r['width'],r['height'],Fraction(r['fps']))!=(p['width'],p['height'],Fraction(p['fps'])) or not r['audio']:
        raise ValueError('候选分辨率、帧率或音轨不符合要求')
    p['frames']=detect_clip(p,src,raw)
    print('DyClean profile',p,flush=True)
    with tempfile.TemporaryFile() as masks:
        rows=compose(src,raw,out,p,mode,masks)
        audit(src,out,p,rows,masks)
    if probe(out)['frames']!=p['frames']:raise ValueError('输出帧数不符')
    return summarize(p,rows,mode,quality)

def summarize(p,rows,mode,quality,**metrics):
    counts=collections.Counter(flag for row in rows for flag in row['flags'])
    issues=[r['frame'] for r in rows if r['flags']]
    q=dict(version=VERSION,mode=mode,status='NEEDS_REVIEW' if issues or not p['supported'] else 'AUTO_CHECKED',
           subtitle_profile=p,frames=len(rows),flag_counts=dict(counts),review_frames=issues,
           routes=dict(collections.Counter(r['route'] for r in rows)),outside_before_encode=0,
           residual_before=[r['frame'] for r in rows if r.get('initial_peak',0)>=80],
           residual_after=[r['frame'] for r in rows if r['peak']>=80],peak_threshold=80,repair_log=rows)
    q.update(metrics)
    quality.write_text(json.dumps(q,ensure_ascii=False,default=lambda n:n.item()),encoding='utf8')
    print('DyClean',q['status'],counts,flush=True)
    return q
