"""Add reviewed subtitles once to the finished picture and existing soundtrack."""
from __future__ import annotations
import json
import os
import re
import subprocess
import tempfile
import math
import hashlib
import shutil
from pathlib import Path

DEFAULT_EDIT_DIR = Path(os.environ.get("DIRECTOR_V2_EDIT_DIR", str(Path(__file__).resolve().parents[1] / "data" / "edits"))).expanduser().resolve()
FFMPEG = os.environ.get("DIRECTOR_V2_FFMPEG") or shutil.which("ffmpeg") or "ffmpeg"
DEFAULT_FFMPEG = Path(FFMPEG)
def _safe_name(name: str) -> str:
    if not re.fullmatch(r"[A-Za-z0-9_.-]{1,140}", name) or name in {".", ".."}:
        raise ValueError("invalid edit filename")
    return name

def _stamp(seconds: float) -> str:
    total = round(seconds * 100)
    hours, rest = divmod(total, 360000)
    minutes, rest = divmod(rest, 6000)
    sec, cent = divmod(rest, 100)
    return f"{hours}:{minutes:02}:{sec:02}.{cent:02}"

def subtitle_document(cues: list[dict], width: int, height: int) -> str:
    """Use actual picture dimensions so portrait subtitles cannot scale up."""
    size, margin = max(16, round(width * .044)), round(width * .07)
    vertical, outline = round(height * .09), max(1, round(width * .0015))
    header = (
        f"[Script Info]\nScriptType: v4.00+\nPlayResX: {width}\nPlayResY: {height}\nWrapStyle: 0\n"
        "\n[V4+ Styles]\nFormat: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, "
        "OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, "
        "Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding\n"
        f"Style: Default,Microsoft YaHei,{size},&H00FFFFFF,&H00FFFFFF,&H70000000,&H80000000,"
        f"0,0,0,0,100,100,0,0,1,{outline},0,2,{margin},{margin},{vertical},1\n"
        "\n[Events]\nFormat: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text\n")
    events = []
    for cue in cues:
        text = str(cue["text"]).strip().replace("\\", "＼").replace("{", "｛").replace("}", "｝")
        text = re.sub(r"[\r\n]+", r"\\N", text)
        events.append(f"Dialogue: 0,{_stamp(float(cue['start']))},{_stamp(float(cue['end']))},"
                      f"Default,,0,0,0,,{{\\fad(120,120)}}{text}")
    return header + "\n".join(events) + "\n"

