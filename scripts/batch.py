"""Serial batch pipeline with single-session Colab T4 reuse and per-item checkpoints."""
import datetime
import hashlib
import json
import os
import re
import shutil
import subprocess as sp
import time
import uuid
from fractions import Fraction
from pathlib import Path

import studio
from cloud import fast_build


LONG_THRESHOLD_S = 180.0
SINGLE_ONLY_S = 360.0
CLEAN_SESSION_OVERHEAD_MIN = 1.0
DUB_COLD_START_MIN = 6.5
DUB_SEC_PER_SEGMENT = 10.2
VOICE_EXTS = (".wav", ".m4a", ".flac", ".mp3")


def batches_root():
    root = studio.ROOT / "batches"
    root.mkdir(parents=True, exist_ok=True)
    return root


def load_defaults():
    path = studio.ROOT / "batch-defaults.json"
    if not path.is_file():
        return {}
    data = studio.read(path)
    return data if isinstance(data, dict) else {}


def estimate_clean_minutes(duration_s):
    return round(2.0 + (max(0.0, float(duration_s)) / 60.0) * 8.5, 1)


def estimate_dub_item_minutes(seg_count):
    return round(max(1, int(seg_count)) * DUB_SEC_PER_SEGMENT / 60.0, 1)


def plan_clean_sessions(items, budget_min=60, max_per_session=5):
    """Slice videos into T4 sessions: >3m capped at 2 items, >6m isolated, <=3m by budget & max 5."""
    budget = max(15.0, float(budget_min))
    chunks = []
    cur = []
    cur_est = CLEAN_SESSION_OVERHEAD_MIN
    cur_has_long = False
    for it in items:
        dur = float(it.get("duration") or 0.0)
        est = estimate_clean_minutes(dur)
        is_single = dur > SINGLE_ONLY_S
        is_long = dur > LONG_THRESHOLD_S
        if cur:
            next_has_long = cur_has_long or is_long
            cap = 1 if (is_single or any(float(x.get("duration") or 0.0) > SINGLE_ONLY_S for x in cur)) else (2 if next_has_long else max_per_session)
            if len(cur) >= cap or (cur_est + est > budget):
                chunks.append(dict(items=cur, est_minutes=round(cur_est, 1), has_long=cur_has_long))
                cur = []
                cur_est = CLEAN_SESSION_OVERHEAD_MIN
                cur_has_long = False
        cur.append(it)
        cur_est += est
        cur_has_long = cur_has_long or is_long
        if is_single:
            chunks.append(dict(items=cur, est_minutes=round(cur_est, 1), has_long=True))
            cur = []
            cur_est = CLEAN_SESSION_OVERHEAD_MIN
            cur_has_long = False
    if cur:
        chunks.append(dict(items=cur, est_minutes=round(cur_est, 1), has_long=cur_has_long))
    return chunks


def plan_dub_sessions(items, budget_min=60, max_per_session=5):
    budget = max(15.0, float(budget_min))
    chunks = []
    cur = []
    cur_est = DUB_COLD_START_MIN
    for it in items:
        est = estimate_dub_item_minutes(it["seg_count"])
        if cur and (len(cur) >= max_per_session or cur_est + est > budget):
            chunks.append(dict(items=cur, est_minutes=round(cur_est, 1)))
            cur = []
            cur_est = DUB_COLD_START_MIN
        cur.append(it)
        cur_est += est
    if cur:
        chunks.append(dict(items=cur, est_minutes=round(cur_est, 1)))
    return chunks


def preflight_video(path):
    """Offline ffprobe guard matching DyClean 2.0 requirements before spending any GPU."""
    import dy
    p = Path(path).resolve()
    if not p.is_file():
        return False, "文件不存在", {}
    if p.suffix.lower() not in dy.VIDEO_EXTS:
        return False, f"不支持的视频格式: {p.suffix}", {}
    try:
        raw = sp.check_output(
            ["ffprobe", "-v", "error", "-show_streams", "-show_format", "-of", "json", str(p)],
            stderr=sp.PIPE,
            timeout=60,
        )
        data = json.loads(raw)
        streams = data.get("streams", [])
        v = next((s for s in streams if s.get("codec_type") == "video" and not s.get("disposition", {}).get("attached_pic")), None)
        if not v:
            return False, "未找到视频轨", {}
        fps = Fraction(v["avg_frame_rate"])
        r_fps = Fraction(v["r_frame_rate"])
        if fps <= 0 or abs(float(fps - r_fps)) > 0.01:
            return False, "VFR 或未知帧率：请先转为恒定帧率 (CFR)", {}
        if any(s.get("rotation", 0) for s in v.get("side_data_list", [])):
            return False, "包含旋转标记：请先烘焙旋转到像素", {}
        if v.get("color_transfer") in ("smpte2084", "arib-std-b67") or v.get("color_range") == "pc":
            return False, "HDR 或 full-range：请先转为 SDR limited range", {}
        if int(v["width"]) % 2 or int(v["height"]) % 2:
            return False, f"需要偶数宽高（当前 {v['width']}x{v['height']}）", {}
        if not any(s.get("codec_type") == "audio" for s in streams):
            return False, "缺少音轨", {}
        dur = round(float(data["format"]["duration"]), 3)
        if dur <= 0:
            return False, "视频时长无效", {}
        return True, "", dict(width=v["width"], height=v["height"], fps=str(fps), duration=dur)
    except Exception as exc:
        return False, f"预检失败: {exc}", {}


def load_batch(batch_id):
    if not batch_id or not re.fullmatch(r"batch_[0-9]{8}_[0-9a-f]{6}", batch_id):
        raise ValueError("无效的批次 ID（示例：batch_20261221_abcdef）")
    bdir = batches_root() / batch_id
    bfile = bdir / "batch.json"
    if not bfile.is_file():
        raise ValueError(f"批次不存在: {batch_id}")
    return bdir, bfile, studio.read(bfile)


def save_batch(bfile, data):
    data["updated"] = datetime.datetime.now().isoformat()
    studio.write(bfile, data)


