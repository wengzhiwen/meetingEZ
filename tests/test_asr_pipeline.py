"""ASR 关键正确性回归测试（仅依赖标准库）。"""

import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

import requests

from app.live.openai_session import normalize_keyword_list, normalize_language_hints
from app.workspace_service import _build_realtime_keywords
from meeting_agent.asr.engine import OpenAIASREngine
from meeting_agent.config import (Config, Settings, TRANSCRIPT_FILE,
                                  TRANSCRIPT_PROGRESS_FILE)
from meeting_agent.models import ProjectConfig, TeamMember, TranscriptSegment
from meeting_agent.scanner import MeetingScanner


class ASRPipelineTests(unittest.TestCase):

    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.root = Path(self.temp_dir.name)
        settings = Settings(openai_api_key="test-key", meetings_dir=self.root)
        self.engine = OpenAIASREngine(Config(settings))

    def tearDown(self):
        self.temp_dir.cleanup()

    def test_realtime_hint_normalization_preserves_chinese_locale(self):
        self.assertEqual(
            normalize_language_hints(["zh-TW", "en-US", "zh_TW"]),
            ["zh-tw", "en"],
        )

    def test_offline_hint_normalization_whitelists_chinese_locales(self):
        self.assertEqual(
            self.engine._normalize_languages(["zh-TW", "zh-SG", "zh-Hans", "en-US"]),
            ["zh-tw", "zh", "en"],
        )

    def test_realtime_keywords_drop_request_breaking_characters(self):
        self.assertEqual(
            normalize_keyword_list(
                ["MeetingEZ", "bad<term", "line\nbreak", "meetingez"]),
            ["MeetingEZ"],
        )

    def test_realtime_keywords_include_project_team_names(self):
        project = ProjectConfig(
            name="demo",
            team=[TeamMember(name="张三", nickname="小张")],
        )
        people = type("People", (), {"people": {}})()
        self.assertEqual(_build_realtime_keywords([], people, project), ["张三", "小张"])

    def test_progress_signature_changes_with_audio_or_hints(self):
        audio = self.root / "meeting.wav"
        audio.write_bytes(b"first")
        first = self.engine._progress_signature([audio], "context", ["term"],
                                                ["zh-tw"])
        changed_hint = self.engine._progress_signature([audio], "context 2", ["term"],
                                                       ["zh-tw"])
        audio.write_bytes(b"second")
        changed_audio = self.engine._progress_signature([audio], "context", ["term"],
                                                        ["zh-tw"])
        self.assertNotEqual(first, changed_hint)
        self.assertNotEqual(first, changed_audio)

    def test_partial_asr_never_publishes_final_transcript(self):
        meeting_dir = self.root / "meeting"
        meeting_dir.mkdir()
        audio = meeting_dir / "audio.wav"
        audio.write_bytes(b"audio")

        with patch.object(self.engine, "_get_audio_duration", return_value=10.0), \
             patch.object(self.engine, "_build_context_hints", return_value=("", [], [])), \
             patch.object(
                 self.engine,
                 "_transcribe_file",
                 return_value=([
                     TranscriptSegment(start=0, end=5, text="部分文本")
                 ], [], False),
             ):
            with self.assertRaisesRegex(RuntimeError, "仅完成部分音频"):
                self.engine.transcribe([audio], meeting_dir)

        self.assertFalse((meeting_dir / TRANSCRIPT_FILE).exists())

    def test_single_small_supported_file_is_uploaded_without_reencoding(self):
        audio = self.root / "meeting.wav"
        audio.write_bytes(b"original-wave")
        uploaded = []

        def fake_request(path, **_kwargs):
            uploaded.append(path)
            return {"text": "测试。", "languages": [{"code": "zh"}]}

        with patch.object(
                self.engine,
                "_build_chunk_boundaries",
                return_value=[(0.0, 10.0)]), patch.object(
                    self.engine, "_request_transcription", side_effect=fake_request):
            segments, _, success = self.engine._transcribe_file(
                audio_path=audio,
                duration=10.0,
                time_offset=0.0,
                existing_progress={},
                progress_file=self.root / "progress",
                chunks_dir=self.root / "chunks",
                base_prompt="",
                keywords=[],
                languages=["zh"],
                progress_signature="abc123",
            )

        self.assertTrue(success)
        self.assertEqual(uploaded, [audio])
        self.assertEqual(segments[0].text, "测试。")

    def test_progress_next_to_legacy_transcript_is_still_pending_asr(self):
        meeting_dir = self.root / "legacy-partial"
        meeting_dir.mkdir()
        (meeting_dir / "audio.wav").write_bytes(b"audio")
        (meeting_dir / TRANSCRIPT_FILE).write_text("{}", encoding="utf-8")
        (meeting_dir / TRANSCRIPT_PROGRESS_FILE).write_text("{}\n", encoding="utf-8")

        task = MeetingScanner(self.engine.config)._scan_meeting_dir(meeting_dir)

        self.assertTrue(task.has_transcript)
        self.assertTrue(task.needs_asr)

    def test_offline_request_retries_rate_limit_then_succeeds(self):
        audio = self.root / "meeting.wav"
        audio.write_bytes(b"audio")
        limited = Mock(ok=False, status_code=429, headers={"Retry-After": "0"})
        limited.raise_for_status.side_effect = requests.HTTPError(response=limited)
        success = Mock(ok=True)
        success.json.return_value = {"text": "恢复成功"}

        with patch("meeting_agent.asr.engine.requests.post",
                   side_effect=[limited, success]) as post, patch(
                       "meeting_agent.asr.engine.time.sleep"):
            result = self.engine._request_transcription(audio, "", [], [])

        self.assertEqual(result["text"], "恢复成功")
        self.assertEqual(post.call_count, 2)

    def test_offline_request_does_not_retry_bad_request(self):
        audio = self.root / "meeting.wav"
        audio.write_bytes(b"audio")
        bad_request = Mock(ok=False, status_code=400, headers={})
        bad_request.raise_for_status.side_effect = requests.HTTPError(
            response=bad_request)

        with patch("meeting_agent.asr.engine.requests.post",
                   return_value=bad_request) as post:
            with self.assertRaises(requests.HTTPError):
                self.engine._request_transcription(audio, "", [], [])

        self.assertEqual(post.call_count, 1)


if __name__ == "__main__":
    unittest.main()
