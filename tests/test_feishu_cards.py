"""Score semantics and immutable card delivery, without external messages."""
from contextlib import closing
import copy
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from app import feishu_cards as c
from app import feishu_worker as w
from app.paper_details import build_paper_details, summarize_snapshot_scores


def review(nid, score=None, field='rating', kind='Official_Review'):
    return {'id': nid, 'replyto': 'paper', 'invitations': ['Venue/-/' + kind],
            'signatures': ['Venue/Reviewer_' + nid],
            'content': {field: {'value': score}} if score is not None else {}}


def snapshot(*reviews):
    return {'paper': {'id': 'paper', 'content': {'title': 'A paper', 'venueid': 'ICLR.cc/2027/Conference'}},
            **{r['id']: r for r in reviews}}


def serialized(cards):
    return json.dumps(cards, ensure_ascii=False)


class ScoreSummaryTests(unittest.TestCase):
    def test_official_numeric_mean_excludes_ai_confidence_and_missing_values(self):
        data = snapshot(review('A', 0), review('B', '6: Weak accept'), review('C', 'Accept'),
                        review('D'), review('AI', 10, kind='AI_Review'))
        data['A']['content']['confidence'] = 5
        summary = summarize_snapshot_scores(data)
        self.assertEqual((summary['average'], summary['scored_count'], summary['review_count']), (3, 2, 4))
        self.assertEqual([r['reviewer'] for r in summary['reviewers']], ['Reviewer A', 'Reviewer B', 'Reviewer C', 'Reviewer D'])
        self.assertEqual(summary, build_paper_details('paper', data)['score_summary'])
        self.assertIsNone(summarize_snapshot_scores({})['average'])
        self.assertEqual(summarize_snapshot_scores(snapshot(review('A', 'Accept')))['groups'], [])

    def test_fields_and_explicit_scales_are_averaged_separately(self):
        data = snapshot(review('A', '4 / 5'), review('B', '2 out of 5'), review('C', '6 / 10'),
                        review('D', 4), review('E', 8, field='overall_evaluation'))
        summary = summarize_snapshot_scores(data)
        self.assertIsNone(summary['average'])
        groups = {(g['field'], g['scale']): (g['average'], g['count']) for g in summary['groups']}
        self.assertEqual(groups, {('rating', 5): (3, 2), ('rating', 10): (6, 1),
                                  ('rating', None): (4, 1), ('overall_evaluation', None): (8, 1)})
        # An incidental fraction in the score description is not a score scale.
        data = snapshot(review('A', '6: supports 3/5 use cases'), review('B', 4))
        self.assertEqual(summarize_snapshot_scores(data)['average'], 5)
        self.assertIsNone(summarize_snapshot_scores(data)['groups'][0]['scale'])