def project_state(pid):
    d = studio.W / pid
    p = studio.read(d / "project.json")
    sfile = d / "skill-state.json"
    st = studio.read(sfile) if sfile.is_file() else {}
    return d, p, sfile, st


def resolve_voice(item, batch, cli_voice=None):
    defaults = load_defaults()
    cand = cli_voice or item.get("voice") or batch.get("default_voice") or defaults.get("voice")
    if not cand:
        return None
    vp = Path(cand).expanduser().resolve()
    if not vp.is_file() or vp.suffix.lower() not in VOICE_EXTS:
        raise ValueError(f"无效的参考音色: {cand}")
    return vp


def clean_checkpoint_ready(pid, mode, asr_model, stems):
    d, p, _, st = project_state(pid)
    old = st.get("clean")
    if not old:
        return False
    src_sha = studio.sha(d / p["source"])
    if (
        old.get("pipeline") != "direct"
        or old.get("mode") != mode
        or old.get("source_sha256") != src_sha
        or old.get("direct_sha256") != fast_build.fingerprint()
        or old.get("search_area") != p["settings"]["vsr"].get("area_ratios", [])
        or old.get("asr_model") != asr_model
        or bool(old.get("stems")) != bool(stems)
        or old.get("missing")
    ):
        return False
    if asr_model and not old.get("asr_ok"):
        return False
    folder = d / old["path"]
    if not (folder / "dyresult.mp4").is_file() or not (folder / "quality.json").is_file() or not (folder / "report.html").is_file():
        return False
    if old.get("quality_sha256") and studio.sha(folder / "quality.json") != old["quality_sha256"]:
        return False
    return True


def write_notebook(path, cells):
    for i, c in enumerate(cells, 1):
        c["id"] = f"dy-batch-{i}"
    studio.write(path, dict(nbformat=4, nbformat_minor=5, metadata={}, cells=cells))


def build_clean_bootstrap_cell(dy, asr_model, cache=False):
    guard, direct, job = fast_build.modules()
    for data in (guard, direct, job):
        compile(data, "dyclean", "exec")
    code = f"""import json, types
from pathlib import Path
_dc=types.ModuleType('dy_guard')
exec(compile({guard!r},'dyclean.py','exec'),vars(_dc))
_direct=types.ModuleType('dy_direct_remote')
_direct.dc=_dc
exec(compile({direct!r},'direct.py','exec'),vars(_direct))
_dyjob=types.ModuleType('dy_job')
exec(compile({job!r},'fast_job.py','exec'),vars(_dyjob))
_dyboot=_dyjob.bootstrap({asr_model!r},{bool(cache)!r})
Path('/content/dy_boot.json').write_text(json.dumps(_dyboot),encoding='utf8')
print('DyStudio batch bootstrap OK:', _dyboot, flush=True)
"""
    return dy.cell(code)


def build_clean_item_cells(dy, remote_name, file_size, source_sha, area, mode, asr_model, outputs):
    remote_path = "/content/" + remote_name
    guard, direct, job = fast_build.modules()
    c_reasm = dy.reassembly_cell(remote_name, file_size, source_sha)
    # Self-contained per-item cell: runs bootstrap once (cached via /content/dy_boot.json) and works even if kernel resets.
    c_run = dy.cell(
        f"""import json, types
from pathlib import Path
if '_dyjob' not in globals():
    _dc=types.ModuleType('dy_guard')
    exec(compile({guard!r},'dyclean.py','exec'),vars(_dc))
    _direct=types.ModuleType('dy_direct_remote')
    _direct.dc=_dc
    exec(compile({direct!r},'direct.py','exec'),vars(_direct))
    _dyjob=types.ModuleType('dy_job')
    exec(compile({job!r},'fast_job.py','exec'),vars(_dyjob))
_boot_path=Path('/content/dy_boot.json')
if _boot_path.is_file():
    _boot=json.loads(_boot_path.read_text(encoding='utf8'))
else:
    _boot=_dyjob.bootstrap({asr_model!r},False)
    _boot_path.write_text(json.dumps(_boot),encoding='utf8')
    print('DyStudio batch bootstrap OK:', _boot, flush=True)
_dyjob.process_one(_dc,_direct,{remote_path!r},{area!r},{mode!r},{asr_model!r},False,_boot)
"""
    )
    c_hash = dy.cell(
        "import hashlib,json\nfiles="
        + repr(outputs)
        + "\nhashes={}\nfor name in files:\n"
        + "    with open('/content/'+name,'rb') as f: hashes[name]=hashlib.file_digest(f,'sha256').hexdigest()\n"
        + "parts=[]\nwith open('/content/dyresult.mp4','rb') as stream:\n"
        + "    while block:=stream.read(16*1024*1024):\n"
        + "        with open('/content/part%04d.bin'%len(parts),'wb') as out: out.write(block)\n"
        + "        parts.append(hashlib.sha256(block).hexdigest())\n"
        + "hashes['video_parts']=parts\nwith open('/content/checks.json','w') as f:json.dump(hashes,f)\n"
    )
    c_run["source"] = fast_build.with_progress("".join(c_run["source"]), 1).splitlines(True)
    return [c_reasm, c_run, c_hash]


def build_clean_cleanup_cell(dy):
    return dy.cell(
        """from pathlib import Path
base=Path('/content')
for pat in ('dyinput*','in*.bin','part*.bin'):
    for f in base.glob(pat): f.unlink(missing_ok=True)
for name in ('pieces.json','dy-visual.mp4','dyresult.mp4','background.wav','english.wav','transcript.json','asr_error.txt','checks.json','quality.json'):
    (base/name).unlink(missing_ok=True)
"""
    )


