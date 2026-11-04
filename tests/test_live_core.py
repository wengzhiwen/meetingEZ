"""实时字幕后端核心逻辑测试：不需要网络，也不需要 API Key。"""
import json
import os
from pathlib import Path
import random
import tempfile
import threading
import time
import unittest
from unittest import mock

from flask import url_for

from app import create_app
from app.live import export
from app.live.chunker import DEFAULT_POLICY, VERB_FINAL_POLICY, next_cut, policy_for
from app.live.dedupe import Candidate, find_duplicate, tokenize
from app.live.glossary import Term, TermBook, parse_terms_text
from app.live.langs import classify, join_parts, normalize_language
from app.live.openai_session import build_session_config
from app.live.hub import Hub
from app.live.room import _accept_polish, aligned_offset, is_hallucination
from app.live import routes as live_routes
from app.live.routes import _HUB_KEY
from app.live.settings import LiveSettings
from app.live.translator import OpenAITranslator, RoomBrief, chunk_input, ChunkJob
from meeting_agent.config import Config, Settings
from meeting_agent.scanner.scanner import MeetingScanner


class FakeTranslator:
    """确定性的翻译器：给译文加语种前缀，方便断言来自哪个调用。"""

    def __init__(self, delay=0.0):
        self.delay = delay
        self.chunks = []
        self.turns = []
        self.polishes = []
        self.fail_chunks = False
        self.fail_turns = False
        self.render_hook = None

    def translate_chunk(self, job, on_delta):
        self.chunks.append(job)
        if self.delay:
            time.sleep(self.delay)
        if self.fail_chunks:
            raise RuntimeError('boom')
        output = f'[{job.target}]{job.fragment}'
        on_delta(output[:len(output) // 2])
        return output

    def render_turn(self, job):
        self.turns.append(job)
        if self.fail_turns:
            raise RuntimeError('boom')
        if self.render_hook:
            return self.render_hook(job)
        return [f'<a>{job.text}', f'<b>{job.text}']

    def polish(self, job):
        self.polishes.append(job)
        return job.text.replace('迷听易', 'MeetingEZ')


class HubTestCase(unittest.TestCase):
    """提供独立数据目录和假翻译器的 Hub。"""

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.translator = FakeTranslator()
        self.clock_value = 1000.0
        self.finished = []
        self.hub = Hub(LiveSettings(data_dir=Path(self.temp.name)),
                       translator=self.translator,
                       clock=lambda: self.clock_value,
                       on_room_finished=self.finished.append)
        # 时钟由测试手动驱动，避免后台 ticker 干扰断言。
        self.hub._start_ticker = lambda: None
        self.hub._ticker = object()

    def tearDown(self):
        self.hub.shutdown()
        self.temp.cleanup()

    def room(self, languages=('zh', 'en'), **kwargs):
        return self.hub.create_room(title='t', languages=list(languages), **kwargs)

    def lanes(self, room, seg_id=None):
        room.wait_idle(5)
        snapshot = room.snapshot(0)
        segs = [seg for seg in snapshot['segs'] if not seg.get('hidden')]
        seg = next(s for s in segs if s['id'] == seg_id) if seg_id else segs[-1]
        return [lane['text'] for lane in seg['lanes']]

    def visible(self, room):
        room.wait_idle(5)
        return [seg for seg in room.snapshot(0)['segs'] if not seg.get('hidden')]


class LanguageTests(unittest.TestCase):

    def test_normalize(self):
        self.assertEqual(normalize_language('zh-CN'), 'zh')
        self.assertEqual(normalize_language('zh_TW'), 'zh-tw')
        self.assertEqual(normalize_language('en-US'), 'en')
        self.assertIsNone(normalize_language('xx'))
        self.assertIsNone(normalize_language(''))

    def test_pure_text_goes_to_its_lane(self):
        self.assertEqual(classify('我们先看一下这个方案', ['zh', 'en']).lane, 0)
        self.assertEqual(classify('Let us look at this plan', ['zh', 'en']).lane, 1)
        self.assertEqual(classify('これを見てみましょう', ['ja', 'en']).lane, 0)
        self.assertEqual(classify('이것 좀 봅시다', ['ko', 'en']).lane, 0)
        self.assertEqual(classify('Давайте посмотрим на это', ['ru', 'en']).lane, 0)

    def test_loanwords_are_not_mixed(self):
        guess = classify('我们这个 sprint 的 deadline 是周五', ['zh', 'en'])
        self.assertEqual((guess.lane, guess.mixed), (0, False))

    def test_real_code_switching_is_mixed(self):
        self.assertTrue(
            classify('这个 feature 我们 next week 再 review 吧', ['zh', 'en']).mixed)

    def test_kana_decides_between_chinese_and_japanese(self):
        self.assertEqual(classify('これは大丈夫です', ['zh', 'ja']).lane, 1)
        self.assertEqual(classify('这个没有问题', ['zh', 'ja']).lane, 0)

    def test_same_script_uses_stopwords(self):
        self.assertEqual(
            classify('the plan is good and we can go', ['en', 'fr']).lane, 0)
        self.assertEqual(
            classify('nous avons une idée pour le projet', ['en', 'fr']).lane, 1)

    def test_undecidable_falls_back_to_sticky(self):
        self.assertEqual(classify('2026', ['zh', 'en'], sticky=1).lane, 1)
        self.assertIsNone(classify('2026', ['zh', 'en']).lane)

    def test_join_respects_spacing_rules(self):
        self.assertEqual(join_parts('zh', ['你好，', '世界。']), '你好，世界。')
        self.assertEqual(join_parts('en', ['Hello,', 'world.']), 'Hello, world.')
        self.assertEqual(join_parts('zh', ['用 Python', 'Flask 写']), '用 Python Flask 写')


class ChunkerTests(unittest.TestCase):

    def test_sentence_end_cuts_immediately(self):
        self.assertEqual(next_cut('好的。我们继续'), 3)
        self.assertEqual(next_cut('Okay. Let us'), 5)

    def test_decimals_and_abbreviations_are_not_boundaries(self):
        self.assertEqual(next_cut('the value is 3.14 percent'), 0)
        self.assertEqual(next_cut('see e.g. the plan'), 0)
        self.assertEqual(next_cut('go to example.com now'), 0)

    def test_trailing_ascii_dot_needs_to_settle(self):
        self.assertEqual(next_cut('The version is 3.', idle_seconds=0.1), 0)
        self.assertEqual(next_cut('The version is 3.', idle_seconds=0.5), 17)

    def test_comma_waits_for_enough_content(self):
        self.assertEqual(next_cut('好的，我们'), 0)
        text = '这个方案我们讨论了很长时间，然后'
        self.assertEqual(next_cut(text), text.index('，') + 1)

    def test_force_cut_respects_word_boundary(self):
        text = 'we ' * 20 + 'unfinis'
        self.assertEqual(next_cut(text), len('we ' * 20))

    def test_stall_cut(self):
        text = '这个方案我们讨论了'
        self.assertEqual(next_cut(text, age_seconds=1.0), 0)
        self.assertEqual(next_cut(text, age_seconds=3.0), len(text))

    def test_final_takes_everything(self):
        self.assertEqual(next_cut('嗯', final=True), 1)
        self.assertEqual(next_cut('   ', final=True), 0)

    def test_verb_final_languages_are_more_conservative(self):
        self.assertIs(policy_for('ja'), VERB_FINAL_POLICY)
        self.assertIs(policy_for('en'), DEFAULT_POLICY)
        text = 'この計画について話し合いました、そして'
        self.assertGreater(next_cut(text, DEFAULT_POLICY), 0)
        self.assertEqual(next_cut(text, VERB_FINAL_POLICY), 0)


class DedupeTests(unittest.TestCase):

    def candidate(self, text, source='A', seg='s1'):
        return Candidate(seg, source, tokenize(text))

    def test_tokenize(self):
        self.assertEqual(tokenize('Hello, 世界！ OK'), ['hello', '世', '界', 'ok'])

    def test_same_sentence_from_two_sources(self):
        tokens = tokenize('我们下周五之前把这个方案定下来')
        self.assertEqual(
            find_duplicate(tokens, 'B', [self.candidate('我们下周五之前把这个方案定下来。')]), 's1')

    def test_asr_differences_still_match(self):
        tokens = tokenize('we should ship the new version on friday')
        self.assertEqual(
            find_duplicate(tokens, 'B',
                           [self.candidate('We should ship a new version on Friday.')]),
            's1')

    def test_different_turn_boundaries_match_across_segments(self):
        tokens = tokenize('第一句话的内容在这里 第二句话的内容在这里')
        candidates = [
            self.candidate('第一句话的内容在这里', seg='s1'),
            self.candidate('第二句话的内容在这里', seg='s2'),
        ]
        self.assertIn(find_duplicate(tokens, 'B', candidates), ('s1', 's2'))

    def test_one_source_ahead_of_a_live_one_still_matches(self):
        # 两路转写不会同步：对方才说到一半，不代表这一路多出来的是别的内容。
        tokens = tokenize('we should ship the new version on friday')
        ahead = Candidate('s1', 'A', tokenize('we should ship the'), live=True)
        self.assertEqual(find_duplicate(tokens, 'B', [ahead]), 's1')
        finished = Candidate('s1', 'A', tokenize('we should ship the'), live=False)
        self.assertIsNone(find_duplicate(tokens, 'B', [finished]))

    def test_live_candidate_right_after_a_previous_turn_still_matches(self):
        # 对方上一句刚结束也在候选里，它的长度不能让“只比较已说到的部分”失效。
        previous = Candidate('s1', 'A', tokenize('我先说一下这周的进度，后端已经全部上线了。'))
        live = Candidate('s2', 'A', tokenize('That sounds'), live=True)
        tokens = tokenize('That sounds great. What about the')
        self.assertEqual(find_duplicate(tokens, 'B', [live]), 's2')
        self.assertEqual(find_duplicate(tokens, 'B', [previous, live]), 's2')

    def test_long_turn_spanning_a_previous_and_a_live_segment_still_matches(self):
        previous = Candidate('s1', 'A', tokenize('we should ship the new version'))
        live = Candidate('s2', 'A', tokenize('on friday after'), live=True)
        tokens = tokenize('we should ship the new version on friday after the review')
        self.assertIsNotNone(find_duplicate(tokens, 'B', [previous, live]))

    def test_finished_turn_is_not_matched_on_a_mere_opening(self):
        tokens = tokenize('好的谢谢大家今天就到这里')
        opening = Candidate('s1', 'A', tokenize('好的'), live=True)
        self.assertEqual(find_duplicate(tokens, 'B', [opening]), 's1')
        self.assertIsNone(find_duplicate(tokens, 'B', [opening], final=True))
        lagging = Candidate('s1', 'A', tokenize('好的谢谢大家今天'), live=True)
        self.assertEqual(find_duplicate(tokens, 'B', [lagging], final=True), 's1')

    def test_same_source_never_duplicates_itself(self):
        tokens = tokenize('我同意我同意')
        self.assertIsNone(find_duplicate(tokens, 'A', [self.candidate('我同意我同意')]))

    def test_unrelated_sentences_with_common_words_are_kept(self):
        tokens = tokenize('we need to talk about the budget for next year')
        candidate = self.candidate('we need the report about the launch for this team')
        self.assertIsNone(find_duplicate(tokens, 'B', [candidate]))

    def test_short_text_requires_exact_match(self):
        self.assertEqual(find_duplicate(tokenize('好的'), 'B', [self.candidate('好的。')]),
                         's1')
        self.assertIsNone(find_duplicate(tokenize('好的'), 'B', [self.candidate('好的吧')]))


class GlossaryTests(unittest.TestCase):

    def book(self):
        return TermBook([
            Term('MeetingEZ', ['Meeting EZ', '迷听易']),
            Term('Go'),
            Term('REST'),
            Term('GPT6'),
        ])

    def test_alias_replaced(self):
        book = self.book()
        self.assertEqual(book.fix('我们的 Meeting EZ 上线了'), '我们的 MeetingEZ 上线了')
        self.assertEqual(book.fix('meeting  ez works'), 'MeetingEZ works')
        self.assertEqual(book.fix('迷听易很好'), 'MeetingEZ很好')

    def test_case_normalized_only_when_it_cannot_be_a_word(self):
        book = self.book()
        self.assertEqual(book.fix('meetingez and gpt6'), 'MeetingEZ and GPT6')
        # Go、REST 同时也是普通英文单词，不能动。
        self.assertEqual(book.fix('we should go and take a rest'),
                         'we should go and take a rest')

    def test_word_boundaries(self):
        book = TermBook([Term('EZ', ['ez'])])
        self.assertEqual(book.fix('breezy'), 'breezy')

    def test_prompt_block_lists_aliases(self):
        self.assertIn('MeetingEZ (may be misheard as: Meeting EZ, 迷听易)',
                      self.book().prompt_block())

    def test_parse_terms(self):
        terms = parse_terms_text('A | a1 | a2\n\nB\n | x')
        self.assertEqual([t.canonical for t in terms], ['A', 'B'])
        self.assertEqual(terms[0].aliases, ['a1', 'a2'])


class PolishGuardTests(unittest.TestCase):
    """校正结果只能动术语，不能改写句子。"""

    book = TermBook([Term('MeetingEZ'), Term('张三')])

    def test_transliteration_fix_in_short_sentence_is_accepted(self):
        self.assertTrue(_accept_polish('这个迷听易挺好用的。', '这个MeetingEZ挺好用的。', self.book))

    def test_person_name_fix_is_accepted(self):
        self.assertTrue(_accept_polish('章三说可以。', '张三说可以。', self.book))

    def test_rewrite_is_rejected(self):
        self.assertFalse(_accept_polish('这个方案我们再讨论一下吧。', '我认为该方案仍需进一步研究。', self.book))

    def test_extra_content_is_rejected(self):
        self.assertFalse(_accept_polish('可以。', '可以，我同意这个方案，下周开始。', self.book))

    def test_deleting_content_is_rejected(self):
        self.assertFalse(_accept_polish('这个方案下周开始，请大家提前准备好材料。', '这个方案下周开始。', self.book))

    def test_empty_is_rejected(self):
        self.assertFalse(_accept_polish('可以。', '', self.book))


class HelperTests(unittest.TestCase):

    def test_hallucinations(self):
        for text in ('Thank you for watching.', '谢谢观看。', '字幕由 Amara 提供', '...',
                     '啊啊啊啊啊啊啊啊'):
            self.assertTrue(is_hallucination(text), text)
        # 讨论字幕本身的正常发言不能被当成幻觉。
        for text in ('这个字幕的延迟太高了', 'Thank you.', '我们来看一下 subtitle 的格式'):
            self.assertFalse(is_hallucination(text), text)

    def test_aligned_offset_ignores_whitespace(self):
        self.assertEqual(aligned_offset('你好 世界。继续', '你好世界。'), 6)
        self.assertEqual(aligned_offset('anything', ''), 0)
        self.assertIsNone(aligned_offset('完全不同', '你好'))

    def test_session_config(self):
        config = build_session_config(LiveSettings(), ['zh', 'en'],
                                      prompt='背景',
                                      keywords=['A', 'bad<term'],
                                      preset='room')
        audio = config['audio']['input']
        self.assertEqual(config['type'], 'transcription')
        self.assertEqual(audio['noise_reduction'], {'type': 'far_field'})
        self.assertEqual(audio['transcription']['languages'], ['zh', 'en'])
        self.assertEqual(audio['transcription']['keywords'], ['A'])
        self.assertEqual(audio['transcription']['delay'], 'medium')
        self.assertNotIn('turn_detection', audio)

    def test_session_noise_profile_per_source(self):
        digital = build_session_config(LiveSettings(), ['zh'], preset='digital')
        self.assertIsNone(digital['audio']['input']['noise_reduction'])
        headset = build_session_config(LiveSettings(), ['zh'], preset='headset')
        self.assertEqual(headset['audio']['input']['noise_reduction'],
                         {'type': 'near_field'})

    def test_traditional_chinese_uses_regional_hint(self):
        config = build_session_config(LiveSettings(), ['zh-tw', 'en'])
        self.assertEqual(config['audio']['input']['transcription']['languages'],
                         ['zh-tw', 'en'])


class RoomFlowTests(HubTestCase):

    def test_chinese_turn_stays_verbatim_and_translates_to_english(self):
        room = self.room()
        source = room.add_source('A', 'mic', 'room')
        room.ingest(source.id, [{'t': 'partial', 'item': 'i1', 'text': '我们开始吧。'}])
        self.assertEqual(self.lanes(room), ['我们开始吧。', '[en]我们开始吧。'])
        room.ingest(source.id, [{'t': 'final', 'item': 'i1', 'text': '我们开始吧。'}])
        room.wait_idle(5)
        # 只有一个子句且文本没变：不重译，避免译文闪烁。
        self.assertEqual(self.translator.turns, [])
        self.assertEqual(len(self.translator.chunks), 1)

    def test_english_turn_goes_the_other_way(self):
        room = self.room()
        source = room.add_source('A', 'mic', 'room')
        room.ingest(source.id, [{'t': 'final', 'item': 'i1', 'text': 'Let us begin.'}])
        self.assertEqual(self.lanes(room), ['[zh]Let us begin.', 'Let us begin.'])

    def test_every_turn_appears_in_both_languages_while_alternating(self):
        """核心场景：两种语言来回切换，每一轮两栏都有内容。"""
        room = self.room()
        source = room.add_source('A', 'mic', 'room')
        turns = [
            '我先讲一下进度。', 'Sounds good, go ahead.', '后端已经上线了。', 'Great, what about QA?'
        ]
        for index, text in enumerate(turns):
            room.ingest(source.id, [{'t': 'final', 'item': f'i{index}', 'text': text}])
        segs = self.visible(room)
        self.assertEqual(len(segs), len(turns))
        for seg in segs:
            self.assertTrue(seg['lanes'][0]['text'])
            self.assertTrue(seg['lanes'][1]['text'])
        self.assertEqual([seg['origin'] for seg in segs], [0, 1, 0, 1])

    def test_code_switching_within_one_turn_routes_each_clause(self):
        room = self.room()
        source = room.add_source('A', 'mic', 'room')
        room.ingest(source.id, [{'t': 'partial', 'item': 'i1', 'text': '这个方案可以。'}])
        room.ingest(source.id, [{
            't': 'partial',
            'item': 'i1',
            'text': '这个方案可以。 I think we should ship it. And'
        }])
        lanes = self.lanes(room)
        self.assertIn('这个方案可以。', lanes[0])
        self.assertIn('[zh]I think we should ship it.', lanes[0])
        self.assertIn('[en]这个方案可以。', lanes[1])
        self.assertIn('I think we should ship it.', lanes[1])

    def test_multi_clause_turn_is_finalized_once(self):
        room = self.room()
        source = room.add_source('A', 'mic', 'room')
        room.ingest(source.id, [{'t': 'partial', 'item': 'i1', 'text': '第一句话。'}])
        room.ingest(source.id, [{'t': 'partial', 'item': 'i1', 'text': '第一句话。第二句话。'}])
        room.ingest(source.id, [{'t': 'final', 'item': 'i1', 'text': '第一句话。第二句话。'}])
        lanes = self.lanes(room)
        self.assertEqual(len(self.translator.turns), 1)
        # 原文栏以转写为准；译文栏用定稿结果。
        self.assertEqual(lanes, ['第一句话。第二句话。', '<b>第一句话。第二句话。'])

    def test_final_text_differing_from_deltas_replaces_source_immediately(self):
        room = self.room()
        source = room.add_source('A', 'mic', 'room')
        room.ingest(source.id, [{'t': 'partial', 'item': 'i1', 'text': '听错的句子。'}])
        room.wait_idle(5)
        room.ingest(source.id, [{'t': 'final', 'item': 'i1', 'text': '正确的句子。'}])
        lanes = self.lanes(room)
        self.assertEqual(lanes[0], '正确的句子。')
        self.assertEqual(lanes[1], '<b>正确的句子。')

    def test_translation_failure_keeps_source_visible(self):
        self.translator.fail_chunks = True
        room = self.room()
        source = room.add_source('A', 'mic', 'room')
        room.ingest(source.id, [{'t': 'final', 'item': 'i1', 'text': '原文不能丢。'}])
        room.wait_idle(5)
        seg = self.visible(room)[0]
        self.assertEqual(seg['lanes'][0]['text'], '原文不能丢。')
        self.assertTrue(seg['lanes'][1]['err'])

    def test_failed_finalization_keeps_chunk_translations(self):
        self.translator.fail_turns = True
        room = self.room()
        source = room.add_source('A', 'mic', 'room')
        room.ingest(source.id, [{'t': 'partial', 'item': 'i1', 'text': '第一句。'}])
        room.ingest(source.id, [{'t': 'partial', 'item': 'i1', 'text': '第一句。第二句。'}])
        room.ingest(source.id, [{'t': 'final', 'item': 'i1', 'text': '第一句。第二句。'}])
        lanes = self.lanes(room)
        self.assertTrue(lanes[1].startswith('[en]第一句。'))
        self.assertIn('第二句。', lanes[1])

    def test_source_lane_is_protected_from_rewrites(self):
        self.translator.render_hook = lambda job: ['模型改写过的原文', '<b>译文']
        room = self.room()
        source = room.add_source('A', 'mic', 'room')
        room.ingest(source.id, [{'t': 'partial', 'item': 'i1', 'text': '第一句。'}])
        room.ingest(source.id, [{'t': 'partial', 'item': 'i1', 'text': '第一句。第二句。'}])
        room.ingest(source.id, [{'t': 'final', 'item': 'i1', 'text': '第一句。第二句。'}])
        self.assertEqual(self.lanes(room)[0], '第一句。第二句。')

    def test_hallucination_is_dropped(self):
        room = self.room()
        source = room.add_source('A', 'mic', 'room')
        room.ingest(source.id, [{
            't': 'final',
            'item': 'i1',
            'text': 'Thanks for watching!'
        }])
        self.assertEqual(self.visible(room), [])
        self.assertEqual(self.translator.chunks, [])

    def test_empty_final_removes_partial_row(self):
        room = self.room()
        source = room.add_source('A', 'mic', 'room')
        room.ingest(source.id, [{'t': 'final', 'item': 'i1', 'text': ''}])
        self.assertEqual(self.visible(room), [])

    def test_ingest_is_idempotent_and_ignores_stale_snapshots(self):
        room = self.room()
        source = room.add_source('A', 'mic', 'room')
        room.ingest(source.id, [{'t': 'partial', 'item': 'i1', 'text': '第一句话，第二'}])
        room.ingest(source.id, [{'t': 'partial', 'item': 'i1', 'text': '第一句'}])
        self.assertEqual(self.visible(room)[0]['lanes'][0]['tail'], '第一句话，第二')
        room.ingest(source.id, [{'t': 'final', 'item': 'i1', 'text': '好。'}])
        room.ingest(source.id, [{'t': 'final', 'item': 'i1', 'text': '好。'}])
        room.ingest(source.id, [{'t': 'partial', 'item': 'i1', 'text': '不该出现'}])
        self.assertEqual(self.lanes(room)[0], '好。')

    def test_single_language_room_does_not_translate(self):
        room = self.room(languages=('zh', ))
        source = room.add_source('A', 'mic', 'room')
        room.ingest(source.id, [{'t': 'final', 'item': 'i1', 'text': '只有中文。'}])
        self.assertEqual(self.lanes(room), ['只有中文。'])
        self.assertEqual(self.translator.chunks, [])

    def test_stall_cut_runs_from_tick(self):
        room = self.room()
        source = room.add_source('A', 'mic', 'room')
        room.ingest(source.id, [{'t': 'partial', 'item': 'i1', 'text': '这个方案我们讨论了'}])
        room.wait_idle(5)
        self.assertEqual(self.translator.chunks, [])
        self.clock_value += 3.0
        room.tick(self.clock_value)
        room.wait_idle(5)
        self.assertEqual(len(self.translator.chunks), 1)

    def test_stale_partial_is_finalized(self):
        room = self.room()
        source = room.add_source('A', 'mic', 'room')
        room.ingest(source.id, [{'t': 'partial', 'item': 'i1', 'text': '说到一半就断线了'}])
        self.clock_value += 31.0
        room.tick(self.clock_value)
        self.assertTrue(self.visible(room)[0]['final'])

    def test_later_clauses_get_earlier_translation_as_context(self):
        room = self.room()
        source = room.add_source('A', 'mic', 'room')
        room.ingest(source.id, [{'t': 'partial', 'item': 'i1', 'text': '第一句。'}])
        room.wait_idle(5)
        room.ingest(source.id, [{'t': 'partial', 'item': 'i1', 'text': '第一句。第二句。'}])
        room.wait_idle(5)
        self.assertEqual(self.translator.chunks[1].translated_so_far, '[en]第一句。')
        self.assertEqual(self.translator.chunks[1].fragment, '第二句。')

    def test_pending_clauses_are_batched_while_translation_runs(self):
        """翻译比说话慢时不能积压：在途期间到达的子句合并成一次调用。"""
        self.translator.delay = 0.05
        room = self.room()
        source = room.add_source('A', 'mic', 'room')
        text = ''
        for index in range(6):
            text += f'第{index}句话。'
            room.ingest(source.id, [{'t': 'partial', 'item': 'i1', 'text': text}])
        room.wait_idle(5)
        self.assertLess(len(self.translator.chunks), 6)
        lanes = self.lanes(room)
        for index in range(6):
            self.assertIn(f'第{index}句话。', lanes[1])


class GlossaryFlowTests(HubTestCase):

    def test_alias_fixed_before_display_and_translation(self):
        room = self.room(terms=[Term('MeetingEZ', ['Meeting EZ'])])
        source = room.add_source('A', 'mic', 'room')
        room.ingest(source.id, [{
            't': 'final',
            'item': 'i1',
            'text': '我们用 Meeting EZ 开会。'
        }])
        lanes = self.lanes(room)
        self.assertEqual(lanes[0], '我们用 MeetingEZ 开会。')
        self.assertIn('MeetingEZ', self.translator.chunks[0].fragment)

    def test_polish_fixes_unknown_mishearing_when_glossary_exists(self):
        room = self.room(terms=[Term('MeetingEZ')])
        source = room.add_source('A', 'mic', 'room')
        room.ingest(source.id, [{'t': 'final', 'item': 'i1', 'text': '这个迷听易挺好用的。'}])
        self.assertEqual(self.lanes(room)[0], '这个MeetingEZ挺好用的。')
        self.assertEqual(len(self.translator.polishes), 1)

    def test_no_polish_without_glossary(self):
        room = self.room()
        source = room.add_source('A', 'mic', 'room')
        room.ingest(source.id, [{'t': 'final', 'item': 'i1', 'text': '这个方案挺好用的。'}])
        room.wait_idle(5)
        self.assertEqual(self.translator.polishes, [])

    def test_glossary_reaches_the_translator(self):
        room = self.room(terms=[Term('MeetingEZ', ['迷听易'])], keywords=['张三'])
        source = room.add_source('A', 'mic', 'room')
        room.ingest(source.id, [{'t': 'final', 'item': 'i1', 'text': '张三说好。'}])
        room.wait_idle(5)
        block = self.translator.chunks[0].brief.terms.prompt_block()
        self.assertIn('MeetingEZ', block)
        self.assertIn('张三', block)


class MultiSourceTests(HubTestCase):

    def setUp(self):
        super().setUp()
        self.room_ = self.room()
        self.a = self.room_.add_source('A', 'mic', 'room')
        self.b = self.room_.add_source('B', 'mic', 'room')

    def test_cross_talk_shows_once(self):
        text = '我们下周五之前把这个方案定下来。'
        self.room_.ingest(self.a.id, [{'t': 'final', 'item': 'x', 'text': text}])
        self.clock_value += 0.5
        self.room_.ingest(self.b.id, [{'t': 'final', 'item': 'y', 'text': text}])
        self.assertEqual(len(self.visible(self.room_)), 1)
        self.assertEqual(len(self.translator.chunks), 1, '重复内容不该再花钱翻译')

    def test_cross_talk_is_detected_while_streaming(self):
        self.room_.ingest(self.a.id, [{
            't': 'partial',
            'item': 'x',
            'text': '我们下周五之前把这个方案'
        }])
        self.clock_value += 0.3
        self.room_.ingest(self.b.id, [{'t': 'partial', 'item': 'y', 'text': '我们下周五之前'}])
        self.assertEqual(len(self.visible(self.room_)), 1)

    def test_new_speech_is_held_briefly_until_it_can_be_judged(self):
        self.room_.ingest(self.a.id, [{'t': 'partial', 'item': 'x', 'text': '我们'}])
        self.assertEqual(self.visible(self.room_), [])
        self.room_.ingest(self.a.id, [{'t': 'partial', 'item': 'x', 'text': '我们下周五之前'}])
        self.assertEqual(len(self.visible(self.room_)), 1)

    def test_different_people_on_different_sources_both_show(self):
        self.room_.ingest(self.a.id, [{
            't': 'final',
            'item': 'x',
            'text': '我觉得这个方案可以。'
        }])
        self.clock_value += 0.5
        self.room_.ingest(self.b.id, [{
            't': 'final',
            'item': 'y',
            'text': 'I disagree with that plan.'
        }])
        self.assertEqual(len(self.visible(self.room_)), 2)

    def test_same_text_long_after_is_not_a_duplicate(self):
        text = '我们下周五之前把这个方案定下来。'
        self.room_.ingest(self.a.id, [{'t': 'final', 'item': 'x', 'text': text}])
        self.clock_value += 120
        self.room_.ingest(self.b.id, [{'t': 'final', 'item': 'y', 'text': text}])
        self.assertEqual(len(self.visible(self.room_)), 2)

    def test_false_match_recovers_when_text_diverges(self):
        self.room_.ingest(self.a.id, [{'t': 'final', 'item': 'x', 'text': '我们下周五开会。'}])
        self.clock_value += 0.3
        self.room_.ingest(self.b.id, [{'t': 'partial', 'item': 'y', 'text': '我们下周五'}])
        self.assertEqual(len(self.visible(self.room_)), 1)
        self.room_.ingest(self.b.id, [{
            't': 'partial',
            'item': 'y',
            'text': '我们下周五还要和客户讨论新的预算和采购流程。'
        }])
        self.assertEqual(len(self.visible(self.room_)), 2)

    def test_reply_repeating_the_question_is_not_hidden(self):
        """对话里复述对方的词很常见，藏掉真话比多一行重复严重得多。"""
        self.room_.ingest(self.a.id, [{
            't': 'final',
            'item': 'x',
            'text': '这个预算下周必须确认吗？'
        }])
        self.clock_value += 1.5
        self.room_.ingest(self.b.id, [{
            't': 'final',
            'item': 'y',
            'text': '这个预算下周必须确认。'
        }])
        self.assertEqual(len(self.visible(self.room_)), 2)

    def test_long_turn_cross_talk_is_caught_while_the_original_is_still_going(self):
        text = '这是一段很长的发言，两支麦克风同时听到了'
        self.room_.ingest(self.a.id, [{'t': 'partial', 'item': 'x', 'text': text}])
        self.clock_value += 2.0
        self.room_.ingest(self.a.id, [{
            't': 'partial',
            'item': 'x',
            'text': text + '，而且还在继续说'
        }])
        self.clock_value += 0.1
        self.room_.ingest(self.b.id, [{'t': 'partial', 'item': 'y', 'text': text}])
        self.assertEqual(len(self.visible(self.room_)), 1)

    def test_half_said_word_does_not_break_the_match(self):
        self.room_.ingest(self.a.id, [{
            't': 'partial',
            'item': 'x',
            'text': 'That sounds great. What'
        }])
        self.room_.ingest(self.b.id, [{
            't': 'partial',
            'item': 'y',
            'text': 'That sounds gr'
        }])
        self.assertEqual(len(self.visible(self.room_)), 1)
        self.assertEqual(len(self.translator.chunks), 1, '不该为重复内容白花一次翻译')

    def test_second_source_running_ahead_is_not_released_early(self):
        """后一路领先时不能判成“不重复”：否则字幕闪一下，还白花一次翻译。"""
        line = 'That sounds great. What about the mobile release?'
        self.room_.ingest(self.a.id, [{'t': 'partial', 'item': 'x', 'text': 'That s'}])
        self.room_.ingest(self.b.id, [{'t': 'partial', 'item': 'y', 'text': 'That so'}])
        self.room_.ingest(self.a.id, [{
            't': 'partial',
            'item': 'x',
            'text': 'That sounds gr'
        }])
        self.room_.ingest(self.b.id, [{
            't': 'partial',
            'item': 'y',
            'text': 'That sounds great. W'
        }])
        self.assertEqual(len(self.visible(self.room_)), 1)
        self.room_.ingest(self.a.id, [{'t': 'final', 'item': 'x', 'text': line}])
        self.room_.ingest(self.b.id, [{'t': 'final', 'item': 'y', 'text': line}])
        self.assertEqual(len(self.visible(self.room_)), 1)
        fragments = [job.fragment for job in self.translator.chunks]
        self.assertEqual(len(fragments), len(set(fragments)), fragments)

    def test_second_source_ahead_right_after_a_previous_turn_is_not_released(self):
        """对方上一句刚结束也在候选里。放出来的话，字幕闪一行，第一个子句还多翻译一次。"""
        previous = '我先说一下这周的进度，后端已经全部上线了。'
        line = 'That sounds great. What about the mobile release?'
        self.room_.ingest(self.a.id, [{'t': 'final', 'item': 'a1', 'text': previous}])
        self.room_.ingest(self.b.id, [{'t': 'final', 'item': 'b1', 'text': previous}])
        self.room_.ingest(self.a.id, [{
            't': 'partial',
            'item': 'a2',
            'text': 'That sounds gr'
        }])
        self.room_.ingest(self.b.id, [{
            't': 'partial',
            'item': 'b2',
            'text': 'That sounds great. What about the'
        }])
        self.assertEqual(len(self.visible(self.room_)), 2)
        self.room_.ingest(self.a.id, [{
            't': 'partial',
            'item': 'a2',
            'text': 'That sounds great. What about the mobile'
        }])
        self.room_.ingest(self.a.id, [{'t': 'final', 'item': 'a2', 'text': line}])
        self.room_.ingest(self.b.id, [{'t': 'final', 'item': 'b2', 'text': line}])
        self.assertEqual(len(self.visible(self.room_)), 2)
        fragments = [job.fragment for job in self.translator.chunks]
        self.assertEqual(len(fragments), len(set(fragments)), fragments)

    def test_finished_turn_is_not_hidden_by_someone_who_just_started_alike(self):
        """藏掉真话比多一行重复严重：两个人同时说“好的”，后面可以是不同的话。"""
        self.room_.ingest(self.a.id, [{'t': 'partial', 'item': 'x', 'text': '好的，那'}])
        self.room_.ingest(self.b.id, [{
            't': 'final',
            'item': 'y',
            'text': '好的谢谢大家，今天就到这里。'
        }])
        self.room_.ingest(self.a.id, [{
            't': 'final',
            'item': 'x',
            'text': '好的，那我们继续讨论下一个问题。'
        }])
        texts = [seg['lanes'][0]['text'] for seg in self.visible(self.room_)]
        self.assertEqual(len(texts), 2, texts)
        self.assertTrue(any('谢谢大家' in text for text in texts), texts)

    def test_finished_turn_is_still_deduped_against_a_lagging_source(self):
        line = '移动端还在等审核，预计下周二能通过。'
        self.room_.ingest(self.a.id, [{
            't': 'partial',
            'item': 'x',
            'text': '移动端还在等审核，预计'
        }])
        self.room_.ingest(self.b.id, [{'t': 'final', 'item': 'y', 'text': line}])
        self.room_.ingest(self.a.id, [{'t': 'final', 'item': 'x', 'text': line}])
        self.assertEqual(len(self.visible(self.room_)), 1)

    def test_second_source_waits_while_the_other_has_barely_started(self):
        self.room_.ingest(self.a.id, [{'t': 'partial', 'item': 'x', 'text': 'That'}])
        self.room_.ingest(self.b.id, [{
            't': 'partial',
            'item': 'y',
            'text': 'That sounds great to me. W'
        }])
        self.assertEqual(self.visible(self.room_), [])
        self.assertEqual(self.translator.chunks, [])

    def test_delayed_delivery_still_counts_as_simultaneous(self):
        """后台标签页的上报可能晚到 1 秒以上，判断“同时”要用实际发生时间。"""
        text = '好的没有问题我们继续'
        self.room_.ingest(self.a.id, [{'t': 'final', 'item': 'x', 'text': text}])
        self.clock_value += 1.5
        self.room_.ingest(self.b.id, [{
            't': 'final',
            'item': 'y',
            'text': text,
            'ago': 1400,
            'age': 1400
        }])
        self.assertEqual(len(self.visible(self.room_)), 1)

    def test_event_age_is_capped(self):
        room = self.room_
        room.ingest(self.a.id, [{
            't': 'partial',
            'item': 'x',
            'text': '很久以前',
            'age': 999999999
        }])
        seg = room.order[-1]
        self.assertEqual(seg.created_at, self.clock_value - 30.0)
        room.ingest(self.a.id, [{
            't': 'partial',
            'item': 'z',
            'text': '坏数据',
            'age': 'x',
            'ago': -5
        }])
        self.assertEqual(room.order[-1].created_at, self.clock_value)

    def test_overlapping_sources_keep_arrival_order(self):
        self.room_.ingest(self.a.id, [{
            't': 'partial',
            'item': 'x',
            'text': '第一个人先开始说话'
        }])
        self.room_.ingest(self.b.id, [{
            't': 'partial',
            'item': 'y',
            'text': 'The second person speaks now'
        }])
        self.room_.ingest(self.b.id, [{
            't': 'final',
            'item': 'y',
            'text': 'The second person speaks now.'
        }])
        self.room_.ingest(self.a.id, [{
            't': 'final',
            'item': 'x',
            'text': '第一个人先开始说话。'
        }])
        segs = self.visible(self.room_)
        self.assertEqual([seg['source'] for seg in segs], [self.a.id, self.b.id])

    def test_stopping_a_source_finalizes_its_speech(self):
        self.room_.ingest(self.a.id, [{
            't': 'partial',
            'item': 'x',
            'text': '说到一半这个音源就停止了'
        }])
        self.room_.remove_source(self.a.id)
        self.room_.wait_idle(5)
        self.assertTrue(self.visible(self.room_)[0]['final'])


class StreamingStateTests(HubTestCase):

    def test_incremental_snapshot_returns_only_changes(self):
        room = self.room()
        source = room.add_source('A', 'mic', 'room')
        room.ingest(source.id, [{'t': 'final', 'item': 'i1', 'text': '第一句。'}])
        room.wait_idle(5)
        rev = room.snapshot(0)['rev']
        room.ingest(source.id, [{'t': 'final', 'item': 'i2', 'text': '第二句。'}])
        room.wait_idle(5)
        delta = room.snapshot(rev)
        self.assertEqual([seg['lanes'][0]['text'] for seg in delta['segs']], ['第二句。'])
        self.assertNotIn('state', delta)

    def test_wait_changes_times_out_then_wakes(self):
        room = self.room()
        rev = room.snapshot(0)['rev']
        self.assertIsNone(room.wait_changes(rev, 0.01))
        source = room.add_source('A', 'mic', 'room')
        result = room.wait_changes(rev, 1.0)
        self.assertEqual(result['state']['sources'][0]['id'], source.id)

    def test_client_ahead_of_restarted_server_gets_full_snapshot(self):
        room = self.room()
        self.assertIn('state', room.wait_changes(10_000, 0.01))

    def test_hidden_segments_are_announced_incrementally_but_not_in_snapshot(self):
        room = self.room()
        source = room.add_source('A', 'mic', 'room')
        room.ingest(source.id, [{'t': 'partial', 'item': 'i1', 'text': '嗯这个'}])
        rev = room.snapshot(0)['rev']
        room.ingest(source.id, [{'t': 'drop', 'item': 'i1'}])
        self.assertEqual(room.snapshot(rev)['segs'][0]['hidden'], True)
        self.assertEqual(room.snapshot(0)['segs'], [])


class PersistenceTests(HubTestCase):

    def test_room_is_restored_after_restart(self):
        room = self.room(terms=[Term('MeetingEZ', ['迷听易'])])
        source = room.add_source('北京', 'mic', 'room')
        room.ingest(source.id, [{'t': 'final', 'item': 'i1', 'text': '第一句话。'}])
        room.wait_idle(5)
        restored_hub = Hub(LiveSettings(data_dir=Path(self.temp.name)),
                           translator=self.translator)
        restored_hub._start_ticker = lambda: None
        restored_hub._lock_file = object()  # 同进程内不再抢文件锁
        restored = restored_hub.get_room(room.id)
        self.assertEqual(restored.key, room.key)
        self.assertEqual(restored.state()['sources'][0]['status'], 'offline')
        self.assertEqual(restored.records()[0]['lanes'][1], '[en]第一句话。')
        self.assertEqual(restored.brief.terms.fix('迷听易'), 'MeetingEZ')
        restored.ingest(source.id, [{'t': 'final', 'item': 'i2', 'text': '恢复后继续说。'}])
        restored.wait_idle(5)
        seqs = [record['seq'] for record in restored.records()]
        self.assertEqual(seqs, sorted(set(seqs)))
        restored_hub._lock_file = None
        restored_hub.shutdown()

    def test_invalid_room_ids_never_touch_the_filesystem(self):
        self.assertIsNone(self.hub.get_room('../../etc'))
        self.assertIsNone(self.hub.get_room(''))

    def test_second_process_is_refused(self):
        self.room()
        other = Hub(LiveSettings(data_dir=Path(self.temp.name)),
                    translator=self.translator)
        with self.assertRaises(Exception) as caught:
            other.create_room(title='t', languages=['zh'])
        self.assertIn('单个进程', str(caught.exception))
        other.shutdown()

    def test_end_finalizes_and_calls_back_once(self):
        room = self.room()
        source = room.add_source('A', 'mic', 'room')
        room.ingest(source.id, [{'t': 'partial', 'item': 'i1', 'text': '还没说完的话'}])
        room.end()
        room.end()
        deadline = time.time() + 5
        while not self.finished and time.time() < deadline:
            time.sleep(0.01)
        self.assertEqual(self.finished, [room])
        self.assertTrue(self.visible(room)[0]['final'])
        with self.assertRaises(Exception):
            room.ingest(source.id, [{'t': 'final', 'item': 'i2', 'text': '已经结束了'}])


class ExportTests(HubTestCase):

    def test_export_formats(self):
        room = self.room()
        a = room.add_source('北京', 'mic', 'room')
        b = room.add_source('东京', 'mic', 'room')
        room.ingest(a.id, [{'t': 'final', 'item': 'x', 'text': '开始吧。'}])
        room.ingest(b.id, [{
            't': 'final',
            'item': 'y',
            'text': 'Sounds good to everyone here.'
        }])
        room.wait_idle(5)
        records, state = room.records(), room.state()
        text = export.to_txt(state, records)
        self.assertIn('北京', text)
        self.assertIn('[en]开始吧。', text)
        vtt = export.to_vtt(state, records)
        self.assertTrue(vtt.startswith('WEBVTT'))
        self.assertIn('00:00:00.000 -->', vtt)
        data = json.loads(export.to_json(state, records))
        self.assertEqual(data['version'], 4)
        self.assertEqual(len(data['segments']), 2)


class TranslatorRequestTests(unittest.TestCase):
    """发给 OpenAI 的请求形状（真实 API 的验证见 tools/live_smoke.py）。"""

    class FakeResponses:

        def __init__(self, reject_tier=False):
            self.calls = []
            self.reject_tier = reject_tier

        def create(self, **kwargs):
            self.calls.append(kwargs)
            if self.reject_tier and 'service_tier' in kwargs:
                raise ValueError('Unsupported service_tier for this model')
            if kwargs.get('stream'):
                return iter([
                    mock.Mock(type='response.output_text.delta', delta='Hel'),
                    mock.Mock(type='response.output_text.delta', delta='lo'),
                    mock.Mock(type='response.completed'),
                ])
            return mock.Mock(output_text='{"lane_a":"你好","lane_b":"Hello"}')

    def make(self, **kwargs):
        client = mock.Mock(responses=self.FakeResponses(**kwargs))
        return OpenAITranslator(LiveSettings(api_key='x'),
                                client=client), client.responses

    def job(self):
        return ChunkJob(RoomBrief(('zh', 'en')), 'en', '你好', '', ())

    def test_chunk_streams_plain_text_without_reasoning(self):
        translator, responses = self.make()
        seen = []
        self.assertEqual(translator.translate_chunk(self.job(), seen.append), 'Hello')
        self.assertEqual(seen, ['Hel', 'Hello'])
        call = responses.calls[0]
        self.assertEqual(call['model'], 'gpt-6-luna')
        self.assertEqual(call['reasoning'], {'effort': 'none'})
        self.assertEqual(call['service_tier'], 'fast')
        self.assertIs(call['store'], False)
        self.assertTrue(call['stream'])

    def test_falls_back_when_fast_tier_is_unavailable(self):
        translator, responses = self.make(reject_tier=True)
        self.assertEqual(translator.translate_chunk(self.job(), lambda _: None),
                         'Hello')
        self.assertNotIn('service_tier', responses.calls[-1])
        translator.translate_chunk(self.job(), lambda _: None)
        self.assertEqual(len(responses.calls), 3, '第二次不该再试 Fast')

    def test_context_goes_into_input(self):
        job = ChunkJob(RoomBrief(('zh', 'en')), 'en', '新的', '之前的', ('上文', ))
        text = chunk_input(job)
        self.assertIn('<recent_dialogue>\n上文\n</recent_dialogue>', text)
        self.assertIn('<translated_so_far>之前的</translated_so_far>', text)
        self.assertIn('<new_fragment>新的</new_fragment>', text)


class OfflinePipelineIsolationTests(unittest.TestCase):
    """实时字幕写进会议目录的文件，不能改变录音处理流程对这场会议的判断。"""

    @staticmethod
    def flags(task):
        return (task.has_audio, [path.name for path in task.audio_files
                                 ], task.has_transcript, task.has_minutes,
                task.needs_asr, task.needs_minutes, task.is_processing)

    def test_room_transcript_does_not_change_offline_scan(self):
        layouts = {
            '只有录音': ['talk.wav'],
            '已转写': ['talk.wav', 'transcript.json'],
            '已出纪要': ['talk.wav', 'transcript.json', 'minutes.md'],
            '没有录音': [],
        }
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            scanner = MeetingScanner(
                Config(Settings(openai_api_key='k', meetings_dir=root / 'meetings')))
            hub = Hub(LiveSettings(api_key='k', data_dir=root / 'live'),
                      translator=FakeTranslator())
            try:
                for name, files in layouts.items():
                    meeting = root / 'meetings' / name
                    meeting.mkdir(parents=True)
                    for filename in files:
                        (meeting / filename).write_text('x', encoding='utf-8')
                    before = self.flags(scanner._scan_meeting_dir(meeting))  # pylint: disable=protected-access
                    room = hub.create_room(title=name,
                                           languages=['zh', 'en'],
                                           project_id='demo',
                                           meeting_dir=name)
                    with mock.patch.object(live_routes,
                                           'resolve_meeting_dir',
                                           return_value=(None, None, meeting)):
                        # 同一场会议开两次房间：第二次不能覆盖第一次。
                        first = live_routes.write_meeting_transcript(room)
                        first_text = first.read_text(encoding='utf-8')
                        second = live_routes.write_meeting_transcript(room)
                    self.assertEqual(first.name, 'realtime_transcript.json')
                    self.assertNotEqual(first, second)
                    self.assertEqual(first.read_text(encoding='utf-8'), first_text)
                    after = self.flags(scanner._scan_meeting_dir(meeting))  # pylint: disable=protected-access
                    self.assertEqual(before, after, name)
            finally:
                hub.shutdown()


class RouteTests(unittest.TestCase):

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.env = mock.patch.dict(os.environ, {
            'ACCESS_CODE': '',
            'OPENAI_API_KEY': 'sk-test'
        })
        self.env.start()
        self.app = create_app()
        self.app.config['TESTING'] = True
        self.translator = FakeTranslator()
        self.hub = Hub(LiveSettings(api_key='sk-test', data_dir=Path(self.temp.name)),
                       translator=self.translator)
        self.app.extensions[_HUB_KEY] = self.hub
        self.client = self.app.test_client()

    def tearDown(self):
        self.hub.shutdown()
        self.env.stop()
        self.temp.cleanup()

    def create(self, **body):
        body.setdefault('languages', ['zh-CN', 'en'])
        return self.client.post('/api/live/rooms', json=body)

    def test_create_validates_languages(self):
        self.assertEqual(self.create(languages=['zh', 'zh']).status_code, 201)
        self.assertEqual(self.create(languages=['xx']).status_code, 400)
        self.assertEqual(self.create(languages=['zh', 'en', 'ja']).status_code, 400)

    def test_every_live_route_requires_login_when_access_code_set(self):
        """按路由表枚举，以后新增的路由忘了保护也会在这里失败。"""
        room = self.create().get_json()
        rules = [
            rule for rule in self.app.url_map.iter_rules()
            if rule.endpoint.startswith('live.')
        ]
        self.assertGreaterEqual(len(rules), 10)
        with mock.patch.dict(os.environ, {'ACCESS_CODE': 'secret'}):
            for rule in rules:
                values = {name: room['id'] for name in rule.arguments}
                with self.app.test_request_context():
                    url = url_for(rule.endpoint, **values)
                for method in rule.methods - {'HEAD', 'OPTIONS'}:
                    response = self.client.open(url, method=method)
                    expected = 401 if url.startswith('/api/') else 302
                    self.assertEqual(response.status_code, expected, (method, url))
            # 观看链接里的字幕内容、导出都拿不到。
            self.assertNotIn(b'data-room', self.client.get(f"/live/{room['id']}").data)

    def test_login_returns_to_the_meeting_keeping_the_key(self):
        room = self.create().get_json()
        with mock.patch.dict(os.environ, {'ACCESS_CODE': 'secret'}):
            target = f"/live/{room['id']}?k={room['key']}"
            bounced = self.client.get(target)
            self.assertEqual(bounced.status_code, 302)
            login_url = bounced.headers['Location']
            self.assertTrue(login_url.startswith('/login?next='))
            # 表单提交的地址要带上 next，否则输完访问码就回控制台了。
            self.assertIn(b'next=', self.client.get(login_url).data)
            wrong = self.client.post(login_url, data={'access_code': 'nope'})
            self.assertEqual(wrong.status_code, 200)
            self.assertEqual(self.client.get(target).status_code, 302)
            right = self.client.post(login_url, data={'access_code': 'secret'})
            self.assertEqual(right.headers['Location'], target)
            self.assertEqual(self.client.get(target).status_code, 200)

    def test_login_never_redirects_off_the_meeting_pages(self):
        with mock.patch.dict(os.environ, {'ACCESS_CODE': 'secret'}):
            for bad in ('https://evil.example/', '//evil.example/', '/api/x', '/'):
                client = self.app.test_client()
                response = client.post('/login',
                                       query_string={'next': bad},
                                       data={'access_code': 'secret'})
                self.assertEqual(response.headers['Location'], '/', bad)

    def test_console_login_still_lands_on_the_console(self):
        with mock.patch.dict(os.environ, {'ACCESS_CODE': 'secret'}):
            self.assertEqual(self.client.get('/').headers['Location'], '/login')
            response = self.client.post('/login', data={'access_code': 'secret'})
            self.assertEqual(response.headers['Location'], '/')

    def test_routes_stay_open_without_access_code(self):
        room = self.create().get_json()
        self.assertEqual(self.client.get(f"/live/{room['id']}").status_code, 200)
        self.assertEqual(
            self.client.get(f"/api/live/rooms/{room['id']}").status_code, 200)

    def test_share_panel_mentions_the_access_code_only_when_needed(self):
        room = self.create().get_json()
        page = f"/live/{room['id']}"
        self.assertNotIn(b'watchHintProtected', self.client.get(page).data)
        with mock.patch.dict(os.environ, {'ACCESS_CODE': 'secret'}):
            with self.client.session_transaction() as cookie:
                cookie['authenticated'] = True
            self.assertIn(b'watchHintProtected', self.client.get(page).data)

    def test_logged_in_viewers_can_watch_but_contributors_need_the_key(self):
        room = self.create().get_json()
        base = f"/api/live/rooms/{room['id']}"
        with mock.patch.dict(os.environ, {'ACCESS_CODE': 'secret'}):
            with self.client.session_transaction() as cookie:
                cookie['authenticated'] = True
            self.assertEqual(self.client.get(f"/live/{room['id']}").status_code, 200)
            self.assertFalse(self.client.get(base).get_json()['canContribute'])
            self.assertEqual(
                self.client.post(f'{base}/sources', json={
                    'label': 'x'
                }).status_code, 403)
            self.assertEqual(self.client.post(f'{base}/end').status_code, 403)
            headers = {'X-Live-Key': room['key']}
            self.assertTrue(
                self.client.get(base, headers=headers).get_json()['canContribute'])
            self.assertEqual(
                self.client.post(f'{base}/sources',
                                 json={
                                     'label': 'x'
                                 },
                                 headers=headers).status_code, 201)

    def test_key_never_appears_in_public_payloads(self):
        room = self.create().get_json()
        text = self.client.get(f"/api/live/rooms/{room['id']}").get_data(as_text=True)
        self.assertNotIn(room['key'], text)

    def test_unknown_room_404(self):
        self.assertEqual(self.client.get('/live/doesnotexist').status_code, 404)
        self.assertEqual(
            self.client.get('/api/live/rooms/doesnotexist').status_code, 404)

    def test_secret_config_comes_from_server(self):
        room = self.create(terms='MeetingEZ | 迷听易').get_json()
        headers = {'X-Live-Key': room['key']}
        base = f"/api/live/rooms/{room['id']}"
        source = self.client.post(f'{base}/sources',
                                  json={
                                      'kind': 'tab',
                                      'preset': 'digital'
                                  },
                                  headers=headers).get_json()
        response = mock.Mock(ok=True)
        response.json.return_value = {'value': 'ek_1', 'expires_at': 99}
        with mock.patch('app.live.openai_session.requests.post',
                        return_value=response) as post:
            result = self.client.post(f"{base}/sources/{source['id']}/secret",
                                      headers=headers)
        self.assertEqual(result.get_json()['clientSecret'], 'ek_1')
        session_config = post.call_args.kwargs['json']['session']
        transcription = session_config['audio']['input']['transcription']
        self.assertEqual(transcription['keywords'], ['MeetingEZ'])
        self.assertEqual(transcription['languages'], ['zh', 'en'])
        self.assertIsNone(session_config['audio']['input']['noise_reduction'])

    def test_events_flow_to_snapshot_and_export(self):
        room = self.create(title='周会').get_json()
        headers = {'X-Live-Key': room['key']}
        base = f"/api/live/rooms/{room['id']}"
        source = self.client.post(f'{base}/sources', json={},
                                  headers=headers).get_json()
        self.client.post(f"{base}/sources/{source['id']}/events",
                         json={'events': [{
                             't': 'final',
                             'item': 'i',
                             'text': '开始吧。'
                         }]},
                         headers=headers)
        self.hub.get_room(room['id']).wait_idle(5)
        snapshot = self.client.get(base).get_json()
        self.assertEqual(snapshot['segs'][0]['lanes'][1]['text'], '[en]开始吧。')
        exported = self.client.get(f'{base}/export.txt')
        self.assertIn('周会', exported.get_data(as_text=True))
        self.assertIn('attachment', exported.headers['Content-Disposition'])
        self.assertEqual(self.client.get(f'{base}/export.exe').status_code, 404)

    def test_events_after_end_are_refused(self):
        room = self.create().get_json()
        headers = {'X-Live-Key': room['key']}
        base = f"/api/live/rooms/{room['id']}"
        source = self.client.post(f'{base}/sources', json={},
                                  headers=headers).get_json()
        self.client.post(f'{base}/end', headers=headers)
        response = self.client.post(f"{base}/sources/{source['id']}/events",
                                    json={'events': []},
                                    headers=headers)
        self.assertEqual(response.status_code, 409)

    def test_sse_stream_delivers_updates(self):
        room = self.create().get_json()
        response = self.client.get(f"/api/live/rooms/{room['id']}/stream")
        self.assertEqual(response.mimetype, 'text/event-stream')
        chunks = response.response
        self.assertEqual(next(chunks), b'retry: 2000\n\n')
        first = next(chunks).decode('utf-8')
        self.assertIn('"status":"open"', first)
        response.close()

    def test_viewer_cap_protects_the_pipeline_and_slots_are_released(self):
        room = self.create().get_json()
        url = f"/api/live/rooms/{room['id']}/stream"
        with mock.patch.object(live_routes, '_MAX_VIEWERS', live_routes._viewers + 1):
            first = self.client.get(url)
            self.assertEqual(first.status_code, 200)
            self.assertEqual(self.client.get(url).status_code, 503)
            first.close()
            second = self.client.get(url)
            self.assertEqual(second.status_code, 200, '断开后名额应当释放')
            second.close()

    def test_qr(self):
        self.assertEqual(self.client.get('/api/live/qr.svg?text=x').status_code, 400)
        response = self.client.get('/api/live/qr.svg?text=http://h/live/abc')
        self.assertEqual(response.mimetype, 'image/svg+xml')

    def test_setup_page_prefills_from_project_launch(self):
        page = self.client.get(
            '/realtime?mode=project&project=__none__&meetingTitle=周会'
            '&primaryLanguage=ja&secondaryLanguage=en&languageMode=bilingual')
        text = page.get_data(as_text=True)
        self.assertEqual(page.status_code, 200)
        self.assertIn('value="周会"', text)
        self.assertRegex(text, r'value="ja" selected')

    def test_setup_page_single_language(self):
        text = self.client.get(
            '/realtime?primaryLanguage=zh&languageMode=single_primary').get_data(
                as_text=True)
        self.assertRegex(text, r'<option value="" selected>不翻译')


class ConcurrencyTests(HubTestCase):

    def test_many_sources_streaming_concurrently_keep_state_consistent(self):
        room = self.room()
        sources = [room.add_source(f's{i}', 'mic', 'room') for i in range(6)]
        errors = []

        def speak(source, index):
            # 每个音源用不同的汉字，保证内容互不相同，不触发去重。
            rng = random.Random(index)
            try:
                for turn in range(10):
                    text = ''
                    for _ in range(3):
                        text += ''.join(
                            chr(rng.randint(0x4e00, 0x9000)) for _ in range(8)) + '。'
                        room.ingest(source.id, [{
                            't': 'partial',
                            'item': f'{turn}',
                            'text': text
                        }])
                    room.ingest(source.id, [{
                        't': 'final',
                        'item': f'{turn}',
                        'text': text
                    }])
            except Exception as exc:  # pylint: disable=broad-exception-caught
                errors.append(exc)

        threads = [
            threading.Thread(target=speak, args=(s, i)) for i, s in enumerate(sources)
        ]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        self.assertEqual(errors, [])
        self.assertTrue(room.wait_idle(10))
        segs = self.visible(room)
        self.assertEqual(len(segs), 60)
        for seg in segs:
            self.assertTrue(seg['done'])
            self.assertTrue(seg['lanes'][1]['text'])


if __name__ == '__main__':
    unittest.main()
