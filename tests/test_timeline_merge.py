import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from audio_processing import TrackExtractionResult
from transcription import _SegmentAccumulator, merge_speaker_segments, transcribe_file


class TimelineMergeTests(unittest.TestCase):
    def test_merge_speaker_segments_sorts_chronologically_and_handles_empty_track(self):
        mic_segments = [
            {"start": 4.0, "end": 5.5, "text": "Perfetto, procediamo.", "speaker": "Tu"},
            {"start": 1.0, "end": 1.8, "text": "Ciao a tutti.", "speaker": "Tu"},
        ]
        speakers_segments = [
            {"start": 2.0, "end": 3.5, "text": "Ciao! Tutto pronto.", "speaker": "Speaker 1"},
            {"start": 1.0, "end": 1.5, "text": "Buongiorno.", "speaker": "Speaker 2"},
            {"start": 5.6, "end": 6.4, "text": "Ottimo.", "speaker": "Speaker 2"},
        ]

        merged = merge_speaker_segments(mic_segments, speakers_segments)
        self.assertEqual(
            [(s["start"], s["end"], s["speaker"], s["text"]) for s in merged],
            [
                (1.0, 1.5, "Speaker 2", "Buongiorno."),
                (1.0, 1.8, "Tu", "Ciao a tutti."),
                (2.0, 3.5, "Speaker 1", "Ciao! Tutto pronto."),
                (4.0, 5.5, "Tu", "Perfetto, procediamo."),
                (5.6, 6.4, "Speaker 2", "Ottimo."),
            ],
        )

        # Works cleanly when mic track is silent/empty
        only_speakers = merge_speaker_segments([], speakers_segments)
        self.assertEqual(
            [s["speaker"] for s in only_speakers],
            ["Speaker 2", "Speaker 1", "Speaker 2"],
        )

        # Works cleanly when speakers track is empty and when both are empty
        only_mic = merge_speaker_segments(mic_segments, [])
        self.assertEqual([s["start"] for s in only_mic], [1.0, 4.0])
        self.assertEqual(merge_speaker_segments([], []), [])

    def test_merge_speaker_segments_defaults_missing_speaker_without_mutating_input(self):
        mic = [{"start": 0.0, "end": 1.0, "text": "Eccomi"}]
        spk = [{"start": 0.5, "end": 1.2, "text": "Ti sento"}]

        merged = merge_speaker_segments(mic, spk)
        self.assertEqual(merged[0]["speaker"], "Tu")
        self.assertEqual(merged[1]["speaker"], "Interlocutore")
        self.assertNotIn("speaker", mic[0])
        self.assertNotIn("speaker", spk[0])


