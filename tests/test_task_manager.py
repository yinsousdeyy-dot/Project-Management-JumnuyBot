"""Offline tests for the per-user multi-task router (SCRUM-47).

Every scenario drives :class:`~src.task_manager.TaskManager` directly with
``asyncio.run``: no database, no Telegram, no network. The router is pure
bookkeeping, so these tests pin the routing rules (reply, keyword, ask back),
the per-user isolation and the "ids are never reused" promise the handlers
rely on.
"""

from __future__ import annotations

import asyncio

import pytest

from src.task_manager import (
    DEFAULT_MAX_OPEN,
    HISTORY_LIMIT,
    TOPIC_LIMIT,
    Task,
    TaskManager,
    tokenize,
)

USER = 500
OTHER = 501


def run(coro):
    """Run one coroutine to completion, as the handlers do per update."""

    return asyncio.run(coro)


# ---------------------------------------------------------------------------
# Opening, cap and closing
# ---------------------------------------------------------------------------


def test_open_task_builds_label_topic_and_keywords() -> None:
    manager = TaskManager()

    async def scenario() -> Task:
        task = await manager.open_task(USER, "Draft the lab report on titrations")
        assert task is not None
        return task

    task = run(scenario())

    assert task.id == 1
    assert task.label == "Task1"
    assert task.owner_id == USER
    assert task.topic == "Draft the lab report on titrations"
    assert "lab" in task.keywords and "report" in task.keywords
    assert task.history == [] and task.message_ids == set()


def test_topic_is_capped_at_sixty_characters() -> None:
    manager = TaskManager()

    async def scenario() -> Task:
        task = await manager.open_task(USER, "x" * 200)
        assert task is not None
        return task

    task = run(scenario())

    assert len(task.topic) <= TOPIC_LIMIT
    assert task.topic.endswith("...")


def test_cap_refuses_the_sixth_task() -> None:
    manager = TaskManager(max_open=5)

    async def scenario() -> list[Task | None]:
        return [await manager.open_task(USER, f"topic number {index}") for index in range(6)]

    opened = run(scenario())

    assert [task.id if task else None for task in opened] == [1, 2, 3, 4, 5, None]
    assert len(run(manager.list_open(USER))) == 5


def test_default_cap_is_five_and_close_frees_a_slot() -> None:
    manager = TaskManager()

    async def scenario() -> None:
        for index in range(DEFAULT_MAX_OPEN):
            assert await manager.open_task(USER, f"topic {index}") is not None
        assert await manager.open_task(USER, "one too many") is None
        assert await manager.close(USER, 3) is True
        reopened = await manager.open_task(USER, "after the close")
        assert reopened is not None
        assert reopened.id == 6

    run(scenario())


def test_close_reports_unknown_ids() -> None:
    manager = TaskManager()

    async def scenario() -> tuple[bool, bool]:
        await manager.open_task(USER, "lab report")
        return await manager.close(USER, 99), await manager.close(USER, 1)

    missing, closed = run(scenario())

    assert missing is False
    assert closed is True
    assert run(manager.list_open(USER)) == []


def test_ids_are_never_reused_after_a_close() -> None:
    manager = TaskManager()

    async def scenario() -> list[int]:
        first = await manager.open_task(USER, "lab report")
        assert first is not None
        await manager.close(USER, first.id)
        second = await manager.open_task(USER, "payroll sheet")
        assert second is not None
        return [first.id, second.id]

    assert run(scenario()) == [1, 2]


def test_closing_forgets_the_message_index() -> None:
    manager = TaskManager()

    async def scenario() -> Task | None:
        task = await manager.open_task(USER, "lab report")
        assert task is not None
        await manager.remember_message(task, 7001)
        await manager.close(USER, task.id)
        return await manager.lookup_by_message(USER, 7001)

    assert run(scenario()) is None


# ---------------------------------------------------------------------------
# Routing
# ---------------------------------------------------------------------------


def test_route_by_reply_to_a_task_message() -> None:
    manager = TaskManager()

    async def scenario():
        lab = await manager.open_task(USER, "lab report on titrations")
        payroll = await manager.open_task(USER, "payroll sheet for November")
        assert lab is not None and payroll is not None
        await manager.remember_message(lab, 4242)
        # The prompt shares no word with the lab task: only the reply decides.
        return await manager.route(USER, "can you extend the deadline?", reply_to_message_id=4242)

    route = run(scenario())

    assert route.needs_choice is False
    assert route.task is not None and route.task.id == 1
    assert route.candidates == []


