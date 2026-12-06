"""Offline tests for AI answers to addressed group questions (SCRUM-47).

A group question addressed to the bot must be answered by the model from that
one authorized group's stored messages, with source links beneath. The group
path is deliberately separate from the private one, so these tests check both
that the group answer works and that the privacy boundary holds: a second
group's messages and a user's private archive never enter the model context.

Everything is offline: the AI client is a recording fake, Telegram objects are
built in memory, storage is ``Database(":memory:")`` and every scenario runs
through :func:`asyncio.run`.
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from typing import Any

from telegram import Chat, Message, Update, User

from src import bot_handlers
from src.bot_services import build_services
from src.chat_assistant import ChatAssistant
from src.config import Database, Settings
from src.models import Message as StoredMessage

BOT_ID = 999
BOT_USERNAME = "testbot"
ADMIN_ID = 1
STUDENT_ID = 500
CHAT_ID = -1001234567890
OTHER_CHAT_ID = -1009876543210

#: Text only the answered group is allowed to contribute.
GROUP_SECRET = "GROUP-ALPHA lab report deadline is Friday at noon"
#: Text from a second authorized group that must never leak.
OTHER_GROUP_SECRET = "GROUP-BETA secret exam answer key is in the vault"
#: Text from the asker's private archive that must never leave private chat.
PRIVATE_SECRET = "PRIVATE-DIARY my therapy appointment is on Monday"


# ---------------------------------------------------------------------------
# Doubles
# ---------------------------------------------------------------------------


class FakeClient:
    """Recording chat client that answers or raises on demand."""

    def __init__(
        self, reply: str = "The lab report is due Friday at noon.", *, error: Any = None
    ) -> None:
        self.reply = reply
        self.error = error
        self.messages: list[list[dict[str, str]]] = []

    def chat(
        self, messages: list[dict[str, str]], *, max_tokens: int | None = None
    ) -> str:
        """Record the conversation and answer (or raise ``error``)."""

        self.messages.append(messages)
        if self.error is not None:
            raise self.error
        return self.reply


class FakeBot:
    """Recorder standing in for ``context.bot``."""

    def __init__(self) -> None:
        self.id = BOT_ID
        self.sent: list[dict[str, Any]] = []
        self.edits: list[dict[str, Any]] = []
        self.actions: list[dict[str, Any]] = []
        self._next_id = 100

    async def send_message(self, **kwargs: Any) -> SimpleNamespace:
        self.sent.append(kwargs)
        self._next_id += 1
        return SimpleNamespace(message_id=self._next_id)

    async def edit_message_text(self, **kwargs: Any) -> SimpleNamespace:
        self.edits.append(kwargs)
        return SimpleNamespace(message_id=kwargs.get("message_id"))

    async def send_chat_action(self, **kwargs: Any) -> bool:
        self.actions.append(kwargs)
        return True

    @property
    def texts(self) -> list[str]:
        return [str(call.get("text", "")) for call in self.sent]

    @property
    def edited_texts(self) -> list[str]:
        return [str(call.get("text", "")) for call in self.edits]


class SpyChat:
    """Record ``answer_group`` calls and forward them to a real assistant."""

    def __init__(self, real: ChatAssistant) -> None:
        self.real = real
        self.calls: list[dict[str, Any]] = []

    def answer_group(
        self, chat_id: int, question: str, *, requester_id: int
    ) -> dict[str, Any]:
        """Record the call, then answer through the real group path."""

        self.calls.append(
            {"chat_id": chat_id, "question": question, "requester_id": requester_id}
        )
        return self.real.answer_group(chat_id, question, requester_id=requester_id)


class EmptyChat:
    """Stand-in for a group path that found nothing to say."""

    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []

    def answer_group(
        self, chat_id: int, question: str, *, requester_id: int
    ) -> dict[str, Any]:
        """Return the empty-answer shape the real path uses."""

        self.calls.append(
            {"chat_id": chat_id, "question": question, "requester_id": requester_id}
        )
        return {"ok": False, "reply": "", "used_ai": False, "sources": []}


# ---------------------------------------------------------------------------
# Factories
# ---------------------------------------------------------------------------


def make_settings(**overrides: Any) -> Settings:
    """Return deterministic settings with one admin and no Rayu key."""

    values: dict[str, Any] = {
        "telegram_bot_token": "123456:TEST-token",
        "admin_user_ids": (ADMIN_ID,),
        "bot_username": BOT_USERNAME,
        "default_timezone": "UTC",
        "chat_context_messages": 12,
        "cache_ttl_seconds": 60,
        # Keep the placeholder out of the way: answers land immediately.
        "thinking_indicator": False,
    }
    values.update(overrides)
    return Settings(**values)  # type: ignore[arg-type]


def make_user(user_id: int = STUDENT_ID) -> User:
    """Return a Telegram user shaped like a group member."""

    return User(id=user_id, first_name="Student", is_bot=False, username="student")


def make_message(
    text: str,
    *,
    chat_id: int = CHAT_ID,
    message_id: int = 1,
    chat_type: str = "supergroup",
    user: User | None = None,
) -> Message:
    """Return a Telegram message shaped like a real group update."""

    return Message(
        message_id=message_id,
        date=datetime.now(timezone.utc),
        chat=Chat(id=chat_id, type=chat_type, title="CS101"),
        from_user=user or make_user(),
        text=text,
    )


def make_update(message: Message) -> Update:
    """Return an update carrying ``message``."""

    return Update(update_id=1, message=message)


def make_context(services: Any, bot: FakeBot | None = None) -> SimpleNamespace:
    """Return a handler context backed by ``services`` and a recording bot."""

    return SimpleNamespace(
        bot=bot or FakeBot(),
        bot_data={"services": services},
        args=[],
        error=None,
    )


def sent_text(context: SimpleNamespace) -> str:
    """Concatenate every text sent or edited through the recording bot."""

    texts = [str(call.get("text", "")) for call in context.bot.sent]
    texts.extend(str(call.get("text", "")) for call in context.bot.edits)
    return "".join(texts)


def authorize(services: Any, chat_id: int, title: str = "CS101") -> None:
    """Register ``chat_id`` and grant admin consent."""

    added = services.groups.on_bot_added(chat_id, title, ADMIN_ID)
    assert added["status"] == "consent_required"
    assert services.groups.on_authorize(chat_id, ADMIN_ID)["ok"] is True


def store(services: Any, chat_id: int, message_id: int, text: str) -> None:
    """Store one archived message directly, bypassing Telegram."""

    services.db.add_message(
        StoredMessage(
            chat_id=chat_id,
            message_id=message_id,
            text=text,
            date=datetime.now(timezone.utc).isoformat(timespec="seconds"),
            user_id=STUDENT_ID,
        )
    )


def build(**overrides: Any) -> Any:
    """Return services on an in-memory database plus the settings used."""

    settings = make_settings(**overrides)
    database = Database(":memory:")
    services = build_services(settings, db=database)
    return services


def ask(services: Any, text: str = f"@{BOT_USERNAME} when is the lab report due?") -> str:
    """Send ``text`` to ``on_group_text`` and return everything sent back."""

    context = make_context(services)
    asyncio.run(
        bot_handlers.on_group_text(make_update(make_message(text, message_id=2)), context)
    )
    return sent_text(context)


# ---------------------------------------------------------------------------
# 1. An addressed question reaches the group answer
# ---------------------------------------------------------------------------


def test_addressed_question_reaches_answer_group_with_a_source_link() -> None:
    """An authorized mention is answered by the AI and cites its sources."""

    services = build()
    try:
        authorize(services, CHAT_ID)
        store(services, CHAT_ID, 1, GROUP_SECRET)
        client = FakeClient("The lab report is due Friday at noon.")
        spy = SpyChat(ChatAssistant(services.db, services.settings, client))
        services.chat = spy

        text = ask(services)
    finally:
        services.db.close()

    assert [call["chat_id"] for call in spy.calls] == [CHAT_ID]
    assert spy.calls[0]["requester_id"] == STUDENT_ID
    assert "due Friday at noon" in text
    assert "https://t.me/" in text
    assert "<a href=" in text


def test_source_links_are_capped_at_three() -> None:
    """At most three source links are shown under one group answer."""

    services = build()
    try:
        authorize(services, CHAT_ID)
        for index in range(1, 7):
            store(services, CHAT_ID, index, f"lab report deadline note {index}")
        services.chat = ChatAssistant(
            services.db, services.settings, FakeClient("See the notes.")
        )

        text = ask(services)
    finally:
        services.db.close()

    assert text.count("https://t.me/") == 3
    assert "Sources:" in text


# ---------------------------------------------------------------------------
# 2. The model context is scoped to the one answered group
# ---------------------------------------------------------------------------


def test_ai_context_holds_only_the_answered_groups_messages() -> None:
    """A second group and the asker's private archive never reach the model."""

    services = build()
    try:
        authorize(services, CHAT_ID, "CS101")
        authorize(services, OTHER_CHAT_ID, "CS102")
        store(services, CHAT_ID, 1, GROUP_SECRET)
        store(services, OTHER_CHAT_ID, 1, OTHER_GROUP_SECRET)
        store(services, STUDENT_ID, 1, PRIVATE_SECRET)
        client = FakeClient("Friday at noon.")
        services.chat = ChatAssistant(services.db, services.settings, client)

        ask(services)
    finally:
        services.db.close()

    assert len(client.messages) == 1
    context = "\n".join(turn["content"] for turn in client.messages[0])
    assert GROUP_SECRET in context
    assert OTHER_GROUP_SECRET not in context
    assert PRIVATE_SECRET not in context
    # The system framing names a course group, not a private archive.
    assert "course group" in client.messages[0][0]["content"]