class SegmentAccumulatorSpeakerTests(unittest.TestCase):
    def test_segment_accumulator_coalesces_consecutive_speaker_txt_and_md(self):
        segments = [
            {"start": 0.0, "end": 1.0, "text": "Ciao,", "speaker": "Tu"},
            {"start": 1.1, "end": 2.0, "text": "come va?", "speaker": "Tu"},
            {"start": 2.2, "end": 3.0, "text": "Bene grazie!", "speaker": "Speaker 1"},
            {"start": 3.5, "end": 4.2, "text": "E tu?", "speaker": "Speaker 1"},
            {"start": 4.5, "end": 5.0, "text": "   ", "speaker": "Speaker 1"},
            {"start": 5.1, "end": 6.0, "text": "Tutto bene.", "speaker": "Tu"},
        ]

        txt_acc = _SegmentAccumulator(output_format=".txt", word_timestamps=False)
        for seg in segments:
            txt_acc.add(seg)
        self.assertEqual(
            txt_acc.render(),
            "[Tu]: Ciao, come va?\n"
            "[Speaker 1]: Bene grazie! E tu?\n"
            "[Tu]: Tutto bene.\n",
        )

        md_acc = _SegmentAccumulator(output_format=".md", word_timestamps=False)
        for seg in segments:
            md_acc.add(seg)
        self.assertEqual(
            md_acc.render(),
            "**Tu:** Ciao, come va?\n\n"
            "**Speaker 1:** Bene grazie! E tu?\n\n"
            "**Tu:** Tutto bene.",
        )

    def test_segment_accumulator_preserves_legacy_output_when_speaker_is_none(self):
        unattributed = [
            {"start": 0.0, "end": 1.0, "text": "First sentence.", "speaker": None},
            {"start": 1.2, "end": 2.0, "text": "Second sentence."},
            {"start": 5.0, "end": 6.0, "text": "After pause.", "speaker": None},
        ]

        txt_acc = _SegmentAccumulator(output_format=".txt", word_timestamps=False)
        for seg in unattributed:
            txt_acc.add(seg)
        self.assertEqual(
            txt_acc.render(),
            "First sentence.\nSecond sentence.\nAfter pause.\n",
        )

        md_acc = _SegmentAccumulator(output_format=".md", word_timestamps=False)
        for seg in unattributed:
            md_acc.add(seg)
        self.assertEqual(
            md_acc.render(),
            "First sentence. Second sentence.\n\nAfter pause.",
        )

    def test_segment_accumulator_incremental_render_and_word_timestamps(self):
        txt_acc = _SegmentAccumulator(output_format=".txt", word_timestamps=False)
        txt_acc.add({"start": 0.0, "end": 1.0, "text": "Uno", "speaker": "Tu"})
        self.assertEqual(txt_acc.render(), "[Tu]: Uno\n")
        txt_acc.add({"start": 1.0, "end": 2.0, "text": "due", "speaker": "Tu"})
        self.assertEqual(txt_acc.render(), "[Tu]: Uno due\n")

        md_acc = _SegmentAccumulator(output_format=".md", word_timestamps=False)
        md_acc.add({"start": 0.0, "end": 1.0, "text": "Uno", "speaker": "Tu"})
        self.assertEqual(md_acc.render(), "**Tu:** Uno")
        md_acc.add({"start": 1.0, "end": 2.0, "text": "due", "speaker": "Tu"})
        self.assertEqual(md_acc.render(), "**Tu:** Uno due")

        wt_txt = _SegmentAccumulator(output_format=".txt", word_timestamps=True)
        wt_txt.add({
            "start": 0.0,
            "end": 1.0,
            "text": "Ciao",
            "speaker": "Tu",
            "words": [{"start": 0.0, "end": 0.5, "word": "Ciao"}],
        })
        wt_txt.add({
            "start": 0.5,
            "end": 1.0,
            "text": "mondo",
            "speaker": "Tu",
            "words": [{"start": 0.5, "end": 1.0, "word": "mondo"}],
        })
        wt_txt.add({
            "start": 1.2,
            "end": 1.8,
            "text": "Salve",
            "speaker": "Speaker 1",
            "words": [{"start": 1.2, "end": 1.8, "word": "Salve"}],
        })
        self.assertEqual(
            wt_txt.render(),
            "[Tu]:\n0.00 -> 0.50 Ciao\n0.50 -> 1.00 mondo\n"
            "[Speaker 1]:\n1.20 -> 1.80 Salve\n",
        )

        wt_md = _SegmentAccumulator(output_format=".md", word_timestamps=True)
        wt_md.add({
            "start": 0.0,
            "end": 0.5,
            "text": "Ciao",
            "speaker": "Tu",
            "words": [{"start": 0.0, "end": 0.5, "word": "Ciao"}],
        })
        wt_md.add({
            "start": 1.2,
            "end": 1.8,
            "text": "Salve",
            "speaker": "Speaker 1",
            "words": [{"start": 1.2, "end": 1.8, "word": "Salve"}],
        })
        self.assertEqual(
            wt_md.render(),
            "**Tu:**\n* **[0.00s -> 0.50s]** Ciao\n\n"
            "**Speaker 1:**\n* **[1.20s -> 1.80s]** Salve\n",
        )