def test_route_by_keyword_when_one_task_wins() -> None:
    manager = TaskManager()

    async def scenario():
        await manager.open_task(USER, "lab report on titrations")
        await manager.open_task(USER, "payroll sheet for November")
        return await manager.route(USER, "the lab report needs one more section")

    route = run(scenario())

    assert route.needs_choice is False
    assert route.task is not None and route.task.label == "Task1"


def test_route_asks_on_a_tie() -> None:
    manager = TaskManager()

    async def scenario():
        await manager.open_task(USER, "lab report")
        await manager.open_task(USER, "report outline")
        # "report" scores for both tasks, so neither clearly wins.
        return await manager.route(USER, "report")

    route = run(scenario())

    assert route.needs_choice is True
    assert route.task is None
    assert [task.id for task in route.candidates] == [2, 1]


def test_route_asks_when_no_open_task_matches_at_all() -> None:
    manager = TaskManager()

    async def scenario():
        await manager.open_task(USER, "lab report on titrations")
        await manager.open_task(USER, "payroll sheet for November")
        return await manager.route(USER, "and what about the deadline?")

    route = run(scenario())

    # With open tasks a zero score must ask, never silently open a third task.
    assert route.needs_choice is True
    assert route.task is None
    assert [task.id for task in route.candidates] == [2, 1]


def test_route_with_no_open_task_means_open_the_first() -> None:
    manager = TaskManager()

    route = run(manager.route(USER, "something entirely new"))

    assert route.task is None
    assert route.needs_choice is False
    assert route.candidates == []


def test_route_ignores_another_users_message_id() -> None:
    manager = TaskManager()

    async def scenario():
        mine = await manager.open_task(USER, "lab report")
        assert mine is not None
        await manager.remember_message(mine, 9001)
        return await manager.route(OTHER, "unrelated words", reply_to_message_id=9001)

    route = run(scenario())

    assert route.task is None
    assert route.needs_choice is False


def test_follow_up_keywords_are_learned_from_user_turns() -> None:
    manager = TaskManager()

    async def scenario() -> None:
        lab = await manager.open_task(USER, "lab report")
        await manager.open_task(USER, "payroll sheet")
        assert lab is not None
        await manager.record(lab, "user", "the spectrophotometer calibration is off")
        route = await manager.route(USER, "spectrophotometer reading")
        assert route.task is lab

    run(scenario())


# ---------------------------------------------------------------------------
# Pending prompt awaiting a button press
# ---------------------------------------------------------------------------


def test_pending_and_take_pending_round_trip() -> None:
    manager = TaskManager()

    async def scenario() -> tuple[str | None, str | None]:
        assert await manager.pending(USER, "  which lab?  ") is True
        taken = await manager.take_pending(USER, 2)
        again = await manager.take_pending(USER, 1)
        return taken, again

    taken, again = run(scenario())

    assert taken == "which lab?"
    # The prompt is cleared by the first press, so a second press gets nothing.
    assert again is None


def test_pending_refuses_blank_text() -> None:
    manager = TaskManager()

    async def scenario() -> tuple[bool, str | None]:
        stored = await manager.pending(USER, "   ")
        return stored, await manager.take_pending(USER, 0)

    assert run(scenario()) == (False, None)


def test_pending_is_per_user() -> None:
    manager = TaskManager()

    async def scenario() -> tuple[str | None, str | None]:
        await manager.pending(USER, "mine")
        return await manager.take_pending(OTHER, 1), await manager.take_pending(USER, 1)

    other, mine = run(scenario())

    assert other is None
    assert mine == "mine"


# ---------------------------------------------------------------------------
# History and message ownership
# ---------------------------------------------------------------------------


def test_history_is_capped_at_twenty_entries_oldest_dropped() -> None:
    manager = TaskManager()

    async def scenario() -> Task:
        task = await manager.open_task(USER, "lab report")
        assert task is not None
        for index in range(HISTORY_LIMIT + 5):
            role = "user" if index % 2 == 0 else "assistant"
            await manager.record(task, role, f"turn {index}")
        return task

    task = run(scenario())

    # The oldest kept turn is an assistant turn, so it is dropped as well and
    # the history stays one shorter, starting on a user turn.
    assert len(task.history) == HISTORY_LIMIT - 1
    assert task.history[0]["role"] == "user"
    assert task.history[0]["content"] == "turn 6"
    assert task.history[-1]["content"] == f"turn {HISTORY_LIMIT + 4}"


