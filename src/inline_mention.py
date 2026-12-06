"""Inline ``@mention`` shortcut menu for JumnuyBot (SCRUM-47).

Telegram builds its inline mention picker from ``answerInlineQuery``, not from
group text: without an :class:`~telegram.ext.InlineQueryHandler` the bot never
appears when a member types ``@jumnuybot``. This module builds the answer and
owns the keyword table shared by the picker and the typed-mention router in
:mod:`src.bot_handlers`.

Privacy: an inline query carries no chat id, only ``chat_type``. Search
previews are therefore scoped with :func:`~src.message_search.visible_chat_ids`
-- the reader's own private archive plus the groups they have posted in -- so a
preview can never quote a chat the reader cannot see.
"""

from __future__ import annotations

import re
from typing import Any, Iterable

from src.message_search import MessageSearch, visible_chat_ids

__all__ = [
    "MAX_RESULTS",
    "MENTION_KEYWORDS",
    "SHORTCUTS",
    "build_results",
    "parse_shortcut",
]

#: Telegram allows 50; a small menu stays scannable.
MAX_RESULTS = 12

#: Maximum characters of a search-hit snippet shown as a description.
SNIPPET_LIMIT = 120

#: Maximum characters of the echoed query in a preview title.
QUERY_TITLE_LIMIT = 60

#: Shortcut table shared by the inline picker and the typed-mention router.
#: ``command`` is the chat message a pick inserts; ``{q}`` is the query.
SHORTCUTS: list[dict[str, str]] = [
    {
        "id": "search",
        "title": "Search messages",
        "title_km": "ស្វែងរកសារ",
        "description": "Find stored messages, photos and files",
        "description_km": "រកសារ រូបភាព និងឯកសារដែលបានរក្សាទុក",
        "command": "/search {q}",
    },
    {
        "id": "ask",
        "title": "Ask a question",
        "title_km": "សួរសំណួរ",
        "description": "Search class messages and cite the best matches",
        "description_km": "ស្វែងរកសារក្នុងថ្នាក់ និងដកស្រង់លទ្ធផលល្អបំផុត",
        "command": "/ask {q}",
    },
    {
        "id": "today",
        "title": "Today's digest",
        "title_km": "សង្ខេបថ្ងៃនេះ",
        "description": "Summarize today's announcements",
        "description_km": "សង្ខេបសេចក្តីជូនដំណឹងថ្ងៃនេះ",
        "command": "/today",
    },
    {
        "id": "deadlines",
        "title": "Deadlines",
        "title_km": "កាលកំណត់",
        "description": "List detected and confirmed deadlines",
        "description_km": "បញ្ជីការងារដែលមានកាលកំណត់",
        "command": "/deadlines",
    },
    {
        "id": "summary",
        "title": "Summary (24h)",
        "title_km": "សង្ខេប (២៤ ម៉ោង)",
        "description": "Recap recent activity and open tasks",
        "description_km": "សង្ខេបសកម្មភាពថ្មីៗ និងការងារដែលនៅសល់",
        "command": "/recap",
    },
    {
        "id": "mytasks",
        "title": "My tasks",
        "title_km": "កិច្ចការរបស់ខ្ញុំ",
        "description": "List the tasks assigned to you",
        "description_km": "បញ្ជីការងារដែលបានចាត់តាំងឱ្យអ្នក",
        "command": "/mytasks",
    },
]

#: Keyword that opens a typed mention shortcut, mapped to the shortcut id.
#: English and Khmer spellings route identically.
MENTION_KEYWORDS: dict[str, str] = {
    "search": "search",
    "find": "search",
    "ask": "ask",
    "today": "today",
    "deadlines": "deadlines",
    "assignments": "deadlines",
    "summary": "summary",
    "mytasks": "mytasks",
    "ស្វែងរក": "search",
    "សួរ": "ask",
    "ថ្ងៃនេះ": "today",
    "ការងារ": "deadlines",
    "សង្ខេប": "summary",
}

#: KHMER script block (letters, marks and digits).
_KHMER_RE = re.compile(r"[\u1780-\u17FF]")

#: Language codes that select Khmer output explicitly.
_KHMER_CODES = frozenset({"km", "kh", "khm"})


def _is_khmer(text: str) -> bool:
    """Return whether ``text`` contains any Khmer character."""

    return _KHMER_RE.search(text or "") is not None


def _resolve_lang(query_text: str, lang: str) -> str:
    """Return ``"km"`` or ``"en"`` from an explicit hint or the query script."""

    if str(lang or "").strip().lower() in _KHMER_CODES:
        return "km"
    return "km" if _is_khmer(query_text) else "en"


def _pick(entry: dict[str, str], base: str, lang: str) -> str:
    """Return the Khmer variant of ``base`` when ``lang`` is Khmer."""

    if lang == "km":
        return entry.get(f"{base}_km") or entry.get(base, "")
    return entry.get(base, "")


def parse_shortcut(text: str) -> tuple[str, list[str]] | None:
    """Recognise a typed mention shortcut such as ``ask why``.

    Only the first whitespace-separated token is compared, so ``todayish`` is
    an ordinary query while ``today`` opens the digest.

    Args:
        text: Text left after the bot mention was stripped.

    Returns:
        ``(shortcut_id, remaining_words)`` when the text opens with a known
        keyword, else ``None``.
    """

    words = (text or "").split()
    if not words:
        return None
    action = MENTION_KEYWORDS.get(words[0].lower())
    if action is None:
        return None
    return action, words[1:]