def test_private_tasks_never_enter_a_group_answer() -> None:
    """The asker's open tasks are private context and stay out of a group."""

    services = build()
    try:
        authorize(services, CHAT_ID)
        store(services, CHAT_ID, 1, GROUP_SECRET)
        services.db.add_assignment(
            "PRIVATE-TASK buy anniversary gift",
            (datetime.now(timezone.utc) + timedelta(days=1)).isoformat(
                timespec="seconds"
            ),
            owner_user_id=STUDENT_ID,
            status="open",
        )
        client = FakeClient("Friday noon.")
        services.chat = ChatAssistant(services.db, services.settings, client)

        ask(services)
    finally:
        services.db.close()

    context = "\n".join(turn["content"] for turn in client.messages[0])
    assert "PRIVATE-TASK" not in context


# ---------------------------------------------------------------------------
# 3. Unauthorized groups are refused before any answer
# ---------------------------------------------------------------------------


def test_unauthorized_group_gets_the_refusal_and_no_ai_call() -> None:
    """A mention in an unauthorized group is refused, never answered."""

    services = build()
    try:
        client = FakeClient()
        services.chat = SpyChat(ChatAssistant(services.db, services.settings, client))

        text = ask(services)
    finally:
        services.db.close()

    assert "not authorized" in text.lower()
    assert services.chat.calls == []
    assert client.messages == []


