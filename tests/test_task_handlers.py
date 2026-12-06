"""Offline tests for the multi-task private-chat flow (SCRUM-47).

A private message with no open thread opens one; a follow-up is routed to a
thread by keyword or by replying to one of its messages, and every reply inside
a thread carries the ``[TaskN] `` prefix. Ambiguous follow-ups are answered with
an inline ask-back keyboard instead of a guess. Every scenario uses a recording
bot, a fake chat assistant and the real in-memory :class:`TaskManager`, so
nothing reaches Telegram, an AI client or the network.
"""

from __future__ import annotations

import asyncio
import inspect
import itertools
from datetime import datetime, timezone
from types import SimpleNamespace
from typing import Any

from telegram import (
    CallbackQuery,
    Chat,
    InlineKeyboardMarkup,
    Message,
    Update,
    User,
)

from src import bot_handlers
from src.config import Database
from src.task_manager import TaskManager

USER = 500
BOT_ID = 999
NOW = datetime(2026, 12, 6, 7, 0, tzinfo=timezone.utc)

#: Opening prompt; its words ("lab", "report") are the routing keywords.
FIRST_PROMPT = "Draft the lab report on titrations"

#: Zero-overlap prompts, each with private words, so a follow-up never matches
#: an earlier thread and the handler has to ask which task is meant.
UNRELATED = (
    "Quarterly quokka",
    "Bramble xylophone",
    "Nimbus zeppelin",
    "Vortex quasar",
)

_message_ids = itertools.count(1)


# ---------------------------------------------------------------------------
# Doubles
# ---------------------------------------------------------------------------


class FakeBot:
    """Recorder standing in for ``context.bot`` and ``query.bot``."""

    def __init__(self) -> None:
        self.id = BOT_ID
        self.sent: list[dict[str, Any]] = []
        self.edits: list[dict[str, Any]] = []
        self.deleted: list[dict[str, Any]] = []
        self.actions: list[dict[str, Any]] = []
        self.answers: list[dict[str, Any]] = []
        self._next_id = 100

    async def send_message(self, **kwargs: Any) -> SimpleNamespace:
        self.sent.append(kwargs)
        self._next_id += 1
        return SimpleNamespace(message_id=self._next_id)

    async def edit_message_text(self, **kwargs: Any) -> SimpleNamespace:
        self.edits.append(kwargs)
        return SimpleNamespace(message_id=kwargs.get("message_id"))

    async def delete_message(self, **kwargs: Any) -> bool:
        self.deleted.append(kwargs)
        return True

    async def send_chat_action(self, **kwargs: Any) -> bool:
        self.actions.append(kwargs)
        return True

    async def answer_callback_query(self, **kwargs: Any) -> bool:
        self.answers.append(kwargs)
        return True

    @property
    def texts(self) -> list[str]:
        """Every text delivered as a new message."""

        return [str(call.get("text", "")) for call in self.sent]

    @property
    def delivered(self) -> list[str]:
        """Every text the user sees, sent or edited into place."""

        return self.texts + [str(call.get("text", "")) for call in self.edits]

    @property
    def inline_keyboards(self) -> list[InlineKeyboardMarkup]:
        """Every inline keyboard sent, in order."""

        return [
            markup
            for markup in (call.get("reply_markup") for call in self.sent)
            if isinstance(markup, InlineKeyboardMarkup)
        ]


class FakeChat:
    """Stand-in for :class:`~src.chat_assistant.ChatAssistant`."""

    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []

    def answer(
        self,
        user_id: int,
        question: str,
        *,
        attachment_text: str = "",
        history: list[dict[str, str]] | None = None,
    ) -> dict[str, Any]:
        """Record the turn (and the history passed with it) and answer."""

        self.calls.append(
            {
                "user_id": user_id,
                "question": question,
                "attachment_text": attachment_text,
                "history": list(history or []),
            }
        )
        return {
            "ok": True,
            "reply": f"Answer to: {question}",
            "used_ai": True,
            "sources": [],
        }


class _Ingestor:
    """Accept and discard private messages; the archive is out of scope here."""

    async def ingest_telegram_message(
        self, payload: dict[str, Any], require_authorization: bool = True
    ) -> None:
        return None


