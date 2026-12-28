from __future__ import annotations

from awards_bot.ranking import MonthlyCandidate, rank_key, select_shortlist


def cand(message_id, reactions, replies=0, day=10, archived=False, reason=None):
    return MonthlyCandidate(
        chat_id=-1001,
        message_id=message_id,
        date_iso=f"2026-11-{day:02d}T12:00:00+00:00",
        reaction_total=reactions,
        reply_count=replies,
        archived=archived,
        archive_reason=reason,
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


def test_shortlist_fallback_buckets_4_3_2_1_and_exclude_zero():
    archived = [cand(1, 5, 0, day=5, archived=True), cand(2, 0, 2, day=6, archived=True, reason="manual")]
    fallback = [
        cand(10, 4, 0, day=7),
        cand(11, 4, 3, day=8),
        cand(12, 3, 5, day=9),
        cand(13, 2, 0, day=10),
        cand(14, 1, 0, day=11),
        cand(15, 1, 0, day=12),
        cand(16, 0, 9, day=13),
    ]
    selected = select_shortlist(archived, fallback, 6)
    ids = [c.message_id for c in selected]
    # 2 archiviati + 2 con 4 reaction (ordinati per risposte) + 1 con 3 + 1 con 2.
    assert set(ids) == {1, 2, 11, 10, 12, 13}
    assert 16 not in ids  # zero reaction non nominato escluso
    # Ordine finale secondo regola di classifica.
    assert [c.message_id for c in selected] == [1, 11, 10, 12, 13, 2]


def test_shortlist_with_only_one_reaction_and_zero_fallback():
    archived = [cand(1, 5, 0, archived=True)]
    fallback = [cand(2, 1, 0), cand(3, 0, 0)]
    selected = select_shortlist(archived, fallback, 10)
    assert [c.message_id for c in selected] == [1, 2]


def test_shortlist_truncates_when_archived_exceed_size():
    archived = [cand(i, 5 + i, 0, day=i, archived=True) for i in range(1, 13)]
    selected = select_shortlist(archived, [], 10)
    assert len(selected) == 10
    assert [c.message_id for c in selected] == list(range(12, 2, -1))


def test_manual_zero_reaction_can_enter_shortlist_after_fallbacks():
    archived = [cand(1, 0, 0, archived=True, reason="manual")]
    fallback = [cand(2, 4, 0), cand(3, 3, 0), cand(4, 2, 0), cand(5, 1, 0)]
    selected = select_shortlist(archived, fallback, 5)
    ids = {c.message_id for c in selected}
    assert ids == {1, 2, 3, 4, 5}
    assert selected[-1].message_id == 1  # 0 reaction in fondo all'ordine
