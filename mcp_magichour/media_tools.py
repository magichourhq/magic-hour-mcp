"""The file work this server does itself with ffmpeg: frames, the join, trim and reframe.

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
        return _run([exe, "-hide_banner", *args], capture_output=True, text=True).stderr
    _run([exe, "-v", "error", "-y", *args], check=True)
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


def loudness_db(file: Path) -> float | None:
    """The peak level of the sound track in dB (0 is full scale, about -91 is silence), or None with no sound track."""
    if not probe(file)["audio"]:
        return None
    report = _ffmpeg(["-i", str(file), "-af", "volumedetect", "-vn", "-f", "null", "-"], capture=True)
    found = re.search(r"max_volume: (-?\d+\.?\d*) dB", report)
    return float(found[1]) if found else None


def last_frame(video: Path, out: Path) -> Path:
    _ffmpeg(["-sseof", "-0.15", "-i", str(video), "-frames:v", "1", "-update", "1",
                           "-q:v", "2", str(out)])
    return out


def first_frame(video: Path, out: Path) -> Path:
    """The end frame of a clip made to fit before this one."""
    _ffmpeg(["-i", str(video), "-frames:v", "1", "-q:v", "2", str(out)])
    return out


CROP_LIMIT = 0.2   # a picture of another shape is cropped to fill the frame when this share or less is lost; else filled with a blur


def crop_share(width: int, height: int, target_w: int, target_h: int) -> float:
    """The share of the picture lost when it is scaled to cover the target frame and cropped."""
    ratio, target = width / height, target_w / target_h
    return 1 - min(ratio / target, target / ratio)


def frame_filter(width: int, height: int, target_w: int, target_h: int, how: str = "auto", focus: float = 0.5,
                 color: str = "black") -> tuple[str, str]:
    """An ffmpeg -vf graph that puts a picture of one shape into a frame of another. Returns (graph, way).
    crop: scale to cover and crop the edges. fill: the whole picture over a blurred, cropped copy of itself.
    pad: the whole picture on bars of one colour. focus: where the crop is centred, 0 = left or top, 1 = right or
    bottom (keep the speaker in the frame)."""
    if how == "auto":
        how = "crop" if crop_share(width, height, target_w, target_h) <= CROP_LIMIT else "fill"
    focus = min(1.0, max(0.0, focus))
    cover = (f"scale={target_w}:{target_h}:force_original_aspect_ratio=increase,"
             f"crop={target_w}:{target_h}:(iw-{target_w})*{focus:.3f}:(ih-{target_h})*{focus:.3f}")
    if how == "crop" or (width * target_h == height * target_w):
        return cover, "crop"
    inside = f"scale={target_w}:{target_h}:force_original_aspect_ratio=decrease"
    if how == "pad":
        return f"{inside},pad={target_w}:{target_h}:(ow-iw)/2:(oh-ih)/2:color={color}", "pad"
    cover = f"scale={target_w}:{target_h}:force_original_aspect_ratio=increase,crop={target_w}:{target_h}"
    return f"split[a][b];[a]{cover},boxblur=20:2[bg];[b]{inside}[fg];[bg][fg]overlay=(W-w)/2:(H-h)/2", "fill"


def size_for(aspect: str, like: dict | None = None) -> tuple[int, int]:
    """The frame size for an aspect: the clip's own size when it has that shape, else 480p of that shape."""
    ratio = {"16:9": 16 / 9, "9:16": 9 / 16, "1:1": 1.0}[aspect]
    if like and abs(like["width"] / like["height"] - ratio) < 0.01 * ratio:
        return like["width"] - like["width"] % 2, like["height"] - like["height"] % 2
    return {"16:9": (854, 480), "9:16": (480, 854), "1:1": (640, 640)}[aspect]


