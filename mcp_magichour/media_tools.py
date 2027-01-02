"""The file work this server does itself with ffmpeg: probe, frames, trim, reframe, the join and the sound mix.

ffmpeg comes from the PATH, else from the imageio-ffmpeg package (a server with no ffmpeg installed).
"""

from __future__ import annotations

import itertools
import json
import math
import re
import shutil
import struct
import subprocess
import tempfile
import unicodedata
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
WATERMARK_TAG = "magichour-watermark"
H264 = ["-c:v", "libx264", "-preset", "veryfast", "-crf", "18"]   # medium, the default, made a 100 s film too slowly to finish in one tool call


def _run(command: list, **options) -> subprocess.CompletedProcess:
    """subprocess.run with the time limit; a run past FFMPEG_TIMEOUT is stopped and raises RuntimeError."""
    try:
        return subprocess.run(command, timeout=FFMPEG_TIMEOUT, stdin=subprocess.DEVNULL, **options)
    except subprocess.TimeoutExpired:
        raise RuntimeError(f"{Path(command[0]).name} ran longer than {FFMPEG_TIMEOUT} s and was stopped") from None


def _ffmpeg(args: list[str], capture: bool = False, exe: str | None = None) -> str:
    exe = exe or ffmpeg_exe()
    if exe is None:
        raise RuntimeError("ffmpeg is not available")
    if capture:
        return _run([exe, "-hide_banner", *args], capture_output=True, text=True, errors="replace").stderr
    done = _run([exe, "-v", "error", "-y", *args], capture_output=True, text=True, errors="replace")
    if done.returncode:
        raise RuntimeError(f"ffmpeg failed: {(done.stderr.strip() or str(done.returncode)).splitlines()[0]}")
    return ""


def probe(file: Path) -> dict:
    """Length, size and whether there is a sound track. With ffprobe when it exists, else from ffmpeg's own report.
    The size is as shown: a phone video stored sideways with a rotation flag reports its turned width and height.
    sar: how wide a pixel is shown, 1 for square pixels (a 1440x1080 video with sar 4/3 is shown 1920x1080)."""
    if shutil.which("ffprobe"):
        raw = _run(["ffprobe", "-v", "error", "-show_entries", "format=duration:format_tags=comment:stream=codec_type,width,height,avg_frame_rate,sample_aspect_ratio:stream_side_data=rotation",
                    "-of", "json", str(file)], check=True, stdout=subprocess.PIPE).stdout
        data = json.loads(raw)
        video = next((s for s in data["streams"] if s["codec_type"] == "video"), {})   # a voice track has no picture
        turned = any(abs(d.get("rotation", 0)) % 180 == 90 for d in video.get("side_data_list", []))
        sides = (video.get("width", 0), video.get("height", 0))[::-1 if turned else 1]
        rate, per = map(float, video.get("avg_frame_rate", "0/1").split("/"))
        wide, high = map(float, video.get("sample_aspect_ratio", "1:1").split(":"))   # "0:1" when the file does not say
        return {"seconds": float(data["format"].get("duration") or 0), "width": sides[0], "height": sides[1],
                "audio": any(s["codec_type"] == "audio" for s in data["streams"]), "fps": rate / per if per else 0.0,
                "sar": wide / high if wide and high else 1.0, "marked": data["format"].get("tags", {}).get("comment") == WATERMARK_TAG}
    report = _ffmpeg(["-i", str(file)], capture=True)
    duration = re.search(r"Duration: (\d+):(\d+):(\d+\.?\d*)", report)
    size = re.search(r"Video: .*? (\d{2,5})x(\d{2,5})", report)
    if not (size or "Audio:" in report):
        raise RuntimeError(f"ffmpeg could not read {file.name}")
    h, m, sec = duration.groups() if duration else (0, 0, 0)   # a picture has no duration ("Duration: N/A"), as with ffprobe
    turned = re.search(r"rotation of (-?\d+)", report)
    sides = ((int(size[1]), int(size[2])) if size else (0, 0))[::-1 if turned and abs(int(turned[1])) % 180 == 90 else 1]
    fps = re.search(r"Video: .*? (\d+\.?\d*) fps", report)
    sar = re.search(r"Video: .*?SAR (\d+):(\d+)", report)
    return {"seconds": int(h) * 3600 + int(m) * 60 + float(sec), "width": sides[0], "height": sides[1], "audio": "Audio:" in report,
            "fps": float(fps[1]) if fps else 0.0, "sar": int(sar[1]) / int(sar[2]) if sar and int(sar[1]) and int(sar[2]) else 1.0,
            "marked": re.search(rf"comment\s*: {WATERMARK_TAG}", report) is not None}


# A frame as shown: an attached camera file can have pixels that are not square. The width is capped because the pixel
# ratio is a header field: a 130 KB 3840x2160 file marked 8:1 made a 30720 px wide frame and took 3.9 GB.
SHOWN = "scale='min(iw*sar,8192)':ih"


PREVIEW = SHOWN + ",scale='min(iw,1920)':'min(ih,1920)':force_original_aspect_ratio=decrease,setsar=1"


def last_frame(video: Path, out: Path, *, preview: bool = False) -> Path:
    display = PREVIEW if preview else SHOWN
    last_only = f"settb=AVTB,setpts=1,fps=1:round=down:eof_action=pass,{display}"
    grab = ["-i", str(video), "-vf", last_only, "-frames:v", "1", "-update", "1", "-q:v", "2", str(out)]
    try:
        _ffmpeg(["-sseof", "-1", *grab])
    except RuntimeError:
        pass
    if not (out.exists() and out.stat().st_size):   # sound that runs past the picture: the last second holds no frame
        _ffmpeg(grab)
    if not (out.exists() and out.stat().st_size):
        raise RuntimeError("ffmpeg found no video frame")
    return out


def first_frame(video: Path, out: Path, at: float = 0.0, *, preview: bool = False) -> Path:
    """The end frame of a clip made to fit before this one; or the frame at a later second."""
    display = PREVIEW + ",format=pix_fmts=yuvj420p|yuvj422p|yuvj444p|yuvj440p" if preview else SHOWN
    no_picture = f'No picture at {at:g} s. Use at_seconds="last" to see the final frame.'
    try:
        _ffmpeg(["-ss", str(at), "-i", str(video), "-vf", display, "-frames:v", "1", "-q:v", "2", str(out)])
    except RuntimeError as error:
        if preview and (
            "Output file is empty, nothing was encoded" in str(error)
            or "Nothing was written into output file, because at least one of its streams received no packets" in str(error)
        ):
            raise ValueError(no_picture) from None
        raise
    if not out.exists():
        if preview:
            raise ValueError(no_picture)
        raise RuntimeError("ffmpeg found no video frame")
    return out


def video_info(video: Path) -> dict:
    info = probe(video)
    if not info["width"]:
        raise ValueError("This file has no picture.")
    if not info["seconds"]:
        info["seconds"] = played_seconds(_ffmpeg(["-i", str(video), "-f", "null", "-"], capture=True))
    return info