def build_multi_dub_runner():
    return r"""import json, os, shutil, subprocess, sys, time, zipfile
import torch

REPO_DIR = sys.argv[1]
CKPT_DIR = sys.argv[2]
JOBS_JSON = sys.argv[3]
RESULT_JSON = sys.argv[4]

with open(JOBS_JSON, 'r', encoding='utf-8') as f:
    jobs = json.load(f)

sys.path.insert(0, REPO_DIR)
from indextts.infer_v2_5 import IndexTTS2

use_bf16 = False
if torch.cuda.is_available():
    major, minor = torch.cuda.get_device_capability(0)
    use_bf16 = (major >= 8)
    print(f'GPU: {torch.cuda.get_device_name(0)} (cc {major}.{minor}) -> use_bf16={use_bf16}', flush=True)

any_emo = any(bool(j.get('use_emo', True)) for j in jobs)
t_load = time.time()
tts = IndexTTS2(
    cfg_path=os.path.join(CKPT_DIR, 'config.yaml'),
    model_dir=CKPT_DIR,
    use_bf16=use_bf16,
    use_cuda_kernel=False,
    use_torch_compile=False,
    use_qwen_emo=any_emo,
)
load_s = round(time.time() - t_load, 1)
print(f'模型加载完成 ({load_s}s) | jobs={len(jobs)} | use_qwen_emo={any_emo}', flush=True)

def wav_duration(path):
    out = subprocess.check_output([
        'ffprobe', '-v', 'error', '-show_entries', 'format=duration',
        '-of', 'default=noprint_wrappers=1:nokey=1', path
    ], text=True).strip()
    return float(out)

def fmt_srt_time(sec):
    ms = int(round(max(0.0, sec) * 1000))
    h, ms = divmod(ms, 3600000)
    m, ms = divmod(ms, 60000)
    s, ms = divmod(ms, 1000)
    return f'{h:02d}:{m:02d}:{s:02d},{ms:03d}'

def sha256_file(path):
    import hashlib
    with open(path, 'rb') as f:
        return hashlib.file_digest(f, 'sha256').hexdigest()

ref_cache = {}
results = {'load_s': load_s, 'items': {}}

def save_results():
    tmp = RESULT_JSON + '.tmp'
    with open(tmp, 'w', encoding='utf-8') as f:
        json.dump(results, f, ensure_ascii=False, indent=2)
    os.replace(tmp, RESULT_JSON)

save_results()

for idx_job, job in enumerate(jobs, 1):
    pid = job['id']
    t_job = time.time()
    out_dir = f'/content/dub_out_{pid}'
    try:
        shutil.rmtree(out_dir, ignore_errors=True)
        seg_dir = os.path.join(out_dir, 'segments')
        os.makedirs(seg_dir, exist_ok=True)

        vhash = job['voice_hash']
        if vhash not in ref_cache:
            clean_ref = f'/content/dub_work/ref_{vhash[:12]}.wav'
            subprocess.run([
                'ffmpeg', '-y', '-v', 'warning', '-i', job['ref_remote'],
                '-ac', '1', '-ar', '24000', '-acodec', 'pcm_s16le', clean_ref
            ], check=True)
            ref_cache[vhash] = clean_ref
        ref_wav = ref_cache[vhash]

        with open(job['script_remote'], 'r', encoding='utf-8') as f:
            segments = json.load(f)

        duration_factor = float(job['rate'])
        use_emo = bool(job.get('use_emo', True))
        aligned_items = []
        print(f'\n=== [{idx_job}/{len(jobs)}] 开始配音 {pid} ({len(segments)} 段, rate={duration_factor}) ===', flush=True)

        for i, seg in enumerate(segments, 1):
            raw_wav = os.path.join(seg_dir, f'seg_{i:02d}_raw.wav')
            trim_wav = os.path.join(seg_dir, f'seg_{i:02d}_trim.wav')
            fit_wav = os.path.join(seg_dir, f'seg_{i:02d}.wav')
            text = seg['text'].strip()
            emo = (seg.get('emo') or '').strip() if use_emo else ''
            emo_alpha = float(seg.get('emo_alpha', 0.5)) if emo else 0.0

            print(f'[{pid} {i}/{len(segments)}] {text[:28]}... (emo={emo or "默认"})', flush=True)
            tts.infer(
                spk_audio_prompt=ref_wav,
                text=text,
                output_path=raw_wav,
                lang='ZH',
                duration_factor=duration_factor,
                use_emo_text=bool(emo),
                emo_text=emo if emo else None,
                emo_alpha=emo_alpha,
                interval_silence=120,
                text_normalization=True,
                verbose=False,
            )
            subprocess.run([
                'ffmpeg', '-y', '-v', 'warning', '-i', raw_wav,
                '-af', 'silenceremove=start_periods=1:start_silence=0.05:start_threshold=-45dB,areverse,silenceremove=start_periods=1:start_silence=0.05:start_threshold=-45dB,areverse',
                '-ar', '44100', '-ac', '2', trim_wav
            ], check=True)
            dur = wav_duration(trim_wav)
            start_t = float(seg['start'])
            next_start = float(segments[i]['start']) if i < len(segments) else float(seg['end'])
            slot = max(0.5, next_start - start_t - 0.08)
            if dur > slot:
                tempo = min(1.35, dur / slot)
                subprocess.run([
                    'ffmpeg', '-y', '-v', 'warning', '-i', trim_wav,
                    '-af', f'atempo={tempo:.4f}', '-ar', '44100', '-ac', '2', fit_wav
                ], check=True)
                dur = wav_duration(fit_wav)
            else:
                os.replace(trim_wav, fit_wav)
            for tmp_f in (raw_wav, trim_wav):
                if os.path.exists(tmp_f):
                    os.remove(tmp_f)
            aligned_items.append((start_t, start_t + dur, text, fit_wav))

        full_wav = os.path.join(out_dir, 'dub_cn_full.wav')
        inputs, filters, labels = [], [], []
        for idx, (st, ed, _, fp) in enumerate(aligned_items):
            inputs += ['-i', fp]
            delay_ms = int(round(st * 1000))
            filters.append(f'[{idx}:a]adelay={delay_ms}|{delay_ms}[a{idx}]')
            labels.append(f'[a{idx}]')
        filter_complex = ';'.join(filters) + ';' + ''.join(labels) + f'amix=inputs={len(aligned_items)}:duration=longest:normalize=0,loudnorm=I=-16:TP=-1.5:LRA=11[aout]'
        subprocess.run([
            'ffmpeg', '-y', '-v', 'warning', *inputs,
            '-filter_complex', filter_complex, '-map', '[aout]',
            '-ar', '44100', '-ac', '2', full_wav
        ], check=True)

        srt_path = os.path.join(out_dir, 'dub_cn_subtitles.srt')
        with open(srt_path, 'w', encoding='utf-8') as f:
            for idx, (st, ed, txt, _) in enumerate(aligned_items, 1):
                f.write(f'{idx}\n{fmt_srt_time(st)} --> {fmt_srt_time(ed)}\n{txt}\n\n')

        zip_name = job['zip_name']
        zip_path = '/content/' + zip_name
        with zipfile.ZipFile(zip_path, 'w', zipfile.ZIP_STORED) as zf:
            for name in ('dub_cn_full.wav', 'dub_cn_subtitles.srt'):
                zf.write(os.path.join(out_dir, name), arcname=name)
            for fn in sorted(os.listdir(seg_dir)):
                zf.write(os.path.join(seg_dir, fn), arcname=f'segments/{fn}')

        digest = sha256_file(zip_path)
        results['items'][pid] = {
            'ok': True,
            'zip_name': zip_name,
            'sha256': digest,
            'count': len(aligned_items),
            'full_dur': round(wav_duration(full_wav), 2),
            'elapsed_s': round(time.time() - t_job, 1),
        }
        print(f'DyStudio batch-dub [{idx_job}/{len(jobs)}] {pid} DONE ({results["items"][pid]["elapsed_s"]}s)', flush=True)
    except Exception as exc:
        results['items'][pid] = {'ok': False, 'error': f'{type(exc).__name__}: {str(exc)[:400]}'}
        print(f'DyStudio batch-dub [{idx_job}/{len(jobs)}] {pid} FAILED: {exc}', flush=True)
    finally:
        shutil.rmtree(out_dir, ignore_errors=True)
        if torch.cuda.is_available():
            torch.cuda.empty_cache()
        save_results()
"""