class CardTests(unittest.TestCase):
    def test_score_change_includes_paper_reviewer_raw_score_old_and_new_mean(self):
        old = snapshot(review('A', '4: Borderline'), review('B', 6))
        new = snapshot(review('A', '6: Weak accept'), review('B', 6))
        cards = c.update_cards('paper', old, new)
        text = serialized(cards)
        for expected in ('A paper', 'ICLR 2027', 'Reviewer A', '4 → 6', '↑ 2', '4: Borderline',
                         '6: Weak accept', '5.00', '6.00', 'https://openreview.net/forum?id=paper'):
            self.assertIn(expected, text)
        self.assertEqual(cards[0]['header']['template'], 'orange')
        self.assertEqual(c.decode_card(c.encode_card(cards[0])), cards[0])

    def test_added_removed_nonnumeric_and_missing_score_changes(self):
        old = snapshot(review('A', 0), review('B', 'Accept'), review('removed', 4), review('empty'))
        new = snapshot(review('A'), review('B', 'Reject'), review('added', 8), review('empty', 3))
        text = serialized(c.update_cards('paper', old, new, lang='zh-CN'))
        for expected in ('0 → 未提供', 'Accept → Reject', '新增评审', '新增评分', '评审不再可见', '未提供 → 3'):
            self.assertIn(expected, text)
        # Scale changes retain raw values but must not claim an arithmetic improvement.
        text = serialized(c.update_cards('paper', snapshot(review('A', '4 / 5')), snapshot(review('A', '6 / 10'))))
        self.assertIn('4 / 5', text)
        self.assertIn('6 / 10', text)
        self.assertNotIn('↑', text)

    def test_generic_records_and_replies_keep_content_and_field_removals(self):
        old = snapshot({'id': 'unknown', 'content': {'rating': 4, 'old_field': 'previous'}})
        new = copy.deepcopy(old)
        new['unknown']['content'] = {'rating': 6}
        new['response'] = {'id': 'response', 'invitations': ['Venue/-/Rebuttal'], 'content': {'rebuttal': 'Author response'}}
        text = serialized(c.update_cards('paper', old, new, lang='zh-CN'))
        for expected in ('4 → 6', 'old\\_field', 'Author response', '作者回复'):
            self.assertIn(expected, text.replace('\\\\', '\\'))
        self.assertEqual(c.update_cards('paper', old, new)[0]['header']['template'], 'blue')

    def test_markdown_cannot_inject_mentions_or_links(self):
        payload = '<at id="all"></at> [click](https://evil.test) **bold** <script>x</script>'
        rendered = c.markdown(payload)
        self.assertNotIn('<at', rendered)
        self.assertNotIn('<script', rendered)
        self.assertIn('&lt;at', rendered)
        self.assertIn('\\[click\\]', rendered)
        self.assertIn('\\*\\*bold\\*\\*', rendered)
        new = snapshot(review('A', 6))
        new['paper']['content']['title'] = payload
        self.assertNotIn('<at', serialized(c.update_cards('paper', snapshot(review('A', 4)), new)))

    def test_all_scores_survive_pagination_and_byte_limit(self):
        old = snapshot(*(review('R' + str(i), '4: ' + '原文' * 100) for i in range(100)))
        new = snapshot(*(review('R' + str(i), '6: ' + '修改' * 100) for i in range(100)))
        cards = c.update_cards('paper', old, new)
        self.assertGreater(len(cards), 1)
        blocks = [b['content'] for page in cards for b in page['body']['elements'] if b['tag'] == 'markdown']
        changes = [b for b in blocks if '4 → 6' in b]
        self.assertEqual(len(changes), 100)
        for i in range(100):
            self.assertEqual(sum(b.startswith('**Reviewer R' + str(i) + '**') for b in changes), 1)
        for page in cards:
            self.assertLess(len(serialized(page).encode()), 20000)

    def test_legacy_alert_baseline_and_test_notifications_are_cards(self):
        alert = c.decode_card('OpenReview Tracker｜检查异常\n请检查网络')
        self.assertEqual(alert['header']['template'], 'red')
        self.assertEqual(c.baseline_card('paper', snapshot())['schema'], '2.0')
        self.assertIn('不代表真实论文', serialized(c.test_card(lang='zh-CN')))
        self.assertIn('does not reflect an actual paper change', serialized(c.test_card()))
        self.assertIn('OpenReview Tracker', serialized(c.test_card()))

    def test_rapid_changes_survive_restart_as_distinct_immutable_transitions(self):
        with tempfile.TemporaryDirectory() as directory:
            path = str(Path(directory) / 'state.sqlite3')
            with closing(w.connect(path)) as db:
                w.observe(db, 'paper', snapshot(review('A', 6)))
                db.execute('DELETE FROM outbox'); db.commit()
                w.observe(db, 'paper', snapshot(review('A', 8)))
                w.observe(db, 'paper', snapshot(review('A', 9)))
                w.observe(db, 'paper', snapshot(review('A', 9)))
            with closing(w.connect(path)) as db:
                sent = []
                with patch.object(w.stop, 'wait'):
                    w.deliver(db, sent.append)
            self.assertEqual(len(sent), 2)
            self.assertIn('6 → 8', sent[0]); self.assertNotIn('8 → 9', sent[0])
            self.assertIn('8 → 9', sent[1]); self.assertNotIn('6 → 8', sent[1])

    def test_paginated_outbox_and_snapshot_roll_back_together(self):
        with tempfile.TemporaryDirectory() as directory:
            with closing(w.connect(str(Path(directory) / 'state.sqlite3'))) as db:
                old = snapshot(*(review('R' + str(i), 4) for i in range(150)))
                new = snapshot(*(review('R' + str(i), 8) for i in range(150)))
                w.observe(db, 'paper', old)
                db.execute('DELETE FROM outbox'); db.commit()
                db.execute("CREATE TRIGGER fail BEFORE INSERT ON snapshots BEGIN SELECT RAISE(ABORT, 'test'); END")
                with self.assertRaises(Exception):
                    w.observe(db, 'paper', new)
                self.assertEqual(db.execute('SELECT count(*) FROM outbox').fetchone()[0], 0)
                self.assertEqual(json.loads(db.execute('SELECT body FROM snapshots').fetchone()[0]), old)

    def test_decision_timestamp_backfill_does_not_mislabel_card_as_decision_update(self):
        decision = {
            'id': 'D1',
            'replyto': 'paper',
            'invitations': ['Venue/-/Decision'],
            'signatures': ['Venue/Program_Chairs'],
            'mdate': 1700001000000,
            'content': {'decision': {'value': 'Accept (Poster)'}},
        }
        old = snapshot(decision)
        decision_with_backfill = {
            **decision,
            'cdate': 1700001000000,
            'tcdate': 1700001000000,
            'tmdate': 1700001000000,
        }
        new_comment = {
            'id': 'C1',
            'replyto': 'paper',
            'invitations': ['Venue/-/Official_Comment'],
            'signatures': ['Venue/Authors'],
            'mdate': 1700005000000,
            'content': {'comment': {'value': 'Camera-ready updated.'}},
        }
        new = snapshot(decision_with_backfill, new_comment)
        cards = c.update_cards('paper', old, new, lang='zh-CN')
        self.assertEqual(len(cards), 1)
        self.assertEqual(cards[0]['header']['template'], 'blue')
        self.assertNotIn('决定', cards[0]['header']['title']['content'])
        self.assertIn('论文动态', cards[0]['header']['title']['content'])
