import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

import remote_transcription
import transcription
from audio_processing import TrackExtractionResult


def _mock_response(status_code: int, json_data: dict | None = None, text: str = "") -> MagicMock:
    resp = MagicMock()
    resp.status_code = status_code
    resp.text = text
    if json_data is not None:
        resp.json.return_value = json_data
    return resp


class RemoteDiarizeClientTests(unittest.TestCase):
    def test_transcribe_remote_file_stream_forwards_diarize_and_preserves_speaker(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            audio_path = Path(tmpdir) / "sample.wav"
            audio_path.write_bytes(b"RIFF-fake-wav")

            post_calls = []

            def fake_post(url, files=None, data=None, timeout=None):
                post_calls.append({"url": url, "data": dict(data or {})})
                return _mock_response(202, {"job_id": "job-123"})

            poll_responses = [
                _mock_response(
                    200,
                    {
                        "status": "processing",
                        "progress": 50.0,
                        "duration": 4.0,
                        "processed_sec": 2.0,
                        "next_index": 1,
                        "segments": [
                            {"start": 0.0, "end": 1.2, "text": "Ciao", "speaker": "Speaker 1"}
                        ],
                    },
                ),
                _mock_response(
                    200,
                    {
                        "status": "completed",
                        "progress": 100.0,
                        "duration": 4.0,
                        "processed_sec": 4.0,
                        "next_index": 2,
                        "text": "Ciao Come stai?",
                        "segments": [
                            {"start": 1.3, "end": 2.5, "text": "Come stai?", "speaker": "Speaker 2"}
                        ],
                    },
                ),
            ]

            with (
                patch.object(remote_transcription.requests, "post", side_effect=fake_post),
                patch.object(remote_transcription.requests, "get", side_effect=poll_responses),
            ):
                events = list(
                    remote_transcription.transcribe_remote_file_stream(
                        str(audio_path),
                        server_url="http://localhost:8088",
                        diarize=True,
                        num_speakers=3,
                        poll_interval=0.0,
                    )
                )

            self.assertEqual(len(post_calls), 1)
            self.assertEqual(post_calls[0]["url"], "http://localhost:8088/api/transcribe/jobs")
            self.assertEqual(post_calls[0]["data"]["diarize"], "true")
            self.assertEqual(post_calls[0]["data"]["num_speakers"], "3")

            seg_events = [ev for ev in events if ev.get("event") == "segments"]
            self.assertEqual(len(seg_events), 2)
            all_segments = [seg for ev in seg_events for seg in ev["segments"]]
            self.assertEqual(
                [(s["text"], s["speaker"]) for s in all_segments],
                [("Ciao", "Speaker 1"), ("Come stai?", "Speaker 2")],
            )

            acc = transcription._SegmentAccumulator(output_format=".txt", word_timestamps=False)
            for seg in all_segments:
                acc.add(seg)
            self.assertEqual(
                acc.render(),
                "[Speaker 1]: Ciao\n[Speaker 2]: Come stai?\n",
            )

    def test_transcribe_remote_file_stream_omits_diarize_when_disabled(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            audio_path = Path(tmpdir) / "sample.wav"
            audio_path.write_bytes(b"RIFF-fake-wav")

            captured_data = []

            def fake_post(url, files=None, data=None, timeout=None):
                captured_data.append(dict(data or {}))
                return _mock_response(202, {"job_id": "job-legacy"})

            poll_resp = _mock_response(
                200,
                {
                    "status": "completed",
                    "progress": 100.0,
                    "text": "Ciao",
                    "segments": [{"start": 0.0, "end": 1.2, "text": "Ciao"}],
                },
            )

            with (
                patch.object(remote_transcription.requests, "post", side_effect=fake_post),
                patch.object(remote_transcription.requests, "get", return_value=poll_resp),
            ):
                list(
                    remote_transcription.transcribe_remote_file_stream(
                        str(audio_path),
                        server_url="http://localhost:8088",
                        diarize=False,
                        num_speakers=3,
                        poll_interval=0.0,
                    )
                )

            self.assertEqual(len(captured_data), 1)
            self.assertNotIn("diarize", captured_data[0])
            self.assertNotIn("num_speakers", captured_data[0])

    def test_transcribe_remote_file_forwards_diarize_and_preserves_speaker(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            audio_path = Path(tmpdir) / "sample.mp3"
            audio_path.write_bytes(b"fake-mp3")

            captured_posts = []

            def fake_post(url, files=None, data=None, timeout=None):
                captured_posts.append({"url": url, "data": dict(data or {})})
                return _mock_response(
                    200,
                    {
                        "text": "Ciao Eccoci",
                        "language": "it",
                        "duration": 3.0,
                        "segments": [
                            {"start": 0.0, "end": 1.2, "text": "Ciao", "speaker": "Speaker 1"},
                            {"start": 1.3, "end": 2.8, "text": "Eccoci", "speaker": "Speaker 2"},
                        ],
                    },
                )

            with patch.object(remote_transcription.requests, "post", side_effect=fake_post):
                text, meta = remote_transcription.transcribe_remote_file(
                    str(audio_path),
                    server_url="http://localhost:8088",
                    diarize=True,
                    num_speakers=2,
                )

            self.assertEqual(text, "Ciao Eccoci")
            self.assertEqual(captured_posts[0]["url"], "http://localhost:8088/v1/audio/transcriptions")
            self.assertEqual(captured_posts[0]["data"]["diarize"], "true")
            self.assertEqual(captured_posts[0]["data"]["num_speakers"], "2")
            self.assertEqual(
                [s["speaker"] for s in meta["segments"]],
                ["Speaker 1", "Speaker 2"],
            )

    def test_transcribe_remote_file_stream_404_fallback_forwards_diarize_and_num_speakers(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            audio_path = Path(tmpdir) / "sample.wav"
            audio_path.write_bytes(b"RIFF-fake-wav")

            captured_posts = []

            def fake_post(url, files=None, data=None, timeout=None):
                captured_posts.append({"url": url, "data": dict(data or {})})
                if url.endswith("/api/transcribe/jobs"):
                    return _mock_response(404, text="Not Found")
                return _mock_response(
                    200,
                    {
                        "text": "Salve",
                        "language": "it",
                        "duration": 1.5,
                        "segments": [
                            {"start": 0.0, "end": 1.2, "text": "Salve", "speaker": "Speaker 1"}
                        ],
                    },
                )

            with patch.object(remote_transcription.requests, "post", side_effect=fake_post):
                events = list(
                    remote_transcription.transcribe_remote_file_stream(
                        str(audio_path),
                        server_url="http://localhost:8088",
                        diarize=True,
                        num_speakers=2,
                    )
                )

            self.assertEqual(len(captured_posts), 2)
            self.assertEqual(captured_posts[0]["url"], "http://localhost:8088/api/transcribe/jobs")
            self.assertEqual(captured_posts[0]["data"]["diarize"], "true")
            self.assertEqual(captured_posts[0]["data"]["num_speakers"], "2")
            self.assertEqual(captured_posts[1]["url"], "http://localhost:8088/v1/audio/transcriptions")
            self.assertEqual(captured_posts[1]["data"]["diarize"], "true")
            self.assertEqual(captured_posts[1]["data"]["num_speakers"], "2")

            seg_events = [ev for ev in events if ev.get("event") == "segments"]
            self.assertEqual(len(seg_events), 1)
            self.assertEqual(seg_events[0]["segments"][0]["speaker"], "Speaker 1")

    def test_transcribe_remote_file_omits_num_speakers_when_none_or_non_positive(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            audio_path = Path(tmpdir) / "sample.mp3"
            audio_path.write_bytes(b"fake-mp3")

            captured_posts = []

            def fake_post(url, files=None, data=None, timeout=None):
                captured_posts.append(dict(data or {}))
                return _mock_response(200, {"text": "Ok", "segments": []})

            with patch.object(remote_transcription.requests, "post", side_effect=fake_post):
                remote_transcription.transcribe_remote_file(
                    str(audio_path),
                    server_url="http://localhost:8088",
                    diarize=True,
                    num_speakers=None,
                )
                remote_transcription.transcribe_remote_file(
                    str(audio_path),
                    server_url="http://localhost:8088",
                    diarize=True,
                    num_speakers=0,
                )
                remote_transcription.transcribe_remote_file(
                    str(audio_path),
                    server_url="http://localhost:8088",
                    diarize=False,
                    num_speakers=2,
                )

            self.assertEqual(captured_posts[0]["diarize"], "true")
            self.assertNotIn("num_speakers", captured_posts[0])
            self.assertEqual(captured_posts[1]["diarize"], "true")
            self.assertNotIn("num_speakers", captured_posts[1])
            self.assertNotIn("diarize", captured_posts[2])
            self.assertNotIn("num_speakers", captured_posts[2])


class RemoteTranscriptionOrchestrationTests(unittest.TestCase):
    def test_transcribe_file_remote_dual_track_diarizes_only_speakers_track_and_merges(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            tmp_path = Path(tmpdir)
            source_file = tmp_path / "call.mkv"
            source_file.write_bytes(b"fake-mkv")
            temp_root = tmp_path / "app_temp"

            def fake_extract(file_path, output_dir, call_mode="auto", swap_tracks=False, device=None):
                out_dir = Path(output_dir)
                out_dir.mkdir(parents=True, exist_ok=True)
                mic_file = out_dir / "call_mic.wav"
                spk_file = out_dir / "call_speakers.wav"
                mic_file.write_bytes(b"mic-wav")
                spk_file.write_bytes(b"spk-wav")
                return TrackExtractionResult(
                    mode="dual",
                    mic_path=str(mic_file),
                    speakers_path=str(spk_file),
                    single_path=None,
                )

            remote_calls = []

            def fake_remote_stream(audio_path, **kwargs):
                remote_calls.append(
                    {
                        "audio_path": audio_path,
                        "diarize": kwargs.get("diarize"),
                        "num_speakers": kwargs.get("num_speakers"),
                    }
                )
                if audio_path.endswith("_mic.wav"):
                    yield {
                        "event": "segments",
                        "segments": [
                            {"start": 0.2, "end": 1.0, "text": "Ciao a tutti."},
                            {"start": 3.0, "end": 4.2, "text": "Perfetto."},
                        ],
                    }
                    yield {"event": "done", "text": "Ciao a tutti. Perfetto."}
                else:
                    yield {
                        "event": "segments",
                        "segments": [
                            {"start": 1.2, "end": 2.4, "text": "Ciao!", "speaker": "Speaker 1"},
                            {"start": 4.5, "end": 5.5, "text": "Grazie.", "speaker": "Speaker 2"},
                        ],
                    }
                    yield {"event": "done", "text": "Ciao! Grazie."}

            with (
                patch.dict(os.environ, {"WHISPER_UTILITY_TEMP_DIR": str(temp_root)}),
                patch.object(transcription, "extract_tracks_to_wav16k", side_effect=fake_extract),
                patch.object(transcription, "transcribe_remote_file_stream", side_effect=fake_remote_stream),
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
                        backend="remote",
                        remote_server_url="http://localhost:8088",
                        call_mode="auto",
                        diarize=True,
                        num_speakers=3,
                    )
                )

            self.assertEqual(len(remote_calls), 2)
            self.assertTrue(remote_calls[0]["audio_path"].endswith("_mic.wav"))
            self.assertFalse(remote_calls[0]["diarize"])
            self.assertIsNone(remote_calls[0]["num_speakers"])
            self.assertTrue(remote_calls[1]["audio_path"].endswith("_speakers.wav"))
            self.assertTrue(remote_calls[1]["diarize"])
            self.assertEqual(remote_calls[1]["num_speakers"], 3)

            final_text, output_path, _folder = yields[-1]
            self.assertIsNotNone(output_path)
            expected_body = (
                "[Tu]: Ciao a tutti.\n"
                "[Speaker 1]: Ciao!\n"
                "[Tu]: Perfetto.\n"
                "[Speaker 2]: Grazie.\n"
            )
            self.assertIn(expected_body, final_text)
            self.assertEqual(Path(output_path).read_text(encoding="utf-8"), expected_body)

    def test_transcribe_file_remote_single_track_forwards_diarize(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            audio_file = Path(tmpdir) / "meeting.mp3"
            audio_file.write_bytes(b"fake-mp3")

            remote_calls = []

            def fake_remote_stream(audio_path, **kwargs):
                remote_calls.append(
                    {
                        "audio_path": audio_path,
                        "diarize": kwargs.get("diarize"),
                        "num_speakers": kwargs.get("num_speakers"),
                    }
                )
                yield {
                    "event": "segments",
                    "segments": [
                        {"start": 0.0, "end": 1.2, "text": "Ciao", "speaker": "Speaker 1"},
                        {"start": 1.5, "end": 2.5, "text": "Buongiorno", "speaker": "Speaker 2"},
                    ],
                }
                yield {"event": "done", "text": "Ciao Buongiorno"}

            with patch.object(transcription, "transcribe_remote_file_stream", side_effect=fake_remote_stream):
                yields = list(
                    transcription.transcribe_file(
                        file_paths=[str(audio_file)],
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
                        call_mode="off",
                        diarize=True,
                        num_speakers=2,
                    )
                )

            self.assertEqual(len(remote_calls), 1)
            self.assertTrue(remote_calls[0]["diarize"])
            self.assertEqual(remote_calls[0]["num_speakers"], 2)

            final_text, output_path, _folder = yields[-1]
            self.assertIsNotNone(output_path)
            expected_body = "[Speaker 1]: Ciao\n[Speaker 2]: Buongiorno\n"
            self.assertIn(expected_body, final_text)
            self.assertEqual(Path(output_path).read_text(encoding="utf-8"), expected_body)


if __name__ == "__main__":
    unittest.main()
