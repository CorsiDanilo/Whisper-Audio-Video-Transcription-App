import os
import shutil
import sys
import time
import logging
import signal
import tempfile

# Windows DLL directory loading helper for Python >= 3.8
if sys.platform == "win32":
    added_paths = set()
    # 1. Search PATH for CUDA/cuDNN/NVIDIA directories and add them
    path_env = os.environ.get("PATH", "")
    for directory in path_env.split(os.path.pathsep):
        if not directory:
            continue
        dir_upper = directory.upper()
        if "NVIDIA" in dir_upper or "CUDA" in dir_upper or "CUDNN" in dir_upper:
            if os.path.isdir(directory) and directory not in added_paths:
                try:
                    os.add_dll_directory(directory)
                    added_paths.add(directory)
                except Exception:
                    pass
    # 2. Check environment variables starting with CUDA_PATH
    for k, v in os.environ.items():
        if k.startswith("CUDA_PATH") and os.path.isdir(v):
            bin_dir = os.path.join(v, "bin")
            if os.path.isdir(bin_dir) and bin_dir not in added_paths:
                try:
                    os.add_dll_directory(bin_dir)
                    added_paths.add(bin_dir)
                except Exception:
                    pass

try:
    import torch  # noqa: F401 - preload torch CUDA DLLs before faster_whisper
except ImportError:
    pass

try:
    from faster_whisper import WhisperModel, BatchedInferencePipeline
except ImportError:
    WhisperModel = None
    BatchedInferencePipeline = None
from config import get_translation as _
from diarization import UNKNOWN_SPEAKER, assign_speakers_to_segments, diarize_audio
from remote_transcription import transcribe_remote_file_stream
from audio_processing import (
    convert_audio_to_mp3,
    convert_whatsapp_audio_to_mp3,
    extract_audio_from_video,
    extract_tracks_to_wav16k,
    is_audio_file,
    is_video_file,
    is_whatsapp_audio_file,
)
from security_utils import (
    SecurityError,
    build_local_output_path,
    build_output_path_in_dir,
    get_app_temp_root,
    remove_controlled_tree,
    validate_local_media_path,
)

def _seg_field(seg, key, default=None):
    return seg.get(key, default) if isinstance(seg, dict) else getattr(seg, key, default)


def _normalize_speaker_segment(segment, default_speaker: str) -> dict:
    """Return a shallow dict copy of *segment* with a non-empty ``speaker`` label."""
    if isinstance(segment, dict):
        normalized = dict(segment)
    else:
        normalized = {
            "start": _seg_field(segment, "start", 0.0),
            "end": _seg_field(segment, "end", 0.0),
            "text": _seg_field(segment, "text", ""),
        }
        words = _seg_field(segment, "words", None)
        if words is not None:
            normalized["words"] = words
        speaker = _seg_field(segment, "speaker", None)
        if speaker is not None:
            normalized["speaker"] = speaker
    raw_speaker = normalized.get("speaker")
    speaker_label = str(raw_speaker).strip() if raw_speaker is not None else ""
    normalized["speaker"] = speaker_label or default_speaker
    return normalized


def merge_speaker_segments(mic_segments: list[dict], speakers_segments: list[dict]) -> list[dict]:
    """Merge mic and speakers segments in chronological ``(start, end)`` order."""
    merged = [_normalize_speaker_segment(seg, "Tu") for seg in (mic_segments or [])]
    merged.extend(_normalize_speaker_segment(seg, "Interlocutore") for seg in (speakers_segments or []))
    merged.sort(key=lambda s: (float(s.get("start") or 0.0), float(s.get("end") or 0.0)))
    return merged