class FakeTaskServices:
    """Real :class:`TaskManager`, fake chat, and the handler's service hooks."""

    def __init__(self, **settings_overrides: Any) -> None:
        values: dict[str, Any] = {
            "telegram_bot_token": "123456:TEST-token",
            "bot_username": "testbot",
            "default_timezone": "UTC",
            "secretary_mode": False,
            "secretary_language": "auto",
            "thinking_indicator": False,
            "chat_free_text": True,
            "chat_context_messages": 12,
            "chat_doc_text_limit": 6000,
            "ai_timeout_seconds": 45,
            "ai_daily_quota_per_user": 60,
            "rayu_api_key": "",
            "task_manager_enabled": True,
            "task_max_open": 5,
        }
        values.update(settings_overrides)
        self.settings = SimpleNamespace(**values)
        self.tasks = TaskManager(self.settings.task_max_open)
        self.chat = FakeChat()
        self.db = Database(":memory:")
        self.ingestor = _Ingestor()
        self.assistant = None
        self.digest = None
        self.search = None
        self.cache = None
        self.access = None
        self.usage = None
        self.lock = asyncio.Lock()
        #: Slow-chat hook: ``call`` sleeps this long before running the fn.
        self.delay = 0.0

    async def call(
        self, fn: Any, *args: Any, user_id: int | None = None, **kwargs: Any
    ) -> Any:
        """Run ``fn`` after an optional delay, awaiting it when needed."""

        if self.delay:
            await asyncio.sleep(self.delay)
        result = fn(*args, **kwargs)
        if inspect.isawaitable(result):
            result = await result
        return result

    async def call_net(self, fn: Any, *args: Any, **kwargs: Any) -> Any:
        """The network entry point degrades to :meth:`call` in this suite."""

        return await self.call(fn, *args, **kwargs)


class HandlerRecorder:
    """Minimal recorder implementing the Application handler API."""

    def __init__(self, services: Any = None) -> None:
        self.handlers: list[Any] = []
        self.error_handlers: list[Any] = []
        self.bot_data: dict[str, Any] = (
            {"services": services} if services is not None else {}
        )
        self.job_queue = None

    def add_handler(self, handler: Any) -> None:
        self.handlers.append(handler)

    def add_error_handler(self, handler: Any) -> None:
        self.error_handlers.append(handler)


# ---------------------------------------------------------------------------
# Update builders
# ---------------------------------------------------------------------------


def make_message(text: str, *, message_id: int | None = None) -> Message:
    """Return a private-chat message whose chat id is the sender's id."""

    return Message(
        message_id=message_id if message_id is not None else next(_message_ids),
        date=NOW,
        chat=Chat(id=USER, type="private"),
        from_user=User(id=USER, first_name="Student", is_bot=False),
        text=text,
    )


def make_update(text: str = "", *, message_id: int | None = None) -> Update:
    """Return an update carrying a private text message."""

    return Update(update_id=next(_message_ids), message=make_message(text, message_id=message_id))


def make_context(services: Any, bot: FakeBot | None = None) -> SimpleNamespace:
    """Return a handler context backed by ``services`` and a recording bot."""

    return SimpleNamespace(
        bot=bot if bot is not None else FakeBot(),
        bot_data={"services": services},
        args=[],
        error=None,
    )


def attach_callback(services: Any) -> Any:
    """Return the task-attach callback registered on ``^task:attach:-?\\d+$``.

    Reading it from :func:`register_handlers` keeps the test independent of the
    function's name while still driving the real handler.
    """

    app = HandlerRecorder(services)
    bot_handlers.register_handlers(app)
    for handler in app.handlers:
        pattern = getattr(handler, "pattern", None)
        if (
            isinstance(handler, bot_handlers.CallbackQueryHandler)
            and getattr(pattern, "pattern", None) == bot_handlers._TASK_ATTACH_PATTERN
        ):
            return handler.callback
    for name in ("on_task_attach", "on_task_choice", "_run_task_attach"):
        fallback = getattr(bot_handlers, name, None)
        if callable(fallback):
            return fallback
    raise AssertionError(
        "no callback is registered for the task:attach pattern in register_handlers"
    )


