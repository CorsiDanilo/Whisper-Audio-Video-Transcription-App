import io
import os
import struct
import tarfile
import tempfile
import types
import unittest
import wave
from pathlib import Path
from unittest.mock import MagicMock, patch

import diarization
import transcription
from audio_processing import TrackExtractionResult


def _write_pcm16_wav(
    path: Path,
    samples: list[int],
    sample_rate: int = 16000,
    channels: int = 1,
) -> None:
    with wave.open(str(path), "wb") as wf:
        wf.setnchannels(channels)
        wf.setsampwidth(2)
        wf.setframerate(sample_rate)
        wf.writeframes(struct.pack(f"<{len(samples)}h", *samples))


class AssignSpeakersTests(unittest.TestCase):
    def test_assign_speakers_by_max_overlap(self):
        segments = [
            {"start": 0.0, "end": 4.0, "text": "Hello there"},
            {"start": 4.0, "end": 9.0, "text": "Hi, how are you?"},
            {"start": 9.0, "end": 12.0, "text": "Doing great"},
        ]
        # Raw speaker IDs intentionally reversed (SPEAKER_01 appears first)
        turns = [
            {"start": 0.0, "end": 3.5, "speaker": "SPEAKER_01"},
            {"start": 3.5, "end": 8.5, "speaker": "SPEAKER_00"},
            {"start": 8.5, "end": 12.0, "speaker": "SPEAKER_01"},
        ]
        original_snapshot = [dict(s) for s in segments]

        assigned = diarization.assign_speakers_to_segments(segments, turns)

        self.assertEqual(segments, original_snapshot)
        self.assertEqual([s["speaker"] for s in assigned], ["Speaker 1", "Speaker 2", "Speaker 1"])
        self.assertEqual([s["text"] for s in assigned], ["Hello there", "Hi, how are you?", "Doing great"])

    def test_assign_speakers_empty_turns_returns_unknown(self):
        segments = [
            {"start": 0.0, "end": 2.0, "text": "Anyone there?"},
            {"start": 2.0, "end": 4.0, "text": "Still here"},
        ]
        original_snapshot = [dict(s) for s in segments]

        assigned = diarization.assign_speakers_to_segments(segments, [])

        self.assertEqual(segments, original_snapshot)
        self.assertEqual([s["speaker"] for s in assigned], ["Speaker ?", "Speaker ?"])

    def test_assign_speakers_empty_segments_returns_empty(self):
        self.assertEqual(
            diarization.assign_speakers_to_segments([], [{"start": 0.0, "end": 1.0, "speaker": 0}]),
            [],
        )

    def test_assign_speakers_nearest_turn_fallback_and_out_of_tolerance(self):
        segments = [
            {"start": 0.0, "end": 1.0, "text": "First"},
            {"start": 1.3, "end": 2.0, "text": "Close gap"},
            {"start": 10.0, "end": 11.0, "text": "Far away"},
        ]
        turns = [
            {"start": 0.0, "end": 1.0, "speaker": 5},
        ]

        assigned = diarization.assign_speakers_to_segments(segments, turns)

        self.assertEqual(
            [s["speaker"] for s in assigned],
            ["Speaker 1", "Speaker 1", "Speaker ?"],
        )

    def test_assign_speakers_sums_multiple_turns_for_same_speaker(self):
        segments = [{"start": 0.0, "end": 5.0, "text": "Long utterance"}]
        turns = [
            {"start": 0.0, "end": 1.5, "speaker": "A"},
            {"start": 1.5, "end": 3.5, "speaker": "B"},
            {"start": 3.5, "end": 5.0, "speaker": "A"},
        ]
        # Speaker A total overlap = 3.0s > Speaker B overlap = 2.0s
        assigned = diarization.assign_speakers_to_segments(segments, turns)
        self.assertEqual(assigned[0]["speaker"], "Speaker 1")


