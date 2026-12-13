import json
import os
import subprocess
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch, MagicMock
from audio_processing import (
    AudioLayout,
    _get_ffprobe_executable,
    extract_tracks_to_wav16k,
    inspect_audio_layout,
)


class AudioLayoutTests(unittest.TestCase):
    @patch("audio_processing.subprocess.run")
    def test_inspect_audio_layout_parses_dual_streams(self, mock_run):
        mock_run.return_value = MagicMock(
            stdout=json.dumps({
                "streams": [
                    {"index": 1, "channels": 1, "sample_rate": "48000", "codec_name": "aac"},
                    {"index": 2, "channels": 2, "sample_rate": "48000", "codec_name": "aac"},
                ]
            })
        )
        layout = inspect_audio_layout("call.mkv")
        self.assertIsInstance(layout, AudioLayout)
        self.assertEqual(layout.stream_count, 2)
        self.assertEqual(layout.streams[1]["channels"], 2)

        cmd = mock_run.call_args.args[0]
        self.assertEqual(
            cmd[1:],
            ["-v", "quiet", "-print_format", "json", "-show_streams", "-select_streams", "a", "call.mkv"],
        )
        self.assertIn("timeout", mock_run.call_args.kwargs)

    @patch("audio_processing.subprocess.run", side_effect=FileNotFoundError("no ffprobe"))
    def test_inspect_audio_layout_fallback_when_ffprobe_missing(self, _mock_run):
        layout = inspect_audio_layout("call.mp3")
        self.assertEqual(layout.stream_count, 1)
        self.assertEqual(layout.streams, [])

    @patch("audio_processing.subprocess.run")
    def test_inspect_audio_layout_fallback_on_invalid_json_or_error(self, mock_run):
        mock_run.return_value = MagicMock(stdout="not-json")
        layout = inspect_audio_layout("broken.mkv")
        self.assertEqual(layout, AudioLayout(stream_count=1, streams=[]))

        mock_run.side_effect = subprocess.CalledProcessError(1, ["ffprobe"], stderr="bad container")
        layout_err = inspect_audio_layout("broken.mkv")
        self.assertEqual(layout_err, AudioLayout(stream_count=1, streams=[]))

    def test_get_ffprobe_executable_prefers_env_and_sibling_to_ffmpeg(self):
        with patch.dict(os.environ, {"WHISPER_FFPROBE_PATH": "/custom/ffprobe"}, clear=False):
            self.assertEqual(_get_ffprobe_executable(), "/custom/ffprobe")

        with TemporaryDirectory() as tmpdir:
            bin_dir = Path(tmpdir)
            ffmpeg_bin = bin_dir / "ffmpeg"
            ffprobe_bin = bin_dir / "ffprobe"
            ffmpeg_bin.write_text("#!/bin/sh\n", encoding="utf-8")
            ffprobe_bin.write_text("#!/bin/sh\n", encoding="utf-8")
            ffmpeg_bin.chmod(0o755)
            ffprobe_bin.chmod(0o755)

            with (
                patch.dict(os.environ, {}, clear=True),
                patch("audio_processing._get_ffmpeg_executable", return_value=str(ffmpeg_bin)),
            ):
                self.assertEqual(_get_ffprobe_executable(), str(ffprobe_bin))


def _fake_ffmpeg_writer(commands_seen: list[list[str]]):
    def _runner(command, _action):
        commands_seen.append(command)
        out_path = Path(command[-1])
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_bytes(b"RIFF\x00\x00\x00\x00WAVEfmt ")

    return _runner