def test_record_ignores_blank_and_unknown_roles() -> None:
    manager = TaskManager()

    async def scenario() -> Task:
        task = await manager.open_task(USER, "lab report")
        assert task is not None
        await manager.record(task, "system", "ignored")
        await manager.record(task, "user", "   ")
        await manager.record(task, "user", "kept")
        return task

    task = run(scenario())

    assert task.history == [{"role": "user", "content": "kept"}]


def test_remember_message_and_lookup_are_per_user() -> None:
    manager = TaskManager()

    async def scenario():
        mine = await manager.open_task(USER, "lab report")
        assert mine is not None
        await manager.remember_message(mine, 555)
        return (
            await manager.lookup_by_message(USER, 555),
            await manager.lookup_by_message(OTHER, 555),
        )

    found, foreign = run(scenario())

    assert found is not None and found.id == 1
    assert foreign is None


# ---------------------------------------------------------------------------
# Per-user isolation and concurrency
# ---------------------------------------------------------------------------


def test_users_keep_independent_counters_and_tasks() -> None:
    manager = TaskManager()

    async def scenario() -> tuple[Task, Task]:
        mine = await manager.open_task(USER, "my lab report")
        theirs = await manager.open_task(OTHER, "their payroll sheet")
        assert mine is not None and theirs is not None
        return mine, theirs

    mine, theirs = run(scenario())

    # Counters are per user, so both first tasks are Task1.
    assert (mine.id, theirs.id) == (1, 1)
    assert run(manager.list_open(USER))[0].topic == "my lab report"
    assert run(manager.list_open(OTHER))[0].topic == "their payroll sheet"


def test_concurrent_opens_do_not_share_ids_or_exceed_the_cap() -> None:
    manager = TaskManager(max_open=3)

    async def scenario():
        results = await asyncio.gather(
            manager.open_task(USER, "first thread"),
            manager.open_task(USER, "second thread"),
            manager.open_task(USER, "a third thread"),
            manager.open_task(USER, "over the cap"),
        )
        return results

    opened = run(scenario())
    ids = sorted(task.id for task in opened if task is not None)

    assert ids == [1, 2, 3]
    assert len([task for task in opened if task is None]) == 1
    assert len(run(manager.list_open(USER))) == 3


# ---------------------------------------------------------------------------
# Tokenizer
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("Lab Report!", {"lab", "report"}),
        ("a b 1", set()),
        ("រាយការណ៍ report", {"រាយការណ៍", "report"}),
        ("", set()),
    ],
)
def test_tokenize_keeps_meaningful_words(text: str, expected: set[str]) -> None:
    assert tokenize(text) == expected


# ---------------------------------------------------------------------------
# SCRUM-47 follow-ups: tokenizer, routing safeguards, state reclamation
# ---------------------------------------------------------------------------


def test_tokenize_keeps_accented_words_and_nfcs() -> None:
    assert tokenize("café résumé") == {"café", "résumé"}
    decomposed = "cafe\u0301"
    assert decomposed != "café"
    assert tokenize(decomposed) == tokenize("café") == {"café"}


def test_tokenize_drops_stopwords_and_singles() -> None:
    tokens = tokenize("What is the deadline?")
    assert "what" not in tokens
    assert "deadline" in tokens
    assert tokens == {"is", "the", "deadline"}
    assert tokenize("a b 1") == set()


def test_khmer_followup_routes_by_substring_overlap() -> None:
    manager = TaskManager()

    async def scenario():
        task = await manager.open_task(USER, "រាយការណ៍ពីការប្រឡង")
        assert task is not None
        return task, await manager.route(USER, "រាយការណ៍")

    task, route = run(scenario())

    assert route.task is task
    assert route.needs_choice is False


def test_khmer_prompt_without_a_shared_run_asks() -> None:
    manager = TaskManager()

    async def scenario():
        await manager.open_task(USER, "រាយការណ៍ពីការប្រឡង")
        return await manager.route(USER, "សួស្តីពិភពលោក")

    route = run(scenario())

    assert route.needs_choice is True
    assert route.task is None