# ---------------------------------------------------------------------------
# 4. Plain group chatter never calls the model
# ---------------------------------------------------------------------------


def test_plain_group_message_is_only_ingested() -> None:
    """An un-addressed message is stored and answered with nothing."""

    services = build()
    try:
        authorize(services, CHAT_ID)
        client = FakeClient()
        services.chat = SpyChat(ChatAssistant(services.db, services.settings, client))

        text = ask(services, "what is the lab report deadline?")

        stored = len(services.db.list_messages(CHAT_ID))
    finally:
        services.db.close()

    assert text == ""
    assert services.chat.calls == []
    assert client.messages == []
    assert stored == 1


# ---------------------------------------------------------------------------
# 5. No AI key: deterministic fallback from the group's own hits
# ---------------------------------------------------------------------------


def test_without_a_key_the_group_gets_its_own_deterministic_hits() -> None:
    """No gateway key falls back to the group's hits, links included."""

    services = build()
    try:
        authorize(services, CHAT_ID)
        store(services, CHAT_ID, 1, GROUP_SECRET)
        result = ChatAssistant(
            services.db, services.settings, None
        ).answer_group(CHAT_ID, "lab report deadline", requester_id=STUDENT_ID)
        text = ask(services)
    finally:
        services.db.close()

    assert result["used_ai"] is False
    assert result["ok"] is True
    assert "GROUP-ALPHA" in result["reply"]
    assert len(result["sources"]) == 1
    assert "Sources:" in text
    assert "https://t.me/" in text


