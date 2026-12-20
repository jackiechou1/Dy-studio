"""Generate ASS subtitles."""
import re
HIGHLIGHT_WORDS = ["注意", "关键", "危险", "最后一秒"]

def parse_srt_time(ts: str) -> float:
    h, m, s_ms = ts.strip().split(":")
    s, ms = s_ms.split(",")
    return int(h) * 3600 + int(m) * 60 + int(s) + int(ms) / 1000.0


def fmt_ass_time(sec: float) -> str:
    cs = int(round(max(0.0, sec) * 100))
    h, cs = divmod(cs, 360000)
    m, cs = divmod(cs, 6000)
    s, cs = divmod(cs, 100)
    return f"{h}:{m:02d}:{s:02d}.{cs:02d}"


def split_cn_clauses(text: str, max_len: int = 12):
    """按中文标点拆成适合抖音竖屏单行展示的短句（每句约 6~12 字）"""
    text = text.strip()
    # 先按强/弱标点切分，保留有意义的感叹号/问号，去掉句尾逗号句号让抖音字幕更干净
    parts = re.split(r"([，。！？；：、])", text)
    raw_clauses = []
    buf = ""
    for p in parts:
        if not p:
            continue
        if p in "，。；：、":
            if buf.strip():
                raw_clauses.append(buf.strip())
            buf = ""
        elif p in "！？":
            buf += p
            if buf.strip():
                raw_clauses.append(buf.strip())
            buf = ""
        else:
            buf += p
    if buf.strip():
        raw_clauses.append(buf.strip())

    # 合并过短碎句（如 <=3 字），拆分过长句（>max_len+2）
    merged = []
    for c in raw_clauses:
        if merged and len(merged[-1]) + len(c) <= max_len:
            merged[-1] += " " + c
        else:
            merged.append(c)

    final_clauses = []
    for c in merged:
        if len(c) <= max_len + 2:
            final_clauses.append(c)
        else:
            mid = len(c) // 2
            final_clauses.append(c[:mid])
            final_clauses.append(c[mid:])
    return [c for c in final_clauses if c]


def apply_highlights(text: str, words=None) -> str:
    out = text
    for kw in sorted(HIGHLIGHT_WORDS if words is None else words, key=len, reverse=True):
        if kw and kw in out:
            out = out.replace(kw, r"{\c&H0000D7FF&}" + kw + r"{\c&H00FFFFFF&}")
    return out


def build_ass(srt_path: str, ass_path: str, width: int = 1080, height: int = 1920, y_ratio: float = 0.70,
              font_name: str = "Microsoft YaHei", font_size: int = 68, highlight: bool = True,
              highlight_words=None):
    with open(srt_path, "r", encoding="utf-8-sig") as f:
        content = f.read().strip()

    blocks = re.split(r"\r?\n\r?\n+", content)
    pos_x = width // 2
    pos_y = int(round(height * y_ratio))
    safe_font = str(font_name or "Microsoft YaHei").replace(",", "").replace("\r", "").replace("\n", "").strip() or "Microsoft YaHei"
    safe_size = int(font_size)

    header = f"""[Script Info]
ScriptType: v4.00+
PlayResX: {width}
PlayResY: {height}
WrapStyle: 2
ScaledBorderAndShadow: yes

[V4+ Styles]
Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding
Style: Douyin,{safe_font},{safe_size},&H00FFFFFF,&H000000FF,&H00000000,&H80000000,-1,0,0,0,100,100,2,0,1,6,3,5,40,40,40,1

[Events]
Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text
"""

    events = []
    for blk in blocks:
        lines = [l.strip() for l in blk.splitlines() if l.strip()]
        if len(lines) < 3 or "-->" not in lines[1]:
            continue
        t1_s, t2_s = lines[1].split("-->")
        st = parse_srt_time(t1_s)
        ed = parse_srt_time(t2_s)
        txt = " ".join(lines[2:])

        clauses = split_cn_clauses(txt, max_len=11)
        weights = [max(1, len(re.sub(r"\s+", "", c))) for c in clauses]
        total_w = sum(weights)
        cur = st
        dur = max(0.2, ed - st)

        for idx, (clause, w) in enumerate(zip(clauses, weights)):
            seg_ed = ed if idx == len(clauses) - 1 else cur + dur * (w / total_w)
            styled = apply_highlights(clause, highlight_words) if highlight else clause
            # 精准锚定在原英文字幕/水印处 (pos_x, pos_y)，加轻微弹入动效 (\t)
            line = (
                f"Dialogue: 0,{fmt_ass_time(cur)},{fmt_ass_time(seg_ed)},Douyin,,0,0,0,,"
                f"{{\\an5\\pos({pos_x},{pos_y})\\fscx95\\fscy95\\t(0,80,\\fscx100\\fscy100)}}{styled}"
            )
            events.append(line)
            cur = seg_ed

    with open(ass_path, "w", encoding="utf-8-sig") as f:
        f.write(header + "\n".join(events) + "\n")
    print(f"已生成抖音短句 ASS 字幕（共 {len(events)} 条，锚点 y={pos_y}/{height} = {y_ratio*100:.0f}%）-> {ass_path}")