def test_reply_to_closed_task_message_asks_instead_of_guessing() -> None:
    manager = TaskManager()

    async def scenario():
        first = await manager.open_task(USER, "lab report on titrations")
        second = await manager.open_task(USER, "payroll sheet for November")
        assert first is not None and second is not None
        await manager.remember_message(first, 8801)
        await manager.close(USER, first.id)
        return await manager.route(
            USER, "payroll sheet for November", reply_to_message_id=8801
        )

    route = run(scenario())

    assert route.needs_choice is True
    assert route.task is None
    assert [task.id for task in route.candidates] == [2]


def test_keywords_come_from_the_full_prompt_not_the_truncated_topic() -> None:
    manager = TaskManager()
    topic = ("x" * 70) + " spectrophotometer"

    async def scenario():
        task = await manager.open_task(USER, topic)
        assert task is not None
        assert len(task.topic) <= TOPIC_LIMIT
        assert "spectrophotometer" not in task.topic
        return task, await manager.route(USER, "spectrophotometer")

    task, route = run(scenario())

    assert "spectrophotometer" in task.keywords
    assert route.task is task
    assert route.needs_choice is False


def test_second_pending_keeps_the_first_prompt() -> None:
    manager = TaskManager()

    async def scenario() -> tuple[bool, bool, str | None]:
        first = await manager.pending(USER, "the first prompt")
        second = await manager.pending(USER, "the second prompt")
        return first, second, await manager.take_pending(USER, 1)

    first, second, taken = run(scenario())

    assert (first, second) == (True, False)
    assert taken == "the first prompt"


def test_record_and_remember_return_false_after_close() -> None:
    manager = TaskManager()

    async def scenario() -> tuple[Task, bool, bool, list[dict[str, str]], set[int]]:
        task = await manager.open_task(USER, "lab report")
        assert task is not None
        await manager.close(USER, task.id)
        stored = await manager.record(task, "user", "late turn")
        remembered = await manager.remember_message(task, 9101)
        return task, stored, remembered, task.history, task.message_ids

    task, stored, remembered, history, message_ids = run(scenario())

    assert (stored, remembered) == (False, False)
    assert history == [] and message_ids == set()
    assert run(manager.lookup_by_message(USER, 9101)) is None


def test_bool_and_fractional_ids_are_rejected() -> None:
    manager = TaskManager()

    async def scenario() -> tuple[bool, Task | None, bool, Task | None, bool]:
        first = await manager.open_task(USER, "lab report")
        assert first is not None
        return (
            await manager.close(USER, True),
            await manager.find(USER, True),
            await manager.close(USER, 1.5),
            await manager.find(USER, 1),
            await manager.close(USER, "1"),
        )

    close_bool, find_bool, close_float, find_one, close_string = run(scenario())

    assert close_bool is False
    assert find_bool is None
    assert close_float is False
    assert find_one is not None and find_one.id == 1
    assert close_string is True


def test_blank_topic_opens_nothing() -> None:
    manager = TaskManager()

    async def scenario() -> tuple[Task | None, list[Task]]:
        opened = await manager.open_task(USER, "   ")
        return opened, await manager.list_open(USER)

    opened, tasks = run(scenario())

    assert opened is None
    assert tasks == []


def test_history_trim_keeps_a_user_turn_first() -> None:
    manager = TaskManager()

    async def scenario() -> Task:
        task = await manager.open_task(USER, "lab report")
        assert task is not None
        for index in range(22):
            role = "user" if index % 2 == 0 else "assistant"
            await manager.record(task, role, f"turn {index}")
        return task

    task = run(scenario())

    assert len(task.history) <= HISTORY_LIMIT
    assert task.history[0]["role"] == "user"
    assert task.history[0]["content"] == "turn 2"


def test_user_state_is_reclaimed_after_last_close() -> None:
    manager = TaskManager()

    async def scenario() -> tuple[Task | None, bool, bool, Task | None]:
        first = await manager.open_task(USER, "lab report")
        assert first is not None
        await manager.remember_message(first, 9301)
        await manager.close(USER, first.id)
        reclaimed = USER not in manager._open, USER not in manager._index
        return first, reclaimed[0], reclaimed[1], await manager.open_task(
            USER, "payroll sheet"
        )

    first, open_gone, index_gone, second = run(scenario())

    assert open_gone is True
    assert index_gone is True
    assert first is not None and second is not None
    assert second.id == 2
    assert run(manager.list_open(USER)) == [second]
