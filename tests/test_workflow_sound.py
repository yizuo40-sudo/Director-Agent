import hashlib
import math
from pathlib import Path
import struct
import subprocess
import wave

import pytest

from director_v2.postprocess import DEFAULT_FFMPEG, finish_edit
from director_v2.workflow_sound import render_sound


def test_real_cpu_dubbing_preserves_picture_duration_and_subtitle_words(tmp_path):
    tool = DEFAULT_FFMPEG
    if not tool.is_file():
        pytest.skip("local ffmpeg unavailable")
    source = tmp_path / "picture.mp4"
    subprocess.run([str(tool), "-hide_banner", "-loglevel", "error", "-f", "lavfi", "-i",
                    "color=c=black:s=320x180:r=24:d=3", "-c:v", "libx264", str(source)], check=True)
    speech = tmp_path / "speech.wav"
    with wave.open(str(speech), "wb") as w:
        w.setparams((1, 2, 16000, 0, "NONE", "not compressed"))
        w.writeframes(b"".join(struct.pack("<h", round(4000 * math.sin(2 * math.pi * 440 * n / 16000))) for n in range(32000)))
    lines = [{"audio": {"candidate_path": str(speech), "source_sha": hashlib.sha256(speech.read_bytes()).hexdigest()},
              "shot_id": "S01", "text": "原文不能改", "start": 1, "window": 1}]
    result = render_sound("picture.mp4", lines, edit_dir=tmp_path, ffmpeg=tool)
    assert result["cues"] == [{"start": 1.0, "end": 2.0, "text": "原文不能改"}]
    assert result["audio_bindings"][0]["tempo"] == 2
    from director_v2.audio_postproduction import probe_duration
    assert abs(probe_duration(tool, tmp_path / result["filename"]) - 3) < .1
    captioned = finish_edit(result["filename"], result["cues"], edit_dir=tmp_path, ffmpeg=tool)
    assert (tmp_path / captioned["filename"]).stat().st_size > 4096
    assert hashlib.sha256(source.read_bytes()).hexdigest() == result["source_sha256"]
    speech.write_bytes(b"changed")
    with pytest.raises(ValueError, match="哈希"):
        render_sound("picture.mp4", lines, edit_dir=tmp_path, ffmpeg=tool)