class TrackExtractionTests(unittest.TestCase):
    def test_extract_tracks_multitrack_swapped(self):
        commands_seen: list[list[str]] = []
        layout = AudioLayout(
            stream_count=2,
            streams=[
                {"index": 1, "channels": 1, "sample_rate": "48000", "codec_name": "aac"},
                {"index": 2, "channels": 2, "sample_rate": "48000", "codec_name": "aac"},
            ],
        )
        with (
            TemporaryDirectory() as tmpdir,
            patch("audio_processing.inspect_audio_layout", return_value=layout),
            patch("audio_processing._run_ffmpeg", side_effect=_fake_ffmpeg_writer(commands_seen)),
        ):
            result = extract_tracks_to_wav16k(
                "meeting.mkv",
                tmpdir,
                call_mode="auto",
                swap_tracks=True,
            )
            self.assertEqual(result.mode, "dual")
            self.assertIsNotNone(result.mic_path)
            self.assertIsNotNone(result.speakers_path)
            self.assertIsNone(result.single_path)
            self.assertTrue(Path(result.mic_path).is_file())
            self.assertTrue(Path(result.speakers_path).is_file())

        self.assertEqual(len(commands_seen), 2)
        cmd_by_output = {cmd[-1]: cmd for cmd in commands_seen}
        mic_cmd = cmd_by_output[result.mic_path]
        speakers_cmd = cmd_by_output[result.speakers_path]

        self.assertEqual(mic_cmd[mic_cmd.index("-map") + 1], "0:a:1")
        self.assertEqual(speakers_cmd[speakers_cmd.index("-map") + 1], "0:a:0")
        for cmd in (mic_cmd, speakers_cmd):
            idx = cmd.index("-ar")
            self.assertEqual(cmd[idx : idx + 6], ["-ar", "16000", "-ac", "1", "-c:a", "pcm_s16le"])

    def test_extract_tracks_stereo_lr_fallback_on_mono(self):
        commands_seen: list[list[str]] = []
        layout = AudioLayout(
            stream_count=1,
            streams=[{"index": 0, "channels": 1, "sample_rate": "44100", "codec_name": "pcm_s16le"}],
        )
        with (
            TemporaryDirectory() as tmpdir,
            patch("audio_processing.inspect_audio_layout", return_value=layout),
            patch("audio_processing._run_ffmpeg", side_effect=_fake_ffmpeg_writer(commands_seen)),
        ):
            result = extract_tracks_to_wav16k(
                "mono_call.wav",
                tmpdir,
                call_mode="stereo_lr",
            )
            self.assertEqual(result.mode, "single")
            self.assertIsNone(result.mic_path)
            self.assertIsNone(result.speakers_path)
            self.assertIsNotNone(result.single_path)
            self.assertTrue(Path(result.single_path).is_file())

        self.assertEqual(len(commands_seen), 1)
        cmd = commands_seen[0]
        idx = cmd.index("-ar")
        self.assertEqual(cmd[idx : idx + 6], ["-ar", "16000", "-ac", "1", "-c:a", "pcm_s16le"])

    def test_extract_tracks_corrupt_single_stream_fallback(self):
        commands_seen: list[list[str]] = []
        layout = AudioLayout(stream_count=1, streams=[])
        with (
            TemporaryDirectory() as tmpdir,
            patch("audio_processing.inspect_audio_layout", return_value=layout),
            patch("audio_processing._run_ffmpeg", side_effect=_fake_ffmpeg_writer(commands_seen)),
        ):
            result = extract_tracks_to_wav16k(
                "corrupt.mkv",
                tmpdir,
                call_mode="auto",
            )
            self.assertEqual(result.mode, "single")
            self.assertIsNone(result.mic_path)
            self.assertIsNone(result.speakers_path)
            self.assertIsNotNone(result.single_path)

        self.assertEqual(len(commands_seen), 1)

    def test_extract_tracks_stereo_lr_splits_and_swaps_channels(self):
        commands_seen: list[list[str]] = []
        layout = AudioLayout(
            stream_count=1,
            streams=[{"index": 0, "channels": 2, "sample_rate": "48000", "codec_name": "pcm_s16le"}],
        )
        with (
            TemporaryDirectory() as tmpdir,
            patch("audio_processing.inspect_audio_layout", return_value=layout),
            patch("audio_processing._run_ffmpeg", side_effect=_fake_ffmpeg_writer(commands_seen)),
        ):
            result = extract_tracks_to_wav16k(
                "stereo_call.wav",
                tmpdir,
                call_mode="stereo_lr",
                swap_tracks=True,
            )
            self.assertEqual(result.mode, "dual")
            self.assertIsNotNone(result.mic_path)
            self.assertIsNotNone(result.speakers_path)
            self.assertIsNone(result.single_path)

        cmd_by_output = {cmd[-1]: cmd for cmd in commands_seen}
        mic_cmd = cmd_by_output[result.mic_path]
        speakers_cmd = cmd_by_output[result.speakers_path]
        self.assertEqual(mic_cmd[mic_cmd.index("-af") + 1], "pan=mono|c0=c1")
        self.assertEqual(speakers_cmd[speakers_cmd.index("-af") + 1], "pan=mono|c0=c0")

    def test_extract_tracks_off_skips_ffprobe_and_extracts_single(self):
        commands_seen: list[list[str]] = []
        with (
            TemporaryDirectory() as tmpdir,
            patch("audio_processing.inspect_audio_layout") as mock_inspect,
            patch("audio_processing._run_ffmpeg", side_effect=_fake_ffmpeg_writer(commands_seen)),
        ):
            result = extract_tracks_to_wav16k("plain.mp3", tmpdir, call_mode="off")
            mock_inspect.assert_not_called()
            self.assertEqual(result.mode, "single")
            self.assertIsNotNone(result.single_path)

        self.assertEqual(len(commands_seen), 1)
        cmd = commands_seen[0]
        self.assertEqual(cmd[cmd.index("-map") + 1], "0:a:0?")

    def test_extract_tracks_single_maps_first_audio_stream_and_cleans_partial_on_error(self):
        commands_seen: list[list[str]] = []
        layout = AudioLayout(
            stream_count=1,
            streams=[{"index": 0, "channels": 2, "sample_rate": "48000", "codec_name": "aac"}],
        )
        with (
            TemporaryDirectory() as tmpdir,
            patch("audio_processing.inspect_audio_layout", return_value=layout),
            patch("audio_processing._run_ffmpeg", side_effect=_fake_ffmpeg_writer(commands_seen)),
        ):
            result = extract_tracks_to_wav16k("multi_fallback.mkv", tmpdir, call_mode="auto")
            self.assertEqual(result.mode, "single")

        self.assertEqual(len(commands_seen), 1)
        cmd = commands_seen[0]
        self.assertEqual(cmd[cmd.index("-map") + 1], "0:a:0?")

        def _write_partial_then_fail(command, _action):
            Path(command[-1]).write_bytes(b"RIFF")
            raise subprocess.CalledProcessError(1, command, stderr="ffmpeg error")

        with (
            TemporaryDirectory() as tmpdir,
            patch("audio_processing.inspect_audio_layout", return_value=layout),
            patch("audio_processing._run_ffmpeg", side_effect=_write_partial_then_fail),
        ):
            with self.assertRaises(subprocess.CalledProcessError):
                extract_tracks_to_wav16k("partial.mkv", tmpdir, call_mode="auto")
            self.assertEqual(list(Path(tmpdir).iterdir()), [])

    def test_extract_tracks_raises_when_output_empty(self):
        def _empty_writer(command, _action):
            Path(command[-1]).write_bytes(b"")

        layout = AudioLayout(stream_count=1, streams=[])
        with (
            TemporaryDirectory() as tmpdir,
            patch("audio_processing.inspect_audio_layout", return_value=layout),
            patch("audio_processing._run_ffmpeg", side_effect=_empty_writer),
        ):
            with self.assertRaises(RuntimeError):
                extract_tracks_to_wav16k("broken.mkv", tmpdir, call_mode="auto")

    def test_extract_tracks_auto_wav_stereo_splits_lr(self):
        commands_seen: list[list[str]] = []
        layout = AudioLayout(
            stream_count=1,
            streams=[{"index": 0, "channels": 2, "sample_rate": "44100", "codec_name": "pcm_s16le"}],
        )
        with (
            TemporaryDirectory() as tmpdir,
            patch("audio_processing.inspect_audio_layout", return_value=layout),
            patch("audio_processing._run_ffmpeg", side_effect=_fake_ffmpeg_writer(commands_seen)),
        ):
            result = extract_tracks_to_wav16k("call.wav", tmpdir, call_mode="auto", swap_tracks=False)
            self.assertEqual(result.mode, "dual")

        cmd_by_output = {cmd[-1]: cmd for cmd in commands_seen}
        mic_cmd = cmd_by_output[result.mic_path]
        speakers_cmd = cmd_by_output[result.speakers_path]
        self.assertEqual(mic_cmd[mic_cmd.index("-af") + 1], "pan=mono|c0=c0")
        self.assertEqual(speakers_cmd[speakers_cmd.index("-af") + 1], "pan=mono|c0=c1")

    def test_extract_tracks_multitrack_fallback_on_single_stream(self):
        commands_seen: list[list[str]] = []
        layout = AudioLayout(
            stream_count=1,
            streams=[{"index": 0, "channels": 2, "sample_rate": "48000", "codec_name": "aac"}],
        )
        with (
            TemporaryDirectory() as tmpdir,
            patch("audio_processing.inspect_audio_layout", return_value=layout),
            patch("audio_processing._run_ffmpeg", side_effect=_fake_ffmpeg_writer(commands_seen)),
        ):
            result = extract_tracks_to_wav16k("call.mkv", tmpdir, call_mode="multitrack")
            self.assertEqual(result.mode, "single")
            self.assertIsNotNone(result.single_path)

    def test_extract_tracks_dual_cleans_up_mic_when_speakers_fails(self):
        call_count = 0

        def _fail_second(command, _action):
            nonlocal call_count
            call_count += 1
            out_path = Path(command[-1])
            if call_count == 1:
                out_path.write_bytes(b"RIFF\x00\x00\x00\x00WAVEfmt ")
            else:
                raise subprocess.CalledProcessError(1, command, stderr="corrupt second stream")

        layout = AudioLayout(
            stream_count=2,
            streams=[{"index": 1, "channels": 1}, {"index": 2, "channels": 1}],
        )
        with (
            TemporaryDirectory() as tmpdir,
            patch("audio_processing.inspect_audio_layout", return_value=layout),
            patch("audio_processing._run_ffmpeg", side_effect=_fail_second),
        ):
            with self.assertRaises(subprocess.CalledProcessError):
                extract_tracks_to_wav16k("broken_dual.mkv", tmpdir, call_mode="auto")
            self.assertEqual(list(Path(tmpdir).iterdir()), [])

    def test_extract_tracks_invalid_call_mode_raises(self):
        with TemporaryDirectory() as tmpdir:
            with self.assertRaises(ValueError):
                extract_tracks_to_wav16k("call.wav", tmpdir, call_mode="invalid_mode")
