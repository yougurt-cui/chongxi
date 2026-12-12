import importlib.util
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[1] / 'vendor/old-server-tools/chongxi-comment-cleaning'
sys.path.insert(0, str(ROOT))
from comment_dedup import choose_winners, decide, history_winners, historical_pairs, preserve_history


def test_latest_new_duplicate_wins_across_batches():
    rows = [dict(external_id='new', comment_text='猫咪吃完以后软便了'),
            dict(external_id='old', comment_text='猫咪吃完以后软便了')]
    winners = choose_winners(rows, {})
    assert decide(rows[0]['comment_text'], 'new', {}, winners)[:2] == ('keep', 'valid_candidate')
    assert decide(rows[1]['comment_text'], 'old', {}, winners) == ('drop', 'duplicate_text', '猫咪吃完以后软便了', 'new')


def test_historical_result_wins_even_when_newer_comment_arrives():
    history = history_winners([dict(comment_snapshot='猫咪吃完以后软便了', comment_external_id='history')])
    rows = [dict(external_id='new', comment_text='猫咪吃完以后软便了')]
    winners = choose_winners(rows, history)
    assert decide(rows[0]['comment_text'], 'new', history, winners) == ('drop', 'duplicate_extracted', '猫咪吃完以后软便了', 'history')
    assert decide(rows[0]['comment_text'], 'history', history, winners)[:2] == ('drop', 'previously_extracted')


def test_history_multiple_event_rows_use_one_most_recent_result():
    rows = [dict(comment_snapshot='猫咪吃完以后软便了', comment_external_id='latest'),
            dict(comment_snapshot='猫咪吃完以后软便了', comment_external_id='older')]
    assert history_winners(rows) == {'猫咪吃完以后软便了': 'latest'}


def test_normalized_text_dedup_and_original_noise_rules():
    rows = [dict(external_id='new', comment_text='吃了  猫粮后软便'), dict(external_id='old', comment_text='吃了 猫粮后软便')]
    winners = choose_winners(rows, {})
    assert decide(rows[1]['comment_text'], 'old', {}, winners)[3] == 'new'
    assert decide('哈哈哈', 'x', {}, winners)[:2] == ('drop', 'social_only')


def test_historical_records_are_identified_without_losing_multiple_events():
    rows = [dict(comment_snapshot='猫咪吃完以后软便了', comment_external_id='a'),
            dict(comment_snapshot='猫咪吃完以后软便了', comment_external_id='a')]
    assert historical_pairs(rows) == {('a', '猫咪吃完以后软便了')}


def test_old_history_is_unchanged_but_missing_denoise_is_initialized():
    pairs = {('a', '猫咪吃完以后软便了')}
    assert preserve_history('a', '猫咪吃完以后软便了', pairs, True)
    assert not preserve_history('a', '猫咪吃完以后软便了', pairs, False)
    assert not preserve_history('a', '猫咪吃完以后软便了', pairs, None)