async def press_attach(
    services: Any, context: SimpleNamespace, bot: FakeBot, task_id: int
) -> None:
    """Drive the real attach callback for ``task:attach:<task_id>``."""

    callback = attach_callback(services)
    query = CallbackQuery(
        id=f"cb-{task_id}",
        from_user=User(id=USER, first_name="Student", is_bot=False),
        chat_instance="chat-instance",
        message=make_message("", message_id=900 + task_id),
        data=f"task:attach:{task_id}",
    )
    update = Update(update_id=900 + task_id, callback_query=query)
    # ``query.answer`` is a shortcut that needs the bot on the query itself.
    query.set_bot(bot)
    update.set_bot(bot)
    await callback(update, context)


async def say(services: FakeTaskServices, context: SimpleNamespace, text: str) -> None:
    """Drive the real private-message handler with ``text``."""

    await bot_handlers.on_private_message(make_update(text), context)


def task_texts(bot: FakeBot) -> list[str]:
    """Return every delivered text that carries a task prefix."""

    return [text for text in bot.delivered if text.startswith("[Task")]


# ---------------------------------------------------------------------------
# Scenarios
# ---------------------------------------------------------------------------


def test_first_prompt_opens_task1_and_prefixes_the_reply() -> None:
    """A first private prompt opens Task1 and the answer carries its prefix."""

    services = FakeTaskServices()
    bot = FakeBot()
    context = make_context(services, bot)

    async def scenario() -> list[Any]:
        await say(services, context, FIRST_PROMPT)
        return await services.tasks.list_open(USER)

    open_tasks = asyncio.run(scenario())

    assert len(open_tasks) == 1
    assert open_tasks[0].label == "Task1"
    assert len(task_texts(bot)) == 1
    assert task_texts(bot)[0].startswith("[Task1] ")


def test_keyword_follow_up_stays_in_task1_without_buttons() -> None:
    """A follow-up sharing a topic word is answered inside Task1, no ask-back."""

    services = FakeTaskServices()
    bot = FakeBot()
    context = make_context(services, bot)

    async def scenario() -> None:
        await say(services, context, FIRST_PROMPT)
        # Not a question word and no ``?``: those route to search before tasks.
        await say(services, context, "the lab report needs a results table")

    asyncio.run(scenario())

    assert bot.inline_keyboards == []
    assert task_texts(bot)[-1].startswith("[Task1] ")
    history = services.chat.calls[-1]["history"]
    assert any(
        turn["role"] == "user" and turn["content"] == FIRST_PROMPT for turn in history
    )
    assert any(
        turn["role"] == "assistant" and turn["content"] == f"Answer to: {FIRST_PROMPT}"
        for turn in history
    )


def test_ambiguous_follow_up_asks_which_task_with_buttons() -> None:
    """Zero keyword overlap asks back with ``✚ New task`` then one per task."""

    services = FakeTaskServices()
    bot = FakeBot()
    context = make_context(services, bot)

    async def scenario() -> tuple[int, int]:
        await say(services, context, FIRST_PROMPT)
        await say(services, context, "Quarterly quokka")
        await press_attach(services, context, bot, 0)  # a second open thread
        before = len(services.chat.calls)
        await say(services, context, "Bramble xylophone")
        return before, len(services.chat.calls)

    calls_before, calls_after = asyncio.run(scenario())

    assert calls_after == calls_before, "an ambiguous prompt must not reach the model"
    assert bot.inline_keyboards, "the handler must ask which task is meant"
    buttons = [button for row in bot.inline_keyboards[-1].inline_keyboard for button in row]
    assert buttons[0].text == "✚ New task"
    assert buttons[0].callback_data == "task:attach:0"
    offered = {button.callback_data for button in buttons[1:]}
    assert {"task:attach:1", "task:attach:2"} <= offered
    labels = " ".join(button.text for button in buttons[1:])
    assert "Task1" in labels and "Task2" in labels
    assert "which task" in " ".join(bot.texts).lower()