def build_dub_setup_cell(dy):
    cells = studio.read(studio.CODE / "cloud/Index.template.ipynb")["cells"]
    setup = next("".join(c["source"]) for c in cells if c["cell_type"] == "code" and "USE_DRIVE_CACHE" in "".join(c["source"]))
    setup = setup.replace("USE_DRIVE_CACHE = True", "USE_DRIVE_CACHE = False")
    if "USE_DRIVE_CACHE = False" not in setup:
        raise ValueError("Index template changed")
    return dy.cell(fast_build.with_progress(setup, 1))


def build_dub_exec_cell(dy):
    runner = build_multi_dub_runner()
    compile(runner, "run_multi_dub.py", "exec")
    code = f"""import os, subprocess
WORK_DIR='/content/dub_work'
os.makedirs(WORK_DIR,exist_ok=True)
runner_path=os.path.join(WORK_DIR,'run_multi_dub.py')
with open(runner_path,'w',encoding='utf-8') as f:
    f.write({runner!r})
venv_py='/content/index-tts/.venv/bin/python'
proc=subprocess.Popen([venv_py,runner_path,'/content/index-tts','/content/index-tts/checkpoints','/content/dub_jobs.json','/content/dub_batch_result.json'],cwd='/content/index-tts',stdout=subprocess.PIPE,stderr=subprocess.STDOUT,text=True,bufsize=1)
for line in proc.stdout:
    print(line,end='',flush=True)
rc=proc.wait()
if rc!=0:
    raise RuntimeError(f'batch IndexTTS exited with {{rc}}')
"""
    code = fast_build.with_progress(code, 2)
    return dy.cell(code)


def cmd_new(args):
    sources = []
    if args.dir:
        folder = args.dir.resolve()
        if not folder.is_dir():
            raise ValueError(f"目录不存在: {folder}")
        import dy
        for p in sorted(folder.iterdir(), key=lambda x: x.name.lower()):
            if p.is_file() and not p.name.startswith(".") and p.suffix.lower() in dy.VIDEO_EXTS:
                sources.append(p.resolve())
    for fp in args.file or []:
        sources.append(Path(fp).resolve())
    seen = set()
    unique = []
    for p in sources:
        key = str(p).lower()
        if key not in seen:
            seen.add(key)
            unique.append(p)
    if not unique:
        raise ValueError("请用 --dir 或至少一个 --file 提供视频素材")

    defaults = load_defaults()
    voice_str = str(args.voice.resolve()) if args.voice else defaults.get("voice")
    if voice_str:
        vp = Path(voice_str)
        if not vp.is_file() or vp.suffix.lower() not in VOICE_EXTS:
            raise ValueError(f"无效的默认参考音色: {voice_str}")
    rate = float(args.rate if args.rate is not None else defaults.get("rate", 0.92))
    if not 0.7 <= rate <= 1.3:
        raise ValueError("rate range 0.7..1.3")

    batch_id = "batch_" + datetime.date.today().strftime("%Y%m%d_") + uuid.uuid4().hex[:6]
    bdir = batches_root() / batch_id
    bdir.mkdir(parents=True)

    items = []
    skipped = []
    for src in unique:
        ok, reason, meta = preflight_video(src)
        if not ok:
            skipped.append(dict(source=str(src), reason=reason))
            print(f"[预检跳过] {src.name}: {reason}")
            continue
        pr = studio.create(src.stem, src)
        items.append(
            dict(
                id=pr["id"],
                name=pr["name"],
                source=str(src),
                duration=meta["duration"],
                width=meta["width"],
                height=meta["height"],
                fps=meta["fps"],
                long=meta["duration"] > LONG_THRESHOLD_S,
                voice=None,
                clean_status="pending",
                dub_status="pending",
                render_status="pending",
            )
        )
        tag = " [长片>3m]" if meta["duration"] > LONG_THRESHOLD_S else ""
        print(f"[已导入] {pr['id']} | {meta['duration']:.1f}s{tag} | {src.name}")

    if not items:
        shutil.rmtree(bdir, ignore_errors=True)
        raise ValueError("没有通过预检的视频")

    data = dict(
        schema_version=1,
        id=batch_id,
        name=args.name or (args.dir.name if args.dir else batch_id),
        created=datetime.datetime.now().isoformat(),
        updated=datetime.datetime.now().isoformat(),
        default_voice=voice_str,
        rate=rate,
        session_minutes=max(15, int(args.session_minutes or 60)),
        items=items,
        skipped=skipped,
    )
    bfile = bdir / "batch.json"
    save_batch(bfile, data)

    print(f"\n批次已创建：{batch_id}（有效 {len(items)} 条，跳过 {len(skipped)} 条）")
    if voice_str:
        print(f"默认音色：{voice_str}（rate={rate}）")
    print_clean_plan(items, data["session_minutes"])
    print(f"下一步：.\\dy.cmd batch-clean {batch_id} --with-asr")


