"""DyClean desktop review and compact delivery; no OpenCV needed for Colab downloads."""
from pathlib import Path
import base64, html, json, os, shutil, subprocess as sp, tempfile, uuid
from fractions import Fraction
import studio

LABELS={'no_mask':'未确认字形，保留原画','unsafe_mask':'遮罩越界，保留原画','retry_failed':'缺可靠参考帧','residual':'疑似残字','static_jump':'局部跳变','detail_loss':'疑似涂抹或细节丢失','outer_change':'遮罩外变化','complex_overlap':'候选疑似误擦，已保护遮罩外原画','weak_alignment':'跨帧参考覆盖不足','outside_edge':'字形外高反差边缘，需辨别场景文字'}
def esc(x):return html.escape(str(x))
def intervals(ids,gap=0):
    out=[]
    for i in sorted(set(ids)):
        if out and i<=out[-1][1]+1+gap:out[-1][1]=i
        else:out.append([i,i])
    return out

def evidence(src,video,job,q):
    fps=float(Fraction(q['subtitle_profile']['fps']))
    rows=q['repair_log'];ranges=intervals(q['review_frames'],round(.12*fps))
    priority=['residual','retry_failed','no_mask','unsafe_mask','static_jump','weak_alignment','complex_overlap','detail_loss','outer_change','outside_edge']
    events=sorted(ranges,key=lambda ab:min((priority.index(f) for r in rows[ab[0]:ab[1]+1] for f in r['flags'] if f in priority),default=9))
    picks=[]
    for a,b in events:
        k=min((i for i in range(a,b+1) if rows[i]['flags']),key=lambda i:(min((priority.index(t) for t in rows[i]['flags'] if t in priority),default=9),-rows[i]['peak']))
        if all(abs(k-j)>.45*fps for j in picks):picks.append(k)
        if len(picks)==6:break
    pics=[]
    y0,y1=q['subtitle_profile']['band'];h=q['subtitle_profile']['height'];w=q['subtitle_profile']['width']
    c=min(h//2*2,max(y1-y0,round(.32*w)//2*2))
    top=max(0,min(h-c,((y0+y1-c)//4)*2))
    filt=f'crop=iw:{c}:0:{top},scale=640:-2,setsar=1'
    filtergraph=f'[0:v]{filt}[a];[1:v]{filt}[b];[a][b]vstack=shortest=1'
    def inputs(t):
        return ['ffmpeg','-nostdin','-v','error','-ss',str(t),'-i',str(src),'-ss',str(t),'-i',str(video),'-filter_complex',filtergraph,'-an']
    with tempfile.TemporaryDirectory(dir=job) as tmp:
        parts=[]
        def render_one(i):
            count=max(1,min(round(1.4*fps),round(len(rows)*.6)))
            first=max(0,min(i-round(count*.45),len(rows)-count))
            start=max(0,(first-.1)/fps)
            part=f'p{i}.mp4'
            args=inputs(start)
            graph=filtergraph+f',split=2[clip][still];[still]select=eq(n\\,{i-first})[jpg]'
            args[args.index('-filter_complex')+1]=graph
            args[1:1]=['-filter_complex_threads','1']
            for pos in reversed([k for k,v in enumerate(args) if v=='-ss']):
                args[pos:pos]=['-threads','2']
            jpg=sp.check_output(args+['-map','[clip]','-frames:v',str(count),'-c:v','libx264','-threads','2','-pix_fmt','yuv420p','-preset','veryfast','-crf','17',str(Path(tmp)/part),
                '-map','[jpg]','-frames:v','1','-c:v','mjpeg','-threads','1','-q:v','3','-f','image2pipe','-'])
            if not jpg:raise ValueError('异常帧截图为空')
            return 'file '+part,f'<figure><figcaption>F{i} · {i/fps:.3f} s　上原片 / 下修复</figcaption><img src="data:image/jpeg;base64,{base64.b64encode(jpg).decode()}"></figure>'
        from concurrent.futures import ThreadPoolExecutor
        with ThreadPoolExecutor(max_workers=2) as pool:
            for part,pic in pool.map(render_one,sorted(picks)):
                parts.append(part);pics.append(pic)
        if parts:
            (Path(tmp)/'clips.txt').write_text('\n'.join(parts),encoding='ascii')
            sp.run(['ffmpeg','-v','error','-nostdin','-f','concat','-i','clips.txt','-c','copy','-movflags','+faststart','review.mp4'],cwd=tmp,check=True)
            os.replace(Path(tmp)/'review.mp4',job/'异常片段对比.mp4')
    return pics,ranges

def report(job,src,video):
    path=job/'quality.json';q=studio.read(path)
    if q['frames']!=len(q['repair_log']):raise ValueError('质检帧数不匹配')
    q.update(source_sha256=studio.sha(src),output_sha256=studio.sha(video))
    profile=q['subtitle_profile']; fps=float(Fraction(profile['fps']))
    pics,ranges=evidence(src,video,job,q)
    q['review_intervals']=ranges
    studio.write(path,q)
    counts='　'.join(f'{esc(LABELS.get(k,k))} {n}' for k,n in q['flag_counts'].items())
    table=[]
    for a,b in ranges:
        flags=sorted({f for r in q['repair_log'][a:b+1] for f in r['flags']})
        table.append(f'<tr><td>{a/fps:.3f} – {(b+1)/fps:.3f}</td><td>F{a}–{b}</td><td>{esc("、".join(LABELS.get(f,f) for f in flags))}</td></tr>')
    tag='需要复核' if q['status']=='NEEDS_REVIEW' else '自动检测未报警'
    perf=''
    if q.get('engine')=='direct':
        m=q['metrics']
        perf=(f"<p>DyClean 2.0 · 直接局部修复　模型输入像素 / 全帧像素 {m['model_pixels']/max(1,m['full_pixels']):.1%} · "
              f"{m['inferred']} 帧 / {m['batches']} 组。像素占比不等于耗时比例。<br>"
              + '　'.join(f"{label} {float(m[key]):.1f}s" for key,label in [('prep_s','准备'),('separation_s','分离'),('asr_s','转写'),('compose_s','修复与编码'),('audit_s','逐帧质检'),('total_s','云端处理')] if key in m)
              + '（并行阶段不累加）</p>')
    clip='<a href="异常片段对比.mp4">播放异常片段节选（上原片，下修复）</a>' if pics else ''
    body=f"""<!doctype html><html lang="zh-CN"><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>DyClean · 去字幕质检</title><style>body{{max-width:1000px;margin:auto;padding:4%;font:16px/1.75 system-ui;background:#f3f4ef;color:#183d3c}}header{{background:#163837;color:white;padding:18px 26px;border-radius:16px}}h1{{margin:6px 0}}a{{color:#036860}}main{{display:grid;grid-template-columns:repeat(auto-fit,minmax(min(370px,100%),1fr));gap:16px}}figure{{margin:0}}img{{width:100%}}td,th{{padding:8px;text-align:left;border-bottom:1px solid #cad4cc}}table{{width:100%}}</style>
<header>DY CLEAN　{esc(q['version'])}　/　{esc(q['mode'])}<h1>{tag}</h1>{esc(src.name)} · {q['frames']} 帧 · {fps:.3f} fps<br>待查 {len(q['review_frames'])} 帧 / {len(ranges)} 段　·　字形内疑似残字 {len(q['residual_before'])} → {len(q['residual_after'])} 帧</header>
{perf}<p>样式 {esc(profile['style'])} · 抽样 {profile['samples']} 帧 · 字幕带 Y {profile['band']} · 检出率 {profile['detection_rate']:.1%}</p>
<p>{counts}　<a href="quality.json">完整逐帧记录</a>。相隔约 0.12 秒以内的报警合并展示，待查帧数仅统计实际报警帧。</p>
<p>以原片为底，仅在字形与羽化带内合成。残字为字形边缘匹配筛查，不是文字识别；细节和静态跳变为复核提示，不能证明人物、动态纹理完整。未确认样式时保留原片画面，需人工确认。</p>
{clip}<main>{''.join(pics)}</main><h2>全部报警时间（帧号从 0 起）</h2><table><tr><th>秒</th><th>帧</th><th>提示</th></tr>{''.join(table)}</table></html>"""
    (job/'report.html').write_text(body,encoding='utf8')
    return q

def link(source,dest):
    if dest.exists():raise FileExistsError(dest)
    try:os.link(source,dest)
    except OSError:
        shutil.copyfile(source,dest)
        if studio.sha(source)!=studio.sha(dest):raise IOError('复制校验失败')

def compact(project,run,video,wav,srt,script,qa,accepted=False):
    root=studio.ROOT/'exports'/project
    root.mkdir(parents=True,exist_ok=True)
    final=root/run.name
    if final.exists():raise FileExistsError(final)
    stage=Path(tempfile.mkdtemp(dir=root,prefix='.building-'))
    try:
        for source,name in [(video,'01_干净底片.mp4'),(wav,'02_中文配音.wav'),(run/'final.mp4','03_最终成片.mp4'),(srt,'04_中文字幕.srt')]:
            link(source,stage/name)
        lines=['# 中文解说稿','']
        for s in script:lines.extend([f"**{s['start']:.2f}–{s['end']:.2f} 秒**　{s['text']}",''])
        (stage/'05_中文解说稿.md').write_text('\n'.join(lines),encoding='utf8')
        qdir=stage/'质检报告';qdir.mkdir()
        if qa:
            for n in ['report.html','异常片段对比.mp4']:
                if (qa/n).is_file():link(qa/n,qdir/n)
            q=studio.read(qa/'quality.json')
        else:
            q={'status':'UNCHECKED','mode':'legacy'}
            (qdir/'report.html').write_text('<meta charset=utf-8><h1>历史底片：未执行 DyClean 视觉质检</h1>',encoding='utf8')
        q.update(accepted_review=bool(accepted),render=studio.read(run/'quality.json'))
        studio.write(qdir/'quality.json',q)
        stage.rename(final)
    except BaseException:
        shutil.rmtree(stage,ignore_errors=True)
        raise
    return final