class _SegmentAccumulator:
    """Incrementally formats local or remote Whisper segments into .txt or .md text."""

    def __init__(self, output_format: str = ".txt", word_timestamps: bool = False):
        self.output_format = output_format
        self.word_timestamps = word_timestamps
        self.prev_end = None
        self.paragraph_words = []
        self.paragraphs = []
        self.raw_chunks = []
        self._last_speaker = None
        self._speaker_turn_words = []

    def _flush_md_speaker_turn(self) -> None:
        if self._speaker_turn_words:
            self.paragraphs.append(f"**{self._last_speaker}:** " + " ".join(self._speaker_turn_words))
            self._speaker_turn_words = []

    def _flush_md_paragraph(self) -> None:
        if self.paragraph_words:
            self.paragraphs.append(" ".join(self.paragraph_words))
            self.paragraph_words = []

    def _format_word_lines(self, words) -> str:
        if self.output_format == ".md":
            return "\n".join(
                f"* **[{float(_seg_field(w, 'start', 0.0)):.2f}s -> {float(_seg_field(w, 'end', 0.0)):.2f}s]** {_seg_field(w, 'word', '')}"
                for w in words
            ) + "\n"
        return "\n".join(
            f"{float(_seg_field(w, 'start', 0.0)):.2f} -> {float(_seg_field(w, 'end', 0.0)):.2f} {_seg_field(w, 'word', '')}"
            for w in words
        ) + "\n"

    def _add_md_segment(self, segment, text: str, speaker: str | None) -> None:
        if not text:
            return
        if speaker is not None:
            self._flush_md_paragraph()
            if self._last_speaker == speaker and self._speaker_turn_words:
                self._speaker_turn_words.append(text)
                return
            self._flush_md_speaker_turn()
            self._last_speaker = speaker
            self._speaker_turn_words = [text]
            return

        if self._speaker_turn_words:
            self._flush_md_speaker_turn()
            self._last_speaker = None
            self.prev_end = None

        seg_start = float(_seg_field(segment, "start", 0.0) or 0.0)
        seg_end = float(_seg_field(segment, "end", 0.0) or 0.0)
        start_new = False
        if self.prev_end is not None and (seg_start - self.prev_end) > 2.0:
            start_new = True
        elif len(self.paragraph_words) >= 60 and text[-1] in {".", "?", "!"}:
            start_new = True
        if start_new and self.paragraph_words:
            self._flush_md_paragraph()
        self.paragraph_words.append(text)
        self.prev_end = seg_end

    def add(self, segment) -> None:
        text = (_seg_field(segment, "text", "") or "").strip()
        raw_speaker = _seg_field(segment, "speaker", None)
        speaker = str(raw_speaker).strip() if raw_speaker is not None else ""
        speaker = speaker or None

        if self.output_format == ".md" and not self.word_timestamps:
            self._add_md_segment(segment, text, speaker)
            return

        if self.word_timestamps:
            words = _seg_field(segment, "words", None) or []
            if words:
                chunk = self._format_word_lines(words)
                if speaker is not None:
                    if self._last_speaker != speaker:
                        if self.output_format == ".md":
                            prefix = f"\n**{speaker}:**\n" if self.raw_chunks else f"**{speaker}:**\n"
                        else:
                            prefix = f"[{speaker}]:\n"
                        chunk = prefix + chunk
                        self._last_speaker = speaker
                else:
                    self._last_speaker = None
                self.raw_chunks.append(chunk)
                return

        if not text:
            return

        if speaker is not None:
            if not self.word_timestamps and self._last_speaker == speaker and self.raw_chunks:
                self.raw_chunks[-1] = self.raw_chunks[-1].rstrip("\n") + " " + text + "\n"
            elif self._last_speaker == speaker and self.raw_chunks:
                self.raw_chunks.append(text + "\n")
            elif self.output_format == ".md":
                prefix = "\n" if self.raw_chunks else ""
                self.raw_chunks.append(f"{prefix}**{speaker}:** {text}\n")
                self._last_speaker = speaker
            else:
                self.raw_chunks.append(f"[{speaker}]: {text}\n")
                self._last_speaker = speaker
        else:
            self._last_speaker = None
            self.raw_chunks.append(text + "\n")

    def render(self) -> str:
        if self.output_format == ".md" and not self.word_timestamps:
            parts = list(self.paragraphs)
            if self._speaker_turn_words:
                parts.append(f"**{self._last_speaker}:** " + " ".join(self._speaker_turn_words))
            elif self.paragraph_words:
                parts.append(" ".join(self.paragraph_words))
            return "\n\n".join(parts)
        return "".join(self.raw_chunks)


