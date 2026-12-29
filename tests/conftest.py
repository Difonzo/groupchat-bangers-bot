"""Fixture e gateway Telegram finto, interamente sintetico (nessuna rete)."""

from __future__ import annotations

import itertools
from collections import defaultdict, deque
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta, timezone

import pytest

from awards_bot.app_core import BotRuntime
from awards_bot.config import Settings, load_settings
from awards_bot.db import Database
from awards_bot.models import (
    ForwardResult,
    GatewayError,
    PollSnapshot,
    SentPoll,
)

UTC = timezone.utc


class Clock:
    def __init__(self, now: datetime | None = None) -> None:
        self.now = now or datetime(2026, 11, 15, 12, 0, tzinfo=UTC)

    def __call__(self) -> datetime:
        return self.now

    def advance(self, **kwargs) -> datetime:
        self.now = self.now + timedelta(**kwargs)
        return self.now


@dataclass
class SentMessage:
    chat_id: int
    message_id: int
    text: str
    thread_id: int | None
    parse_mode: str | None


@dataclass
class ForwardRecord:
    channel_id: int
    from_chat_id: int
    original_message_id: int
    channel_message_id: int
    original_date: datetime | None


@dataclass
class FakePoll:
    poll_id: str
    message_id: int
    chat_id: int
    question: str
    options: list[str]
    counts: list[int] = field(default_factory=list)
    total_voters: int = 0
    is_closed: bool = False
    stop_calls: int = 0
    buttons: object | None = None


class FakeGateway:
    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self.group_id = settings.source_group_id
        self.channel_id = settings.private_channel_id
        self._msg_counter: dict[int, int] = defaultdict(int)
        self.messages: list[SentMessage] = []
        self.forwards: list[ForwardRecord] = []
        self.poll_posts: list[tuple[int, int, str, str]] = []
        self.polls: dict[str, FakePoll] = {}
        self._poll_by_message: dict[tuple[int, int], FakePoll] = {}
        self._poll_counter = itertools.count(1)
        self.original_dates: dict[tuple[int, int], datetime] = {}
        self.previews: dict[tuple[int, int], str] = {}
        self.failures: dict[tuple, deque[GatewayError]] = defaultdict(deque)
        self.calls: list[tuple] = []
        self.deleted: list[tuple[int, int]] = []

    # ------------------------------------------------------------- test helpers
    def fail_next(self, op: str, key, error: GatewayError) -> None:
        self.failures[(op, key)].append(error)

    def _maybe_fail(self, op: str, key) -> None:
        queue = self.failures.get((op, key))
        if queue:
            raise queue.popleft()

    def next_message_id(self, chat_id: int) -> int:
        self._msg_counter[chat_id] += 1
        return 1000 + self._msg_counter[chat_id]

    def sent_to(self, chat_id: int) -> list[SentMessage]:
        return [m for m in self.messages if m.chat_id == chat_id]

    def channel_texts(self) -> list[str]:
        return [m.text for m in self.messages if m.chat_id == self.channel_id]

    def forwarded_ids(self) -> list[int]:
        return [
            f.original_message_id
            for f in self.forwards
            if f.channel_id == self.channel_id
        ]

    def set_poll_counts(self, poll_id: str, counts: list[int], *, closed: bool = False) -> None:
        poll = self.polls[poll_id]
        poll.counts = list(counts)
        poll.total_voters = sum(counts)
        if closed:
            poll.is_closed = True

    # ---------------------------------------------------------------- protocol
    async def send_message(
        self,
        chat_id: int,
        text: str,
        *,
        message_thread_id: int | None = None,
        parse_mode: str | None = None,
    ) -> int:
        self.calls.append(("send_message", chat_id))
        self._maybe_fail("send_message", chat_id)
        message_id = self.next_message_id(chat_id)
        self.messages.append(
            SentMessage(chat_id, message_id, text, message_thread_id, parse_mode)
        )
        return message_id

    async def forward_message(
        self, channel_id: int, from_chat_id: int, message_id: int
    ) -> ForwardResult:
        self.calls.append(("forward_message", message_id))
        self._maybe_fail("forward", message_id)
        channel_message_id = self.next_message_id(channel_id)
        original_date = self.original_dates.get((from_chat_id, message_id))
        self.forwards.append(
            ForwardRecord(
                channel_id,
                from_chat_id,
                message_id,
                channel_message_id,
                original_date,
            )
        )
        return ForwardResult(
            channel_message_id=channel_message_id,
            original_date_utc=original_date,
            preview=self.previews.get((from_chat_id, message_id)),
        )

    async def send_poll(
        self,
        chat_id: int,
        question: str,
        options,
        *,
        message_thread_id: int | None = None,
        buttons: object | None = None,
    ) -> SentPoll:
        self.calls.append(("send_poll", chat_id))
        self._maybe_fail("send_poll", chat_id)
        number = next(self._poll_counter)
        poll_id = f"poll{number}"
        message_id = self.next_message_id(chat_id)
        poll = FakePoll(
            poll_id=poll_id,
            message_id=message_id,
            chat_id=chat_id,
            question=question,
            options=list(options),
            counts=[0] * len(list(options)),
            buttons=buttons,
        )
        self.polls[poll_id] = poll
        self._poll_by_message[(chat_id, message_id)] = poll
        self.poll_posts.append((chat_id, message_id, poll_id, question))
        return SentPoll(poll_id=poll_id, message_id=message_id)

    async def stop_poll(self, chat_id: int, message_id: int) -> PollSnapshot:
        self.calls.append(("stop_poll", message_id))
        poll = self._poll_by_message.get((chat_id, message_id))
        if poll is None:
            raise GatewayError("bad_request", retryable=False)
        self._maybe_fail("stop_poll", poll.poll_id)
        poll.stop_calls += 1
        poll.is_closed = True
        return PollSnapshot(
            poll_id=poll.poll_id,
            option_counts=tuple(poll.counts),
            total_voters=poll.total_voters or sum(poll.counts),
            is_closed=True,
        )

    async def delete_message(self, chat_id: int, message_id: int) -> None:
        self.calls.append(("delete_message", chat_id, message_id))
        self._maybe_fail("delete", message_id)
        self.deleted.append((chat_id, message_id))
        self.messages = [
            m
            for m in self.messages
            if not (m.chat_id == chat_id and m.message_id == message_id)
        ]
        self.poll_posts = [
            p
            for p in self.poll_posts
            if not (p[0] == chat_id and p[1] == message_id)
        ]