def print_clean_plan(items, budget_min):
    chunks = plan_clean_sessions(items, budget_min)
    print(f"预计 Phase 1 (batch-clean) 切分为 {len(chunks)} 次 T4 会话（单会话预算 {budget_min} 分钟，>3 分钟长片最多 2 条/会话）：")
    for idx, ch in enumerate(chunks, 1):
        flag = " [含长片>3m]" if ch["has_long"] else ""
        names = ", ".join(f"{x['id']}({x['duration']:.0f}s)" for x in ch["items"])
        print(f"  会话 {idx}: {len(ch['items'])} 条, 预计 {ch['est_minutes']}m{flag} -> {names}")


def cmd_list():
    root = batches_root()
    found = sorted(root.glob("batch_*/batch.json"), reverse=True)
    if not found:
        print("暂无批次记录")
        return
    for bf in found:
        b = studio.read(bf)
        n = len(b.get("items", []))
        c = sum(1 for x in b["items"] if x.get("clean_status") in ("AUTO_CHECKED", "NEEDS_REVIEW"))
        db = sum(1 for x in b["items"] if x.get("dub_status") == "done")
        rn = sum(1 for x in b["items"] if x.get("render_status") == "done")
        print(f"{b['id']} | {b.get('name','')} | {n}条 (clean {c}/{n}, dub {db}/{n}, render {rn}/{n})")


def cmd_status(args):
    _, _, data = load_batch(args.id)
    print(f"批次: {data['id']} ({data.get('name','')}) | 默认音色: {data.get('default_voice') or '未设置'} | rate={data.get('rate',0.92)}")
    print("-" * 100)
    for x in data["items"]:
        d, p, _, st = project_state(x["id"])
        sc = st.get("script", {}).get("count", 0)
        cl = st.get("clean", {}).get("status", x.get("clean_status", "pending"))
        db = "done" if "dub" in st else x.get("dub_status", "pending")
        rn = "done" if "render" in st else x.get("render_status", "pending")
        tag = " [>3m]" if float(x.get("duration") or 0) > LONG_THRESHOLD_S else ""
        err = f" | ERR: {x['last_error']}" if x.get("last_error") else ""
        print(f"{x['id']} | {x['duration']:6.1f}s{tag} | clean={cl:<12} | script={sc:2d} | dub={db:<7} | render={rn:<7} | {x['name'][:34]}{err}")
    if data.get("skipped"):
        print("\n预检跳过：")
        for s in data["skipped"]:
            print(f"  - {s['source']}: {s['reason']}")
    print_clean_plan(data["items"], data.get("session_minutes", 60))