def load_model(model_size, compute_type, device, cpu_threads, num_workers):
    """Load the Whisper model with the specified parameters."""
    try:
        logging.info(f"Loading model: {model_size} | Compute type: {compute_type} | Device: {device} | CPU Threads: {cpu_threads} | Number of Workers: {num_workers}...")
        model = WhisperModel(model_size, device=device, compute_type=compute_type, cpu_threads=cpu_threads, num_workers=num_workers)
        logging.info("Model loaded successfully.")
        return model
    except Exception as e:
        logging.error(f"Error loading model: {e}")
        return None

def _segment_to_dict(segment, speaker: str | None = None) -> dict:
    """Convert a local or remote segment object/dict into a plain dict."""
    if isinstance(segment, dict):
        seg_dict = dict(segment)
    else:
        seg_dict = {
            "start": _seg_field(segment, "start", 0.0),
            "end": _seg_field(segment, "end", 0.0),
            "text": _seg_field(segment, "text", ""),
        }
        words = _seg_field(segment, "words", None)
        if words is not None:
            seg_dict["words"] = words
        existing_speaker = _seg_field(segment, "speaker", None)
        if existing_speaker is not None:
            seg_dict["speaker"] = existing_speaker
    if speaker is not None:
        seg_dict["speaker"] = speaker
    return seg_dict


def _transcribe_track_segments(
    audio_path: str,
    *,
    backend: str,
    batched_model,
    batch_size: int,
    language: str | None,
    beam_size: int,
    condition_on_previous_text: bool,
    word_timestamps: bool,
    temperature: float,
    remote_server_url: str,
    initial_prompt: str,
    speaker: str | None = None,
    diarize: bool = False,
    num_speakers: int | None = None,
) -> list[dict]:
    """Transcribe a single audio track to normalized segment dicts (local or remote)."""
    collected: list[dict] = []

    if backend == "remote":
        logging.info(f"Sending track {audio_path} to remote server at {remote_server_url}...")
        final_text = ""
        for event in transcribe_remote_file_stream(
            audio_path,
            server_url=remote_server_url,
            language=language,
            temperature=temperature,
            prompt=initial_prompt,
            beam_size=beam_size,
            condition_on_previous_text=condition_on_previous_text,
            word_timestamps=word_timestamps,
            diarize=diarize,
            num_speakers=num_speakers,
        ):
            ev_type = event.get("event")
            if ev_type == "segments":
                for seg in event.get("segments", []):
                    collected.append(_segment_to_dict(seg, speaker=speaker))
            elif ev_type == "done":
                final_text = (event.get("text") or "").strip()
        if not collected and final_text:
            fallback_seg = {"start": 0.0, "end": 0.0, "text": final_text}
            if speaker is not None:
                fallback_seg["speaker"] = speaker
            collected.append(fallback_seg)
        return collected

    turns: list[dict] | None = None
    if diarize and speaker is None:
        logging.info(f"Diarizing track {audio_path}...")
        turns = diarize_audio(audio_path, num_speakers=num_speakers)

    logging.info(f"Transcribing track {audio_path}...")
    segments, _info = batched_model.transcribe(
        audio_path,
        batch_size=batch_size,
        language=language,
        beam_size=beam_size,
        condition_on_previous_text=condition_on_previous_text,
        word_timestamps=word_timestamps,
        temperature=temperature,
    )
    for segment in segments:
        collected.append(_segment_to_dict(segment, speaker=speaker))
    if turns is not None:
        collected = assign_speakers_to_segments(collected, turns)
    return collected


