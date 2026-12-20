"""Local ONNX speaker diarization engine backed by sherpa-onnx.

Downloads open-access ONNX segmentation and speaker-embedding models lazily
into ``HF_HOME/diarization`` (or the application cache directory when
``HF_HOME`` is unset) without requiring any HuggingFace credentials or PyTorch.
"""

from __future__ import annotations

from array import array
import logging
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tarfile
import tempfile
import threading
import urllib.request
import wave

from audio_processing import _get_ffmpeg_executable
from config import get_app_config_dir
from security_utils import (
    SecurityError,
    ensure_within,
    get_ffmpeg_timeout_seconds,
    validate_local_media_path,
)

SEGMENTATION_MODEL_DIRNAME = "sherpa-onnx-pyannote-segmentation-3-0"
SEGMENTATION_ARCHIVE_FILENAME = f"{SEGMENTATION_MODEL_DIRNAME}.tar.bz2"
SEGMENTATION_MODEL_URL = (
    "https://github.com/k2-fsa/sherpa-onnx/releases/download/"
    f"speaker-segmentation-models/{SEGMENTATION_ARCHIVE_FILENAME}"
)

EMBEDDING_MODEL_FILENAME = "3dspeaker_speech_eres2net_base_sv_zh-cn_3dspeaker_16k.onnx"
EMBEDDING_MODEL_URL = (
    "https://github.com/k2-fsa/sherpa-onnx/releases/download/"
    f"speaker-recongition-models/{EMBEDDING_MODEL_FILENAME}"
)

DEFAULT_CLUSTERING_THRESHOLD = 0.5
NEAREST_TURN_TOLERANCE_SECONDS = 0.5
TARGET_SAMPLE_RATE = 16000
UNKNOWN_SPEAKER = "Speaker ?"

_DIARIZER_LOCK = threading.Lock()
_DIARIZER_CACHE: dict[tuple[str, str, int, float], object] = {}


def reset_diarizer_cache() -> None:
    """Clear cached diarizer instances (primarily for tests)."""
    with _DIARIZER_LOCK:
        _DIARIZER_CACHE.clear()


def get_diarization_cache_dir() -> Path:
    """Return persistent cache directory for ONNX diarization models."""
    hf_home = os.environ.get("HF_HOME")
    if hf_home and hf_home.strip():
        return Path(os.path.expanduser(hf_home.strip())).resolve() / "diarization"
    return Path(get_app_config_dir()).resolve() / "cache" / "diarization"


def _import_sherpa_onnx():
    """Import sherpa_onnx lazily with an actionable error when unavailable."""
    try:
        import sherpa_onnx  # type: ignore[import-not-found]
    except ImportError as exc:
        raise RuntimeError(
            "sherpa-onnx is not installed. Install it with `pip install sherpa-onnx` "
            "to enable local speaker diarization."
        ) from exc
    return sherpa_onnx