def test_fallback_sources_stay_inside_the_answered_group() -> None:
    """The deterministic fallback never cites another group's messages."""

    services = build()
    try:
        authorize(services, CHAT_ID, "CS101")
        authorize(services, OTHER_CHAT_ID, "CS102")
        store(services, CHAT_ID, 1, GROUP_SECRET)
        store(services, OTHER_CHAT_ID, 1, OTHER_GROUP_SECRET)

        result = ChatAssistant(
            services.db, services.settings, None
        ).answer_group(CHAT_ID, "lab report deadline", requester_id=STUDENT_ID)
    finally:
        services.db.close()

    assert result["used_ai"] is False
    assert {source["chat_id"] for source in result["sources"]} == {CHAT_ID}
    assert OTHER_GROUP_SECRET not in result["reply"]


# ---------------------------------------------------------------------------
# 6. An empty group archive is a clean no-match, not a crash
# ---------------------------------------------------------------------------


def test_empty_group_archive_says_nothing_matched() -> None:
    """An empty answer from the group path is shown as the no-match notice.

    The addressed question itself is ingested before answering, so the group
    archive is never truly empty through the handler. This stubs the answer
    the group path returns for a group with nothing usable, and checks the
    handler publishes the shared ``NO_MATCHES`` text instead of a crash or an
    empty message.
    """

    services = build()
    try:
        authorize(services, CHAT_ID)
        services.chat = EmptyChat()

        text = ask(services)
    finally:
        services.db.close()

    assert bot_handlers.NO_MATCHES in text


def test_empty_group_archive_without_a_key_returns_no_reply() -> None:
    """A group with nothing stored yields an empty reply, never an exception."""

    services = build()
    try:
        result = ChatAssistant(
            services.db, services.settings, None
        ).answer_group(CHAT_ID, "lab report deadline", requester_id=STUDENT_ID)
    finally:
        services.db.close()

    assert result == {"ok": False, "reply": "", "used_ai": False, "sources": []}


def test_empty_group_archive_with_a_key_does_not_call_the_model() -> None:
    """With no stored message there is no grounding, so the model is skipped."""

    services = build()
    try:
        authorize(services, CHAT_ID)
        client = FakeClient()
        result = ChatAssistant(
            services.db, services.settings, client
        ).answer_group(CHAT_ID, "lab report deadline", requester_id=STUDENT_ID)
    finally:
        services.db.close()

    assert result == {"ok": False, "reply": "", "used_ai": False, "sources": []}
    assert client.messages == []


def test_group_answer_times_out_without_raising() -> None:
    """A slow gateway degrades to the timeout text and ``used_ai=False``."""

    services = build()
    try:
        authorize(services, CHAT_ID)
        store(services, CHAT_ID, 1, GROUP_SECRET)
        client = FakeClient(error=TimeoutError("slow"))
        result = ChatAssistant(
            services.db, services.settings, client
        ).answer_group(CHAT_ID, "lab report deadline", requester_id=STUDENT_ID)
    finally:
        services.db.close()

    assert result["used_ai"] is False
    assert result["ok"] is False
    assert "took too long" in result["reply"]


