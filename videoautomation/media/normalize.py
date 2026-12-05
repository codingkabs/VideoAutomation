"""Turn any input video into a vertical 1080x1920 H.264/AAC master."""

from __future__ import annotations

from pathlib import Path

from ..errors import MediaError
from ..ffmpeg import has_filter, probe, run_ffmpeg
from ..models import MediaInfo

TARGET_W, TARGET_H = 1080, 1920
FIT_MODES = ("auto", "crop", "pad", "blur")


def resolve_fit(mode: str, src_aspect: float, target_aspect: float) -> str:
    """``auto`` crops when the source is already close to the target shape,
    otherwise it places the video over a blurred copy of itself."""
    if mode not in FIT_MODES:
        raise MediaError(f"Unknown fit mode {mode!r}; use one of {', '.join(FIT_MODES)}")
    if mode != "auto":
        return mode
    if target_aspect and abs(src_aspect - target_aspect) / target_aspect <= 0.03:
        return "crop"
    return "blur"


def fit_graph(in_label: str, out_label: str, mode: str, w: int, h: int, prefix: str = "f") -> str:
    """Filter graph that fits ``[in_label]`` into a w x h frame as ``[out_label]``."""
    if mode == "crop":
        return (
            f"[{in_label}]scale={w}:{h}:force_original_aspect_ratio=increase,"
            f"crop={w}:{h},setsar=1[{out_label}]"
        )
    if mode == "pad":
        return (
            f"[{in_label}]scale={w}:{h}:force_original_aspect_ratio=decrease,"
            f"pad={w}:{h}:(ow-iw)/2:(oh-ih)/2:color=black,setsar=1[{out_label}]"
        )
    if mode == "blur":
        return (
            f"[{in_label}]split=2[{prefix}bg0][{prefix}fg0];"
            f"[{prefix}bg0]scale={w}:{h}:force_original_aspect_ratio=increase,crop={w}:{h},"
            f"boxblur=luma_radius=40:luma_power=2[{prefix}bg];"
            f"[{prefix}fg0]scale={w}:{h}:force_original_aspect_ratio=decrease[{prefix}fg];"
            f"[{prefix}bg][{prefix}fg]overlay=(W-w)/2:(H-h)/2,setsar=1[{out_label}]"
        )
    raise MediaError(f"Unknown fit mode {mode!r}")


# HDR (HLG/PQ, as iPhones record by default) to standard BT.709 video. Platforms show
# 8-bit H.264 as SDR, so without this HDR clips come out grey and washed out.
TONEMAP = ("zscale=t=linear:npl=100,format=gbrpf32le,zscale=p=bt709,tonemap=tonemap=hable:desat=0,"
           "zscale=t=bt709:m=bt709:r=tv,format=yuv420p")
SDR_TAGS = ["-colorspace", "bt709", "-color_primaries", "bt709", "-color_trc", "bt709"]


def output_fps(src_fps: float) -> float | None:
    """Keep the source rate when platforms accept it (24-60), else force 30."""
    if 23.0 <= src_fps <= 60.0:
        return None
    return 30.0


def video_codec_args(video_bitrate_k: int | None = None) -> list[str]:
    args = [
        "-c:v", "libx264", "-preset", "medium", "-pix_fmt", "yuv420p",
        "-profile:v", "high",
    ]
    if video_bitrate_k:
        args += ["-b:v", f"{video_bitrate_k}k", "-maxrate", f"{int(video_bitrate_k * 1.2)}k",
                 "-bufsize", f"{video_bitrate_k * 2}k"]
    else:
        args += ["-crf", "18", "-maxrate", "16M", "-bufsize", "32M"]
    return args


AUDIO_ARGS = ["-c:a", "aac", "-b:a", "128k", "-ar", "48000", "-ac", "2"]
CONTAINER_ARGS = ["-movflags", "+faststart"]


def encode(
    src: MediaInfo,
    out: Path,
    video_graph: str,
    *,
    duration: float | None = None,
    video_bitrate_k: int | None = None,
    audio_filter: str | None = None,
    extra_args: list[str] | None = None,
) -> Path:
    """Run one encode. ``video_graph`` reads ``[0:v]`` and writes ``[v]``.

    Inputs without audio get a silent stereo track, because some platforms
    reject video files with no audio stream.
    """
    out.parent.mkdir(parents=True, exist_ok=True)
    total = duration if duration is not None else src.duration
    args: list[str] = ["-i", src.path]
    if src.has_audio:
        graph = video_graph
        if audio_filter:
            graph += f";[0:a]{audio_filter}[a]"
            audio_map = "[a]"
        else:
            audio_map = "0:a:0"
    else:
        args += ["-f", "lavfi", "-i", "anullsrc=channel_layout=stereo:sample_rate=48000"]
        graph = video_graph
        audio_map = "1:a:0"
    args += ["-filter_complex", graph, "-map", "[v]", "-map", audio_map]
    args += video_codec_args(video_bitrate_k) + AUDIO_ARGS + CONTAINER_ARGS + (extra_args or [])
    if total:
        args += ["-t", f"{total:.3f}"]
    args.append(str(out))
    run_ffmpeg(args)
    return out


def ready_as_is(src: MediaInfo) -> bool:
    """A finished vertical video that platforms take as it is: 1080x1920 H.264 in 8-bit 4:2:0, standard
    colour, a frame rate they accept and AAC sound. Re-encoding one only loses quality (and the
    platform re-encodes it again), so it's sent untouched."""
    if src.is_image or src.is_hdr or (src.width, src.height) != (TARGET_W, TARGET_H):
        return False
    if src.vcodec != "h264" or src.acodec != "aac" or output_fps(src.fps) is not None:
        return False
    return _pix_fmt(src.path) == "yuv420p"


def _pix_fmt(path: str) -> str:
    from ..ffmpeg import ffprobe_bin
    import subprocess

    result = subprocess.run([ffprobe_bin(), "-v", "error", "-select_streams", "v:0", "-show_entries",
                             "stream=pix_fmt", "-of", "csv=p=0", str(path)], capture_output=True, text=True)
    return result.stdout.strip()


def normalize_video(src: MediaInfo, out: Path, fit: str = "auto") -> tuple[Path, MediaInfo]:
    """Render the vertical master every other rendition is derived from (a straight copy when the
    video is already in the right format: see ready_as_is)."""
    if src.is_image:
        raise MediaError(f"{Path(src.path).name} is an image, not a video")
    if src.duration <= 0:
        raise MediaError(f"{Path(src.path).name} has no measurable duration")
    if ready_as_is(src):
        out.parent.mkdir(parents=True, exist_ok=True)
        run_ffmpeg(["-i", src.path, "-map", "0:v:0", "-map", "0:a:0", "-c", "copy"] + CONTAINER_ARGS + [str(out)])
        return out, probe(out)
    mode = resolve_fit(fit, src.aspect, TARGET_W / TARGET_H)
    source, prefix, extra = "0:v", "", None
    if src.is_hdr and has_filter("zscale"):
        prefix, source, extra = f"[0:v]{TONEMAP}[sdr];", "sdr", SDR_TAGS
    graph = prefix + fit_graph(source, "vfit", mode, TARGET_W, TARGET_H)
    fps = output_fps(src.fps)
    graph += f";[vfit]{'fps=' + str(fps) if fps else 'null'}[v]"
    encode(src, out, graph, extra_args=extra)
    return out, probe(out)