class TranscribeFileCallModeTests(unittest.TestCase):
    def test_transcribe_file_dual_track_merges_and_cleans_temp(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            source_file = tmp_path / "call.mkv"
            source_file.write_bytes(b"fake-mkv")
            temp_root = tmp_path / "app_temp"

            created_paths: dict[str, Path] = {}

            def fake_extract(file_path, output_dir, call_mode="auto", swap_tracks=False, device=None):
                out_dir = Path(output_dir)
                out_dir.mkdir(parents=True, exist_ok=True)
                mic_file = out_dir / "call_mic.wav"
                spk_file = out_dir / "call_speakers.wav"
                mic_file.write_bytes(b"mic-wav")
                spk_file.write_bytes(b"spk-wav")
                created_paths["dir"] = out_dir
                created_paths["mic"] = mic_file
                created_paths["speakers"] = spk_file
                return TrackExtractionResult(
                    mode="dual",
                    mic_path=str(mic_file),
                    speakers_path=str(spk_file),
                    single_path=None,
                )

            class FakeBatchedPipeline:
                def __init__(self, model):
                    self.model = model
                    self.calls = []

                def transcribe(self, audio_path, **kwargs):
                    self.calls.append(audio_path)
                    # Temp tracks must still exist while transcribing
                    self.assert_exists(audio_path)
                    if audio_path.endswith("_mic.wav"):
                        return (
                            [
                                SimpleNamespace(start=0.5, end=1.4, text="Ciao, mi senti?"),
                                SimpleNamespace(start=4.0, end=5.0, text="Perfetto, iniziamo."),
                            ],
                            SimpleNamespace(),
                        )
                    return (
                        [
                            SimpleNamespace(start=1.8, end=3.2, text="Si, forte e chiaro!"),
                        ],
                        SimpleNamespace(),
                    )

                @staticmethod
                def assert_exists(path_str):
                    if not Path(path_str).is_file():
                        raise AssertionError(f"Expected temp file to exist: {path_str}")

            with (
                mock.patch.dict(os.environ, {"WHISPER_UTILITY_TEMP_DIR": str(temp_root)}),
                mock.patch("transcription.WhisperModel", object()),
                mock.patch("transcription.load_model", return_value=object()),
                mock.patch("transcription.BatchedInferencePipeline", FakeBatchedPipeline),
                mock.patch("transcription.extract_tracks_to_wav16k", side_effect=fake_extract) as mock_extract,
            ):
                results = list(
                    transcribe_file(
                        file_paths=[str(source_file)],
                        device="cpu",
                        cpu_threads=2,
                        num_workers=1,
                        language="it",
                        whisper_model="tiny",
                        compute_type="int8",
                        temperature=0.0,
                        beam_size=1,
                        batch_size=4,
                        condition_on_previous_text=False,
                        word_timestamps=False,
                        output_format=".txt",
                        backend="local",
                        call_mode="auto",
                        swap_tracks=False,
                        diarize=False,
                        num_speakers=None,
                    )
                )

            mock_extract.assert_called_once()
            self.assertEqual(mock_extract.call_args.kwargs["call_mode"], "auto")
            self.assertEqual(mock_extract.call_args.kwargs["swap_tracks"], False)

            final_text, output_path, _folder = results[-1]
            self.assertIsNotNone(output_path)
            expected_body = (
                "[Tu]: Ciao, mi senti?\n"
                "[Interlocutore]: Si, forte e chiaro!\n"
                "[Tu]: Perfetto, iniziamo.\n"
            )
            self.assertIn(expected_body, final_text)
            self.assertEqual(Path(output_path).read_text(encoding="utf-8"), expected_body)

            # Temp extracted files and their temp directory must be removed in finally
            self.assertFalse(created_paths["mic"].exists())
            self.assertFalse(created_paths["speakers"].exists())
            self.assertFalse(created_paths["dir"].exists())

    def test_transcribe_file_call_mode_single_fallback_and_cleans_temp(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            source_file = tmp_path / "mono_call.mp4"
            source_file.write_bytes(b"fake-mp4")
            temp_root = tmp_path / "app_temp"

            created_paths: dict[str, Path] = {}

            def fake_extract(file_path, output_dir, call_mode="auto", swap_tracks=False, device=None):
                out_dir = Path(output_dir)
                out_dir.mkdir(parents=True, exist_ok=True)
                single_file = out_dir / "mono_call_mono16k.wav"
                single_file.write_bytes(b"mono-wav")
                created_paths["dir"] = out_dir
                created_paths["single"] = single_file
                return TrackExtractionResult(
                    mode="single",
                    mic_path=None,
                    speakers_path=None,
                    single_path=str(single_file),
                )

            seen_paths = []

            class FakeBatchedPipeline:
                def __init__(self, model):
                    self.model = model

                def transcribe(self, audio_path, **kwargs):
                    seen_paths.append(audio_path)
                    return ([SimpleNamespace(start=0.0, end=1.5, text="Solo una traccia.")], SimpleNamespace())

            with (
                mock.patch.dict(os.environ, {"WHISPER_UTILITY_TEMP_DIR": str(temp_root)}),
                mock.patch("transcription.WhisperModel", object()),
                mock.patch("transcription.load_model", return_value=object()),
                mock.patch("transcription.BatchedInferencePipeline", FakeBatchedPipeline),
                mock.patch("transcription.extract_tracks_to_wav16k", side_effect=fake_extract),
            ):
                results = list(
                    transcribe_file(
                        file_paths=[str(source_file)],
                        device="cpu",
                        cpu_threads=2,
                        num_workers=1,
                        language="it",
                        whisper_model="tiny",
                        compute_type="int8",
                        temperature=0.0,
                        beam_size=1,
                        batch_size=4,
                        condition_on_previous_text=False,
                        word_timestamps=False,
                        output_format=".txt",
                        backend="local",
                        call_mode="multitrack",
                    )
                )

            self.assertEqual(seen_paths, [str(created_paths["single"])])
            _final_text, output_path, _folder = results[-1]
            self.assertIsNotNone(output_path)
            self.assertEqual(Path(output_path).read_text(encoding="utf-8"), "Solo una traccia.\n")
            self.assertFalse(created_paths["single"].exists())
            self.assertFalse(created_paths["dir"].exists())

    def test_transcribe_file_default_call_mode_off_preserves_legacy_behavior(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            source_file = tmp_path / "voice.mp3"
            source_file.write_bytes(b"fake-mp3")

            seen_paths = []

            class FakeBatchedPipeline:
                def __init__(self, model):
                    self.model = model

                def transcribe(self, audio_path, **kwargs):
                    seen_paths.append(audio_path)
                    return ([SimpleNamespace(start=0.0, end=1.2, text="Legacy single track.")], SimpleNamespace())

            with (
                mock.patch("transcription.WhisperModel", object()),
                mock.patch("transcription.load_model", return_value=object()),
                mock.patch("transcription.BatchedInferencePipeline", FakeBatchedPipeline),
                mock.patch("transcription.extract_tracks_to_wav16k") as mock_extract,
            ):
                results = list(
                    transcribe_file(
                        file_paths=[str(source_file)],
                        device="cpu",
                        cpu_threads=2,
                        num_workers=1,
                        language="en",
                        whisper_model="tiny",
                        compute_type="int8",
                        temperature=0.0,
                        beam_size=1,
                        batch_size=4,
                        condition_on_previous_text=False,
                        word_timestamps=False,
                        output_format=".txt",
                        backend="local",
                    )
                )

            mock_extract.assert_not_called()
            self.assertEqual(seen_paths, [str(source_file)])
            _final_text, output_path, _folder = results[-1]
            self.assertIsNotNone(output_path)
            self.assertEqual(Path(output_path).read_text(encoding="utf-8"), "Legacy single track.\n")

    def test_transcribe_file_dual_track_remote_and_cleanup_on_error(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            source_file = tmp_path / "meeting.mkv"
            source_file.write_bytes(b"fake-mkv")
            temp_root = tmp_path / "app_temp"

            created_dirs: list[Path] = []

            def fake_extract(file_path, output_dir, call_mode="auto", swap_tracks=False, device=None):
                out_dir = Path(output_dir)
                out_dir.mkdir(parents=True, exist_ok=True)
                mic_file = out_dir / "meeting_mic.wav"
                spk_file = out_dir / "meeting_speakers.wav"
                mic_file.write_bytes(b"mic-wav")
                spk_file.write_bytes(b"spk-wav")
                created_dirs.append(out_dir)
                return TrackExtractionResult(
                    mode="dual",
                    mic_path=str(mic_file),
                    speakers_path=str(spk_file),
                    single_path=None,
                )

            def fake_remote_stream(audio_path, **kwargs):
                if audio_path.endswith("_mic.wav"):
                    yield {
                        "event": "segments",
                        "segments": [{"start": 2.0, "end": 3.0, "text": "Ottimo."}],
                    }
                    yield {"event": "done", "text": "Ottimo."}
                else:
                    yield {
                        "event": "segments",
                        "segments": [{"start": 0.5, "end": 1.5, "text": "Partiamo pure."}],
                    }
                    yield {"event": "done", "text": "Partiamo pure."}

            with (
                mock.patch.dict(os.environ, {"WHISPER_UTILITY_TEMP_DIR": str(temp_root)}),
                mock.patch("transcription.extract_tracks_to_wav16k", side_effect=fake_extract),
                mock.patch("transcription.transcribe_remote_file_stream", side_effect=fake_remote_stream),
            ):
                results = list(
                    transcribe_file(
                        file_paths=[str(source_file)],
                        device="cpu",
                        cpu_threads=2,
                        num_workers=1,
                        language="it",
                        whisper_model="tiny",
                        compute_type="int8",
                        temperature=0.0,
                        beam_size=1,
                        batch_size=4,
                        condition_on_previous_text=False,
                        word_timestamps=False,
                        output_format=".md",
                        backend="remote",
                        remote_server_url="http://localhost:8088",
                        call_mode="multitrack",
                    )
                )

            _final_text, output_path, _folder = results[-1]
            self.assertIsNotNone(output_path)
            self.assertEqual(
                Path(output_path).read_text(encoding="utf-8"),
                "**Interlocutore:** Partiamo pure.\n\n**Tu:** Ottimo.",
            )
            self.assertFalse(created_dirs[-1].exists())

            # Error path still cleans up temp directory in finally
            with (
                mock.patch.dict(os.environ, {"WHISPER_UTILITY_TEMP_DIR": str(temp_root)}),
                mock.patch("transcription.extract_tracks_to_wav16k", side_effect=fake_extract),
                mock.patch("transcription.transcribe_remote_file_stream", side_effect=RuntimeError("remote boom")),
            ):
                error_results = list(
                    transcribe_file(
                        file_paths=[str(source_file)],
                        device="cpu",
                        cpu_threads=2,
                        num_workers=1,
                        language="it",
                        whisper_model="tiny",
                        compute_type="int8",
                        temperature=0.0,
                        beam_size=1,
                        batch_size=4,
                        condition_on_previous_text=False,
                        word_timestamps=False,
                        output_format=".txt",
                        backend="remote",
                        remote_server_url="http://localhost:8088",
                        call_mode="multitrack",
                    )
                )

            self.assertIn("Skipped (error): remote boom", error_results[-1][0])
            self.assertIsNone(error_results[-1][1])
            self.assertFalse(created_dirs[-1].exists())


if __name__ == "__main__":
    unittest.main()
