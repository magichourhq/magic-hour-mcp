"""The file work this server does itself with ffmpeg: probe, frames and trim.

ffmpeg comes from the PATH, else from the imageio-ffmpeg package (a server with no ffmpeg installed).
"""

from __future__ import annotations

import json
import re
import shutil
import subprocess
from pathlib import Path


def ffmpeg_exe() -> str | None:
    """ffmpeg on the PATH, else the one the `imageio-ffmpeg` package ships (for a server with no ffmpeg installed)."""
    found = shutil.which("ffmpeg")
    if found:
        return found
    try:
        import imageio_ffmpeg
        return imageio_ffmpeg.get_ffmpeg_exe()
    except Exception:
        return None


def have_ffmpeg() -> bool:
    return ffmpeg_exe() is not None


FFMPEG_TIMEOUT = 600   # seconds; an ffmpeg run still going after this is stopped (one call cannot run for ever)


def _run(command: list, **options) -> subprocess.CompletedProcess:
    """subprocess.run with the time limit; a run past FFMPEG_TIMEOUT is stopped and raises RuntimeError."""
    try:
        return subprocess.run(command, timeout=FFMPEG_TIMEOUT, stdin=subprocess.DEVNULL, **options)
    except subprocess.TimeoutExpired:
        raise RuntimeError(f"{Path(command[0]).name} ran longer than {FFMPEG_TIMEOUT} s and was stopped") from None


def _ffmpeg(args: list[str], capture: bool = False) -> str:
    exe = ffmpeg_exe()
    if exe is None:
        raise RuntimeError("ffmpeg is not available")
    if capture:
        return _run([exe, "-hide_banner", *args], capture_output=True, text=True, errors="replace").stderr
    done = _run([exe, "-v", "error", "-y", *args], capture_output=True, text=True, errors="replace")
    if done.returncode:
        raise RuntimeError(f"ffmpeg failed: {(done.stderr.strip() or str(done.returncode)).splitlines()[0]}")
    return ""


def probe(file: Path) -> dict:
    """Length, size and whether there is a sound track. With ffprobe when it exists, else from ffmpeg's own report."""
    if shutil.which("ffprobe"):
        raw = _run(["ffprobe", "-v", "error", "-show_entries", "format=duration:stream=codec_type,width,height",
                    "-of", "json", str(file)], check=True, stdout=subprocess.PIPE).stdout
        data = json.loads(raw)
        video = next((s for s in data["streams"] if s["codec_type"] == "video"), {})   # a voice track has no picture
        return {"seconds": float(data["format"].get("duration") or 0), "width": video.get("width", 0), "height": video.get("height", 0),
                "audio": any(s["codec_type"] == "audio" for s in data["streams"])}
    report = _ffmpeg(["-i", str(file)], capture=True)
    duration = re.search(r"Duration: (\d+):(\d+):(\d+\.?\d*)", report)
    size = re.search(r"Video: .*? (\d{2,5})x(\d{2,5})", report)
    if not (size or "Audio:" in report):
        raise RuntimeError(f"ffmpeg could not read {file.name}")
    h, m, sec = duration.groups() if duration else (0, 0, 0)   # a picture has no duration ("Duration: N/A"), as with ffprobe
    return {"seconds": int(h) * 3600 + int(m) * 60 + float(sec), "width": int(size[1]) if size else 0,
            "height": int(size[2]) if size else 0, "audio": "Audio:" in report}


def last_frame(video: Path, out: Path) -> Path:
    # no -frames:v 1: each frame of the last second overwrites `out`, so the true last frame is the one kept
    _ffmpeg(["-sseof", "-1", "-i", str(video), "-update", "1", "-q:v", "2", str(out)])
    return out


def first_frame(video: Path, out: Path) -> Path:
    """The end frame of a clip made to fit before this one."""
    _ffmpeg(["-i", str(video), "-frames:v", "1", "-q:v", "2", str(out)])
    return out


def trim(source: Path, out: Path, start: float = 0.0, end: float | None = None) -> Path:
    """The part of a video or sound file from `start` to `end` seconds, cut frame-exact (re-encoded), sound kept."""
    length = probe(source)["seconds"]
    end = length if end is None or end > length else end
    if not 0 <= start < end:
        raise ValueError(f"start {start} and end {end} do not give a part of the {length:.1f} s file")
    if out.suffix.lower() in (".m4a", ".mp3", ".wav"):
        codec = {".wav": ["-c:a", "pcm_s16le"], ".mp3": ["-c:a", "libmp3lame", "-q:a", "2"]}.get(out.suffix.lower(), ["-c:a", "aac"])
        _ffmpeg(["-ss", f"{start:.3f}", "-i", str(source), "-t", f"{end - start:.3f}", "-vn", *codec, str(out)])
    else:
        _ffmpeg(["-ss", f"{start:.3f}", "-i", str(source), "-t", f"{end - start:.3f}", "-c:v", "libx264", "-crf", "18",
                 "-vf", "scale=trunc(iw/2)*2:trunc(ih/2)*2", "-pix_fmt", "yuv420p", "-c:a", "aac", str(out)])   # x264 needs even sides
    return out