def _stream_single_track(
    audio_path: str,
    *,
    accumulator: _SegmentAccumulator,
    backend: str,
    batched_model,
    batch_size: int,
    language: str | None,
    beam_size: int,
    condition_on_previous_text: bool,
    word_timestamps: bool,
    temperature: float,
    remote_server_url: str,
    initial_prompt: str,
    session_transcription: str,
    header: str,
    folder_path: str,
    diarize: bool = False,
    num_speakers: int | None = None,
    remote_job_ref=None,
):
    """Stream-transcribe a single audio file, yielding progress and returning final text."""
    if backend == "remote":
        logging.info(f"Sending {audio_path} to remote server at {remote_server_url}...")
        yield session_transcription + header + _("progress_uploading_remote"), None, folder_path

        final_text = ""
        has_segments = False
        for event in transcribe_remote_file_stream(
            audio_path,
            server_url=remote_server_url,
            language=language,
            temperature=temperature,
            prompt=initial_prompt,
            beam_size=beam_size,
            condition_on_previous_text=condition_on_previous_text,
            word_timestamps=word_timestamps,
            job_ref=remote_job_ref,
            diarize=diarize,
            num_speakers=num_speakers,
        ):
            ev_type = event.get("event")
            if ev_type == "started":
                yield session_transcription + header + "Queued on remote server (0%)...", None, folder_path
            elif ev_type == "status" and not has_segments:
                pct = int(round(event.get("progress", 0.0)))
                st = event.get("status", "processing")
                yield session_transcription + header + f"Remote: {st} ({pct}%)...", None, folder_path
            elif ev_type == "segments":
                for seg in event.get("segments", []):
                    accumulator.add(seg)
                rendered = accumulator.render()
                if rendered:
                    has_segments = True
                    yield session_transcription + header + rendered, None, folder_path
            elif ev_type == "done":
                final_text = (event.get("text") or "").strip()

        return accumulator.render() or final_text

    turns: list[dict] | None = None
    if diarize:
        logging.info(f"Diarizing {audio_path}...")
        yield session_transcription + header + "Diarizing speakers...", None, folder_path
        turns = diarize_audio(audio_path, num_speakers=num_speakers)

    logging.info(f"Transcribing {audio_path}...")
    yield session_transcription + header + "Transcribing...", None, folder_path

    segments, _info = batched_model.transcribe(
        audio_path,
        batch_size=batch_size,
        language=language,
        beam_size=beam_size,
        condition_on_previous_text=condition_on_previous_text,
        word_timestamps=word_timestamps,
        temperature=temperature,
    )

    logging.info("File transcribed successfully, generating transcript...")
    seen_anchors: list[dict] = []
    seen_speakers: set[str] = set()
    for segment in segments:
        if turns is not None:
            seg_dict = _segment_to_dict(segment)
            tagged = assign_speakers_to_segments([*seen_anchors, seg_dict], turns)[-1]
            assigned_label = tagged["speaker"]
            if assigned_label != UNKNOWN_SPEAKER and assigned_label not in seen_speakers:
                seen_speakers.add(assigned_label)
                seen_anchors.append({"start": seg_dict["start"], "end": seg_dict["end"]})
            segment = tagged
        accumulator.add(segment)
        rendered = accumulator.render()
        if rendered:
            # Yield partial result. Output path is None until transcription is complete.
            yield session_transcription + header + rendered, None, folder_path
    return accumulator.render()