def cmd_clean(args, auto):
    import dy
    from engines import delivery
    from portable import cloud_prefix

    bdir, bfile, data = load_batch(args.id)
    mode = args.clean_mode or "smart"
    if mode not in ("fast", "smart", "quality"):
        raise ValueError("batch-clean 仅支持 fast / smart / quality")
    asr_model = args.asr_model if args.with_asr else None
    budget = max(15, int(args.session_minutes or data.get("session_minutes", 60)))

    only = set(args.only or [])
    if only:
        unknown = only - {x["id"] for x in data["items"]}
        if unknown:
            raise ValueError(f"--only 包含不在该批次中的项目 ID: {sorted(unknown)}")
    pending = []
    for it in data["items"]:
        if only and it["id"] not in only:
            continue
        if clean_checkpoint_ready(it["id"], mode, asr_model, args.stems):
            _, _, _, st = project_state(it["id"])
            it["clean_status"] = st["clean"]["status"]
            it.pop("last_error", None)
            print(f"[跳过已完成] {it['id']} ({it['clean_status']})")
            continue
        pending.append(it)
    save_batch(bfile, data)
    if not pending:
        print("Phase 1 所有视频均已完成清洗，可直接进入 Phase 2（复核报告与批量改稿）。")
        return

    chunks = plan_clean_sessions(pending, budget)
    print_clean_plan(pending, budget)
    approved = bool(args.approve_upload_t4)
    if not approved:
        print("PREPARED ONLY / 未上传、未分配 GPU")
        return

    outputs = ["quality.json"] + (["transcript.json", "asr_error.txt"] if asr_model else []) + ["dyresult.mp4"]
    if args.stems:
        outputs += ["background.wav", "english.wav"]

    prefix = cloud_prefix()
    for ci, ch in enumerate(chunks, 1):
        sid = "dy" + uuid.uuid4().hex[:12]
        sdir = bdir / "sessions" / sid
        sdir.mkdir(parents=True, exist_ok=True)
        times = {}
        def cli(*cmd, timeout=180):
            dy.run(*prefix, cmd[0], "-s", sid, *cmd[1:], cwd=sdir, stdin=sp.DEVNULL, timeout=timeout)

        print(f"\n=== Phase 1 会话 {ci}/{len(chunks)}: {sid} ({len(ch['items'])} 条, 预计 {ch['est_minutes']}m) ===", flush=True)
        try:
            t0 = time.monotonic()
            cli("new", "--gpu", "T4", timeout=240)
            times["allocated"] = True
            times["allocate_s"] = round(time.monotonic() - t0, 2)

            for it in ch["items"]:
                d, p, sfile, st = project_state(it["id"])
                src = d / p["source"]
                src_sha = studio.sha(src)
                remote_name = "dyinput" + src.suffix.lower()
                area = p["settings"]["vsr"].get("area_ratios", [])
                job = d / "reports" / ("dy" + uuid.uuid4().hex[:12])
                job.mkdir(parents=True)
                staged = []
                it_times = {}
                missing = []
                def icli(*cmd, timeout=180):
                    dy.run(*prefix, cmd[0], "-s", sid, *cmd[1:], cwd=job, stdin=sp.DEVNULL, timeout=timeout)

                print(f"\n--- [{it['id']}] {it['name']} ({it['duration']:.1f}s) ---", flush=True)
                try:
                    tmp_src = job / remote_name
                    staged.append(tmp_src)
                    shutil.copyfile(src, tmp_src)
                    ti = time.monotonic()
                    dy.upload_chunked(icli, job, remote_name, staged)
                    it_times["upload_s"] = round(time.monotonic() - ti, 2)

                    cells = build_clean_item_cells(dy, remote_name, src.stat().st_size, src_sha, area, mode, asr_model, outputs)
                    write_notebook(job / "job.ipynb", cells)
                    ti = time.monotonic()
                    per_item_min = max(20, int(estimate_clean_minutes(it["duration"]) * 2))
                    for exec_try in range(2):
                        try:
                            dy.run_exec(*prefix, "exec", "-s", sid, "--timeout", "0", "-f", "job.ipynb", cwd=job, timeout=per_item_min * 60)
                            break
                        except sp.CalledProcessError:
                            if exec_try == 0 and (time.monotonic() - ti) < 45:
                                print(f"[{it['id']}] 首次 exec 握手断开，5 秒后重试一次...", flush=True)
                                time.sleep(5)
                                continue
                            raise
                    it_times["exec_s"] = round(time.monotonic() - ti, 2)

                    ti = time.monotonic()
                    missing = dy.fetch_bundle(icli, job, outputs)
                    it_times["download_s"] = round(time.monotonic() - ti, 2)

                    dy.verify_video(job / "dyresult.mp4", p)
                    dy.check(studio.sha(src) == src_sha, "处理期间原片已变化")
                    t_rep = time.monotonic()
                    q = delivery.report(job, src, job / "dyresult.mp4")
                    extra = dict(
                        mode=mode,
                        pipeline="direct",
                        source_sha256=src_sha,
                        asr_model=asr_model,
                        stems=bool(args.stems),
                        direct_sha256=fast_build.fingerprint(),
                        search_area=area,
                        engine_sha256=studio.sha(studio.CODE / "engines/dyclean.py"),
                        cache_mode="none",
                        report_s=round(time.monotonic() - t_rep, 2),
                        quality_sha256=studio.sha(job / "quality.json"),
                        status=q["status"],
                        batch_session=sid,
                    )
                    if missing:
                        extra["missing"] = missing
                    if asr_model:
                        extra["asr_ok"] = (job / "transcript.json").is_file() and bool(studio.read(job / "transcript.json"))
                    st.pop("visual", None)
                    st["clean"] = dict(path=job.relative_to(d).as_posix(), **extra)
                    studio.write(sfile, st)
                    studio.write(job / "result.json", st["clean"])
                    dest = dy.publish(d, p, "clean", job)
                    it["clean_status"] = q["status"]
                    it["clean_report"] = str(job / "report.html")
                    it["delivery"] = str(dest)
                    if asr_model:
                        it["asr_ok"] = extra.get("asr_ok")
                    it.pop("last_error", None)
                    print(f"[{it['id']}] 完成: {q['status']} | 报告: {job / 'report.html'}", flush=True)
                except Exception as exc:
                    it["clean_status"] = "failed"
                    it["last_error"] = f"{type(exc).__name__}: {str(exc)[:240]}"
                    print(f"[{it['id']}] 失败: {it['last_error']}", flush=True)
                finally:
                    for fp in staged:
                        fp.unlink(missing_ok=True)
                    studio.write(job / "transfer.json", dict(times=it_times, missing=missing, session=sid))
                    save_batch(bfile, data)
                    # Clean per-video scratch files in Colab while keeping pip packages & big-lama.pt warm.
                    try:
                        write_notebook(sdir / "cleanup.ipynb", [build_clean_cleanup_cell(dy)])
                        dy.run_exec(*prefix, "exec", "-s", sid, "--timeout", "0", "-f", "cleanup.ipynb", cwd=sdir, timeout=120)
                    except Exception:
                        print(f"会话 {sid} 异常不可用，提前释放并停止当前分片（已完成条目已落盘，可重跑续作）", flush=True)
                        break
        finally:
            dy.release_session(prefix, cli, sid, sdir, times)
            studio.write(sdir / "transfer.json", dict(times=times))

    print("\n=== Phase 1 (batch-clean) 已完成并自动停下，请确认报告与批量改稿 ===")
    for it in data["items"]:
        print(f"  - {it['id']} | {it['clean_status']} | asr={it.get('asr_ok')} | {it.get('clean_report') or it.get('last_error','')}")
    print("\n下一步 (Phase 2，0 GPU 本地)：")
    print("  1. 查看以上每条 report.html（特别是 NEEDS_REVIEW），必要时用 refine/activate 返修")
    print("  2. 为每条执行 .\\dy.cmd frames <ID>，结合英文转写生成并导入中文分镜 .\\dy.cmd script <ID> --file <JSON>")
    print(f"  3. 全部稿件就绪后，运行 .\\dy.cmd batch-dub {data['id']} 启动 Phase 3（单次加载 IndexTTS 批量配音 + 生成 SRT）")