def test_group_answer_failure_falls_back_to_the_groups_own_hits() -> None:
    """A crashing model falls back to this group's hits, never another's."""

    services = build()
    try:
        authorize(services, CHAT_ID, "CS101")
        authorize(services, OTHER_CHAT_ID, "CS102")
        store(services, CHAT_ID, 1, GROUP_SECRET)
        store(services, OTHER_CHAT_ID, 1, OTHER_GROUP_SECRET)
        client = FakeClient(error=RuntimeError("gateway down"))
        result = ChatAssistant(
            services.db, services.settings, client
        ).answer_group(CHAT_ID, "lab report deadline", requester_id=STUDENT_ID)
    finally:
        services.db.close()

    assert result["used_ai"] is False
    assert "GROUP-ALPHA" in result["reply"]
    assert OTHER_GROUP_SECRET not in result["reply"]
    assert {source["chat_id"] for source in result["sources"]} == {CHAT_ID}


def test_malformed_sources_render_no_links_instead_of_crashing() -> None:
    """A non-list or non-mapping source payload is ignored, not fatal."""

    services = build()
    try:
        mixed = bot_handlers._group_answer_body(
            services,
            {
                "ok": True,
                "reply": "Done.",
                "used_ai": True,
                "sources": [None, "nope", {"chat_id": None}],
            },
            "q",
            STUDENT_ID,
            "en",
        )
        not_a_list = bot_handlers._group_answer_body(
            services,
            {"ok": True, "reply": "Done.", "used_ai": True, "sources": "oops"},
            "q",
            STUDENT_ID,
            "en",
        )
    finally:
        services.db.close()

    assert "https://t.me/" not in mixed
    assert not_a_list == "Done."


def test_hard_timeout_is_reported_as_a_timeout_not_a_no_match() -> None:
    """``call_net`` returning ``None`` must not read as an empty archive."""

    services = build()
    try:
        text = bot_handlers._group_answer_body(services, None, "q", STUDENT_ID, "en")
    finally:
        services.db.close()

    assert text == bot_handlers.TIMEOUT_REPLY
    assert bot_handlers.NO_MATCHES not in text


def test_group_question_with_an_exhausted_quota_is_refused_not_answered() -> None:
    """The per-user daily cap applies to a group answer via ``services.call``."""

    services = build(ai_daily_quota_per_user=1)
    try:
        authorize(services, CHAT_ID)
        store(services, CHAT_ID, 1, GROUP_SECRET)
        # Spend the single allowed call so the gate refuses before the model.
        services.usage.record(STUDENT_ID, STUDENT_ID, "test")
        client = FakeClient("Should never be produced.")
        services.chat = ChatAssistant(services.db, services.settings, client)

        text = ask(services)
    finally:
        services.db.close()

    assert client.messages == []
    assert "AI limit" in text
    assert "Should never be produced" not in text


# ---------------------------------------------------------------------------
# 7. The private path is unchanged and still excludes group messages
# ---------------------------------------------------------------------------


def test_private_answer_still_excludes_group_messages() -> None:
    """Private ``answer`` reads the private archive only, never a group."""

    services = build()
    try:
        authorize(services, CHAT_ID)
        store(services, STUDENT_ID, 1, PRIVATE_SECRET)
        store(services, CHAT_ID, 1, GROUP_SECRET)
        client = FakeClient("Monday it is.")
        assistant = ChatAssistant(services.db, services.settings, client)

        result = assistant.answer(STUDENT_ID, "when is my appointment")
    finally:
        services.db.close()

    context = "\n".join(turn["content"] for turn in client.messages[0])
    assert "PRIVATE-DIARY" in context
    assert GROUP_SECRET not in context
    assert result["used_ai"] is True
    assert {source["chat_id"] for source in result["sources"]} <= {STUDENT_ID}