def transcribe_file(
    file_paths,
    device,
    cpu_threads,
    num_workers,
    language,
    whisper_model,
    compute_type,
    temperature,
    beam_size,
    batch_size,
    condition_on_previous_text,
    word_timestamps,
    output_format=".txt",
    output_dir=None,
    common_root=None,
    backend="local",
    remote_server_url="http://192.168.1.32:8088",
    initial_prompt: str = "",
    call_mode: str = "off",
    swap_tracks: bool = False,
    diarize: bool = False,
    num_speakers: int | None = None,
    remote_job_ref=None,
):
    """
    Transcribe the provided files:
      - Convert the file (video/WhatsApp/audio) to MP3 if necessary (or extract call tracks when call_mode != 'off').
      - Use the Whisper model (local or remote server) to transcribe the content.
      - Save the transcript to a file and return the transcription, output file path, and folder.
    """
    try:
        if not file_paths:
            logging.warning("No file paths provided for transcription.")
            yield "Please select a file", None, None
            return

        if isinstance(file_paths, str):
            file_paths = [file_paths]

        if backend == "remote":
            logging.info(f"Using remote server backend at {remote_server_url}")
            batched_model = None
        else:
            if WhisperModel is None:
                yield "Error: faster_whisper is not installed. Please install it or use the Remote Server backend.", None, None
                return
            logging.info(f"Using local device: {device}")
            model = load_model(whisper_model, compute_type, device, cpu_threads, num_workers)
            if model is None:
                yield "Error loading model", None, None
                return
            batched_model = BatchedInferencePipeline(model=model)

        normalized_call_mode = (call_mode or "off").strip().lower()
        session_transcription = ""
        total_files = len(file_paths)
        for index, file_path_str in enumerate(file_paths, 1):
            # --- validate path (security check) ---
            try:
                source_path = validate_local_media_path(file_path_str)
            except SecurityError as e:
                logging.warning("Rejected transcription input: %s", e)
                yield f"Invalid file: {e}", None, None
                continue

            file_name = source_path.name
            folder_path = str(source_path.parent)
            header = f"### File {index}/{total_files}: {file_name}\n\n"
            logging.info(f"Processing file {index}/{total_files}: {file_name}")

            # --- per-file processing: any failure is caught and logged,
            #     then the loop continues with the next file ---
            try:
                if normalized_call_mode == "off":
                    current_file_path = str(source_path)
                    yield session_transcription + header + "Converting/Preparing audio...", None, folder_path

                    # Prepare the audio file in MP3 in output_dir
                    if output_dir and common_root:
                        audio_file = build_output_path_in_dir(source_path, output_dir, common_root, ".mp3")
                    else:
                        audio_file = build_local_output_path(current_file_path, ".mp3")

                    file_ext = source_path.suffix.lower()
                    if file_ext != ".mp3":
                        if is_video_file(current_file_path):
                            extract_audio_from_video(current_file_path, str(audio_file), device=device)
                            current_file_path = str(audio_file)
                        elif is_whatsapp_audio_file(current_file_path):
                            convert_whatsapp_audio_to_mp3(current_file_path, str(audio_file), device=device)
                            current_file_path = str(audio_file)
                        elif is_audio_file(current_file_path):
                            try:
                                convert_audio_to_mp3(current_file_path, str(audio_file), device=device)
                                current_file_path = str(audio_file)
                            except Exception as conv_err:
                                logging.warning("Could not convert audio to MP3 (%s), using original audio file: %s", conv_err, current_file_path)
                        else:
                            error_msg = "Invalid file type"
                            yield session_transcription + header + error_msg, None, folder_path
                            session_transcription += header + error_msg + "\n\n---\n\n"
                            continue
                    else:
                        if output_dir and common_root and source_path.resolve() != audio_file.resolve():
                            try:
                                shutil.copy2(source_path, audio_file)
                                current_file_path = str(audio_file)
                            except Exception as e:
                                logging.warning(f"Could not copy MP3 to output directory: {e}")

                    accumulator = _SegmentAccumulator(output_format=output_format, word_timestamps=word_timestamps)
                    accumulated_transcription = yield from _stream_single_track(
                        current_file_path,
                        accumulator=accumulator,
                        backend=backend,
                        batched_model=batched_model,
                        batch_size=batch_size,
                        language=language,
                        beam_size=beam_size,
                        condition_on_previous_text=condition_on_previous_text,
                        word_timestamps=word_timestamps,
                        temperature=temperature,
                        remote_server_url=remote_server_url,
                        initial_prompt=initial_prompt,
                        session_transcription=session_transcription,
                        header=header,
                        folder_path=folder_path,
                        diarize=diarize,
                        num_speakers=num_speakers,
                        remote_job_ref=remote_job_ref,
                    )
                else:
                    yield session_transcription + header + "Extracting call audio tracks...", None, folder_path
                    temp_root = get_app_temp_root()
                    temp_root.mkdir(parents=True, exist_ok=True)
                    track_temp_dir = tempfile.mkdtemp(prefix="call_tracks_", dir=str(temp_root))
                    try:
                        extraction = extract_tracks_to_wav16k(
                            str(source_path),
                            track_temp_dir,
                            call_mode=normalized_call_mode,
                            swap_tracks=swap_tracks,
                            device=device,
                        )
                        accumulator = _SegmentAccumulator(output_format=output_format, word_timestamps=word_timestamps)

                        if extraction.mode == "dual":
                            yield session_transcription + header + "Transcribing Mic track...", None, folder_path
                            mic_segments = _transcribe_track_segments(
                                extraction.mic_path,
                                backend=backend,
                                batched_model=batched_model,
                                batch_size=batch_size,
                                language=language,
                                beam_size=beam_size,
                                condition_on_previous_text=condition_on_previous_text,
                                word_timestamps=word_timestamps,
                                temperature=temperature,
                                remote_server_url=remote_server_url,
                                initial_prompt=initial_prompt,
                                speaker="Tu",
                                diarize=False,
                                num_speakers=None,
                            )

                            yield session_transcription + header + "Transcribing Speakers track...", None, folder_path
                            speakers_default_label = None if diarize else "Interlocutore"
                            speakers_segments = _transcribe_track_segments(
                                extraction.speakers_path,
                                backend=backend,
                                batched_model=batched_model,
                                batch_size=batch_size,
                                language=language,
                                beam_size=beam_size,
                                condition_on_previous_text=condition_on_previous_text,
                                word_timestamps=word_timestamps,
                                temperature=temperature,
                                remote_server_url=remote_server_url,
                                initial_prompt=initial_prompt,
                                speaker=speakers_default_label,
                                diarize=diarize,
                                num_speakers=num_speakers,
                            )

                            merged_segments = merge_speaker_segments(mic_segments, speakers_segments)
                            for seg in merged_segments:
                                accumulator.add(seg)
                            accumulated_transcription = accumulator.render()
                        else:
                            accumulated_transcription = yield from _stream_single_track(
                                extraction.single_path,
                                accumulator=accumulator,
                                backend=backend,
                                batched_model=batched_model,
                                batch_size=batch_size,
                                language=language,
                                beam_size=beam_size,
                                condition_on_previous_text=condition_on_previous_text,
                                word_timestamps=word_timestamps,
                                temperature=temperature,
                                remote_server_url=remote_server_url,
                                initial_prompt=initial_prompt,
                                session_transcription=session_transcription,
                                header=header,
                                folder_path=folder_path,
                                diarize=diarize,
                                num_speakers=num_speakers,
                            )
                    finally:
                        shutil.rmtree(track_temp_dir, ignore_errors=True)

                logging.info(f"Transcript generated. Saving transcript to folder: {folder_path}...")
                if output_dir is not None and common_root is not None:
                    output_path = build_output_path_in_dir(
                        source_path, output_dir, common_root, f"_transcription{output_format}"
                    )
                else:
                    output_path = build_local_output_path(source_path, f"_transcription{output_format}")
                with open(output_path, "w", encoding="utf-8") as f:
                    f.write(accumulated_transcription)
                logging.info(f"Transcription saved to: {output_path}")

                # Final yield with output path for the current file
                yield session_transcription + header + accumulated_transcription, str(output_path), folder_path

                session_transcription += header + accumulated_transcription + "\n\n---\n\n"

            except Exception as file_error:
                error_msg = f"Skipped (error): {file_error}"
                logging.error("Error processing file %s: %s", file_name, file_error)
                yield session_transcription + header + error_msg, None, folder_path
                session_transcription += header + error_msg + "\n\n---\n\n"

    except Exception as e:
        logging.error(f"Error transcribing file: {e}")
        yield f"Error during transcription: {e}", None, None

def clear(folder_path):
    """Delete the specified folder (if it exists)."""
    try:
        if folder_path and os.path.exists(folder_path):
            logging.info(f"Clearing folder: {folder_path}...")
            remove_controlled_tree(folder_path)
            logging.info(f"Deleted folder: {folder_path}")
        else:
            logging.warning(f"Folder does not exist: {folder_path}")
    except Exception as e:
        logging.error(f"Error clearing folder: {e}")

def clear_and_close(folder_path):
    """Delete the folder and terminate the script."""
    try:
        if folder_path and os.path.exists(folder_path):
            logging.info(f"Clearing folder: {folder_path}...")
            remove_controlled_tree(folder_path)
            logging.info(f"Deleted folder: {folder_path}")
        else:
            logging.warning(f"Folder does not exist: {folder_path}")

        logging.info("Terminating the script...")
        os.kill(os.getpid(), signal.SIGINT)
    except Exception as e:
        logging.error(f"Error clearing folder and closing script: {e}")