def cmd_dub(args, auto):
    import dy
    from portable import cloud_prefix

    bdir, bfile, data = load_batch(args.id)
    cli_voice = str(args.voice.resolve()) if args.voice else None
    rate_override = args.rate
    budget = max(15, int(args.minutes if args.minutes != 60 else data.get("session_minutes", 60)))

    only = set(args.only or [])
    pending = []
    blocked = []
    for it in data["items"]:
        if only and it["id"] not in only:
            continue
        d, p, _, st = project_state(it["id"])
        script_path = d / p["script"]
        try:
            rows = dy.segments(studio.read(script_path), p["video"]["duration"])
            voice = resolve_voice(it, data, cli_voice)
            if not voice:
                raise ValueError("未指定参考音色")
        except Exception as exc:
            blocked.append((it["id"], str(exc)))
            continue
        rate = float(rate_override if rate_override is not None else p["settings"]["tts"].get("duration_factor", data.get("rate", 0.92)))
        if not 0.7 <= rate <= 1.3:
            blocked.append((it["id"], f"rate 超出范围: {rate}"))
            continue
        vhash = studio.sha(voice)
        shash = studio.sha(script_path)
        old = st.get("dub")
        if old and old.get("script_hash") == shash and old.get("voice_hash") == vhash and float(old.get("rate", -1)) == rate:
            it["dub_status"] = "done"
            it.pop("last_error", None)
            print(f"[跳过已配音] {it['id']} ({len(rows)} 段)")
            continue
        pending.append(
            dict(
                item=it,
                id=it["id"],
                script_path=script_path,
                script_hash=shash,
                seg_count=len(rows),
                voice=voice,
                voice_hash=vhash,
                rate=rate,
                use_emo=bool(p["settings"]["tts"].get("emotion_control", True)),
            )
        )
    save_batch(bfile, data)

    if blocked:
        print("以下项目尚未满足配音条件（已跳过）：")
        for pid, reason in blocked:
            print(f"  - {pid}: {reason}")
    if not pending:
        print("没有待配音条目。")
        return

    chunks = plan_dub_sessions(pending, budget)
    total_single = round(sum(DUB_COLD_START_MIN + estimate_dub_item_minutes(x["seg_count"]) for x in pending), 1)
    total_batch = round(sum(ch["est_minutes"] for ch in chunks), 1)
    print(f"Phase 3 (batch-dub): 待配音 {len(pending)} 条，切分 {len(chunks)} 次 T4 会话")
    print(f"预计耗时 {total_batch}m（对比逐条重开 T4 预计 {total_single}m，约省 {round(max(0.0, total_single - total_batch), 1)}m）")
    for ci, ch in enumerate(chunks, 1):
        print(f"  会话 {ci}: {len(ch['items'])} 条, 预计 {ch['est_minutes']}m -> " + ", ".join(f"{x['id']}({x['seg_count']}段)" for x in ch["items"]))

    if not args.approve_upload_t4:
        print("PREPARED ONLY / 未上传、未分配 GPU")
        return

    prefix = cloud_prefix()
    for ci, ch in enumerate(chunks, 1):
        sid = "dy" + uuid.uuid4().hex[:12]
        sdir = bdir / "sessions" / sid
        sdir.mkdir(parents=True, exist_ok=True)
        times = {}
        staged = []
        def cli(*cmd, timeout=180):
            dy.run(*prefix, cmd[0], "-s", sid, *cmd[1:], cwd=sdir, stdin=sp.DEVNULL, timeout=timeout)

        print(f"\n=== Phase 3 会话 {ci}/{len(chunks)}: {sid} ({len(ch['items'])} 条) ===", flush=True)
        try:
            t0 = time.monotonic()
            cli("new", "--gpu", "T4", timeout=240)
            times["allocated"] = True

            # Deduplicate identical voice files so shared zjl.wav uploads only once.
            uploaded_voices = {}
            jobs_payload = []
            for x in ch["items"]:
                if x["voice_hash"] not in uploaded_voices:
                    vrname = f"ref_{x['voice_hash'][:12]}{x['voice'].suffix.lower()}"
                    tmp_v = sdir / vrname
                    shutil.copyfile(x["voice"], tmp_v)
                    staged.append(tmp_v)
                    cli("upload", vrname, "/content/" + vrname, timeout=300)
                    uploaded_voices[x["voice_hash"]] = "/content/" + vrname
                srname = f"seg_{x['id']}.json"
                tmp_s = sdir / srname
                shutil.copyfile(x["script_path"], tmp_s)
                staged.append(tmp_s)
                cli("upload", srname, "/content/" + srname, timeout=120)
                jobs_payload.append(
                    dict(
                        id=x["id"],
                        ref_remote=uploaded_voices[x["voice_hash"]],
                        voice_hash=x["voice_hash"],
                        script_remote="/content/" + srname,
                        rate=x["rate"],
                        use_emo=x["use_emo"],
                        zip_name=f"dub_{x['id']}.zip",
                    )
                )
            studio.write(sdir / "dub_jobs.json", jobs_payload)
            staged.append(sdir / "dub_jobs.json")
            cli("upload", "dub_jobs.json", "/content/dub_jobs.json", timeout=120)
            times["allocate_upload_s"] = round(time.monotonic() - t0, 2)

            write_notebook(sdir / "job.ipynb", [build_dub_setup_cell(dy), build_dub_exec_cell(dy)])
            t0 = time.monotonic()
            exec_min = max(budget, int(ch["est_minutes"] * 1.8) + 10)
            for exec_try in range(2):
                try:
                    dy.run_exec(*prefix, "exec", "-s", sid, "--timeout", "0", "-f", "job.ipynb", cwd=sdir, timeout=exec_min * 60)
                    break
                except sp.CalledProcessError:
                    if exec_try == 0 and (time.monotonic() - t0) < 45:
                        print(f"[{sid}] 首次 exec 握手断开，5 秒后重试一次...", flush=True)
                        time.sleep(5)
                        continue
                    raise
            times["exec_s"] = round(time.monotonic() - t0, 2)

            t0 = time.monotonic()
            cli("download", "/content/dub_batch_result.json", "dub_batch_result.json", timeout=180)
            res = studio.read(sdir / "dub_batch_result.json")
            item_results = res.get("items", {})
            for x in ch["items"]:
                it = x["item"]
                ir = item_results.get(x["id"])
                if not ir or not ir.get("ok"):
                    it["dub_status"] = "failed"
                    it["last_error"] = (ir or {}).get("error", "未返回结果")
                    print(f"[{x['id']}] 配音失败: {it['last_error']}", flush=True)
                    save_batch(bfile, data)
                    continue
                d, p, sfile, st = project_state(x["id"])
                job = d / "reports" / ("dy" + uuid.uuid4().hex[:12])
                job.mkdir(parents=True)
                def icli(*cmd, timeout=180):
                    dy.run(*prefix, cmd[0], "-s", sid, *cmd[1:], cwd=job, stdin=sp.DEVNULL, timeout=timeout)
                ok = dy.fetch_file(icli, job, "indextts_dub_bundle.zip", ir["sha256"], optional=False, remote_name=ir["zip_name"])
                if ok:
                    dy.unpack(job, x["seg_count"], "indextts_dub_bundle.zip")
                    st["dub"] = dict(
                        path=job.relative_to(d).as_posix(),
                        voice=str(x["voice"]),
                        voice_hash=x["voice_hash"],
                        rate=x["rate"],
                        script_hash=x["script_hash"],
                        cache_mode="none",
                        batch_session=sid,
                    )
                    studio.write(sfile, st)
                    studio.write(job / "result.json", st["dub"])
                    dy.publish(d, p, "dub", job)
                    it["dub_status"] = "done"
                    it.pop("last_error", None)
                    print(f"[{x['id']}] 配音与 SRT 已落盘 ({ir.get('full_dur')}s, {ir.get('elapsed_s')}s)", flush=True)
                save_batch(bfile, data)
            times["download_s"] = round(time.monotonic() - t0, 2)
        finally:
            dy.release_session(prefix, cli, sid, sdir, times)
            for fp in staged:
                fp.unlink(missing_ok=True)
            studio.write(sdir / "transfer.json", dict(times=times))

    print(f"\n=== Phase 3 (batch-dub) 完成 ===")
    print(f"下一步 (Phase 4，0 GPU 本地混音 + 烧录中文字幕): .\\dy.cmd batch-render {data['id']} --y 0.70")


