import json
import os
import re
import shutil
import subprocess
import sys
import logging
from dataclasses import dataclass, field
from pathlib import Path
from config import load_default_values
from security_utils import ensure_within, get_ffmpeg_timeout_seconds

DEFAULT_VALUES = load_default_values()


def bundled_runtime_roots(runtime_dir: Path, system: str) -> tuple[Path, ...]:
    """Return directories that may contain installer-managed runtime files."""
    roots = [runtime_dir]
    if system == "darwin" and runtime_dir.name == "MacOS" and runtime_dir.parent.name == "Contents":
        roots.append(runtime_dir.parent.parent)
        roots.append(runtime_dir.parent.parent.parent)
    return tuple(roots)


def _ensure_executable(path: Path) -> bool:
    """Return True if *path* is an executable file (adding +x on POSIX when possible)."""
    if not path.is_file():
        return False
    if sys.platform != "win32" and not os.access(path, os.X_OK):
        try:
            os.chmod(path, path.stat().st_mode | 0o111)
        except OSError:
            return False
    return sys.platform == "win32" or os.access(path, os.X_OK)


def _find_bundled_executable(tool_name: str) -> str | None:
    """Locate a bundled FFmpeg-suite executable installed beside the app."""
    runtime_dir = (
        Path(sys.executable).resolve().parent
        if getattr(sys, "frozen", False)
        else Path(__file__).resolve().parent
    )
    for root in bundled_runtime_roots(runtime_dir, sys.platform):
        candidates = [
            root / "ffmpeg" / tool_name,
            root / "ffmpeg" / f"{tool_name}.exe",
            root / "ffmpeg" / "bin" / tool_name,
            root / "ffmpeg" / "bin" / f"{tool_name}.exe",
        ]
        for candidate in candidates:
            if _ensure_executable(candidate):
                return str(candidate)

        # Static FFmpeg archives contain a versioned directory. Search only below
        # the installer-managed ffmpeg directory to avoid scanning the whole disk.
        bundled_root = root / "ffmpeg"
        if bundled_root.is_dir():
            for candidate in bundled_root.rglob(tool_name):
                if _ensure_executable(candidate):
                    return str(candidate)
            for candidate in bundled_root.rglob(f"{tool_name}.exe"):
                if _ensure_executable(candidate):
                    return str(candidate)

    return None


def _get_ffmpeg_executable() -> str:
    """Locate system FFmpeg or the bundled copy installed beside the app."""
    configured = os.environ.get("WHISPER_FFMPEG_PATH")
    if configured:
        return configured

    system_ffmpeg = shutil.which("ffmpeg")
    if system_ffmpeg:
        return system_ffmpeg

    bundled = _find_bundled_executable("ffmpeg")
    if bundled:
        return bundled

    return "ffmpeg"


def _get_ffprobe_executable() -> str:
    """Locate FFprobe via env override, sibling to FFmpeg, system PATH, or bundled copy."""
    configured = os.environ.get("WHISPER_FFPROBE_PATH")
    if configured:
        return configured

    ffmpeg_path = Path(_get_ffmpeg_executable())
    if ffmpeg_path.parent != Path("."):
        sibling_names = (
            ("ffprobe.exe", "ffprobe")
            if ffmpeg_path.suffix.lower() == ".exe" or sys.platform == "win32"
            else ("ffprobe", "ffprobe.exe")
        )
        for name in sibling_names:
            sibling = ffmpeg_path.with_name(name)
            if _ensure_executable(sibling):
                return str(sibling)

    system_ffprobe = shutil.which("ffprobe")
    if system_ffprobe:
        return system_ffprobe

    bundled = _find_bundled_executable("ffprobe")
    if bundled:
        return bundled

    return "ffprobe"


@dataclass
class AudioLayout:
    """Audio stream layout discovered by FFprobe."""

    stream_count: int
    streams: list[dict] = field(default_factory=list)