def _download_file(url: str, dest: Path, timeout: int = 120) -> Path:
    """Download *url* atomically to *dest* using a sibling temporary file."""
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = dest.with_name(f"{dest.name}.part")
    req = urllib.request.Request(url, headers={"User-Agent": "WhisperUtility/1.0"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as response, open(tmp_path, "wb") as out:
            while True:
                chunk = response.read(65536)
                if not chunk:
                    break
                out.write(chunk)
        os.replace(tmp_path, dest)
        return dest
    except Exception:
        try:
            if tmp_path.exists():
                tmp_path.unlink()
        except OSError:
            pass
        raise


def _safe_extract_tar(archive_path: Path, target_dir: Path) -> None:
    """Safely extract a tar archive, preventing path traversal and link escapes."""
    resolved_target = target_dir.resolve()
    resolved_target.mkdir(parents=True, exist_ok=True)

    with tarfile.open(archive_path, "r:*") as tf:
        members = tf.getmembers()
        for member in members:
            if member.issym() or member.islnk():
                raise RuntimeError(
                    f"Unsafe link entry in diarization model archive: {member.name}"
                )
            dest_path = resolved_target / member.name
            try:
                ensure_within(
                    dest_path,
                    resolved_target,
                    f"Archive entry escapes target directory: {member.name}",
                )
            except SecurityError as exc:
                raise RuntimeError(
                    f"Unsafe path in diarization model archive: {member.name}"
                ) from exc

        for member in members:
            dest_path = (resolved_target / member.name).resolve()
            if member.isdir():
                dest_path.mkdir(parents=True, exist_ok=True)
            elif member.isfile():
                dest_path.parent.mkdir(parents=True, exist_ok=True)
                extracted = tf.extractfile(member)
                if extracted is None:
                    continue
                with extracted, open(dest_path, "wb") as out:
                    while True:
                        chunk = extracted.read(65536)
                        if not chunk:
                            break
                        out.write(chunk)


def _find_segmentation_onnx(cache_dir: Path) -> Path | None:
    model_dir = cache_dir / SEGMENTATION_MODEL_DIRNAME
    for candidate_name in ("model.onnx", "model.int8.onnx"):
        candidate = model_dir / candidate_name
        if candidate.is_file() and candidate.stat().st_size > 0:
            return candidate
    return None


def _ensure_diarization_models() -> tuple[Path, Path]:
    """Ensure segmentation and embedding ONNX models exist locally."""
    cache_dir = get_diarization_cache_dir()

    seg_override = os.environ.get("WHISPER_DIARIZATION_SEGMENTATION_MODEL")
    if seg_override and seg_override.strip():
        seg_path = Path(os.path.expanduser(seg_override.strip())).resolve()
        if not seg_path.is_file():
            raise RuntimeError(
                f"Configured diarization segmentation model does not exist: {seg_path}"
            )
    else:
        seg_path = _find_segmentation_onnx(cache_dir)
        if seg_path is None:
            cache_dir.mkdir(parents=True, exist_ok=True)
            staging_dir = Path(tempfile.mkdtemp(prefix=".staging-seg-", dir=cache_dir))
            archive_path = staging_dir / SEGMENTATION_ARCHIVE_FILENAME
            try:
                logging.info("Downloading diarization segmentation model to %s", cache_dir)
                _download_file(SEGMENTATION_MODEL_URL, archive_path)
                _safe_extract_tar(archive_path, staging_dir)
                staged_onnx = _find_segmentation_onnx(staging_dir)
                if staged_onnx is None:
                    raise RuntimeError(
                        f"Diarization model archive did not contain a non-empty model.onnx under {cache_dir}"
                    )
                staged_model_dir = staging_dir / SEGMENTATION_MODEL_DIRNAME
                target_model_dir = cache_dir / SEGMENTATION_MODEL_DIRNAME
                if target_model_dir.exists():
                    shutil.rmtree(target_model_dir)
                os.replace(staged_model_dir, target_model_dir)
            except RuntimeError:
                raise
            except Exception as exc:
                raise RuntimeError(
                    f"Failed to download or prepare diarization model "
                    f"({SEGMENTATION_MODEL_DIRNAME}): {exc}"
                ) from exc
            finally:
                shutil.rmtree(staging_dir, ignore_errors=True)
            seg_path = _find_segmentation_onnx(cache_dir)
            if seg_path is None:
                raise RuntimeError(
                    f"Diarization model archive did not contain a non-empty model.onnx under {cache_dir}"
                )

    emb_override = os.environ.get("WHISPER_DIARIZATION_EMBEDDING_MODEL")
    if emb_override and emb_override.strip():
        emb_path = Path(os.path.expanduser(emb_override.strip())).resolve()
        if not emb_path.is_file():
            raise RuntimeError(
                f"Configured diarization embedding model does not exist: {emb_path}"
            )
    else:
        emb_path = cache_dir / EMBEDDING_MODEL_FILENAME
        if not emb_path.is_file():
            try:
                logging.info("Downloading diarization embedding model to %s", emb_path)
                _download_file(EMBEDDING_MODEL_URL, emb_path)
            except Exception as exc:
                raise RuntimeError(
                    f"Failed to download or prepare diarization model "
                    f"({EMBEDDING_MODEL_FILENAME}): {exc}"
                ) from exc

    return seg_path, emb_path


def _get_diarizer(num_speakers: int | None = None):
    """Return a thread-safe cached sherpa_onnx.OfflineSpeakerDiarization instance."""
    sherpa_onnx = _import_sherpa_onnx()
    num_clusters = int(num_speakers) if num_speakers is not None and num_speakers > 0 else -1
    threshold = DEFAULT_CLUSTERING_THRESHOLD

    with _DIARIZER_LOCK:
        seg_path, emb_path = _ensure_diarization_models()
        cache_key = (str(seg_path), str(emb_path), num_clusters, threshold)
        cached = _DIARIZER_CACHE.get(cache_key)
        if cached is not None:
            return cached

        config = sherpa_onnx.OfflineSpeakerDiarizationConfig(
            segmentation=sherpa_onnx.OfflineSpeakerSegmentationModelConfig(
                pyannote=sherpa_onnx.OfflineSpeakerSegmentationPyannoteModelConfig(
                    model=str(seg_path),
                ),
            ),
            embedding=sherpa_onnx.SpeakerEmbeddingExtractorConfig(
                model=str(emb_path),
            ),
            clustering=sherpa_onnx.FastClusteringConfig(
                num_clusters=num_clusters,
                threshold=threshold,
            ),
        )
        diarizer = sherpa_onnx.OfflineSpeakerDiarization(config)
        _DIARIZER_CACHE[cache_key] = diarizer
        return diarizer


def _pcm16le_bytes_to_float32(raw_bytes: bytes):
    """Convert little-endian 16-bit PCM bytes to normalized float32 samples in [-1, 1]."""
    if not raw_bytes:
        try:
            import numpy as np

            return np.zeros(0, dtype=np.float32)
        except ImportError:
            return []

    usable_len = len(raw_bytes) - (len(raw_bytes) % 2)
    if usable_len <= 0:
        try:
            import numpy as np

            return np.zeros(0, dtype=np.float32)
        except ImportError:
            return []

    pcm_view = memoryview(raw_bytes)[:usable_len]
    try:
        import numpy as np

        return np.frombuffer(pcm_view, dtype="<i2").astype(np.float32) / 32768.0
    except ImportError:
        samples = array("h")
        samples.frombytes(pcm_view)
        if sys.byteorder != "little":
            samples.byteswap()
        return [s / 32768.0 for s in samples]


def _load_audio_16k_mono(audio_path: str):
    """Load audio as 16 kHz mono float32 samples, using FFmpeg fallback if needed."""
    resolved = validate_local_media_path(audio_path)

    if resolved.suffix.lower() == ".wav":
        try:
            with wave.open(str(resolved), "rb") as wf:
                if (
                    wf.getnchannels() == 1
                    and wf.getframerate() == TARGET_SAMPLE_RATE
                    and wf.getsampwidth() == 2
                ):
                    raw_frames = wf.readframes(wf.getnframes())
                    return _pcm16le_bytes_to_float32(raw_frames)
        except (wave.Error, EOFError):
            pass

    ffmpeg = _get_ffmpeg_executable()
    cmd = [
        ffmpeg,
        "-y",
        "-i",
        str(resolved),
        "-ac",
        "1",
        "-ar",
        str(TARGET_SAMPLE_RATE),
        "-f",
        "s16le",
        "-acodec",
        "pcm_s16le",
        "pipe:1",
    ]
    try:
        result = subprocess.run(
            cmd,
            capture_output=True,
            timeout=get_ffmpeg_timeout_seconds(),
            check=False,
        )
    except FileNotFoundError as exc:
        raise RuntimeError(
            "FFmpeg is required to decode non-16kHz WAV audio for diarization."
        ) from exc
    except subprocess.TimeoutExpired as exc:
        raise RuntimeError(
            f"FFmpeg timed out while decoding {resolved.name} for diarization."
        ) from exc

    if result.returncode != 0:
        stderr_text = (result.stderr or b"").decode("utf-8", errors="replace").strip()
        raise RuntimeError(
            f"FFmpeg failed to decode {resolved.name} for diarization: {stderr_text}"
        )

    return _pcm16le_bytes_to_float32(result.stdout or b"")


def diarize_audio(audio_path: str, num_speakers: int | None = None) -> list[dict]:
    """Run local ONNX speaker diarization on *audio_path*.

    Returns chronologically ordered turns ``[{"start": float, "end": float,
    "speaker": "Speaker 1"}, ...]`` with speaker labels normalized in order
    of first appearance.
    """
    samples = _load_audio_16k_mono(audio_path)
    if len(samples) == 0:
        return []

    diarizer = _get_diarizer(num_speakers=num_speakers)
    result = diarizer.process(samples)
    raw_turns = (
        list(result.sort_by_start_time())
        if hasattr(result, "sort_by_start_time")
        else list(result)
    )
    raw_turns.sort(key=lambda item: (float(item.start), float(item.end)))

    speaker_map: dict[object, str] = {}
    turns: list[dict] = []
    for item in raw_turns:
        raw_speaker = item.speaker
        if raw_speaker not in speaker_map:
            speaker_map[raw_speaker] = f"Speaker {len(speaker_map) + 1}"
        turns.append(
            {
                "start": float(item.start),
                "end": float(item.end),
                "speaker": speaker_map[raw_speaker],
            }
        )
    return turns


def assign_speakers_to_segments(segments: list[dict], turns: list[dict]) -> list[dict]:
    """Assign each transcription segment the speaker with maximum timestamp overlap.

    Falls back to the nearest diarization turn within
    ``NEAREST_TURN_TOLERANCE_SECONDS`` when no turn overlaps, or ``"Speaker ?"``
    when *turns* is empty or no turn is within tolerance. Speaker labels are
    normalized as ``Speaker 1``, ``Speaker 2``, ... in order of first appearance.
    Input segment dictionaries are never mutated.
    """
    if not segments:
        return []

    if not turns:
        return [{**seg, "speaker": UNKNOWN_SPEAKER} for seg in segments]

    parsed_turns: list[tuple[float, float, object]] = [
        (float(t["start"]), float(t["end"]), t.get("speaker"))
        for t in turns
    ]

    raw_assignments: list[object | None] = []
    for seg in segments:
        seg_start = float(seg.get("start", 0.0))
        seg_end = float(seg.get("end", seg_start))

        overlap_by_speaker: dict[object, float] = {}
        for turn_start, turn_end, raw_speaker in parsed_turns:
            if raw_speaker is None:
                continue
            overlap = min(seg_end, turn_end) - max(seg_start, turn_start)
            if overlap > 0.0:
                overlap_by_speaker[raw_speaker] = (
                    overlap_by_speaker.get(raw_speaker, 0.0) + overlap
                )

        if overlap_by_speaker:
            best_speaker = max(overlap_by_speaker.items(), key=lambda kv: kv[1])[0]
            raw_assignments.append(best_speaker)
            continue

        nearest_speaker: object | None = None
        nearest_distance = float("inf")
        for turn_start, turn_end, raw_speaker in parsed_turns:
            if raw_speaker is None:
                continue
            distance = max(0.0, turn_start - seg_end, seg_start - turn_end)
            if distance < nearest_distance:
                nearest_distance = distance
                nearest_speaker = raw_speaker

        if nearest_speaker is not None and nearest_distance <= NEAREST_TURN_TOLERANCE_SECONDS:
            raw_assignments.append(nearest_speaker)
        else:
            raw_assignments.append(None)

    speaker_map: dict[object, str] = {}
    output: list[dict] = []
    for seg, raw_speaker in zip(segments, raw_assignments):
        if raw_speaker is None:
            label = UNKNOWN_SPEAKER
        else:
            if raw_speaker not in speaker_map:
                speaker_map[raw_speaker] = f"Speaker {len(speaker_map) + 1}"
            label = speaker_map[raw_speaker]
        output.append({**seg, "speaker": label})

    return output