def phone_chat_events(cues,width,height):
    """CPU ASS vectors/text. Positions require actual composition review, never auto-pass."""
    import unicodedata
    size=max(16,round(width*.031));padding=round(size*.7);gap=round(size*.3)
    def units(s):return sum(1 if unicodedata.east_asian_width(c) in ('W','F') else .6 for c in s)
    def wrap(s):
        limit=max(5,int(width*.37/size));lines=['']
        for c in s:
            if c in '\r\n' or units(lines[-1]+c)>limit:lines.append('')
            if c not in '\r\n':lines[-1]+=c
        if len(lines)>2:raise ValueError('手机消息超过两行，须调整布局，不能省略原文')
        return lines
    def clean(s):return s.replace('\\','＼').replace('{','｛').replace('}','｝')
    events=[]
    for cue in cues:
        text=wrap(str(cue['text']));sender=cue.get('sender');linecount=len(text)+(1 if sender else 0)
        display=([str(sender)] if sender else [])+text
        boxw=math.ceil(max(units(s) for s in display)*size)+2*padding
        boxh=math.ceil(linecount*size*1.3)+2*padding
        x,y=round(float(cue['x'])*width),round(float(cue['y'])*height)
        if x<width*.04 or y<height*.04 or x+boxw>width*.96 or y+boxh>height*.78:raise ValueError('手机气泡越出安全区或遮挡对白字幕区，须重排位置')
        start,end=float(cue['start']),float(cue['end'])
        if not all(map(math.isfinite,(start,end))) or start<0 or end<=start:raise ValueError('手机气泡时间无效')
        r=min(round(size*.4),boxh//4);w,h=boxw,boxh;k=.5523*r
        shape=(f'm {r} 0 l {w-r} 0 b {w-r+k} 0 {w} {r-k} {w} {r} l {w} {h-r} '
               f'b {w} {h-r+k} {w-r+k} {h} {w-r} {h} l {r} {h} '
               f'b {r-k} {h} 0 {h-r+k} 0 {h-r} l 0 {r} b 0 {r-k} {r-k} 0 {r} 0')
        color='&H00CEEFCF&' if cue['side']=='right' else '&H00EEEEEE&'
        prefix=f'Dialogue: 2,{_stamp(start)},{_stamp(end)},Default,,0,0,0,,'
        events.append(prefix+f'{{\\an7\\pos({x},{y})\\p1\\bord0\\shad0\\1c{color}\\fad(100,100)}}'+shape)
        body=r'\N'.join(clean(s) for s in display)
        events.append(f'Dialogue: 3,{_stamp(start)},{_stamp(end)},Default,,0,0,0,,'+
            f'{{\\an7\\pos({x+padding},{y+padding})\\fs{size}\\1c&H00222222&\\bord0\\shad0\\q2\\fad(100,100)}}'+body)
    return '\n'.join(events)+'\n'

def finish_edit(filename: str, cues: list[dict], *, edit_dir: Path | None = None,
                ffmpeg: Path | None = None, resolution: str | None = None, phone_chat_cues: list[dict] | None = None) -> dict[str, object]:
    """Caption the complete film and copy audio without synthesizing narration."""
    directory = (edit_dir or Path(os.getenv("DIRECTOR_V2_EDIT_DIR") or DEFAULT_EDIT_DIR)).resolve()
    tool = (ffmpeg or Path(os.getenv("DIRECTOR_V2_FFMPEG") or DEFAULT_FFMPEG)).resolve()
    source = directory / _safe_name(filename)
    if source.resolve().parent != directory:
        raise ValueError("剪辑源文件越界")
    if not source.is_file() or not source.stat().st_size:
        raise FileNotFoundError(f"剪辑源文件不存在：{source}")
    phone_chat_cues=phone_chat_cues or []
    if not cues and not phone_chat_cues:
        raise ValueError("字幕为空，不能当作已完成字幕；无对白作品需记录不适用及真实声音证据")
    if "_subtitles_v2" in source.stem:
        raise ValueError("不能再次烧录已有字幕的交付片；请使用无字幕母版")
    if not tool.is_file():
        raise FileNotFoundError(f"FFmpeg 不存在：{tool}")
    probe = subprocess.run([str(tool), "-hide_banner", "-i", str(source)], capture_output=True,
                           text=True, encoding="utf-8", errors="replace", timeout=30)
    duration_match = re.search(r"Duration:\s*(\d+):(\d+):(\d+(?:\.\d+)?)", probe.stderr)
    if not duration_match:
        raise ValueError("无法读取成片实际时长，不能验证字幕区间")
    hours, minutes, seconds = map(float, duration_match.groups())
    duration = hours * 3600 + minutes * 60 + seconds
    previous_end = 0.0
    for cue in cues:
        start, end = float(cue["start"]), float(cue["end"])
        if not all(map(math.isfinite, (start, end))) or start < previous_end or end <= start or end > duration:
            raise ValueError("字幕必须按时间顺序、无重叠且在实际片长内")
        if not str(cue["text"]).strip():
            raise ValueError("字幕文本不能为空")
        previous_end = end
    for cue in phone_chat_cues:
        if float(cue["end"])>duration:raise ValueError("手机消息超过实际片长")
    match = re.fullmatch(r"(\d+)x(\d+)", resolution or "")
    if match is None:
        match = re.search(r"Video:[^\n]*?[, ](\d{2,5})x(\d{2,5})", probe.stderr)
    if match is None:
        raise ValueError("无法读取成片尺寸")
    width, height = map(int, match.groups())
    with source.open("rb") as stream:
        source_hash = hashlib.file_digest(stream, "sha256").hexdigest()
    signature = hashlib.sha256((source_hash + json.dumps({"subtitles":cues,"phone_chat":phone_chat_cues}, ensure_ascii=False, sort_keys=True)).encode()).hexdigest()[:10]
    output_name = source.stem + "_subtitles_v2_" + signature + ".mp4"
    output = directory / _safe_name(output_name)
    document = subtitle_document(cues, width, height)+phone_chat_events(phone_chat_cues,width,height)
    (directory / (Path(output_name).stem + ".json")).write_text(
        json.dumps({"subtitles":cues,"phone_chat":phone_chat_cues}, ensure_ascii=False, indent=2), encoding="utf-8")
    with tempfile.TemporaryDirectory(prefix="director-v2-subtitles-") as scratch:
        work = Path(scratch)
        (work / "subtitles.ass").write_text(document, encoding="utf-8-sig")
        temporary = directory / (Path(output_name).stem + ".tmp.mp4")
        command = [str(tool), "-hide_banner", "-loglevel", "error", "-y", "-i", str(source),
                   "-vf", "ass=subtitles.ass", "-map", "0:v:0", "-map", "0:a?",
                   "-c:v", "libx264", "-preset", "veryfast", "-crf", "20", "-pix_fmt", "yuv420p",
                   "-c:a", "copy", "-movflags", "+faststart", str(temporary)]
        result = subprocess.run(command, cwd=work, capture_output=True, text=True,
                                encoding="utf-8", errors="replace", timeout=600)
        if result.returncode or not temporary.is_file() or temporary.stat().st_size < 4096:
            temporary.unlink(missing_ok=True)
            raise RuntimeError("字幕合成失败：" + result.stderr[-800:])
        temporary.replace(output)
    from .phone_chat import digest
    phone_receipt={"cues_sha256":digest(phone_chat_cues),"policy_sha256":phone_chat_cues[0]["policy_sha256"],"count":len(phone_chat_cues),"source_sha256":source_hash,"status":"rendered_pending_full_review"} if phone_chat_cues else None
    return {"phone_chat":phone_receipt,"filename": output_name, "subtitles": len(cues), "voiceover": False,
            "soundtrack": "source_audio_copied", "reused": False}