def contact_sheet(video: Path, out: Path, start: float = 0.0, end: float | None = None) -> tuple[list[float], dict]:
    """Frames of the video from `start` to `end`, evenly spaced, in one picture, left to right and then down, each marked with
    its second. Returns those seconds and the full file's properties, even when the sheet covers only a part."""
    from PIL import Image, ImageDraw, ImageFont

    info = video_info(video)
    length = info["seconds"]
    end = length if end is None else min(end, length)
    if not 0 <= start < end:
        raise ValueError(f"start_seconds {start:g} and end_seconds {end:g} do not give a part of the {length:.1f} s video.")
    shape = info["width"] * info["sar"] / info["height"]
    across, down = (4, 4) if shape > 1.2 else (5, 3) if shape > 0.8 else (6, 2)
    wide = 1536 // across
    step = (end - start) / (across * down)
    with tempfile.TemporaryDirectory() as folder:   # the middle frame of each step
        _ffmpeg(["-ss", f"{start + step / 2:.3f}", "-t", f"{end - start - step / 2:.3f}", "-i", str(video), "-an", "-vf",
                 f"setpts=PTS-STARTPTS,fps={1 / step:.6f}:round=up,{SHOWN},scale={wide}:-2,setsar=1", "-frames:v", str(across * down), f"{folder}/%03d.png"])
        frames = [Image.open(file).convert("RGB") for file in sorted(Path(folder).glob("*.png"))]
    if not frames:
        raise RuntimeError("ffmpeg found no video frame")
    high = frames[0].height
    sheet = Image.new("RGB", (wide * across, high * math.ceil(len(frames) / across)))
    font, times = ImageFont.truetype(str(FONT_DIR / TEXT_FONTS[0]), 20), []
    for n, frame in enumerate(frames):
        times.append(round(start + (n + 0.5) * step, 2))
        ImageDraw.Draw(frame).text((6, 4), f"{times[-1]:g} s", font=font, fill="white", stroke_width=3, stroke_fill="black")
        sheet.paste(frame, (n % across * wide, n // across * high))
    sheet.save(out, quality=85)
    return times, info


_TEXT_SAMPLE_SIZE = 96
_TEXT_SAMPLE_RATE = 2


def cut_times(video: Path, start: float = 0.0, end: float | None = None, *, text_samples: Path | None = None) -> list[float]:
    """The seconds at which the picture cuts to another shot, from `start` to `end`."""
    part = ["-ss", f"{start:.3f}", *(["-t", f"{end - start:.3f}"] if end is not None else [])]
    cuts = "select='gt(scene,0.25)',showinfo"
    if text_samples is None:
        filters = ["-an", "-vf", f"scale=320:-2,{cuts}", "-f", "null", "-"]
    else:
        samples = f"fps={_TEXT_SAMPLE_RATE},scale={_TEXT_SAMPLE_SIZE}:{_TEXT_SAMPLE_SIZE}:flags=area,format=gray"
        filters = ["-filter_complex", f"[0:v]scale=320:-2,split[for_cuts][for_text];[for_cuts]{cuts}[cuts];[for_text]{samples}[detail]",
                   "-map", "[cuts]", "-an", "-f", "null", "-", "-map", "[detail]", "-an", "-f", "rawvideo", str(text_samples)]
    report = _ffmpeg([*part, "-i", str(video), *filters], capture=True)
    return [round(start + float(at), 2) for at in re.findall(r"pts_time:(\d+\.?\d*)", report)]


def played_seconds(report: str) -> float:
    """How far ffmpeg got in the file it played, from its report."""
    times = re.findall(r"time=(\d+):(\d+):(\d+\.?\d*)", report)
    return sum(float(part) * unit for part, unit in zip(times[-1], (3600, 60, 1))) if times else 0.0


def length(file: Path) -> float:
    # no length in the header, as in a browser recording: play the file through for it
    return probe(file)["seconds"] or played_seconds(_ffmpeg(["-i", str(file), "-f", "null", "-"], capture=True))


def trim(source: Path, out: Path, start: float = 0.0, end: float | None = None) -> Path:
    """The part of a video or sound file from `start` to `end` seconds, cut frame-exact (re-encoded), sound kept."""
    seconds = length(source)
    end = seconds if end is None or end > seconds else end
    if not 0 <= start < end:
        raise ValueError(f"start {start} and end {end} do not give a part of the {seconds:.1f} s file")
    if out.suffix.lower() in (".m4a", ".mp3", ".wav"):
        codec = {".wav": ["-c:a", "pcm_s16le"], ".mp3": ["-c:a", "libmp3lame", "-q:a", "2"]}.get(out.suffix.lower(), ["-c:a", "aac"])
        _ffmpeg(["-ss", f"{start:.3f}", "-i", str(source), "-t", f"{end - start:.3f}", "-vn", *codec, str(out)])
    else:
        _ffmpeg(["-ss", f"{start:.3f}", "-i", str(source), "-t", f"{end - start:.3f}", *H264,
                 "-vf", "scale=trunc(iw/2)*2:trunc(ih/2)*2", "-pix_fmt", "yuv420p", "-c:a", "aac", str(out)])   # x264 needs even sides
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
    if not re.fullmatch(r"(#|0x)?[0-9A-Fa-f]{6,8}|[a-z]+", color):   # it goes into the filter graph as written
        raise ValueError("color is a code like 0x1B2A4A or a name like black")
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
    blur = min(20, (min(target_w, target_h) - 1) // 4)   # ffmpeg refuses a radius of half the colour plane's short side or more
    return f"split[a][b];[a]{cover},boxblur={blur}:2[bg];[b]{inside}[fg];[bg][fg]overlay=(W-w)/2:(H-h)/2", "fill"


def join(files: list[Path], out: Path, audio: bool = True, size: tuple[int, int] | None = None, gains: list[float] | None = None,
         up_to: int = 0, lengths: list[float] | None = None) -> Path:
    """Hard cuts, in the order given. Every clip is fitted to `size` (default: the first clip's size) and to the first clip's frame rate, and gets a sound track.
    A clip of another shape is cropped to fill the frame, or filled with a blur when a crop loses too much (frame_filter).
    up_to: without `size`, a later clip larger than the first raises the frame, keeping the first clip's shape, to that
    clip's long side, stopping at a long side of up_to and a short side of 9/16 of it (1280: 720p).
    audio=False: every clip is made silent. gains: dB for each clip's sound. lengths: gets the seconds each clip lasts in the film: a generated
    clip's file is up to 0.13 s longer than its picture, which put the later lines and words of a film half a second late."""
    infos = [probe(f) for f in files]
    if any(not i["width"] for i in infos):
        raise ValueError("Some files have no picture.")
    for info in infos:   # as shown: an attached camera file can have pixels that are not square, and each clip's graph makes them square
        info["width"] = round(info["width"] * info["sar"])
    width, height = size or (infos[0]["width"] - infos[0]["width"] % 2, infos[0]["height"] - infos[0]["height"] % 2)
    if up_to and not size:
        longest = min(up_to, max(max(i["width"], i["height"]) for i in infos))
        grow = max(1.0, min(longest / max(width, height), up_to * 9 / 16 / min(width, height)))
        width, height = round(width * grow / 2) * 2, round(height * grow / 2) * 2
    with tempfile.TemporaryDirectory() as folder:   # the working files go even when a step fails
        parts = []
        for i, (file, info) in enumerate(zip(files, infos)):
            part = Path(folder) / f"part{i}.mov"
            silent = ["-i", str(file), "-f", "lavfi", "-i", "anullsrc=r=48000:cl=stereo", "-map", "0:v:0", "-map", "1:a:0", "-shortest"]
            # apad + -shortest: the sound ends with the picture, or the next clip would start late and the picture freeze
            sound = ["-i", str(file), "-af", f"volume={gains[i] if gains else 0:.2f}dB,apad", "-shortest"] if audio and info["audio"] else silent
            graph, _ = frame_filter(info["width"], info["height"], width, height)
            # -t: -shortest alone let the endless sound of a still 1080p card run 15 s past its 3 s picture
            length = ["-t", f"{info['seconds']:.3f}"] if info["seconds"] else []
            _ffmpeg([*sound, *length, "-vf", f"scale=iw*sar:ih,setsar=1,{graph},fps={infos[0]['fps'] or 24:.3f},format=yuv420p",
                     *H264, "-c:a", "pcm_s16le", "-ar", "48000", "-ac", "2", str(part)])
            parts.append(part)
            if lengths is not None:
                lengths.append(probe(part)["seconds"])
        listing = Path(folder) / "parts.txt"
        listing.write_text("".join(f"file '{p}'\n" for p in parts))
        # the sound is encoded once, here: copying each part's AAC added some 30 ms of delay at every cut, and lips fell behind
        _ffmpeg(["-f", "concat", "-safe", "0", "-i", str(listing), "-c:v", "copy", "-af", "aresample=async=1:first_pts=0", "-c:a", "aac",
                 *(["-metadata", f"comment={WATERMARK_TAG}"] if all(i["marked"] for i in infos) else []), str(out)])
    return out


def reframe(source: Path, aspect: str, out: Path, how: str = "auto", focus: float = 0.5, color: str = "black") -> dict:
    """A picture or video of another shape put into `aspect`: crop (edges cut) or fill (whole picture over a blur).
    auto: crop when it loses 20% or less, else fill. Keeps the sound. Returns the new size and the way used."""
    info = probe(source)
    if not info["width"]:
        raise ValueError("This file has no picture.")
    ratio = {"16:9": 16 / 9, "9:16": 9 / 16, "1:1": 1.0}[aspect]
    info["width"] = round(info["width"] * info["sar"])   # as shown; the graph starts by making the pixels square
    long_side = (min if ratio == 1 else max)(info["width"], info["height"])   # a square from the long side would be scaled up
    if ratio >= 1:
        target = (long_side - long_side % 2, round(long_side / ratio / 2) * 2)
    else:
        target = (round(long_side * ratio / 2) * 2, long_side - long_side % 2)
    graph, way = frame_filter(info["width"], info["height"], *target, how, focus, color)
    graph = f"scale=iw*sar:ih,setsar=1,{graph}"
    if out.suffix.lower() in (".jpg", ".jpeg", ".png", ".webp"):
        _ffmpeg(["-i", str(source), "-vf", graph, "-frames:v", "1", str(out)])
    else:
        _ffmpeg(["-i", str(source), "-vf", f"{graph},format=yuv420p", *H264, "-c:a", "aac", str(out)])
    return {"width": target[0], "height": target[1], "way": way, "lost": round(crop_share(info["width"], info["height"], *target), 2) if way == "crop" else 0}


def join_audio(files: list[Path], out: Path) -> Path:
    """Sound files end to end into one file (.m4a, .mp3 or .wav by the suffix of `out`)."""
    inputs, chain = [], []
    for i, file in enumerate(files):
        inputs += ["-i", str(file)]
        chain.append(f"[{i}:a]aresample=48000,aformat=channel_layouts=stereo[a{i}]")
    chain.append("".join(f"[a{i}]" for i in range(len(files))) + f"concat=n={len(files)}:v=0:a=1[a]")
    codec = {".wav": ["-c:a", "pcm_s16le"], ".mp3": ["-c:a", "libmp3lame", "-q:a", "2"]}.get(out.suffix.lower(), ["-c:a", "aac", "-b:a", "192k"])
    _ffmpeg([*inputs, "-filter_complex", ";".join(chain), "-map", "[a]", "-vn", *codec, str(out)])
    return out


def add_sound(video: Path, sound: Path, out: Path, keep_own: bool = True, volume: float = 1.0) -> Path:
    """`sound` laid on a video from its start, at `volume` (1 = as it is). An H.264 picture is copied as it is, any other is encoded as H.264; the sound is
    cut, or followed by silence, to the video's length. keep_own: the video's own sound stays, mixed with the new one."""
    info = probe(video)
    if not info["width"]:
        raise ValueError("This file has no picture.")
    new = f"[1:a]aresample=48000,aformat=channel_layouts=stereo,volume={volume:.3f},apad"
    if keep_own and info["audio"]:   # first_pts=0 and apad: own sound that starts late or ends early does not move or cut the new one
        new += "[new];[0:a]aresample=48000:async=1:first_pts=0,aformat=channel_layouts=stereo,apad[own];[own][new]amix=inputs=2:normalize=0"
    # an attached WebM or MOV can hold VP8 or ProRes, which MP4 cannot take, or VP9 or HEVC, which not every player shows
    picture = (["-c:v", "copy"] if "Video: h264" in _ffmpeg(["-i", str(video)], capture=True)
               else ["-vf", "scale=trunc(iw/2)*2:trunc(ih/2)*2,format=yuv420p", *H264])
    # alimiter: sounds summed, or one raised by `volume`, would clip. -shortest: both sounds are endless, so the picture sets the length
    _ffmpeg(["-i", str(video), "-i", str(sound), "-filter_complex", f"{new},alimiter=limit=0.89:level=0[a]", "-map", "0:v:0", "-map", "[a]",
             *picture, "-c:a", "aac", "-b:a", "192k", "-shortest", str(out)])
    return out


# A film's sound, in layers: 1 the narrator, 2 the music, 3 the clips' own sound. A layer is lowered only under a higher one.
# The levels are the interns', set by ear over their test films and measured (ENG-7084, their #241).
MUSIC_UNDER_SPEECH_DB = 9    # music under the narrator (18, then 12, left too little music)
MUSIC_RISE_DB = 6            # how much it comes up while the narrator is silent: at one level all through, a pause sounded empty
MUSIC_EVEN = "acompressor=threshold=0.01:ratio=4:attack=300:release=1500:detection=rms:knee=6"   # one generated track was 25 dB quieter for its first 13 s: nobody heard it under the voice
MUSIC_SPARE_SECONDS = 20     # a track no more than this longer than the film was made for it, so it ends with it; a whole song plays from its start
EFFECTS_UNDER_DB = 10        # the clips' own sound under narration or music
MATCH_DB = 10                # the most the narrator is turned down to the level of people speaking in the clips
TARGET_LUFS = -16.0          # the whole film: social video
SPEECH_RAISE_DB = 15         # the most a clip in which people speak is raised: more brings up the noise of one where nobody is heard
DUCK_RAMP = 0.3              # seconds to go down or up
DUCK_BRIDGE = 1.0            # a gap shorter than this between two lines stays lowered (no pumping)




def wav_seconds(head: bytes) -> float | None:
    """A WAV recording's length, from the first bytes of the file; None when they do not say."""
    if head[:4] != b"RIFF" or head[8:12] != b"WAVE":
        return None
    at, rate = 12, 0
    while at + 8 <= len(head):
        chunk, size = head[at:at + 4], struct.unpack_from("<I", head, at + 4)[0]
        if chunk == b"fmt " and at + 20 <= len(head):
            rate = struct.unpack_from("<I", head, at + 16)[0]   # bytes a second
        elif chunk == b"data":   # a recording written as a stream leaves the size at 0 or all ones
            return size / rate if rate and 0 < size < 0xFFFFFFFF else None
        at += 8 + size + size % 2
    return None


def loudness(file: Path, seconds: float | None = None, without: str = "") -> float | None:
    """Integrated loudness in LUFS of the file, or of its first `seconds`; None when nothing is heard.
    without: an ffmpeg expression of t that is 1 where the sound is not counted."""
    cut = ["-t", f"{seconds:.3f}"] if seconds else []
    heard = f"volume='1-{without}':eval=frame,ebur128" if without else "ebur128"
    found = re.findall(r"I:\s+(-?\d+\.?\d*) LUFS", _ffmpeg([*cut, "-i", str(file), "-af", heard, "-vn", "-f", "null", "-"], capture=True))
    return float(found[-1]) if found and float(found[-1]) > -69 else None


def sound_end(file: Path, *, exact_tail: bool = False) -> float:
    """The second the sound ends. For a tight fit, verify the silence reaches the end of the recording."""
    silence_filter = "silencedetect=n=-40dB:d=0.05"
    filters = f"asetpts=N/SR/TB,{silence_filter},ashowinfo" if exact_tail else silence_filter
    report = _ffmpeg(["-i", str(file), "-vn", "-af", filters, "-f", "null", "-"], capture=True)
    total = played_seconds(report)   # not from the header: some MP3s give a wrong length there, a browser recording none
    if exact_tail:
        frames = re.findall(r"rate:(\d+) nb_samples:(\d+)", report)
        if not frames:
            raise ValueError("Could not measure the end of a recorded narration line.")
        total = math.fsum(int(samples) / int(rate) for rate, samples in frames)
    marks = re.findall(r"silence_(start|end): (-?\d+\.?\d*)", report)
    if marks and marks[-1][0] == "end":
        silence_end = float(marks[-1][1])
        trailing = abs(total - silence_end) <= 0.0005 if exact_tail else silence_end > total - 0.1
        if trailing:
            marks.pop()
    return max(0.0, float(marks[-1][1])) if marks and marks[-1][0] == "start" else total


def late_lines(lines: list[tuple[Path, float]], seconds: float, *, speech_durations: list[float] | None = None,
               tolerance: float = 0.1, end_at: float | None = None) -> str | None:
    """When each of the narrator's lines is spoken, if one still is when the next starts or a film of `seconds` ends. lines: as for film_sound."""
    up = lambda value: f"{math.ceil(round(value * 10, 2)) / 10:g}"   # so that a line can start at the second another is said to end
    late, told, order = False, [], sorted(range(len(lines)), key=lambda n: lines[n][1])
    deadline = seconds if end_at is None else end_at
    for n, after in zip(order, [*order[1:], None]):
        file, at = lines[n]
        end = at + (sound_end(file) if speech_durations is None else speech_durations[n])
        over = end - (deadline if after is None else lines[after][1])
        told.append(f"line {n + 1} from {at:g} to {up(end)} s")
        if over > tolerance:
            late = True
            told[-1] += f" ({up(over)} s {'past the end' if after is None else f'into line {after + 1}'})"
    return f"{', '.join(told)}, and the film ends at {seconds:.1f} s" if late else None


def fit_narration_starts(starts: list[float], speech_durations: list[float], clip_windows: list[tuple[float, float]],
                         seconds: float) -> list[float] | None:
    """Keep voiceover in clip order at the mixer's millisecond precision."""
    max_shift = 500
    requested = [at * 1000 for at in starts]
    durations = [math.ceil(seconds * 1000 - 1e-7) for seconds in speech_durations]
    order = sorted(range(len(starts)), key=lambda i: (clip_windows[i][0], starts[i]))
    first_allowed = [math.ceil(max(at - max_shift, clip_start * 1000) - 1e-7)
                     for at, (clip_start, _) in zip(requested, clip_windows)]
    last_allowed = [min(math.floor(at + max_shift + 1e-7), math.ceil(clip_end * 1000 - 1e-7) - 1)
                    for at, (_, clip_end) in zip(requested, clip_windows)]
    end = math.floor(seconds * 1000 + 1e-7)

    for gap in (80, 0):
        latest = [0] * len(starts)
        next_start = end
        for i in reversed(order):
            latest[i] = min(last_allowed[i], next_start - durations[i])
            next_start = latest[i] - gap

        fitted = [0] * len(starts)
        next_start = 0
        for i in order:
            earliest = max(first_allowed[i], next_start)
            if earliest > latest[i]:
                break
            fitted[i] = max(earliest, min(round(requested[i]), latest[i]))
            next_start = fitted[i] + durations[i] + gap
        else:
            return [math.nextafter(at / 1000, math.inf) for at in fitted]
    return None


def speech_gains(clips: list[Path], talking: list[int], music: bool) -> list[float]:
    """dB for each clip of a film, for join. A video model's voices came out 23 dB apart from clip to clip, so each clip in which
    people speak (`talking`, numbers from 1) goes to TARGET_LUFS. Any other goes under the music, or is at most as loud as they are."""
    def gain(clip: Path, talks: bool) -> float:
        to_target = TARGET_LUFS - (loudness(clip) or TARGET_LUFS)
        return min(SPEECH_RAISE_DB, to_target) if talks else -EFFECTS_UNDER_DB if music else min(0.0, to_target)
    return [gain(clip, n in talking) for n, clip in enumerate(clips, 1)]


def film_sound(film: Path, lines: list[tuple[Path, float]], music: Path | None, out: Path, music_volume: float = 1.0,
               clips_talk: bool = False, *, compensate_latency: bool = False) -> Path:
    """A film's sound track mixed from its layers and set to TARGET_LUFS. lines: the narrator's lines, each a file and the second
    it starts. The music is set MUSIC_UNDER_SPEECH_DB under the measured voice, comes up while no line plays, and its ending is the film's; the film's own sound goes
    EFFECTS_UNDER_DB down while a line plays, and all through when there is music too. clips_talk: people speak in the clips: the
    narrator is set to their level, the music goes under both, and the film's own sound is lowered only while a line plays.
    music_volume: times the level set this way."""
    info = probe(film)
    seconds, work = info["seconds"], out.parent
    fit = f"aresample=48000:async=1:first_pts=0,aformat=channel_layouts=stereo,apad=whole_dur={seconds:.3f},atrim=0:{seconds:.3f}"
    inputs, chain, spans, under, voice = ["-i", str(film)], [], [], "0", None
    said = loudness(film) if clips_talk else None
    if lines:
        speech = mix_audio([{"file": file, "at": at} for file, at in lines], work / "speech.wav", seconds,
                           compensate_latency=compensate_latency)
        for start, end in sorted((at, at + probe(file)["seconds"]) for file, at in lines):   # merged: a short gap stays lowered
            spans = [*spans[:-1], (spans[-1][0], max(spans[-1][1], end))] if spans and start - spans[-1][1] < DUCK_BRIDGE else [*spans, (start, end)]
        under = "max(" * (len(spans) - 1) + ",".join(   # 1 while a line plays, 0 elsewhere, a linear ramp at each edge
            f"clip(min((t-{a - DUCK_RAMP:.3f})/{DUCK_RAMP},({b + DUCK_RAMP:.3f}-t)/{DUCK_RAMP}),0,1)" + (")" if n else "") for n, (a, b) in enumerate(spans))
        voice = loudness(speech)
        inputs += ["-i", str(speech)]
        chain.append(f"[1:a]{fit},volume={said - voice if said is not None and voice is not None else 0:.2f}dB[l0]")
    if said is not None:
        voice = said
    if music:
        # Tracks end by themselves, up to 7 s before the length that was asked for. That ending is put at the film's end: a track cut
        # there stops in the middle of a bar, and one that ended earlier left a film silent for its last seconds
        ends = sound_end(music)
        skip = ends - seconds if 0 < ends - seconds <= MUSIC_SPARE_SECONDS else 0.0
        _ffmpeg(["-ss", f"{skip:.3f}", "-i", str(music), "-t", f"{seconds:.3f}", "-vn", *(["-af", MUSIC_EVEN] if voice is not None else []), "-c:a", "pcm_f32le", str(used := work / "music.wav")])
        fade = 0.5 if skip and probe(music)["seconds"] - ends > 0.2 else 2.0   # its own ending needs no fade
        track = loudness(used)
        # a steady bed under the voice, however loud either file came out
        level = music_volume * (10 ** ((voice - MUSIC_UNDER_SPEECH_DB - track) / 20) if voice is not None and track is not None else 1.0)
        inputs += ["-i", str(used)]
        rise = f"*(1+{10 ** (MUSIC_RISE_DB / 20) - 1:.4f}*(1-{under}))" if lines and not clips_talk else ""
        chain.append(f"[{len(chain) + 1}:a]{fit},volume='{level:.4f}{rise}':eval=frame,afade=t=in:d=0.5,afade=t=out:st={max(0, seconds - fade):.2f}:d={fade}[l{len(chain)}]")
    if info["audio"]:
        depth = 1 - 10 ** (-EFFECTS_UNDER_DB / 20)
        chain.append(f"[0:a]{fit},volume='1-{depth:.4f}*({under if clips_talk or not music else '1'})':eval=frame[l{len(chain)}]")
    mix = work / "mix.wav"
    _ffmpeg([*inputs, "-filter_complex", ";".join(chain) + ";" + "".join(f"[l{i}]" for i in range(len(chain)))
             + f"amix=inputs={len(chain)}:normalize=0[a]", "-map", "[a]", "-vn", "-c:a", "pcm_f32le", "-t", f"{seconds:.3f}", str(mix)])   # float: a sum over full level is not cut flat before the limiter
    before = loudness(mix)
    gain = 0 if before is None else TARGET_LUFS - before
    if not lines and not music and not clips_talk:
        gain = min(gain, SPEECH_RAISE_DB)
    if music and not lines and loudness(film) is None:   # the music alone (joined clips get a silent track): the set loudness would undo
        # a quieter music_volume. Never louder: a song past the set loudness is squashed
        gain += min(0.0, 20 * math.log10(music_volume))
    limiter = "alimiter=limit=0.89:level=0" + (":latency=1" if compensate_latency else "")
    _ffmpeg(["-i", str(film), "-i", str(mix), "-map", "0:v:0", "-map", "1:a", "-c:v", "copy",
             "-af", f"volume={gain:.2f}dB,{limiter}", "-c:a", "aac", "-b:a", "192k",
             "-t", f"{seconds:.3f}", str(out)])
    return out


TEXT_PLACES = {"top": 0.15, "caption_high": 0.29, "middle": 0.5, "caption": 0.69, "bottom": 0.80}     # where the middle of the text is, as a share of the height
NO_FIT = "A text does not fit in the picture. Use fewer words or a smaller size, or split it into several texts."
TEXT_SIZES = {"small": 0.032, "normal": 0.052, "large": 0.075}   # letter height, as a share of the short side
FONT_DIR = Path(__file__).with_name("fonts")   # open licences beside them
# the first with every letter of a text draws it: Latin; Greek, Cyrillic and Vietnamese; Armenian; Chinese, Japanese and Korean.
# Only scripts whose letters stand alone: Pillow would draw joined letters apart, see JOINED_FONTS
TEXT_FONTS = ("ArchivoBlack-Regular.ttf", "NotoSans-Black.ttf", "NotoSansArmenian-Black.ttf", "NotoSansCJK-Black.ttc")
# scripts whose letters join, drawn by ffmpeg's subtitle renderer: their letters, the font and its name
JOINED_FONTS = (("[\u0600-\u06ff\u0750-\u077f\ufb50-\ufdff\ufe70-\ufefc]", "NotoSansArabic-Black.ttf", "Noto Sans Arabic Black"),   # Persian and Urdu too
                ("[\u0900-\u0963\u0966-\u097f]", "NotoSansDevanagari-Black.ttf", "Noto Sans Devanagari Black"),   # Hindi, Marathi and Nepali. Not the full stops । ॥, which the next ones use too
                ("[\u0980-\u09ff]", "NotoSansBengali-Black.ttf", "Noto Sans Bengali Black"),
                ("[\u0a80-\u0aff]", "NotoSansGujarati-Black.ttf", "Noto Sans Gujarati Black"),
                ("[\u0b80-\u0bff]", "NotoSansTamil-Black.ttf", "Noto Sans Tamil Black"),
                ("[\u0c80-\u0cff]", "NotoSansKannada-Black.ttf", "Noto Sans Kannada Black"))
ABOVE, BELOW = 1.9, 1.0   # the room these get around the baseline, in letter sizes: stacked marks go past the fonts' own
KANA, HANGUL, HAN = "\u3040-\u30ff\uff66-\uff9f", "\uac00-\ud7a3", "\u3005\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff\U00020000-\U0003ffff"
WAYS = 8   # so many commas or pauses back are weighed for each pause of a voice: a long line takes no longer than it must
STOPS = ",.!?;:…—，。！？；：、؟،؛۔।"
NO_SPACES = KANA + HAN   # Chinese and Japanese: a line can break at any letter
OPENS, CLOSES = "（「『【《〈〔", "）」』】》〉〕、。，．！？：；…”’!?,.:;)%ーぁぃぅぇぉっゃゅょァィゥェォッャュョ々ｧ-ｰﾞﾟ・･·ヵヶゝゞヽヾ〜～"   # but not after, or before, these
WIDE_STOPS = "）」』】》〉〕、。，．！？：；"   # a line can break after these in a list of Latin names too
PIECES = re.compile(rf"\s*(?:[{OPENS}“‘(]*[{NO_SPACES}][{CLOSES}]*|[{OPENS}]*[^\s{OPENS}{NO_SPACES}{WIDE_STOPS}]+[{WIDE_STOPS}]*|\S)")


def _cjk_face(text: str, others: str) -> int:
    """Which shapes of the CJK font file to draw `text` with: 0 Japanese, 1 Korean, 2 Simplified and 3 Traditional Chinese.
    Chinese characters alone can be any of these: then the video's other texts tell, or a character only one of them has."""
    def fits(words: str, codec: str) -> bool:   # each country's codec has the characters it writes with
        try:
            "".join(re.findall(f"[{HAN}]", words)).encode(codec)
        except UnicodeEncodeError:
            return False
        return True

    kana = "[\u3041-\u3096\u30a1-\u30fa\uff66-\uff6f\uff71-\uff9d]"   # not ・ and ー, which Chinese has too
    if script := re.search(f"({kana})|[{HANGUL}]", text):
        return 0 if script[1] else 1
    if not re.search(f"[{HAN}]", text) or re.search(kana, others) and fits(text, "cp932"):   # with no Chinese characters: the Chinese shapes have wide quotes
        return 0
    if re.search(f"[{HANGUL}]", others) and fits(text, "euc_kr"):
        return 1
    for words in (text, others):
        simplified, traditional = fits(words, "gb2312"), fits(re.sub("[着衞]", "", words), "big5")   # Hong Kong writes these two; big5 lacks them
        if simplified != traditional:
            return 2 if simplified else 3
        if not simplified:
            return 0 if fits(words, "cp932") else 3 if fits(words, "big5hkscs") else 2
    return 2


def _missing(font, text: str) -> list[str]:
    """The letters of `text` the font does not have."""
    def drawn(letter: str) -> bytes | None:
        try:
            return bytes(font.getmask(letter))
        except OSError:   # too wide for Pillow, as \ufdfd is, so the font has it
            return None

    blank = drawn("\U0010ffff")   # what the font draws for a letter it does not have
    return sorted(c for c in set(text) if not c.isspace() and drawn(c) == blank)


def _no_letter(missing: list[str]) -> ValueError:
    return ValueError(f"The text font has no letter for: {' '.join(missing)}. One text can have Latin letters, digits and most common signs, "
                      "with one of: Greek and Cyrillic; Armenian; Arabic, Persian and Urdu; Hindi; Bengali; Gujarati; Tamil; Kannada; Chinese, Japanese and Korean.")


class _EmojiFont:
    """Measure and draw the same runs of ordinary text and individual pictographs."""

    def __init__(self, base, emoji, pictographs: list[str]):
        self.base = base
        self.emoji = emoji
        self.index = base.index
        self.pictographs = set(pictographs)

    def runs(self, text: str):
        for pictograph, chars in itertools.groupby(text, key=self.pictographs.__contains__):
            if pictograph:
                for char in chars:
                    yield self.emoji, char
            else:
                yield self.base, "".join(chars)

    def getlength(self, text: str) -> float:
        return sum(font.getlength(run) for font, run in self.runs(text))


def _draw_text(draw, xy, text: str, font, **style) -> None:
    if not isinstance(font, _EmojiFont):
        draw.text(xy, text, font=font, **style)
        return
    x, y = xy
    for face, run in font.runs(text):
        draw.text((x, y), run, font=face, **style)
        x += face.getlength(run)


def _text_font(text: str, points: int, others: str, allow_emoji: bool):
    """Use the first font that covers the text, or fill pictograph gaps with Noto Emoji."""
    from PIL import ImageFont

    lacks, symbol_gaps = [], []
    for name in TEXT_FONTS:
        font = ImageFont.truetype(str(FONT_DIR / name), points, index=_cjk_face(text, others) if name.endswith(".ttc") else 0)
        missing = sorted({*_missing(font, text), *filter(unicodedata.combining, text)})   # Pillow draws a loose accent beside its letter
        if not missing:
            return font
        lacks.append(missing)
        if allow_emoji and all(unicodedata.category(c)[0] in "PS" for c in missing):
            symbol_gaps.append((font, missing))
    if symbol_gaps:
        emoji = ImageFont.truetype(str(FONT_DIR / "NotoEmoji[wght].ttf"), round(points * 0.8))
        emoji.set_variation_by_axes([700])
        for font, missing in symbol_gaps:
            if not _missing(emoji, "".join(missing)):
                return _EmojiFont(font, emoji, missing)
    raise _no_letter(min(lacks, key=len))


def _joined_lines(text: str, size: tuple[int, int], share: float) -> tuple[list, int, int] | None:
    """If `text` has letters that join: a picture of each line it wraps to, where the baseline is in it, and the line
    height. The same look, wrapping and errors as text_lines and _text_png."""
    import imageio_ffmpeg
    from PIL import Image, ImageFont

    text = "".join(c for c in unicodedata.normalize("NFC", text.strip()) if unicodedata.category(c) != "Cf" or c in "\u200c\u200d\u06dd\u0600\u0601\u0602\u0603\u0604\u0605")   # two that say which letters join, and visible signs
    text = re.sub("[\ufe00-\ufe0f]", "", text)
    script = next((s for s in JOINED_FONTS if re.search(s[0], text)), None)
    if script is None:
        return None
    letters, file, name = script
    width, height = size
    points = round(min(width, height) * share)
    if missing := _missing(ImageFont.truetype(str(FONT_DIR / file), points), re.sub("[\u200c\u200d]", "", text)):
        raise _no_letter(missing)
    words = text.replace("\\", "\\\u2060").replace("{", "\\{").replace("}", "\\}")   # else a typed \N or {...} is a command
    lines = [line.strip() or "\u200c" for line in words.splitlines()]   # an empty line would be half as high
    if "Arabic" in name:   # each reads from the right if it starts in Arabic, or has mostly Arabic after an English name
        lines = [("\u200f" if re.match(f"[^A-Za-z]*?{letters}", line) or len(re.findall(letters, line)) >= len(re.findall("[A-Za-z]", line)) else "\u200e") + line
                 for line in lines]
    joined = "\\N".join(lines)
    row, margin = round(points * (ABOVE + BELOW)), round(width * 0.08)
    font = bytearray((FONT_DIR / file).read_bytes())
    metrics = struct.unpack_from(">I", font, font.index(b"OS/2") + 8)[0]   # the renderer takes a line's room from this table
    struct.pack_into(">HH", font, metrics + 74, round(ABOVE * 1000), round(BELOW * 1000))   # these fonts have 1000 units to a letter size
    with tempfile.TemporaryDirectory() as folder:   # with the one font: the renderer reads every font of its folder
        (Path(folder) / file).write_bytes(font)
        (Path(folder) / "text.ass").write_text(f"""[Script Info]
ScriptType: v4.00+
PlayResX: {width}
PlayResY: {height * 2}
WrapStyle: 0
YCbCr Matrix: None

[V4+ Styles]
Format: Name, Fontname, Fontsize, PrimaryColour, OutlineColour, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding
Style: Text,{name},{row},&H00FFFFFF,&H00000000,1,{max(2, round(points * 0.09))},0,8,{margin},{margin},0,-1

[Events]
Format: Start, End, Style, Text
Dialogue: 0:00:00.00,0:00:09.00,Text,{joined}
""", encoding="utf-8")
        # the ffmpeg on the PATH can be built without the subtitle renderer
        _ffmpeg(["-f", "lavfi", "-i", f"color=black@0:s={width}x{height * 2},format=rgba", "-vf", f"ass='{folder}/text.ass':fontsdir='{folder}':alpha=1",
                 "-frames:v", "1", f"{folder}/text.png"], exe=imageio_ffmpeg.get_ffmpeg_exe())
        with Image.open(f"{folder}/text.png") as picture:
            image = picture.convert("RGBA")
    left, _, right, bottom = image.getbbox() or (0, 0, 0, 0)
    lines = [image.crop((0, i * row, width, (i + 1) * row)) for i in range(math.ceil(bottom / row))]
    inks = [box for line in lines if (box := line.getbbox())]
    first, last = min((box[1] for box in inks), default=1) - 1, max((box[3] for box in inks), default=0) + 1
    line_height = max(round(points * 1.6), last - first)   # so the marks of one line are not over those of the next
    if line_height * len(lines) > height - points or right - left > width * 0.96:
        raise ValueError(NO_FIT)
    return [line.crop((0, first, width, last)) for line in lines], round(points * ABOVE) - first, line_height


def check_text(text: str, size: tuple[int, int], share: float) -> None:
    """ValueError if `text` cannot be drawn on a picture of `size`."""
    if _joined_lines(text, size, share) is None:
        text_lines(text, size, share)


def text_share(text: str, size: tuple[int, int], name: str) -> float:
    """The letter height for `name` of TEXT_SIZES; normal for a large text that does not fit, such as a site's address, which cannot be split."""
    try:
        check_text(text, size, TEXT_SIZES[name])
    except ValueError:
        name = "normal" if name == "large" else name
    return TEXT_SIZES[name]


def text_lines(text: str, size: tuple[int, int], share: float, others: str = "") -> tuple[object, int, list[str]]:
    """The font, its size and the lines `text` wraps to in a picture of `size`. ValueError if the font has no letter for
    a character, or the text does not fit."""
    width, height = size
    points = round(min(width, height) * share)
    # é as one letter, not e and an accent. The old forms of characters in Japanese names stay: NFC makes them the new ones
    text = re.sub("[^\uf900-\ufaff\U0002f800-\U0002fa1f]+", lambda part: unicodedata.normalize("NFC", part[0]), text)
    text = re.sub("[\ufe00-\ufe0f\U000e0100-\U000e01ef]", "", text)
    allow_emoji = not re.search("[\u200d\u20e3\U0001f3fb-\U0001f3ff\U000e0020-\U000e007f]|[\U0001f1e6-\U0001f1ff]{2}", text)
    text = "".join(c for c in text if unicodedata.category(c) != "Cf")   # invisible marks in pasted text, which some fonts draw
    font = _text_font(text, points, others, allow_emoji)
    if font.index in (2, 3):   # the Chinese shapes have a letter-wide ’, a gap in the middle of don’t
        text = re.sub("(?<=[A-Za-z])’(?=[A-Za-z])", "'", text)
    lines = []
    for given in text.split("\n"):
        pieces = PIECES.findall(" ".join(given.split()))
        widths, space = [font.getlength(piece) for piece in pieces], font.getlength(" ")
        best = [(0, 0.0, [])]
        for end in range(1, len(pieces) + 1):
            options = []
            for start in reversed(range(end)):
                filled = (sum(widths[start:end]) - space * pieces[start][0].isspace()) / (width * 0.84)
                if filled > 1 and options:
                    break
                line = "".join(pieces[start:end]).strip()
                count, uneven, before = best[start]
                uneven += (1 - filled) ** 2 - 0.1 * (end < len(pieces) and line[-1] in STOPS + "–•")
                options.append((count + 1, uneven + (start > 0 and not re.search(r"\w", pieces[start])), [*before, line]))
            best.append(min(options))
        lines += best[-1][2] or [""]
    line_height = round(points * 1.3)
    if line_height * len(lines) > height - points or max(map(font.getlength, lines)) > width * 0.96:
        raise ValueError(NO_FIT)
    return font, points, lines


def above_watermark(width: int, height: int) -> int:
    """The row where the free plan's watermark starts: 278x114, at most 0.4 of the width, 10 px from the bottom of a 480p clip."""
    unit = min(width, height) / 480
    return round(height - unit * 10 - min(unit * 114, width * 0.4 * 114 / 278))


def _text_png(text: str, size: tuple[int, int], out: Path, at: float, share: float, others: str = "", lit: int | None = None,
              lowest: int | None = None, under: int = 0) -> Path:
    """`text` on a clear picture of `size`: white letters with a black outline, centred, wrapped to the width. lit: the word, from 0, in yellow.
    lowest: the row the text stays above, unless that moves it up over the text that ends at the row `under`."""
    from PIL import Image, ImageDraw

    width, height = size
    joined = _joined_lines(text, size, share)
    if joined:
        lines, baseline, line_height = joined
        points = round(min(size) * share)
    else:
        font, points, lines = text_lines(text, size, share, others)
        line_height = round(points * 1.3)
    image = Image.new("RGBA", size, (0, 0, 0, 0))
    draw = ImageDraw.Draw(image)
    top = round(height * at) - line_height * len(lines) // 2
    above = baseline - math.ceil(points * 0.878) if joined else 0   # marks higher than Latin letters
    room = line_height * len(lines) + round(points * 0.5)
    top = max(round(points * 0.5), above, min(top, height - room, max((lowest or height) - room, under)))   # the text stays inside the frame
    for i, line in enumerate(lines):   # placed by the baseline: the fonts leave different room above their letters
        base = top + i * line_height + math.ceil(points * 0.878)
        if joined:
            whole = Image.new("RGBA", size, (0, 0, 0, 0))
            whole.paste(line, (0, base - baseline))
            image.alpha_composite(whole)
        else:
            left, stroke = (width - font.getlength(line)) / 2, {"stroke_width": max(2, round(points * 0.09)), "stroke_fill": "black"}
            _draw_text(draw, (left, base), line, font, anchor="ls", fill="white", **stroke)
            words, before = line.split(" "), sum(len(line.split(" ")) for line in lines[:i])
            if lit is not None and before <= lit < before + len(words) and not re.search(f"[{NO_SPACES}]", line):   # these have no words to tell apart
                left += font.getlength(" ".join([*words[:lit - before], ""]) if lit > before else "")
                _draw_text(draw, (left, base), words[lit - before], font, anchor="ls", fill="#ffe14d", **stroke)
    image.save(out)
    return out


def _text_canvas(width: int, height: int, short_side: int) -> tuple[int, int]:
    if min(width, height) >= short_side:
        return width, height
    scale = short_side / min(width, height)
    return round(width * scale / 8) * 8, round(height * scale / 8) * 8


def place_film_text(samples: Path, texts: list[dict], shape: dict, cuts: list[float], short_side: int, *, marked: bool) -> None:
    from bisect import bisect_left, bisect_right
    from PIL import Image, ImageFilter, ImageStat

    groups = {}
    for text in texts:
        if span := text.get("auto_span"):
            start, end = span
            first = bisect_right(cuts, start + 0.01)
            last = max(first, bisect_left(cuts, end - 0.01))
            groups.setdefault((first, last, text["place"]), []).append(text)
    if not groups:
        return

    side, rate = _TEXT_SAMPLE_SIZE, _TEXT_SAMPLE_RATE
    try:
        raw = samples.read_bytes()
    except OSError:
        return

    frames = {}
    frame_bytes = side * side
    for index, offset in enumerate(range(0, len(raw) - frame_bytes + 1, frame_bytes)):
        shot = bisect_right(cuts, (index + 0.5) / rate)
        frame = Image.frombytes("L", (side, side), raw[offset:offset + frame_bytes])
        frames.setdefault(shot, []).append(frame.filter(ImageFilter.FIND_EDGES))

    size = _text_canvas(shape["width"], shape["height"], short_side)
    limit = above_watermark(*size) / size[1] if marked else 1.0
    lengths = {}

    def half_height(text):
        key = (text["text"], text["size"])
        if key not in lengths:
            share = text_share(key[0], size, key[1])
            if joined := _joined_lines(key[0], size, share):
                lines, _, step = joined
            else:
                _, points, lines = text_lines(key[0], size, share)
                step = round(points * 1.3)
            lengths[key] = (len(lines) * step + round(min(size) * share * 0.5)) / (2 * size[1])
        return lengths[key]

    for (first, last, original), group in groups.items():
        active_frames = [frame for shot in range(first, last + 1) for frame in frames.get(shot, ())]
        if not active_frames:
            continue
        start = min(text["start_seconds"] for text in group)
        end = max(text["end_seconds"] for text in group)
        radius = max(half_height(text) for text in group)
        group_ids = {id(text) for text in group}
        occupied = []
        for other in texts:
            if other["start_seconds"] >= end or other["end_seconds"] <= start or id(other) in group_ids:
                continue
            margin = half_height(other)
            center = max(margin, min(TEXT_PLACES[other["place"]], limit - margin))
            occupied.append((center, margin, other["place"]))

        def detail(center):
            top = max(1, int((center - radius) * side))
            bottom = min(side - 1, math.ceil((center + radius) * side))
            box = (side // 7, top, side - side // 7, bottom)
            return max(ImageStat.Stat(frame.crop(box)).mean[0] for frame in active_frames)

        original_score = detail(max(radius, min(TEXT_PLACES[original], limit - radius)))
        conflicts = any(place == original for _, _, place in occupied)
        options = []
        for place, center in TEXT_PLACES.items():
            if place in (original, "middle") or center - radius < 0.05 or center + radius > min(0.87, limit):
                continue
            if any(abs(center - used) < radius + margin + 0.04 for used, margin, _ in occupied):
                continue
            score = detail(center)
            if conflicts or score < original_score * 0.70 - 1.0:
                options.append((score, abs(center - TEXT_PLACES[original]), place))
        if options:
            _, _, place = min(options)
            for text in group:
                text["place"] = place


def add_text(video: Path, texts: list[dict], out: Path, short_side: int = 0, *, copy_audio: bool = False, marked: bool = False) -> Path:
    """Exact words drawn on a video. texts: [{text, place (TEXT_PLACES), size (TEXT_SIZES), start_seconds, end_seconds
    (None: to the end)}]. Keeps the sound. short_side: a video with a shorter one is scaled up to it first, so the letters are drawn sharp.
    marked: the picture shows the free plan's watermark, though the file no longer says so."""
    from PIL import Image

    info = probe(video)
    if not info["width"]:
        raise ValueError("This file has no picture.")
    grow = min(info["width"], info["height"]) < short_side
    info["width"], info["height"] = _text_canvas(info["width"], info["height"], short_side)
    lowest = above_watermark(info["width"], info["height"]) if marked or info["marked"] else None
    others, tracks = " ".join(t["text"] for t in texts), {}
    for i, t in sorted(enumerate(texts), key=lambda one: one[1]["place"] != "middle"):
        start, end = round(t["start_seconds"], 2), round(t["end_seconds"], 2) if t["end_seconds"] is not None else 1e5
        if start >= end or (info["seconds"] and start >= info["seconds"]):
            raise ValueError(f"A text from {start} s is never on screen: it must start before it ends and before the {info['seconds']} s video ends.")
        track = tracks.setdefault(t["place"], [])
        if any(start < b and a < end for a, b, _ in track):
            raise ValueError(f"Two texts are at the {t['place']} at the same time. Give them different places or times.")
        under = max((box[3] for a, b, png in tracks.get("middle", []) if start < b and a < end and (box := Image.open(png).getbbox())),
                    default=0) if lowest and t["place"] == "bottom" else 0
        track.append((start, end, _text_png(t["text"], (info["width"], info["height"]), out.with_name(f"text{i}.png"), TEXT_PLACES[t["place"]],
                                            text_share(t["text"], (info["width"], info["height"]), t["size"]), others, t.get("lit"), lowest, under)))
    # one input for each place, its texts one after the other with a clear picture between: an input for each text took 2 GB for 20 at 1080p
    Image.new("RGBA", (info["width"], info["height"]), (0, 0, 0, 0)).save(clear := out.with_name("clear.png"))
    # not started again at a cut where the clips' colour tags differ: ffmpeg 9 then drops the pictures it has already read.
    # The scale keeps a video that changes size part way, as a screen recording can, at its first size
    sharp = ",unsharp=7:7:0.8:7:7:0" if grow else ""   # what scaling up softens
    inputs, chain = ["-reinit_filter", "0", "-i", str(video)], [f"[0:v]scale={info['width']}:{info['height']}:flags=lanczos{sharp}[v]"]
    for n, (place, track) in enumerate(tracks.items()):
        shown, at = [], 0.0
        for start, end, png in [*sorted(track), (1e5, 1e5 + 1, clear)]:   # to past the video's end, where shortest=1 stops
            shown += [(clear, start - at)] if start > at else []
            shown.append((png, end - start))
            at = end
        listed = out.with_name(f"{place}.txt")
        listed.write_text("ffconcat version 1.0\n" + "".join(f"file {png.name}\noption framerate 100\nduration {seconds:.2f}\n" for png, seconds in shown))
        inputs += ["-f", "concat", "-safe", "0", "-i", str(listed)]
        chain.append(f"[{f'v{n - 1}' if n else 'v'}][{n + 1}:v]overlay=shortest=1[v{n}]")
    chain.append(f"[{f'v{len(tracks) - 1}' if tracks else 'v'}]scale=trunc(iw/2)*2:trunc(ih/2)*2,format=yuv420p[out]")   # x264 needs even sides
    _ffmpeg([*inputs, "-filter_complex", ";".join(chain), "-map", "[out]", "-map", "0:a:0?", *H264, "-c:a", "copy" if copy_audio else "aac", "-movflags", "+faststart", str(out)])
    return out


def voice_in_clip(clip: Path, out: Path, start: float, seconds: float) -> Path:
    """The sound of a part of a clip with its noise taken down, so caption_times hears the voice and not a lid or pouring water."""
    _ffmpeg(["-ss", str(start), "-t", str(seconds), "-i", str(clip), "-vn", "-af", "afftdn=nr=30:nf=-30,highpass=f=250,lowpass=f=3000", str(out)])
    return out


def caption_times(file: Path, phrases: list[str]) -> list[tuple[float, float]]:
    """When each of `phrases`, the words said in `file`, in order, is on screen: from when it is said to when the next one is.
    A voice comes with no word times. The letters of a phrase say how long it takes. Of all ways to lay the phrases over the
    voice's pauses, the likeliest is taken: each stretch as long as its letters say, a pause at each comma and nowhere else."""
    # a pause is quieter than the voice's own level: at a fixed one, the soft words of a quiet voice were pauses
    report = _ffmpeg(["-i", str(file), "-vn", "-af", f"silencedetect=n={(loudness(file) or TARGET_LUFS) - 11:.1f}dB:d=0.12", "-f", "null", "-"], capture=True)
    starts, ends = ([max(0.0, float(at)) for at in re.findall(rf"silence_{edge}: (-?[\d.]+)", report)] for edge in ("start", "end"))
    spoken = [(a, b) for a, b in zip([0.0, *ends], [*starts, probe(file)["seconds"]]) if b - a > 0.05]
    if not spoken:
        raise ValueError("A line has captions and no voice in it.")

    def said(words: str) -> int:   # about as long as so many Latin letters
        return sum(4 if c.isdigit() or re.match(f"[{HAN}]", c) else 2 if re.match(f"[{KANA}{HANGUL}]", c) else 1 for c in words if c.isalnum())
    parts = [(n, part) for n, phrase in enumerate(phrases) for part in re.findall(rf"[^{STOPS}]+[{STOPS}]*|[{STOPS}]+", phrase)]   # a voice pauses at a comma inside a phrase too
    letters = [0, *itertools.accumulate(said(part) or 1 for _, part in parts)]
    talk = [0, *itertools.accumulate(b - a for a, b in spoken)]   # seconds spoken before each pause, and in all
    pace = talk[-1] / letters[-1]
    # what it costs to say that a voice went on through a full stop or a comma, and that it stopped inside a part
    stops = [0, *itertools.accumulate(1.5 * (part.strip()[-1:] in tuple(STOPS)) for _, part in parts)]
    breaks = [0, *itertools.accumulate(2 * min(b[0] - a[1], 0.6) for a, b in itertools.pairwise(spoken))]
    best = {(0, 0): (0.0, (0, 0))}   # the likeliest way to have said so many parts by a pause: its cost, and the pause before it
    last_stop = 0
    for j in range(1, len(parts) + 1):
        previous = {0, last_stop, *range(max(0, j - WAYS), j)}
        for b in range(1, len(spoken)) if j < len(parts) else [len(spoken)]:
            best[j, b] = min((best[i, a][0] + stops[j - 1] - stops[i] + breaks[b - 1] - breaks[a]
                              + (talk[b] - talk[a] - (due := (letters[j] - letters[i]) * pace)) ** 2 / (0.24 * due + 0.02), (i, a))
                             for i in previous for a in {0, *range(max(0, b - WAYS), b)} if (i, a) in best)
        if stops[j] > stops[j - 1]:
            last_stop = j
    told, way = [], (len(parts), len(spoken))   # the parts that start or end at a pause, last first, and the seconds spoken by then
    while way != (0, 0):
        told.append((way[0], talk[way[1]]))
        way = best[way][1]
    at = []
    for (i, a), (j, b) in itertools.pairwise([(0, 0.0), *reversed(told)]):
        for n in range(i, j):
            if n and parts[n][0] == parts[n - 1][0]:
                continue
            before = a + (b - a) * (letters[n] - letters[i]) / (letters[j] - letters[i])
            span = next(k for k in range(len(spoken)) if before < talk[k + 1])
            at.append(spoken[span][0] + before - talk[span])
    return list(zip(at, [*at[1:], spoken[-1][1]]))


def words_light(phrase: str) -> bool:
    """False for scripts written without spaces, and for those ffmpeg draws, whose words are not placed one by one."""
    return not re.search("|".join([f"[{NO_SPACES}]", *(letters for letters, _, _ in JOINED_FONTS)]), phrase)


def word_times(file: Path, phrases: list[str]) -> list[tuple[str, list[float]]]:
    """Each of `phrases` with when each of its words starts, and when it goes."""
    phrases = [phrase for phrase in phrases if phrase.strip()]
    words = [phrase.split() for phrase in phrases]
    times = iter(caption_times(file, [word for phrase in words for word in phrase]))
    spans = [[next(times) for _ in phrase] for phrase in words]
    return [(phrase, [*(start for start, _ in span), span[-1][1]]) for phrase, span in zip(phrases, spans)]


def card(texts: list[dict], out: Path, seconds: float = 3.0, size: tuple[int, int] = (1920, 1080), color: str = "black",
         fps: float = 30.0) -> Path:
    """A still video of one color with words on it (texts as for add_text), with a silent sound track so it joins
    with clips that have sound. size and fps: those of the clips it will join, since join follows its first clip."""
    if not re.fullmatch(r"(#|0x)?[0-9A-Fa-f]{6}|[a-z]+", color):   # it goes into the filter graph as written
        raise ValueError("background is a code like #1B2A4A or a name like black.")
    blank = out.with_name("blank.mp4")
    try:
        _ffmpeg(["-f", "lavfi", "-i", f"color=c={color}:s={size[0] - size[0] % 2}x{size[1] - size[1] % 2}:r={fps:.3f}", "-f", "lavfi", "-i", "anullsrc=r=48000:cl=stereo",
                 "-t", f"{seconds:.2f}", *H264, "-pix_fmt", "yuv420p", "-c:a", "aac", str(blank)])   # -t, not -shortest: see join
    except RuntimeError as error:
        if "Cannot find color" not in str(error):
            raise
        raise ValueError(f"{color} is not a color name ffmpeg knows. Use a code like #1B2A4A.") from None
    return add_text(blank, texts, out)


PICTURE_PLACES = {"top_left": ("{m}", "{m}"), "top_right": ("W-w-{m}", "{m}"), "bottom_left": ("{m}", "H-h-{m}"),
                  "bottom_right": ("W-w-{m}", "H-h-{m}"), "center": ("(W-w)/2", "(H-h)/2")}


def add_picture(video: Path, picture: Path, out: Path, place: str = "top_right", size: float = 0.15, opacity: float = 1.0,
                start: float = 0.0, end: float | None = None) -> Path:
    """A picture (a logo; a clear background stays clear, an animation repeats) on a video, from `start` to `end` (default: its whole
    length). size: the share of the video's width and height the picture fits in. Keeps the sound."""
    info = probe(video)
    if not info["width"]:
        raise ValueError("This file has no picture.")
    if (end is not None and end <= start) or (info["seconds"] and start >= info["seconds"]):
        raise ValueError(f"The picture would never show: it starts at {start:g} s" + (f" and ends at {end:g} s" if end is not None else "") + f", and the video is {info['seconds']:.1f} s long.")
    shown_at = f":enable='gte(t,{start:.3f})" + (f"*lt(t,{end:.3f})'" if end is not None else "'") if start or end is not None else ""
    x, y = (p.format(m=round(min(info["width"], info["height"]) * 0.03)) for p in PICTURE_PLACES[place])   # a gap to the edges
    w, h = max(2, round(info["width"] * size)), max(2, round(info["height"] * size))
    from PIL import Image
    try:
        with Image.open(picture) as shown:   # reads the header only
            (wide, high), frames = shown.size, getattr(shown, "n_frames", 1)
    except Image.DecompressionBombError:   # Pillow's own refusal, far past the limit below
        raise ValueError("The picture is too large. The largest this tool takes is 4096x4096.") from None
    except OSError:
        raise ValueError("The picture could not be read.") from None
    # ffmpeg holds the picture, and every frame of an animation at its shown size, in memory: a 0.8 MiB 16000x16000 PNG took 3.9 GB
    if wide * high > 4096 * 4096:
        raise ValueError(f"The picture is {wide}x{high}. The largest this tool takes is 4096x4096.")
    if frames * w * h * 4 > 256 * 2**20:
        raise ValueError(f"The animated picture has {frames} frames, too many to show this large. Use a smaller size.")
    # square pixels first, or the picture is stretched with the video. premultiply: no dark edge from the clear pixels' hidden color.
    # No side under 2 px: a 3000x40 banner scaled to 26x0 failed. Looped whole (an animation plays on), with shortest=1:
    # a single frame is dropped when the video starts a moment after 0 s
    graph = ("[0:v]scale=trunc(iw*sar/2)*2:ih,setsar=1[b];[1:v]format=rgba,premultiply=inplace=1,"
             f"scale=w='max(2,min({w},iw*{h}/ih))':h='max(2,min({h},ih*{w}/iw))',unpremultiply=inplace=1,"
             f"colorchannelmixer=aa={opacity:.2f},loop=-1:32767[p];"
             f"[b][p]overlay={x}:{y}:shortest=1{shown_at},scale=trunc(iw/2)*2:trunc(ih/2)*2,format=yuv420p[v]")
    _ffmpeg(["-i", str(video), "-i", str(picture), "-filter_complex", graph, "-map", "[v]", "-map", "0:a:0?", *H264, "-c:a", "aac", str(out)])
    return out


def recolor(video: Path, out: Path, warmth: float = 0.0, saturation: float = 1.0, brightness: float = 0.0, contrast: float = 1.0) -> Path:
    """Only the colors of a video change, nothing is redrawn. warmth -1 (cooler) to 1 (warmer), saturation 0 (black and
    white) to 2, brightness -0.5 to 0.5, contrast 0.5 to 2. Keeps the sound."""
    if not probe(video)["width"]:
        raise ValueError("This file has no picture.")
    steps = [f"eq=saturation={saturation:.3f}:brightness={brightness:.3f}:contrast={contrast:.3f}"]
    if saturation == 0:
        steps.append("format=gray")   # black and white exactly, with no tint left by the color conversion
    # warmth last, so black and white can be tinted (sepia). Warmer: more red, less blue
    steps.append(f"colorchannelmixer=rr={1 + 0.4 * warmth:.3f}:gg={1 + 0.08 * warmth:.3f}:bb={1 - 0.4 * warmth:.3f}")
    steps.append("scale=trunc(iw/2)*2:trunc(ih/2)*2,format=yuv420p")   # x264 needs even sides
    _ffmpeg(["-i", str(video), "-vf", ",".join(steps), "-map", "0:v:0", "-map", "0:a:0?", *H264, "-c:a", "aac", str(out)])
    return out


MIX_MAX_SECONDS = 600   # the longest mix (a mix padded to seconds=1e6 wrote a 63 GB file)


def mix_audio(tracks: list[dict], out: Path, seconds: float | None = None, fade_out: float = 0.0, *,
              compensate_latency: bool = False) -> Path:
    """Sound files laid over each other into one sound file (a voice over music, no picture).
    tracks: [{file, at (seconds into the mix), volume (1 = as it is), fade_in (seconds), fade_out (seconds, at the end of the mix)}]. seconds: the mix length
    (default: to the end of the longest track), at most MIX_MAX_SECONDS. fade_out: seconds of fade at the end of the mix."""
    if (seconds is not None and seconds <= 0) or fade_out < 0:
        raise ValueError("seconds must be more than 0, and fade_out 0 or more")
    inputs, chain = [], []
    total = seconds or max(float(t.get("at", 0)) + probe(Path(t["file"]))["seconds"] for t in tracks)
    for i, t in enumerate(tracks):
        inputs += ["-i", str(t["file"])]
        steps = [f"aresample=48000,aformat=channel_layouts=stereo,volume={float(t.get('volume', 1)):.3f}"]
        if t.get("fade_in"):
            steps.append(f"afade=t=in:d={float(t['fade_in']):.2f}")
        if t.get("fade_out"):   # this track alone: music fades under a voice that does not
            steps.append(f"afade=t=out:st={max(0, total - float(t.get('at', 0)) - float(t['fade_out'])):.2f}:d={float(t['fade_out']):.2f}")
        steps.append(f"adelay={int(float(t.get('at', 0)) * 1000)}:all=1")
        chain.append(f"[{i}:a]{','.join(steps)}[t{i}]")
    if total > MIX_MAX_SECONDS:
        raise ValueError(f"The mix would be {total:.0f} s long; the most is {MIX_MAX_SECONDS} s.")
    end = f",afade=t=out:st={max(0, total - fade_out):.2f}:d={fade_out:.2f}" if fade_out else ""
    # alimiter: full-level tracks summed would clip; level=0 leaves a quieter mix as it is
    # apad: a `seconds` longer than the tracks ends in silence (a line padded to the video's length). -t ends it: with an atrim
    # behind the apad, ffmpeg 9 never finished some mixes of two or more tracks
    limiter = "alimiter=limit=0.89:level=0" + (":latency=1" if compensate_latency else "")
    chain.append("".join(f"[t{i}]" for i in range(len(tracks)))
                 + f"amix=inputs={len(tracks)}:duration=longest:normalize=0,{limiter},apad{end}[a]")
    codec = {".wav": ["-c:a", "pcm_s16le"], ".mp3": ["-c:a", "libmp3lame", "-q:a", "2"]}.get(out.suffix.lower(), ["-c:a", "aac", "-b:a", "192k"])
    _ffmpeg([*inputs, "-filter_complex", ";".join(chain), "-map", "[a]", "-vn", *codec, "-t", f"{total:.2f}", str(out)])
    return out