def test_private_answer_keeps_its_own_usage_attribution() -> None:
    """A private answer is still metered against the user, not a group id."""

    services = build()
    try:
        store(services, STUDENT_ID, 1, PRIVATE_SECRET)
        client = FakeClient("Monday it is.")
        assistant = ChatAssistant(
            services.db, services.settings, client, usage=services.usage
        )

        assistant.answer(STUDENT_ID, "when is my appointment")
        day = datetime.now(timezone.utc).date().isoformat()
        private_events = services.usage.events(STUDENT_ID, day)
    finally:
        services.db.close()

    assert [event["group_id"] for event in private_events] == [STUDENT_ID]


def test_group_answer_meters_the_requester_with_the_group_id() -> None:
    """A group answer is charged to the asker and records the group it served."""

    services = build()
    try:
        authorize(services, CHAT_ID)
        store(services, CHAT_ID, 1, GROUP_SECRET)
        assistant = ChatAssistant(
            services.db,
            services.settings,
            FakeClient("Friday noon."),
            usage=services.usage,
        )

        assistant.answer_group(CHAT_ID, "lab report deadline", requester_id=STUDENT_ID)
        day = datetime.now(timezone.utc).date().isoformat()
        events = services.usage.events(STUDENT_ID, day)
    finally:
        services.db.close()

    assert len(events) == 1
    assert events[0]["kind"] == "free_chat"
    assert events[0]["group_id"] == CHAT_ID


# ---------------------------------------------------------------------------
# 7. A capability question is answered from constants, not from the archive
# ---------------------------------------------------------------------------


def test_group_capability_question_is_answered_without_the_model() -> None:
    """A capability question is answered from constants, never the model."""

    services = build()
    try:
        authorize(services, CHAT_ID)
        client = FakeClient("should never be used")
        services.chat = ChatAssistant(services.db, services.settings, client)

        text = ask(services, f"@{BOT_USERNAME} what can you do")
    finally:
        services.db.close()

    assert client.messages == []
    assert "document" in text
    assert "image" in text
    assert "https://t.me/" not in text


def test_group_capability_question_tolerates_a_leading_aside() -> None:
    """The live phrasing "Out of find file what can you do" is recognised."""

    services = build()
    try:
        authorize(services, CHAT_ID)
        client = FakeClient("should never be used")
        services.chat = ChatAssistant(services.db, services.settings, client)

        text = ask(services, f"@{BOT_USERNAME} Out of find file what can you do")
    finally:
        services.db.close()

    assert client.messages == []
    assert "document" in text


def test_group_capability_question_in_khmer_gets_khmer_reply() -> None:
    """A Khmer capability question gets the Khmer group reply."""

    services = build()
    try:
        authorize(services, CHAT_ID)
        services.chat = ChatAssistant(
            services.db, services.settings, FakeClient("unused")
        )

        text = ask(services, f"@{BOT_USERNAME} តើអ្នកអាចអានឯកសារបានទេ?")
    finally:
        services.db.close()

    assert "ឯកសារ" in text
    assert "រូបភាព" in text
    assert "documents" not in text


def test_group_ordinary_question_still_reaches_the_model() -> None:
    """A real question about the group is not mistaken for a capability one."""

    services = build()
    try:
        authorize(services, CHAT_ID)
        store(services, CHAT_ID, 1, GROUP_SECRET)
        client = FakeClient("The lab report is due Friday at noon.")
        services.chat = ChatAssistant(services.db, services.settings, client)

        text = ask(services, f"@{BOT_USERNAME} when is the lab report due?")
    finally:
        services.db.close()

    assert len(client.messages) == 1
    assert "due Friday at noon" in text


def test_capability_helper_rejects_ordinary_questions() -> None:
    """Positive and negative cases for the aside-tolerant helper."""

    check = bot_handlers._is_capability_question
    for text in (
        "can you read file and img",
        "what can you do",
        "Out of find file what can you do",
        "can u read photos",
        "តើអ្នកអាចអានឯកសារបានទេ?",
    ):
        assert check(text), text
    for text in (
        "where is the lab report?",
        "what is the deadline for the lab report",
        "can you remind me to submit the report tomorrow 5pm",
        "show me my schedule",
        "hi",
    ):
        assert not check(text), text