@pytest.fixture
def base_env(tmp_path):
    return {
        "TELEGRAM_BOT_TOKEN": "SYNTHETIC_TEST_TOKEN_NOT_REAL",
        "SOURCE_GROUP_ID": "-1001111111111",
        "PRIVATE_CHANNEL_ID": "-1002222222222",
        "TIMEZONE": "Europe/Rome",
        "DATABASE_PATH": str(tmp_path / "test.sqlite3"),
        "AUTO_FORWARD_REACTIONS": "5",
        "BANGER_VOTE_HOURS": "24",
        "BANGER_APPROVAL_VOTES": "5",
        "BANGER_REJECTION_VOTES": "5",
        "MONTHLY_SHORTLIST_SIZE": "10",
        "CONTEXT_MESSAGES_BEFORE": "3",
        "CONTEXT_MESSAGES_AFTER": "3",
        "CONTEXT_WINDOW_MINUTES": "5",
        "MAX_REPLY_CHAIN_DEPTH": "10",
        "MONTHLY_VOTE_DURATION_HOURS": "24",
        "TOURNAMENT_ROUND_HOURS": "24",
        "TIEBREAK_VOTE_HOURS": "12",
        "MANUAL_POLL_MIN_MINUTES": "1",
        "MANUAL_POLL_MAX_DAYS": "365",
        "METADATA_RETENTION_MONTHS": "13",
        "ADMIN_USER_IDS": "9001,9002",
    }


@pytest.fixture
def settings(base_env) -> Settings:
    return load_settings(base_env)


@pytest.fixture
def clock() -> Clock:
    return Clock()


@pytest.fixture
def gateway(settings) -> FakeGateway:
    return FakeGateway(settings)


@pytest.fixture
def db() -> Database:
    database = Database(":memory:")
    yield database
    database.close()


@pytest.fixture
def runtime(settings, db, gateway, clock) -> BotRuntime:
    return BotRuntime(settings, db, gateway, clock)


DASH_FRAGMENT = "-" * 16


def dash_lines(texts):
    return [t for t in texts if DASH_FRAGMENT in t]


def make_event(
    *,
    update_id: int,
    chat_id: int,
    message_id: int,
    date: datetime | None = None,
    topic_id: int | None = None,
    reply_to: int | None = None,
    user_id: int | None = 501,
    is_bot: bool = False,
    command_text: str | None = None,
    reply_target_date: datetime | None = None,
    reply_target_topic: int | None = None,
    reply_target_reply_to: int | None = None,
):
    from awards_bot.models import MessageEvent

    return MessageEvent(
        update_id=update_id,
        chat_id=chat_id,
        message_id=message_id,
        date_utc=date,
        topic_id=topic_id,
        reply_to_message_id=reply_to,
        user_id=user_id,
        is_bot=is_bot,
        command_text=command_text,
        reply_target_date_utc=reply_target_date,
        reply_target_topic_id=reply_target_topic,
        reply_target_reply_to_id=reply_target_reply_to,
    )


def replace_settings(settings: Settings, **kwargs) -> Settings:
    return replace(settings, **kwargs)