class DiarizeAudioTests(unittest.TestCase):
    def setUp(self):
        diarization.reset_diarizer_cache()

    def tearDown(self):
        diarization.reset_diarizer_cache()

    def test_diarize_audio_raises_clear_error_when_model_unavailable(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            wav_path = Path(tmpdir) / "sample.wav"
            _write_pcm16_wav(wav_path, [0, 1000, -1000, 500])

            fake_sherpa = types.SimpleNamespace(
                OfflineSpeakerSegmentationPyannoteModelConfig=MagicMock(),
                OfflineSpeakerSegmentationModelConfig=MagicMock(),
                SpeakerEmbeddingExtractorConfig=MagicMock(),
                FastClusteringConfig=MagicMock(),
                OfflineSpeakerDiarizationConfig=MagicMock(),
                OfflineSpeakerDiarization=MagicMock(),
            )

            with (
                patch.dict(os.environ, {"HF_HOME": tmpdir}, clear=False),
                patch.object(diarization, "_import_sherpa_onnx", return_value=fake_sherpa),
                patch.object(
                    diarization,
                    "_download_file",
                    side_effect=OSError("network unreachable"),
                ),
            ):
                with self.assertRaises(RuntimeError) as ctx:
                    diarization.diarize_audio(str(wav_path))

            msg = str(ctx.exception).lower()
            self.assertIn("diarization model", msg)
            self.assertIn("network unreachable", msg)

    def test_diarize_audio_raises_clear_error_when_sherpa_onnx_missing(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            wav_path = Path(tmpdir) / "sample.wav"
            _write_pcm16_wav(wav_path, [0, 1000, -1000, 500])

            with patch(
                "builtins.__import__",
                side_effect=ImportError("No module named 'sherpa_onnx'"),
            ):
                with self.assertRaises(RuntimeError) as ctx:
                    diarization._import_sherpa_onnx()

            self.assertIn("sherpa-onnx", str(ctx.exception).lower())

    def test_diarize_audio_uses_hf_home_and_normalizes_speakers(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            wav_path = Path(tmpdir) / "call.wav"
            _write_pcm16_wav(wav_path, [0, 16384, -16384, 0])

            cache_dir = Path(tmpdir) / "diarization"
            seg_path = cache_dir / "sherpa-onnx-pyannote-segmentation-3-0" / "model.onnx"
            emb_path = cache_dir / diarization.EMBEDDING_MODEL_FILENAME
            seg_path.parent.mkdir(parents=True, exist_ok=True)
            seg_path.write_bytes(b"fake-seg")
            emb_path.write_bytes(b"fake-emb")

            seg1 = types.SimpleNamespace(start=2.0, end=5.0, speaker=0)
            seg2 = types.SimpleNamespace(start=0.0, end=2.0, speaker=1)
            seg3 = types.SimpleNamespace(start=5.0, end=7.0, speaker=1)

            fake_result = MagicMock()
            fake_result.sort_by_start_time.return_value = [seg2, seg1, seg3]

            fake_diarizer_instance = MagicMock()
            fake_diarizer_instance.process.return_value = fake_result

            fake_diarizer_cls = MagicMock(return_value=fake_diarizer_instance)
            fake_sherpa = types.SimpleNamespace(
                OfflineSpeakerSegmentationPyannoteModelConfig=MagicMock(return_value="pyannote_cfg"),
                OfflineSpeakerSegmentationModelConfig=MagicMock(return_value="seg_cfg"),
                SpeakerEmbeddingExtractorConfig=MagicMock(return_value="emb_cfg"),
                FastClusteringConfig=MagicMock(return_value="cluster_cfg"),
                OfflineSpeakerDiarizationConfig=MagicMock(return_value="sd_cfg"),
                OfflineSpeakerDiarization=fake_diarizer_cls,
            )

            with (
                patch.dict(os.environ, {"HF_HOME": tmpdir}, clear=False),
                patch.object(diarization, "_import_sherpa_onnx", return_value=fake_sherpa),
            ):
                turns = diarization.diarize_audio(str(wav_path), num_speakers=2)
                # Second call should reuse cached singleton
                turns_second = diarization.diarize_audio(str(wav_path), num_speakers=2)

            self.assertEqual(fake_diarizer_cls.call_count, 1)
            fake_sherpa.FastClusteringConfig.assert_called_once_with(
                num_clusters=2, threshold=diarization.DEFAULT_CLUSTERING_THRESHOLD
            )
            self.assertEqual(
                turns,
                [
                    {"start": 0.0, "end": 2.0, "speaker": "Speaker 1"},
                    {"start": 2.0, "end": 5.0, "speaker": "Speaker 2"},
                    {"start": 5.0, "end": 7.0, "speaker": "Speaker 1"},
                ],
            )
            self.assertEqual(turns_second, turns)

    def test_cache_dir_falls_back_to_app_config_dir_when_hf_home_unset(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            env = {k: v for k, v in os.environ.items() if k != "HF_HOME"}
            with (
                patch.dict(os.environ, env, clear=True),
                patch("diarization.get_app_config_dir", return_value=tmpdir),
            ):
                cache_dir = diarization.get_diarization_cache_dir()

            self.assertEqual(cache_dir, Path(tmpdir).resolve() / "cache" / "diarization")

    def test_load_audio_uses_ffmpeg_for_non_16k_wav(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            wav_path = Path(tmpdir) / "stereo_48k.wav"
            _write_pcm16_wav(wav_path, [0, 0, 1000, 1000], sample_rate=48000, channels=2)

            pcm_bytes = struct.pack("<2h", 16384, -16384)
            completed = types.SimpleNamespace(returncode=0, stdout=pcm_bytes, stderr=b"")

            with (
                patch("diarization._get_ffmpeg_executable", return_value="/usr/bin/ffmpeg"),
                patch("diarization.subprocess.run", return_value=completed) as mock_run,
            ):
                samples = diarization._load_audio_16k_mono(str(wav_path))

            mock_run.assert_called_once()
            self.assertEqual(len(samples), 2)
            self.assertAlmostEqual(float(samples[0]), 0.5, places=4)
            self.assertAlmostEqual(float(samples[1]), -0.5, places=4)

    def test_load_audio_truncated_wav_falls_back_to_ffmpeg(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            wav_path = Path(tmpdir) / "truncated.wav"
            # Empty file causes wave.open to raise EOFError
            wav_path.write_bytes(b"")

            failed = types.SimpleNamespace(
                returncode=1, stdout=b"", stderr=b"Invalid data found when processing input"
            )
            with (
                patch("diarization._get_ffmpeg_executable", return_value="/usr/bin/ffmpeg"),
                patch("diarization.subprocess.run", return_value=failed) as mock_run,
            ):
                with self.assertRaises(RuntimeError) as ctx:
                    diarization._load_audio_16k_mono(str(wav_path))

            mock_run.assert_called_once()
            self.assertIn("ffmpeg failed", str(ctx.exception).lower())

    def test_atomic_segmentation_extract_cleans_staging_on_empty_model(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            cache_dir = Path(tmpdir) / "diarization"
            emb_path = cache_dir / diarization.EMBEDDING_MODEL_FILENAME
            emb_path.parent.mkdir(parents=True, exist_ok=True)
            emb_path.write_bytes(b"fake-emb")

            def _write_archive(model_bytes: bytes):
                def _fake_download(_url, dest):
                    dest.parent.mkdir(parents=True, exist_ok=True)
                    with tarfile.open(dest, "w:bz2") as tf:
                        info = tarfile.TarInfo(
                            name=f"{diarization.SEGMENTATION_MODEL_DIRNAME}/model.onnx"
                        )
                        info.size = len(model_bytes)
                        tf.addfile(info, io.BytesIO(model_bytes))
                    return dest

                return _fake_download

            # Empty model.onnx must fail and leave no poisoned target or staging dir
            with (
                patch.dict(os.environ, {"HF_HOME": tmpdir}, clear=False),
                patch.object(diarization, "_download_file", side_effect=_write_archive(b"")),
            ):
                with self.assertRaises(RuntimeError):
                    diarization._ensure_diarization_models()

            self.assertFalse((cache_dir / diarization.SEGMENTATION_MODEL_DIRNAME).exists())
            self.assertEqual(list(cache_dir.glob(".staging-seg-*")), [])

            # Non-empty model.onnx must extract atomically and clean up staging dir
            with (
                patch.dict(os.environ, {"HF_HOME": tmpdir}, clear=False),
                patch.object(
                    diarization, "_download_file", side_effect=_write_archive(b"onnx-bytes")
                ),
            ):
                seg_path, resolved_emb = diarization._ensure_diarization_models()

            self.assertEqual(
                seg_path,
                cache_dir / diarization.SEGMENTATION_MODEL_DIRNAME / "model.onnx",
            )
            self.assertEqual(seg_path.read_bytes(), b"onnx-bytes")
            self.assertEqual(resolved_emb, emb_path)
            self.assertEqual(list(cache_dir.glob(".staging-seg-*")), [])

    def test_safe_extract_tar_rejects_path_traversal(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            archive_path = Path(tmpdir) / "evil.tar.bz2"
            extract_dir = Path(tmpdir) / "extract"
            extract_dir.mkdir()

            with tarfile.open(archive_path, "w:bz2") as tf:
                info = tarfile.TarInfo(name="../escape.txt")
                data = b"malicious"
                info.size = len(data)
                tf.addfile(info, io.BytesIO(data))

            with self.assertRaises(RuntimeError):
                diarization._safe_extract_tar(archive_path, extract_dir)


class RequirementsTests(unittest.TestCase):
    def test_requirements_include_sherpa_onnx_without_torch_in_cpu(self):
        repo_root = Path(__file__).resolve().parent.parent
        all_files = [
            "requirements_cpu.txt",
            "requirements_gpu.txt",
            "requirements_linux.txt",
            "requirements_macos.txt",
            "requirements_docker_cpu.txt",
            "requirements_docker_gpu.txt",
        ]
        cpu_only_files = [
            "requirements_cpu.txt",
            "requirements_linux.txt",
            "requirements_macos.txt",
            "requirements_docker_cpu.txt",
        ]
        for filename in all_files:
            text = (repo_root / filename).read_text(encoding="utf-8")
            self.assertRegex(text, r"(?im)^sherpa-onnx>=1\.10\.0$", msg=filename)

        for filename in cpu_only_files:
            text = (repo_root / filename).read_text(encoding="utf-8")
            self.assertNotRegex(text, r"(?im)^torch(?:[<>=!~].*)?$", msg=filename)


class LocalDiarizationTranscriptionTests(unittest.TestCase):
    def test_local_transcribe_file_runs_diarization_before_decoding(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            audio_path = Path(tmpdir) / "meeting.mp3"
            audio_path.write_bytes(b"fake-mp3")

            call_order = []

            def fake_diarize(path, num_speakers=None):
                call_order.append(("diarize", path, num_speakers))
                return [
                    {"start": 0.0, "end": 2.5, "speaker": "SPEAKER_01"},
                    {"start": 2.5, "end": 5.0, "speaker": "SPEAKER_00"},
                    {"start": 5.0, "end": 7.5, "speaker": "SPEAKER_01"},
                ]

            class FakeBatchedPipeline:
                def __init__(self, model):
                    self.model = model

                def transcribe(self, path, **kwargs):
                    call_order.append(("transcribe", path))

                    def _gen():
                        yield types.SimpleNamespace(start=0.2, end=2.0, text="Ciao a tutti.")
                        yield types.SimpleNamespace(start=2.7, end=4.8, text="Buongiorno!")
                        yield types.SimpleNamespace(start=5.1, end=7.0, text="Iniziamo.")

                    return (_gen(), types.SimpleNamespace())

            with (
                patch.object(transcription, "WhisperModel", object()),
                patch.object(transcription, "load_model", return_value=object()),
                patch.object(transcription, "BatchedInferencePipeline", FakeBatchedPipeline),
                patch.object(transcription, "diarize_audio", side_effect=fake_diarize),
            ):
                yields = list(
                    transcription.transcribe_file(
                        file_paths=[str(audio_path)],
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
                        call_mode="off",
                        diarize=True,
                        num_speakers=2,
                    )
                )

            self.assertEqual(
                call_order,
                [
                    ("diarize", str(audio_path), 2),
                    ("transcribe", str(audio_path)),
                ],
            )

            partial_texts = [text for text, path, _ in yields if path is None]
            self.assertTrue(any("[Speaker 1]: Ciao a tutti.\n" in t and "[Speaker 2]:" not in t for t in partial_texts))
            self.assertTrue(any("[Speaker 1]: Ciao a tutti.\n[Speaker 2]: Buongiorno!\n" in t for t in partial_texts))

            final_text, output_path, _folder = yields[-1]
            self.assertIsNotNone(output_path)
            expected_body = (
                "[Speaker 1]: Ciao a tutti.\n"
                "[Speaker 2]: Buongiorno!\n"
                "[Speaker 1]: Iniziamo.\n"
            )
            self.assertIn(expected_body, final_text)
            self.assertEqual(Path(output_path).read_text(encoding="utf-8"), expected_body)

    def test_local_transcribe_file_dual_track_diarize_only_diarizes_speakers_track(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            tmp_path = Path(tmpdir)
            source_file = tmp_path / "call.mkv"
            source_file.write_bytes(b"fake-mkv")
            temp_root = tmp_path / "app_temp"

            created_paths: dict[str, Path] = {}
            call_order = []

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

            def fake_diarize(path, num_speakers=None):
                call_order.append(("diarize", path, num_speakers))
                return [
                    {"start": 1.0, "end": 3.0, "speaker": "SPEAKER_00"},
                    {"start": 5.0, "end": 7.0, "speaker": "SPEAKER_01"},
                ]

            class FakeBatchedPipeline:
                def __init__(self, model):
                    self.model = model

                def transcribe(self, path, **kwargs):
                    call_order.append(("transcribe", path))
                    if path.endswith("_mic.wav"):
                        return (
                            [
                                types.SimpleNamespace(start=0.2, end=0.9, text="Ciao team."),
                                types.SimpleNamespace(start=3.2, end=4.5, text="Ottimo punto."),
                            ],
                            types.SimpleNamespace(),
                        )
                    return (
                        [
                            types.SimpleNamespace(start=1.2, end=2.8, text="Eccomi!"),
                            types.SimpleNamespace(start=5.2, end=6.8, text="Concordo."),
                        ],
                        types.SimpleNamespace(),
                    )

            with (
                patch.dict(os.environ, {"WHISPER_UTILITY_TEMP_DIR": str(temp_root)}),
                patch.object(transcription, "WhisperModel", object()),
                patch.object(transcription, "load_model", return_value=object()),
                patch.object(transcription, "BatchedInferencePipeline", FakeBatchedPipeline),
                patch.object(transcription, "extract_tracks_to_wav16k", side_effect=fake_extract),
                patch.object(transcription, "diarize_audio", side_effect=fake_diarize) as mock_diarize,
            ):
                yields = list(
                    transcription.transcribe_file(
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
                        diarize=True,
                        num_speakers=2,
                    )
                )

            mic_str = str(created_paths["mic"])
            spk_str = str(created_paths["speakers"])
            mock_diarize.assert_called_once_with(spk_str, num_speakers=2)
            self.assertEqual(
                call_order,
                [
                    ("transcribe", mic_str),
                    ("diarize", spk_str, 2),
                    ("transcribe", spk_str),
                ],
            )

            final_text, output_path, _folder = yields[-1]
            self.assertIsNotNone(output_path)
            expected_body = (
                "[Tu]: Ciao team.\n"
                "[Speaker 1]: Eccomi!\n"
                "[Tu]: Ottimo punto.\n"
                "[Speaker 2]: Concordo.\n"
            )
            self.assertIn(expected_body, final_text)
            self.assertEqual(Path(output_path).read_text(encoding="utf-8"), expected_body)
            self.assertFalse(created_paths["mic"].exists())
            self.assertFalse(created_paths["speakers"].exists())
            self.assertFalse(created_paths["dir"].exists())


if __name__ == "__main__":
    unittest.main()
