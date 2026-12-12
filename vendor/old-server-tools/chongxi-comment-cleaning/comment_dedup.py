"""Choose one candidate per normalized comment; prefer already saved results."""
from community_denoise import classify, normalize


def history_winners(rows):
    """Rows are newest-first, so the first saved result is the reuse target."""
    result = {}
    for row in rows:
        text = normalize(row['comment_snapshot'])
        if text:
            result.setdefault(text, row['comment_external_id'])
    return result



def historical_pairs(rows):
    """Keep previously extracted comments' existing denoise rows untouched."""
    return {(row['comment_external_id'], normalize(row['comment_snapshot'])) for row in rows}


def preserve_history(external_id, text, previous_pairs, has_current_denoise):
    """Do not rewrite history, unless no up-to-date denoise row exists."""
    return bool(has_current_denoise) and (external_id, text) in previous_pairs


def choose_winners(rows, history):
    """Rows sorted by comment date, ingest time and row ID, newest first."""
    result = {}
    for row in rows:
        status, _, text = classify(row['comment_text'])
        if text and status != 'drop' and text not in history:
            result.setdefault(text, row['external_id'])
    return result


def decide(raw, external_id, history, winners):
    status, reason, text = classify(raw)
    if not text or status == 'drop':
        return status, reason, text, None
    previous = history.get(text)
    if previous:
        return 'drop', 'previously_extracted' if previous == external_id else 'duplicate_extracted', text, previous if previous != external_id else None
    winner = winners.get(text)
    if winner and winner != external_id:
        return 'drop', 'duplicate_text', text, winner
    return status, reason, text, None