def inspect_audio_layout(file_path: str) -> AudioLayout:
    """Inspect audio streams in a media file using ffprobe, falling back to single-track on failure."""
    command = [
        _get_ffprobe_executable(),
        "-v",
        "quiet",
        "-print_format",
        "json",
        "-show_streams",
        "-select_streams",
        "a",
        str(file_path),
    ]
    kwargs = {
        "stdout": subprocess.PIPE,
        "stderr": subprocess.PIPE,
        "text": True,
        "check": True,
        "timeout": get_ffmpeg_timeout_seconds(),
    }
    if sys.platform == "win32":
        kwargs["creationflags"] = subprocess.CREATE_NO_WINDOW

    try:
        result = subprocess.run(command, **kwargs)
        payload = json.loads(result.stdout or "{}")
        raw_streams = payload.get("streams")
        if not isinstance(raw_streams, list):
            raise ValueError("Invalid ffprobe output: 'streams' is not a list")
        streams = [dict(stream) for stream in raw_streams if isinstance(stream, dict)]
        return AudioLayout(stream_count=len(streams), streams=streams)
    except FileNotFoundError:
        logging.warning("ffprobe is not installed or not available on PATH; falling back to single-track audio layout.")
    except subprocess.TimeoutExpired:
        logging.warning("ffprobe timed out inspecting %s; falling back to single-track audio layout.", file_path)
    except subprocess.CalledProcessError as e:
        stderr = (e.stderr or "").strip()
        if len(stderr) > 500:
            stderr = stderr[-500:]
        logging.warning("ffprobe failed inspecting %s (%s); falling back to single-track audio layout.", file_path, stderr)
    except (json.JSONDecodeError, TypeError, ValueError, OSError) as e:
        logging.warning("Unable to parse ffprobe output for %s (%s); falling back to single-track audio layout.", file_path, e)

    return AudioLayout(stream_count=1, streams=[])


def _run_ffmpeg(command, action):
    kwargs = {
        "stdout": subprocess.PIPE,
        "stderr": subprocess.PIPE,
        "text": True,
        "check": True,
        "timeout": get_ffmpeg_timeout_seconds(),
    }
    import sys
    if sys.platform == "win32":
        kwargs["creationflags"] = subprocess.CREATE_NO_WINDOW

    try:
        subprocess.run(command, **kwargs)
    except FileNotFoundError:
        logging.error("ffmpeg is not installed or not available on PATH.")
        raise
    except subprocess.TimeoutExpired:
        logging.error("%s timed out.", action)
        raise
    except subprocess.CalledProcessError as e:
        stderr = (e.stderr or "").strip()
        if len(stderr) > 500:
            stderr = stderr[-500:]
        logging.error("%s failed: %s", action, stderr)
        raise


@dataclass
class TrackExtractionResult:
    """Paths to 16 kHz mono WAV track(s) extracted by FFmpeg."""

    mode: str
    mic_path: str | None = None
    speakers_path: str | None = None
    single_path: str | None = None


def _safe_track_stem(file_path: str) -> str:
    """Return a filesystem-safe filename stem for temporary extracted tracks."""
    safe_stem = re.sub(r"[^A-Za-z0-9_.-]+", "_", Path(file_path).stem).strip("._")
    return safe_stem or "audio"


def _stream_channels(stream: dict) -> int:
    """Safely extract integer channel count from an FFprobe stream dict."""
    try:
        return int(stream.get("channels") or 0)
    except (TypeError, ValueError):
        return 0


def _build_wav16k_command(
    file_path: str,
    output_path: Path,
    device: str | None,
    extra_args: list[str],
) -> list[str]:
    """Build an FFmpeg command producing 16 kHz mono 16-bit PCM WAV output."""
    command = [_get_ffmpeg_executable(), "-hide_banner", "-nostdin"]
    if device and str(device).lower() == "cuda":
        command.extend(["-hwaccel", "auto"])
    command.extend(["-y", "-i", str(file_path), "-vn", "-sn", "-dn"])
    command.extend(extra_args)
    command.extend(["-ar", "16000", "-ac", "1", "-c:a", "pcm_s16le", str(output_path)])
    return command


def _extract_wav16k_track(
    file_path: str,
    output_path: Path,
    device: str | None,
    extra_args: list[str],
    action: str,
) -> str:
    """Run FFmpeg to extract one 16 kHz mono WAV track and verify it is non-empty."""
    command = _build_wav16k_command(file_path, output_path, device, extra_args)
    try:
        _run_ffmpeg(command, action)
    except Exception:
        output_path.unlink(missing_ok=True)
        raise
    if not output_path.is_file() or output_path.stat().st_size == 0:
        output_path.unlink(missing_ok=True)
        raise RuntimeError(
            f"FFmpeg produced an empty or missing audio track ({output_path}) from {file_path}"
        )
    return str(output_path)