def cmd_render(args):
    import dy

    _, bfile, data = load_batch(args.id)
    only = set(args.only or [])
    done_list, blocked, failed = [], [], []
    for it in data["items"]:
        if only and it["id"] not in only:
            continue
        try:
            d, p, sfile, st = project_state(it["id"])
            if "dub" not in st or st["dub"].get("script_hash") != studio.sha(dy.inside(d, p["script"])):
                blocked.append((it["id"], "尚未按当前文案完成配音"))
                continue
            stage = "visual" if st.get("visual", {}).get("activated") else "clean"
            if stage not in st:
                blocked.append((it["id"], "缺少底片"))
                continue
            video = dy.inside(d, Path(st[stage]["path"]) / "dyresult.mp4")
            checkpoint = st.get(stage)
            # Reuse the exact QA review gate from single-video render.
            if not checkpoint or not checkpoint.get("quality_sha256"):
                if not args.accept_review:
                    blocked.append((it["id"], "未经视觉质检，确认后加 --accept-review"))
                    continue
                qa = None
            else:
                folder = video.parent
                dy.check(studio.sha(folder / "quality.json") == checkpoint["quality_sha256"], "质检文件已变化")
                q = studio.read(folder / "quality.json")
                dy.check(q["output_sha256"] == studio.sha(video) and q["source_sha256"] == studio.sha(dy.inside(d, p["source"])), "底片或原片已变化")
                if q["status"] != "AUTO_CHECKED" and not args.accept_review:
                    blocked.append((it["id"], f"NEEDS_REVIEW（查看 {folder / 'report.html'}，确认后加 --accept-review）"))
                    continue
                qa = folder
            wav = dy.inside(d, Path(st["dub"]["path"]) / "dub_cn_full.wav")
            srt = dy.inside(d, Path(st["dub"]["path"]) / "dub_cn_subtitles.srt")
            job = d / "output" / ("dy" + uuid.uuid4().hex[:12])
            job.mkdir(parents=True)
            y = args.y if args.y is not None else p["settings"]["subtitle"]["position_y"]
            dy.render(job, p, video, wav, srt, y)
            if qa:
                dy.publish(d, p, "clean", qa)
            dest = dy.publish(d, p, "render", job, (video, wav, srt))
            st["render"] = dict(
                path=job.relative_to(d).as_posix(),
                archived=False,
                video=str(video),
                wav=str(wav),
                srt=str(srt),
                delivery=str(dest),
            )
            studio.write(sfile, st)
            studio.write(job / "result.json", st["render"])
            it["render_status"] = "done"
            it["delivery"] = str(dest)
            it.pop("last_error", None)
            done_list.append((it["id"], str(dest / "03_最终成片.mp4")))
        except Exception as exc:
            it["render_status"] = "failed"
            it["last_error"] = f"{type(exc).__name__}: {str(exc)[:240]}"
            failed.append((it["id"], it["last_error"]))
        save_batch(bfile, data)

    print(f"\n=== Phase 4 (batch-render) 汇总：成功 {len(done_list)} / 阻断 {len(blocked)} / 失败 {len(failed)} ===")
    for pid, mp4 in done_list:
        print(f"  [OK] {pid} -> {mp4}")
    for pid, reason in blocked:
        print(f"  [WAIT] {pid}: {reason}")
    for pid, reason in failed:
        print(f"  [ERR] {pid}: {reason}")


def dispatch(args, auto):
    action = args.stage
    if action == "batch-list":
        return cmd_list()
    if action == "batch-new":
        return cmd_new(args)
    if action == "batch-status":
        return cmd_status(args)
    if action == "batch-clean":
        if args.plan_only:
            args.approve_upload_t4 = False
        elif auto and args.cache_mode == "none":
            args.approve_upload_t4 = True
        return cmd_clean(args, auto)
    if action == "batch-dub":
        if args.plan_only:
            args.approve_upload_t4 = False
        elif auto and args.cache_mode == "none":
            args.approve_upload_t4 = True
        return cmd_dub(args, auto)
    if action == "batch-render":
        return cmd_render(args)
    raise ValueError(f"未知批量命令: {action}")