def test_attach_callback_answers_the_stashed_prompt_in_the_chosen_task() -> None:
    """``task:attach:<id>`` acknowledges once and answers as ``[Task1] ``."""

    services = FakeTaskServices()
    bot = FakeBot()
    context = make_context(services, bot)

    async def scenario() -> None:
        await say(services, context, FIRST_PROMPT)
        await say(services, context, "Quarterly quokka")
        await press_attach(services, context, bot, 1)

    asyncio.run(scenario())

    assert len(bot.answers) == 1
    assert task_texts(bot)[-1].startswith("[Task1] ")
    assert any("Quarterly quokka" in text for text in task_texts(bot))


def test_attach_callback_zero_opens_a_new_task() -> None:
    """``task:attach:0`` opens Task2 for the prompt that had no thread."""

    services = FakeTaskServices()
    bot = FakeBot()
    context = make_context(services, bot)

    async def scenario() -> list[Any]:
        await say(services, context, FIRST_PROMPT)
        await say(services, context, "Quarterly quokka")
        await press_attach(services, context, bot, 0)
        return await services.tasks.list_open(USER)

    open_tasks = asyncio.run(scenario())

    assert task_texts(bot)[-1].startswith("[Task2] ")
    assert {task.label for task in open_tasks} == {"Task1", "Task2"}


def test_done_closes_the_task_and_confirms() -> None:
    """``done Task1`` confirms the close and leaves no open task."""

    services = FakeTaskServices()
    bot = FakeBot()
    context = make_context(services, bot)

    async def scenario() -> list[Any]:
        await say(services, context, FIRST_PROMPT)
        await say(services, context, "done Task1")
        return await services.tasks.list_open(USER)

    open_tasks = asyncio.run(scenario())

    assert open_tasks == []
    assert any("task1" in text.lower() for text in bot.delivered)


def test_sixth_task_is_refused_and_the_five_remain_open() -> None:
    """At the five-task cap a new thread is refused, naming all five labels."""

    services = FakeTaskServices()
    bot = FakeBot()
    context = make_context(services, bot)

    async def open_five() -> None:
        await say(services, context, FIRST_PROMPT)
        for prompt in UNRELATED:
            await say(services, context, prompt)
            if not bot.inline_keyboards:
                continue
            buttons = [
                button
                for row in bot.inline_keyboards[-1].inline_keyboard
                for button in row
            ]
            if any(button.callback_data == "task:attach:0" for button in buttons):
                await press_attach(services, context, bot, 0)

    async def scenario() -> list[Any]:
        await open_five()
        await say(services, context, "Gizmo kakapo")  # would be the sixth thread
        if bot.inline_keyboards:
            buttons = [
                button
                for row in bot.inline_keyboards[-1].inline_keyboard
                for button in row
            ]
            if any(button.callback_data == "task:attach:0" for button in buttons):
                await press_attach(services, context, bot, 0)
        return await services.tasks.list_open(USER)

    open_tasks = asyncio.run(scenario())

    assert len(open_tasks) == 5
    refusal = " ".join(bot.delivered)
    for label in ("Task1", "Task2", "Task3", "Task4", "Task5"):
        assert label in refusal


def test_concurrent_messages_both_get_prefixed_answers() -> None:
    """Two gathered messages for one user both get a task reply, never raising."""

    services = FakeTaskServices()
    services.delay = 0.05
    bot = FakeBot()
    context = make_context(services, bot)

    async def scenario() -> None:
        await asyncio.gather(
            say(services, context, FIRST_PROMPT),
            say(services, context, FIRST_PROMPT),
        )

    asyncio.run(scenario())

    replies = task_texts(bot)
    assert len(replies) == 2, f"expected two task replies, got {bot.delivered!r}"
    assert all(reply.startswith("[Task") for reply in replies)


def test_disabled_task_manager_opens_nothing_and_sends_no_prefix() -> None:
    """``TASK_MANAGER_ENABLED=false`` keeps the old free-form path."""

    services = FakeTaskServices(task_manager_enabled=False)
    bot = FakeBot()
    context = make_context(services, bot)

    async def scenario() -> list[Any]:
        await say(services, context, FIRST_PROMPT)
        return await services.tasks.list_open(USER)

    open_tasks = asyncio.run(scenario())

    assert open_tasks == []
    assert not any(text.startswith("[Task") for text in bot.delivered)