def _extract_dual_tracks(
    file_path: str,
    mic_path: Path,
    speakers_path: Path,
    device: str | None,
    mic_args: list[str],
    speakers_args: list[str],
) -> TrackExtractionResult:
    """Extract separate Mic and Speakers 16 kHz mono WAV tracks, cleaning up on failure."""
    mic_out = _extract_wav16k_track(
        file_path,
        mic_path,
        device,
        mic_args,
        "Mic track extraction",
    )
    try:
        speakers_out = _extract_wav16k_track(
            file_path,
            speakers_path,
            device,
            speakers_args,
            "Speakers track extraction",
        )
    except Exception:
        mic_path.unlink(missing_ok=True)
        raise
    return TrackExtractionResult(
        mode="dual",
        mic_path=mic_out,
        speakers_path=speakers_out,
        single_path=None,
    )


def extract_tracks_to_wav16k(
    file_path: str,
    output_dir: str,
    call_mode: str = "auto",
    swap_tracks: bool = False,
    device: str | None = None,
) -> TrackExtractionResult:
    """Extract 16 kHz mono 16-bit PCM WAV track(s) according to call_mode and stream layout."""
    mode = (call_mode or "off").strip().lower()
    if mode not in {"off", "auto", "multitrack", "stereo_lr"}:
        raise ValueError(f"Unsupported call_mode: {call_mode}")

    out_dir = Path(output_dir).resolve()
    out_dir.mkdir(parents=True, exist_ok=True)
    stem = _safe_track_stem(file_path)

    mic_path = ensure_within(
        out_dir / f"{stem}_mic.wav",
        out_dir,
        "Mic output path escaped target directory.",
    )
    speakers_path = ensure_within(
        out_dir / f"{stem}_speakers.wav",
        out_dir,
        "Speakers output path escaped target directory.",
    )
    single_path = ensure_within(
        out_dir / f"{stem}_mono16k.wav",
        out_dir,
        "Single output path escaped target directory.",
    )

    if mode == "off":
        single_out = _extract_wav16k_track(
            file_path,
            single_path,
            device,
            ["-map", "0:a:0?"],
            "Single-track 16kHz extraction",
        )
        return TrackExtractionResult(mode="single", single_path=single_out)

    layout = inspect_audio_layout(file_path)

    if mode in {"auto", "multitrack"} and layout.stream_count >= 2:
        mic_stream, speakers_stream = ("0:a:1", "0:a:0") if swap_tracks else ("0:a:0", "0:a:1")
        return _extract_dual_tracks(
            file_path,
            mic_path,
            speakers_path,
            device,
            ["-map", mic_stream],
            ["-map", speakers_stream],
        )

    first_channels = _stream_channels(layout.streams[0]) if layout.streams else 0
    is_wav = Path(file_path).suffix.lower() == ".wav"

    if (mode == "stereo_lr" and layout.stream_count >= 1 and first_channels >= 2) or (
        mode == "auto" and layout.stream_count == 1 and is_wav and first_channels == 2
    ):
        mic_ch, speakers_ch = ("c1", "c0") if swap_tracks else ("c0", "c1")
        return _extract_dual_tracks(
            file_path,
            mic_path,
            speakers_path,
            device,
            ["-map", "0:a:0", "-af", f"pan=mono|c0={mic_ch}"],
            ["-map", "0:a:0", "-af", f"pan=mono|c0={speakers_ch}"],
        )

    logging.info(
        "Falling back to single-track 16kHz extraction for %s (call_mode=%s, streams=%d, channels=%d).",
        file_path,
        mode,
        layout.stream_count,
        first_channels,
    )
    single_out = _extract_wav16k_track(
        file_path,
        single_path,
        device,
        ["-map", "0:a:0?"],
        "Single-track 16kHz extraction",
    )
    return TrackExtractionResult(mode="single", single_path=single_out)


