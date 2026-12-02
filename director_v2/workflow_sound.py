"""CPU dubbing and captions from immutable storyboard words and actual WAVs."""
from __future__ import annotations

import hashlib
import json
import math
import os
import re
from pathlib import Path
import subprocess
import wave

from .postprocess import DEFAULT_EDIT_DIR, DEFAULT_FFMPEG, _safe_name


def render_sound(filename, lines, *, edit_dir=None, ffmpeg=None):
    root = Path(edit_dir or os.getenv("DIRECTOR_V2_EDIT_DIR") or DEFAULT_EDIT_DIR).resolve()
    tool = Path(ffmpeg or os.getenv("DIRECTOR_V2_FFMPEG") or DEFAULT_FFMPEG).resolve()
    source = root / _safe_name(filename)
    if not source.is_file() or not lines:
        raise ValueError("配音需要真实母版和语音素材")
    probe = subprocess.run([str(tool), "-hide_banner", "-i", str(source)], capture_output=True,
                           text=True, encoding="utf8", errors="replace", timeout=30)
    duration_match = re.search(r"Duration:\s*(\d+):(\d+):(\d+(?:\.\d+)?)", probe.stderr)
    if not duration_match:
        raise ValueError("无法确认母版实际时长")
    hours, minutes, seconds = map(float, duration_match.groups())
    total_duration = hours * 3600 + minutes * 60 + seconds
    signature = hashlib.sha256(json.dumps([filename, lines], sort_keys=True, ensure_ascii=False).encode()).hexdigest()[:12]
    output = root / _safe_name(source.stem + "_dub_" + signature + ".mp4")
    command = [str(tool), "-hide_banner", "-loglevel", "error", "-y", "-i", str(source)]
    filters = []; inputs = []; cues = []; bindings = []
    for i, line in enumerate(lines, 1):
        audio = line["audio"]; path = Path(audio["candidate_path"]).resolve()
        if hashlib.sha256(path.read_bytes()).hexdigest() != audio["source_sha"]:
            raise ValueError("配音素材哈希改变")
        with wave.open(str(path), "rb") as wav:
            duration = wav.getnframes() / wav.getframerate()
        window = float(line["window"]); start = float(line["start"])
        if not all(map(math.isfinite, (duration, window, start))) or duration <= 0 or window <= 0 or start < 0:
            raise ValueError("配音时长或区间无效")
        if start + window > total_duration + .02:
            raise ValueError("配音区间超过母版时长")
        # Deterministic fit to the reviewed picture window, with recorded tempo.
        ratio = max(1.0, duration / window)
        tempo = []; remaining = ratio
        while remaining > 2:
            tempo.append("atempo=2"); remaining /= 2
        tempo.append(f"atempo={remaining:.9f}")
        end = start + min(duration / ratio, window)
        delay = round(start * 1000)
        command += ["-i", str(path)]
        filters.append(f"[{i}:a]{','.join(tempo)},atrim=duration={window},adelay={delay}|{delay}[v{i}]")
        inputs.append(f"[v{i}]")
        cues.append({"start": start, "end": end, "text": line["text"]})
        bindings.append({"source_sha256": audio["source_sha"], "tempo": ratio, "shot_id": line["shot_id"]})
    # Keep diegetic ambience under the new dialogue bus.
    if "Audio:" in probe.stderr:
        filters.append("[0:a]volume=0.25[ambient]")
        inputs.insert(0, "[ambient]")
    filters.append("".join(inputs) + f"amix=inputs={len(inputs)}:duration=longest:normalize=0,apad=whole_dur={total_duration},atrim=duration={total_duration}[a]")
    temp = output.with_suffix(".tmp.mp4")
    command += ["-filter_complex", ";".join(filters), "-map", "0:v:0", "-map", "[a]", "-c:v", "copy",
                "-c:a", "aac", "-t", str(total_duration), "-movflags", "+faststart", str(temp)]
    result = subprocess.run(command, capture_output=True, text=True, encoding="utf8", errors="replace", timeout=600)
    if result.returncode or not temp.is_file() or temp.stat().st_size < 4096:
        raise RuntimeError("配音合成失败：" + result.stderr[-800:])
    temp.replace(output)
    return {"filename": output.name, "cues": cues, "source_sha256": hashlib.sha256(source.read_bytes()).hexdigest(),
            "audio_bindings": bindings, "voice_profile": "user-configured-voice", "status": "rendered"}