def _coerce_user_id(user_id: Any) -> int:
    """Return ``user_id`` as an int, or ``0`` when it is unusable."""

    if isinstance(user_id, int) and not isinstance(user_id, bool):
        return user_id
    return 0


def _visible(db: Any, user_id: int) -> list[int]:
    """Return the chat ids the reader may see, or ``[]`` on failure."""

    try:
        return list(visible_chat_ids(db, user_id))
    except Exception:  # noqa: BLE001 - an unreadable archive grants no scope
        return []


def _snippet(text: Any) -> str:
    """Collapse whitespace in a hit's text and cap it at :data:`SNIPPET_LIMIT`."""

    clean = " ".join(str(text or "").split())
    if not clean:
        return ""
    if len(clean) <= SNIPPET_LIMIT:
        return clean
    return clean[: max(SNIPPET_LIMIT - 3, 0)].rstrip() + "..."


def _add_to_group_hint(settings: Any, lang: str) -> str:
    """Return the add-to-group hint, with a deep link when the name is known."""

    username = str(getattr(settings, "bot_username", "") or "").strip().lstrip("@")
    if lang == "km":
        label = "មិនទាន់មានក្រុមដែលបានអនុញ្ញាតទេ - បន្ថែមខ្ញុំទៅក្រុមមួយ"
    else:
        label = "No authorized group yet - add me to one"
    if username:
        return f"{label}: https://t.me/{username}?startgroup=true"
    return f"{label} first."


def _preview_result(
    query_text: str,
    *,
    user_id: int,
    chat_type: str,
    db: Any,
    settings: Any,
    lang: str,
) -> dict[str, Any]:
    """Build the live search preview shown above the shortcut menu."""

    visible = _visible(db, user_id)
    group_chats = [chat for chat in visible if chat < 0]
    hits: Iterable[Any] = []
    if visible:
        try:
            hits = MessageSearch(db).search(query_text, chat_ids=visible, limit=1)
        except Exception:  # noqa: BLE001 - a preview must never break the menu
            hits = []
    top = next(iter(hits), None)
    message = getattr(top, "message", None)

    if message is not None:
        description = _snippet(getattr(message, "text", ""))
    elif group_chats:
        description = (
            "គ្មានសារដែលរកឃើញទេ។" if lang == "km" else "No stored match yet."
        )
    else:
        # No group is visible to this reader: a hit could only come from
        # somewhere they cannot read, so point them at adding the bot instead.
        description = _add_to_group_hint(settings, lang)

    echo = query_text if len(query_text) <= QUERY_TITLE_LIMIT else (
        query_text[: QUERY_TITLE_LIMIT - 3].rstrip() + "..."
    )
    return {
        "id": "preview",
        "type": "article",
        "title": f"\U0001F50D '{echo}'",
        "description": description,
        "input_message_content": {"message_text": f"/search {query_text}"},
    }


def _shortcut_result(
    entry: dict[str, str], query_text: str, *, lang: str
) -> dict[str, Any]:
    """Build one shortcut row for the inline menu."""

    template = entry["command"]
    if "{q}" in template:
        message_text = (
            template.format(q=query_text).strip() if query_text else template.replace(" {q}", "")
        )
        message_text = " ".join(message_text.split())
    else:
        message_text = template

    description = _pick(entry, "description", lang)
    if not query_text and entry["id"] == "ask":
        description = (
            "បន្តវាយពាក្យបន្ទាប់ពីការលើកឡើង ដើម្បីស្វែងរកសារ។"
            if lang == "km"
            else "Keep typing after the mention to search messages."
        )

    return {
        "id": entry["id"],
        "type": "article",
        "title": _pick(entry, "title", lang),
        "description": description,
        "input_message_content": {"message_text": message_text},
    }


def build_results(
    query_text: str,
    *,
    user_id: Any,
    chat_type: str,
    db: Any,
    settings: Any,
    lang: str,
) -> list[dict[str, Any]]:
    """Build the inline answer for one ``@mention`` query.

    Args:
        query_text: Words typed after the mention (may be empty).
        user_id: Telegram user id of the asker; unusable values see nothing.
        chat_type: Telegram's chat context (``"group"``, ``"private"``, ...).
            Inline queries carry no chat id, so it only tunes the copy.
        db: Storage handle used for the scoped pre-view search.
        settings: Runtime settings exposing ``bot_username``.
        lang: Optional explicit ``"km"``/``"en"``; empty auto-detects Khmer.

    Returns:
        A list of plain ``InlineQueryResultArticle`` mappings, the search
        preview first when a query was typed, capped at :data:`MAX_RESULTS`.
        No message text from a chat outside ``visible_chat_ids`` is included.
    """

    text = " ".join(str(query_text or "").split())
    language = _resolve_lang(text, lang)

    results: list[dict[str, Any]] = []
    if text:
        results.append(
            _preview_result(
                text,
                user_id=_coerce_user_id(user_id),
                chat_type=str(chat_type or ""),
                db=db,
                settings=settings,
                lang=language,
            )
        )
    for entry in SHORTCUTS:
        if len(results) >= MAX_RESULTS:
            break
        results.append(_shortcut_result(entry, text, lang=language))
    return results[:MAX_RESULTS]