def is_whatsapp_audio_file(file_path):
    """Checks if the audio file is in WhatsApp format (e.g., .opus)."""
    whatsapp_audio_extensions = ['.opus']
    file_extension = os.path.splitext(file_path)[1].lower()
    return file_extension in whatsapp_audio_extensions

def convert_whatsapp_audio_to_mp3(file_path, output_audio_file, device=None):
    """Converts a WhatsApp audio file to MP3 format."""
    logging.info(f"Converting WhatsApp audio file to MP3: {file_path}...")
    command = [_get_ffmpeg_executable(), "-hide_banner", "-nostdin"]
    if device and str(device).lower() == "cuda":
        command.extend(["-hwaccel", "auto"])
    command.extend([
        "-y",
        "-i",
        file_path,
        "-vn",
        "-sn",
        "-dn",
        "-codec:a",
        "libmp3lame",
        "-q:a",
        "2",
        "-threads",
        "0",
        output_audio_file,
    ])
    _run_ffmpeg(command, "WhatsApp audio conversion")
    logging.info(f"Converted file saved as: {output_audio_file}")

def is_video_file(file_path):
    """Checks if the file is a video based on its extension."""
    try:
        video_extensions = DEFAULT_VALUES['default_values']['video_extensions']
        file_extension = os.path.splitext(file_path)[1].lower()
        return file_extension in video_extensions
    except Exception as e:
        logging.error(f"Error checking if file is a video: {e}")
        return False

def extract_audio_from_video(video_file, output_audio_file, device=None):
    """Extracts audio from a video file using ffmpeg.

    Uses '-vn' to skip video stream processing, '-sn'/'-dn' to skip subtitles/data,
    '-threads 0' for multithreading, and '-hwaccel auto' when CUDA is enabled for
    fast container demuxing. Uses '-map a?' so that ffmpeg does not abort when
    the video has no audio track.
    """
    try:
        logging.info(f"Extracting audio from video file: {video_file}...")
        command = [_get_ffmpeg_executable(), "-hide_banner", "-nostdin"]
        if device and str(device).lower() == "cuda":
            command.extend(["-hwaccel", "auto"])
        command.extend([
            "-y",
            "-i",
            video_file,
            "-vn",          # Skip video decoding/processing completely
            "-sn",          # Skip subtitles
            "-dn",          # Skip data streams
            "-map",
            "a?",           # Skip mapping silently if no audio stream exists
            "-codec:a",
            "libmp3lame",
            "-q:a",
            "2",
            "-threads",
            "0",
            output_audio_file,
        ])
        _run_ffmpeg(command, "Video audio extraction")

        # If ffmpeg exited cleanly but produced no file (or an empty one),
        # the video simply had no audio track.
        if not os.path.exists(output_audio_file) or os.path.getsize(output_audio_file) == 0:
            raise RuntimeError(
                f"Video has no audio track, skipping: {video_file}"
            )

        logging.info(f"Audio extracted to: {output_audio_file}")
    except Exception as e:
        logging.error(f"Error extracting audio from video: {e}")
        raise

def is_audio_file(file_path):
    """Checks if the file is an audio based on its extension."""
    try:
        audio_extensions = DEFAULT_VALUES['default_values']['audio_extensions']
        file_extension = os.path.splitext(file_path)[1].lower()
        return file_extension in audio_extensions
    except Exception as e:
        logging.error(f"Error checking if file is an audio file: {e}")
        return False

def convert_audio_to_mp3(audio_file, output_audio_file, device=None):
    """Converts an audio file to MP3 format."""
    try:
        logging.info(f"Converting audio file to MP3: {audio_file}...")
        command = [_get_ffmpeg_executable(), "-hide_banner", "-nostdin"]
        if device and str(device).lower() == "cuda":
            command.extend(["-hwaccel", "auto"])
        command.extend([
            "-y",
            "-i",
            audio_file,
            "-vn",
            "-sn",
            "-dn",
            "-codec:a",
            "libmp3lame",
            "-q:a",
            "2",
            "-threads",
            "0",
            output_audio_file,
        ])
        _run_ffmpeg(command, "Audio conversion")
        logging.info(f"Audio file converted to MP3: {output_audio_file}")
    except Exception as e:
        logging.error(f"Error converting audio to MP3: {e}")
        raise
