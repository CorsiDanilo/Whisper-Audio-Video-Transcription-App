import os
import sys
import time
import logging
import signal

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
from remote_transcription import transcribe_remote_file_stream
from audio_processing import is_video_file, extract_audio_from_video, is_whatsapp_audio_file, convert_whatsapp_audio_to_mp3, is_audio_file, convert_audio_to_mp3
from security_utils import (
    SecurityError,
    build_local_output_path,
    build_output_path_in_dir,
    remove_controlled_tree,
    validate_local_media_path,
)

def _seg_field(seg, key, default=None):
    return seg.get(key, default) if isinstance(seg, dict) else getattr(seg, key, default)


class _SegmentAccumulator:
    """Incrementally formats local or remote Whisper segments into .txt or .md text."""

    def __init__(self, output_format: str = ".txt", word_timestamps: bool = False):
        self.output_format = output_format
        self.word_timestamps = word_timestamps
        self.prev_end = None
        self.paragraph_words = []
        self.paragraphs = []
        self.raw_chunks = []

    def add(self, segment) -> None:
        text = (_seg_field(segment, "text", "") or "").strip()
        if self.output_format == ".md" and not self.word_timestamps:
            if not text:
                return
            seg_start = float(_seg_field(segment, "start", 0.0) or 0.0)
            seg_end = float(_seg_field(segment, "end", 0.0) or 0.0)
            start_new = False
            if self.prev_end is not None and (seg_start - self.prev_end) > 2.0:
                start_new = True
            elif len(self.paragraph_words) >= 60 and text[-1] in {".", "?", "!"}:
                start_new = True
            if start_new and self.paragraph_words:
                self.paragraphs.append(" ".join(self.paragraph_words))
                self.paragraph_words = []
            self.paragraph_words.append(text)
            self.prev_end = seg_end
            return

        if self.word_timestamps:
            words = _seg_field(segment, "words", None) or []
            if words:
                if self.output_format == ".md":
                    chunk = "\n".join(
                        f"* **[{float(_seg_field(w, 'start', 0.0)):.2f}s -> {float(_seg_field(w, 'end', 0.0)):.2f}s]** {_seg_field(w, 'word', '')}"
                        for w in words
                    ) + "\n"
                else:
                    chunk = "\n".join(
                        f"{float(_seg_field(w, 'start', 0.0)):.2f} -> {float(_seg_field(w, 'end', 0.0)):.2f} {_seg_field(w, 'word', '')}"
                        for w in words
                    ) + "\n"
                self.raw_chunks.append(chunk)
                return

        if text:
            self.raw_chunks.append(text + "\n")

    def render(self) -> str:
        if self.output_format == ".md" and not self.word_timestamps:
            parts = list(self.paragraphs)
            if self.paragraph_words:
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
    remote_job_ref=None,
):
    """
    Transcribe the provided files:
      - Convert the file (video/WhatsApp/audio) to MP3 if necessary.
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
                            import shutil
                            shutil.copy2(source_path, audio_file)
                            current_file_path = str(audio_file)
                        except Exception as e:
                            logging.warning(f"Could not copy MP3 to output directory: {e}")

                accumulator = _SegmentAccumulator(output_format=output_format, word_timestamps=word_timestamps)

                if backend == "remote":
                    logging.info(f"Sending {current_file_path} to remote server at {remote_server_url}...")
                    yield session_transcription + header + _("progress_uploading_remote"), None, folder_path

                    final_text = ""
                    has_segments = False
                    last_yield_time = time.time()
                    for event in transcribe_remote_file_stream(
                        current_file_path,
                        server_url=remote_server_url,
                        language=language,
                        temperature=temperature,
                        prompt=initial_prompt,
                        beam_size=beam_size,
                        condition_on_previous_text=condition_on_previous_text,
                        word_timestamps=word_timestamps,
                        job_ref=remote_job_ref,
                    ):
                        ev_type = event.get("event")
                        if ev_type == "started":
                            last_yield_time = time.time()
                            yield session_transcription + header + "Queued on remote server (0%)...", None, folder_path
                        elif ev_type == "status":
                            if not has_segments:
                                pct = int(round(event.get("progress", 0.0)))
                                st = event.get("status", "processing")
                                last_yield_time = time.time()
                                yield session_transcription + header + f"Remote: {st} ({pct}%)...", None, folder_path
                            elif (time.time() - last_yield_time) >= 10.0:
                                # Keep Gradio SSE stream alive during slow segments or long silent audio gaps
                                last_yield_time = time.time()
                                yield session_transcription + header + accumulator.render(), None, folder_path
                        elif ev_type == "segments":
                            for seg in event.get("segments", []):
                                accumulator.add(seg)
                            rendered = accumulator.render()
                            if rendered:
                                has_segments = True
                                last_yield_time = time.time()
                                yield session_transcription + header + rendered, None, folder_path
                        elif ev_type == "done":
                            final_text = (event.get("text") or "").strip()

                    accumulated_transcription = accumulator.render() or final_text

                else:
                    logging.info(f"Transcribing {current_file_path}...")
                    yield session_transcription + header + "Transcribing...", None, folder_path

                    segments, info = batched_model.transcribe(
                        current_file_path,
                        batch_size=batch_size,
                        language=language,
                        beam_size=beam_size,
                        condition_on_previous_text=condition_on_previous_text,
                        word_timestamps=word_timestamps,
                        temperature=temperature
                    )

                    logging.info("File transcribed successfully, generating transcript...")
                    for segment in segments:
                        accumulator.add(segment)
                        rendered = accumulator.render()
                        if rendered:
                            # Yield partial result. Output path is None until transcription is complete.
                            yield session_transcription + header + rendered, None, folder_path
                    accumulated_transcription = accumulator.render()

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