def join(files: list[Path], out: Path, audio: bool | list[bool] = True, seconds: list[float | None] | None = None,
         size: tuple[int, int] | None = None) -> Path:
    """Hard cuts, in the order given. Every clip is fitted to `size` (default: the first clip's size) and gets a sound track.
    A clip of another shape is cropped to fill the frame, or filled with a blur when a crop loses too much (frame_filter).
    seconds: one planned length per clip; a longer clip is cut to it (minimax-h3 returns at least about 2 s).
    audio=False: every clip is made silent (minimax-h3 adds a music bed even with audio off).
    A list: one flag per clip (the user's own clip keeps its sound while generated clips are made silent)."""
    keep = list(audio) if isinstance(audio, list) else [audio] * len(files)
    seconds = list(seconds) if seconds else [None] * len(files)
    infos = [probe(f) for f in files]
    if all(not i["width"] for i in infos):   # voice clips have no picture; join the sound only
        return join_audio(files, out)
    if any(not i["width"] for i in infos):
        raise ValueError("Some files have no picture. Join sound files apart from video files, or use mix_audio.")
    if size is None:
        size = (infos[0]["width"] - infos[0]["width"] % 2, infos[0]["height"] - infos[0]["height"] % 2)
    width, height = size
    parts = []
    for i, file in enumerate(files):
        part = out.with_name(f"{out.stem}-part{i}.mp4")
        info = infos[i]
        silent = ["-i", str(file), "-f", "lavfi", "-i", "anullsrc=r=48000:cl=stereo", "-map", "0:v:0", "-map", "1:a:0", "-shortest"]
        sound = ["-i", str(file)] if keep[i] and info["audio"] else silent
        cut = ["-t", f"{seconds[i]:.3f}"] if seconds[i] and info["seconds"] > seconds[i] + 0.05 else []
        graph, _ = frame_filter(info["width"], info["height"], width, height)
        _ffmpeg([*sound, *cut, "-vf", f"{graph},fps=24,format=yuv420p",
                 "-c:v", "libx264", "-crf", "18", "-c:a", "aac", "-ar", "48000", "-ac", "2", str(part)])
        parts.append(part)
    listing = out.with_suffix(".txt")
    listing.write_text("".join(f"file '{p.resolve()}'\n" for p in parts))
    _ffmpeg(["-f", "concat", "-safe", "0", "-i", str(listing), "-c", "copy", str(out)])
    for p in [*parts, listing]:
        p.unlink()
    return out


def join_audio(files: list[Path], out: Path, gap: float = 0.0) -> Path:
    """Sound files end to end into one file (.m4a, .mp3 or .wav by the suffix of `out`). gap: seconds of silence between."""
    inputs, chain = [], []
    for i, file in enumerate(files):
        inputs += ["-i", str(file)]
        pad = f",apad=pad_dur={gap:.2f}" if gap and i < len(files) - 1 else ""
        chain.append(f"[{i}:a]aresample=48000,aformat=channel_layouts=stereo{pad}[a{i}]")
    chain.append("".join(f"[a{i}]" for i in range(len(files))) + f"concat=n={len(files)}:v=0:a=1[a]")
    codec = {".wav": ["-c:a", "pcm_s16le"], ".mp3": ["-c:a", "libmp3lame", "-q:a", "2"]}.get(out.suffix.lower(), ["-c:a", "aac", "-b:a", "192k"])
    _ffmpeg([*inputs, "-filter_complex", ";".join(chain), "-map", "[a]", "-vn", *codec, str(out)])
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
                 "-pix_fmt", "yuv420p", "-c:a", "aac", str(out)])
    return out


def reframe(source: Path, aspect: str, out: Path, how: str = "auto", focus: float = 0.5, color: str = "black") -> dict:
    """A picture or video of another shape put into `aspect`: crop (edges cut) or fill (whole picture over a blur).
    auto: crop when it loses 20% or less, else fill. Keeps the sound. Returns the new size and the way used."""
    info = probe(source)
    ratio = {"16:9": 16 / 9, "9:16": 9 / 16, "1:1": 1.0}[aspect]
    long_side = max(info["width"], info["height"])
    if ratio >= 1:
        target = (long_side - long_side % 2, round(long_side / ratio / 2) * 2)
    else:
        target = (round(long_side * ratio / 2) * 2, long_side - long_side % 2)
    graph, way = frame_filter(info["width"], info["height"], *target, how, focus, color)
    if out.suffix.lower() in (".jpg", ".jpeg", ".png", ".webp"):
        _ffmpeg(["-i", str(source), "-vf", graph, "-frames:v", "1", str(out)])
    else:
        _ffmpeg(["-i", str(source), "-vf", f"{graph},format=yuv420p", "-c:v", "libx264", "-crf", "18", "-c:a", "aac", str(out)])
    return {"width": target[0], "height": target[1], "way": way, "lost": round(crop_share(info["width"], info["height"], *target), 2) if way == "crop" else 0}
