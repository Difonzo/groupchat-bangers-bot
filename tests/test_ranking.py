from __future__ import annotations

from awards_bot.ranking import MonthlyCandidate, rank_key, select_shortlist


def cand(message_id, reactions, replies=0, day=10):
    return MonthlyCandidate(
        chat_id=-1001,
        message_id=message_id,
        date_iso=f"2026-11-{day:02d}T12:00:00+00:00",
        reaction_total=reactions,
        reply_count=replies,
    )


def test_ranking_order_reactions_then_replies_then_date_then_message_id():
    items = [
        cand(1, 5, 0, day=10),
        cand(2, 5, 2, day=12),
        cand(3, 5, 2, day=11),
        cand(4, 5, 2, day=11),
        cand(5, 7, 0, day=20),
        cand(6, 4, 9, day=1),
    ]
    ordered = sorted(items, key=rank_key)
    assert [c.message_id for c in ordered] == [5, 3, 4, 2, 1, 6]


def test_shortlist_uses_only_provided_archived_candidates():
    archived = [
        cand(1, 5, 0, day=5),
        cand(2, 0, 2, day=6),
        cand(3, 4, 3, day=8),
        cand(4, 3, 5, day=9),
    ]
    selected = select_shortlist(archived, 10)
    assert [c.message_id for c in selected] == [1, 3, 4, 2]


def test_shortlist_truncates_when_archived_exceed_size():
    archived = [cand(i, 5 + i, 0, day=i) for i in range(1, 13)]
    selected = select_shortlist(archived, 10)
    assert len(selected) == 10
    assert [c.message_id for c in selected] == list(range(12, 2, -1))


def test_manual_zero_reaction_archived_candidate_is_ranked_last():
    archived = [
        cand(1, 0, 0, day=10),
        cand(2, 4, 0, day=9),
    ]
    selected = select_shortlist(archived, 5)
    assert [c.message_id for c in selected] == [2, 1]
