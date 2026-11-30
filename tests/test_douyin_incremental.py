from datetime import datetime, timedelta

import pytest

from services.douyin_incremental import next_visit, validated


def test_refresh_schedule_and_two_quiet_observations():
    now = datetime(2026, 11, 30)
    assert next_visit(now, "term", False, 0, 0, 0) == (None, 0)
    assert next_visit(now, "term", True, 1, 0, 0) == (now + timedelta(days=7), 0)
    assert next_visit(now, "post", False, 0, 0, 0) == (now + timedelta(days=2), 1)
    assert next_visit(now, "post", False, 1, 1, 0) == (None, 2)
    assert next_visit(now, "post", False, 1, 1, 0, False) == (
        now + timedelta(days=3),
        1,
    )
    assert next_visit(now, "post", False, 1, 1, 3) == (now + timedelta(days=3), 0)


def test_revisit_cannot_accept_other_posts_or_ambiguous_empty_comments():
    job = {"kind": "post", "target": "123"}
    post = {"id": "123", "title": "标题", "comments": [], "empty_confirmed": True}
    capture = dict(job, posts=[post])
    assert validated(job, capture) == [post]
    for invalid in [dict(post, id="456"), dict(post, empty_confirmed=False)]:
        with pytest.raises(ValueError):
            validated(job, dict(capture, posts=[invalid]))
    with pytest.raises(ValueError):
        validated(job, dict(capture, status="known_window", posts=[]))


def test_distinct_comment_ids_with_identical_text():
    job = {"kind": "post", "target": "123"}
    comments = [{"id": "34", "text": "一样"}, {"id": "56", "text": "一样"}]
    post = {"id": "123", "title": "标题", "comments": comments}
    assert validated(job, dict(job, posts=[post]))[0]["comments"] == comments
