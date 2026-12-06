"""Task urgency scoring with an optional AI second opinion (personal assistant).

The analyzer decides how loudly the assistant should nag about a task. It is
heuristic first: deadlines, urgency keywords and importance keywords combine
into a small score that maps onto a ``critical`` / ``high`` / ``normal`` /
``low`` priority. When a Rayu API key is configured, the hosted model is asked
for a strict JSON verdict as an extra signal, but the model can only raise the
stakes, never silence an explicit urgent flag.

Everything here is offline-safe. Without a key, or on any network or parsing
failure, :class:`UrgencyAnalyzer` silently falls back to the heuristic and
reports ``used_ai=False``. Constructing an analyzer never performs I/O.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import TYPE_CHECKING, cast

from src.config import Settings
from src.deadline_parser import ParsedDeadline

if TYPE_CHECKING:
    from src.ai_usage import UsageMeter

__all__ = ["UrgencyAnalyzer", "UrgencyVerdict", "PRIORITIES"]

#: ``analyze`` parameter names in declaration order, so a quota refusal can
#: re-bind the original arguments without importing ``inspect``.
_ANALYZE_PARAMETERS: tuple[str, ...] = (
    "title",
    "text",
    "deadline",
    "now",
    "urgent_flag",
    "important_flag",
)

#: Priorities ordered from most to least pressing.
PRIORITIES: tuple[str, ...] = ("critical", "high", "normal", "low")

#: Score thresholds for each priority band.
_CRITICAL_SCORE = 3.0
_HIGH_SCORE = 2.0
_LOW_CEILING = 0.5

#: Deadline windows mapped to their heuristic score.
_CRITICAL_WINDOW_HOURS = 6
_HIGH_WINDOW_HOURS = 24
_MEDIUM_WINDOW_HOURS = 72
_CRITICAL_DEADLINE_SCORE = 3.0
_HIGH_DEADLINE_SCORE = 2.0
_MEDIUM_DEADLINE_SCORE = 1.0

#: Score added per distinct urgency keyword (capped) and per task kind.
_URGENCY_KEYWORD_SCORE = 1.5
_MAX_KEYWORD_SCORE = 3.0
_IMPORTANT_KEYWORD_SCORE = 0.75
_MAX_IMPORTANT_SCORE = 1.5
#: An explicit urgent flag is strong but not by itself call-worthy, so it
#: lands in the "high" band and needs a tight deadline to reach "critical".
_URGENT_FLAG_SCORE = 2.5
_IMPORTANT_FLAG_SCORE = 1.0

_URGENCY_KEYWORDS: tuple[str, ...] = (
    "asap",
    "immediately",
    "emergency",
    "urgent",
    "cannot wait",
    "can't wait",
    "cant wait",
    "due today",
    "last chance",
    "final call",
    "now",
    "today",
    "tonight",
    "!!!",
)

_IMPORTANT_KEYWORDS: tuple[str, ...] = (
    "important",
    "must",
    "exam",
    "quiz",
    "interview",
    "payment",
    "deadline",
    "submit",
    "presentation",
)

_FENCE_RE = re.compile(r"```(?:json)?", re.IGNORECASE)

_AI_PROMPT = """You classify a personal task by urgency.

Reply with strict JSON only, no prose and no code fences:
{{"priority": "critical|high|normal|low", "urgent": true|false, "reason": "short reason"}}

Mark the task "urgent" only when waiting would cause real harm or a missed
commitment. Use "critical" only for deadlines within hours or explicit
emergencies.

Task title: {title}
Task details: {text}
Deadline: {deadline}
Explicit urgent flag: {urgent_flag}
Explicit important flag: {important_flag}
"""


def _clamp(value: float, low: float = 0.0, high: float = 10.0) -> float:
    """Return ``value`` limited to the inclusive ``low``..``high`` range."""

    return max(low, min(high, value))


def _as_utc(moment: datetime | None) -> datetime:
    """Return ``moment`` as an aware UTC datetime, defaulting to now."""

    if moment is None:
        return datetime.now(timezone.utc)
    if moment.tzinfo is None:
        return moment.replace(tzinfo=timezone.utc)
    return moment.astimezone(timezone.utc)


def _deadline_moment(deadline: ParsedDeadline | datetime | str | None) -> datetime | None:
    """Coerce a deadline representation into an aware UTC datetime.

    Accepts a :class:`~src.deadline_parser.ParsedDeadline`, a ``datetime`` or
    an ISO-8601 string. Unparseable values yield ``None``.
    """

    if deadline is None:
        return None
    if isinstance(deadline, ParsedDeadline):
        return _as_utc(deadline.due_at)
    if isinstance(deadline, datetime):
        return _as_utc(deadline)
    if isinstance(deadline, str):
        try:
            return _as_utc(datetime.fromisoformat(deadline.strip()))
        except (TypeError, ValueError):
            return None
    return None


def _contains_any(haystack: str, needles: tuple[str, ...]) -> list[str]:
    """Return the ``needles`` present in ``haystack``, in declaration order.

    Word keywords are matched on word boundaries so ``"now"`` does not fire on
    ``"know"``. Symbol-only keywords such as ``"!!!"`` use plain containment.
    """

    hits: list[str] = []
    for needle in needles:
        if needle[:1].isalnum():
            pattern = rf"(?<![a-z0-9]){re.escape(needle)}(?![a-z0-9])"
            if re.search(pattern, haystack):
                hits.append(needle)
        elif needle in haystack:
            hits.append(needle)
    return hits


def _priority_from_score(score: float) -> str:
    """Map a numeric urgency score onto a priority band."""

    if score >= _CRITICAL_SCORE:
        return "critical"
    if score >= _HIGH_SCORE:
        return "high"
    if score <= _LOW_CEILING:
        return "low"
    return "normal"


def _worst(left: str, right: str) -> str:
    """Return whichever priority is more pressing."""

    def rank(value: str) -> int:
        return PRIORITIES.index(value) if value in PRIORITIES else len(PRIORITIES)

    return left if rank(left) <= rank(right) else right


@dataclass(frozen=True)
class UrgencyVerdict:
    """How urgently a task should be surfaced.

    Attributes:
        urgent: Whether the task deserves immediate attention.
        priority: One of ``critical``, ``high``, ``normal`` or ``low``.
        score: Numeric urgency score the priority was derived from.
        reason: Short human-readable justification.
        should_call: Whether a phone call escalation is warranted.
        used_ai: Whether the hosted model contributed to this verdict.
    """

    urgent: bool
    priority: str
    score: float
    reason: str
    should_call: bool
    used_ai: bool


class UrgencyAnalyzer:
    """Score task urgency, optionally consulting the Rayu gateway.

    Args:
        settings: Runtime settings supplying the Rayu key, model and the call
            escalation switch.
        client: Optional object exposing ``complete(prompt) -> str``. When
            omitted and ``settings.rayu_api_key`` is set, a
            :class:`~src.announcement_summary.RayuClient` is created lazily.
        now: Optional fixed reference instant, mainly for tests.
        usage: Optional :class:`~src.ai_usage.UsageMeter` recording estimated
            token usage after each successful AI verdict.
    """

    def __init__(
        self,
        settings: Settings,
        client: object | None = None,
        now: datetime | None = None,
        usage: "UsageMeter | None" = None,
    ) -> None:
        self.settings = settings
        self.now = now
        self.usage: "UsageMeter | None" = usage
        self._client = client
        self._client_resolved = client is not None

    # -- public API --------------------------------------------------------

    def quota_denied(
        self, reply: str, *args: object, **kwargs: object
    ) -> "UrgencyVerdict":
        """Return the heuristic verdict for a call the AI quota refused.

        :meth:`~src.bot_services.BotServices.call` invokes this instead of the
        model once a user has exhausted the daily allowance, so classification
        stays exact: the deterministic heuristic still runs with
        ``used_ai=False`` and no further model request is made. The refusal
        ``reply`` is not used -- a verdict is a data object and the assistant
        renders its own message from it.

        Args:
            reply: The refusal text, accepted for the shared hook signature.
            *args: The original positional arguments of ``analyze``.
            **kwargs: The original keyword arguments of ``analyze``.
        """

        bound: dict[str, object] = dict(zip(_ANALYZE_PARAMETERS, args, strict=False))
        for key, value in kwargs.items():
            if key in _ANALYZE_PARAMETERS:
                bound[key] = value
        return self._classify(
            str(bound.get("title") or ""),
            str(bound.get("text") or ""),
            cast("ParsedDeadline | datetime | str | None", bound.get("deadline")),
            cast("datetime | None", bound.get("now")),
            bool(bound.get("urgent_flag")),
            bool(bound.get("important_flag")),
            ask_ai=False,
        )

    def analyze(
        self,
        title: str,
        text: str = "",
        deadline: ParsedDeadline | datetime | str | None = None,
        now: datetime | None = None,
        urgent_flag: bool = False,
        important_flag: bool = False,
    ) -> UrgencyVerdict:
        """Classify a task by urgency.

        Args:
            title: Short task title.
            text: Additional task detail such as the original announcement.
            deadline: Deadline as a :class:`ParsedDeadline`, ``datetime`` or
                ISO-8601 string.
            now: Overrides the analyzer reference instant for this call.
            urgent_flag: Caller-known urgent marker. It is never downgraded.
            important_flag: Caller-known importance marker.

        Returns:
            An :class:`UrgencyVerdict`. Failures inside the AI step always fall
            back to the heuristic with ``used_ai=False``.
        """

        return self._classify(
            title,
            text,
            deadline,
            now,
            urgent_flag,
            important_flag,
            ask_ai=True,
        )

    def _classify(
        self,
        title: str,
        text: str = "",
        deadline: ParsedDeadline | datetime | str | None = None,
        now: datetime | None = None,
        urgent_flag: bool = False,
        important_flag: bool = False,
        *,
        ask_ai: bool,
    ) -> UrgencyVerdict:
        """Score a task, consulting the model only when ``ask_ai`` is true.

        ``ask_ai=False`` is the quota-refusal path: the deterministic heuristic
        still classifies the task, but no hosted-model request is made and the
        verdict reports ``used_ai=False``.
        """

        reference = _as_utc(now if now is not None else self.now)
        due = _deadline_moment(deadline)
        score, reason = self._heuristic(
            title, text, due, reference, urgent_flag, important_flag
        )
        priority = _priority_from_score(score)

        used_ai = False
        if ask_ai:
            ai_priority, ai_urgent, ai_reason = self._ask_ai(
                title, text, due, urgent_flag, important_flag
            )
            used_ai = ai_priority is not None
            if ai_priority is not None:
                escalated = _worst(priority, ai_priority)
                if ai_urgent:
                    escalated = _worst(escalated, "high")
                if escalated != priority:
                    # Only an escalation is adopted, so the reason matches.
                    reason = ai_reason or reason
                    priority = escalated
                    score = max(score, self._score_for_priority(priority))

        # An explicit urgent flag can never be talked down below "high".
        if urgent_flag:
            priority = _worst(priority, "high")

        urgent = priority in {"critical", "high"}
        should_call = (
            urgent
            and priority == "critical"
            and bool(self.settings.call_escalation_enabled)
        )
        return UrgencyVerdict(
            urgent=urgent,
            priority=priority,
            score=round(_clamp(score), 2),
            reason=reason,
            should_call=should_call,
            used_ai=used_ai,
        )

    # -- heuristic ---------------------------------------------------------

    def _heuristic(
        self,
        title: str,
        text: str,
        due: datetime | None,
        reference: datetime,
        urgent_flag: bool,
        important_flag: bool,
    ) -> tuple[float, str]:
        """Return the heuristic score and its dominant reason."""

        score = 0.0
        reasons: list[str] = []

        if urgent_flag:
            score += _URGENT_FLAG_SCORE
            reasons.append("flagged urgent")

        if important_flag:
            score += _IMPORTANT_FLAG_SCORE
            reasons.append("flagged important")

        if due is not None:
            hours = (due - reference).total_seconds() / 3600.0
            if hours <= _CRITICAL_WINDOW_HOURS:
                score += _CRITICAL_DEADLINE_SCORE
                reasons.append("deadline within 6 hours")
            elif hours <= _HIGH_WINDOW_HOURS:
                score += _HIGH_DEADLINE_SCORE
                reasons.append("deadline within 24 hours")
            elif hours <= _MEDIUM_WINDOW_HOURS:
                score += _MEDIUM_DEADLINE_SCORE
                reasons.append("deadline within 3 days")

        haystack = f"{title} {text}".lower().replace("’", "'")
        urgency_hits = _contains_any(haystack, _URGENCY_KEYWORDS)
        if urgency_hits:
            keyword_score = min(
                len(urgency_hits) * _URGENCY_KEYWORD_SCORE, _MAX_KEYWORD_SCORE
            )
            score += keyword_score
            reasons.append("urgency words: " + ", ".join(urgency_hits[:3]))

        important_hits = _contains_any(haystack, _IMPORTANT_KEYWORDS)
        if important_hits:
            important_score = min(
                len(important_hits) * _IMPORTANT_KEYWORD_SCORE, _MAX_IMPORTANT_SCORE
            )
            score += important_score
            reasons.append("importance words: " + ", ".join(important_hits[:3]))

        if not reasons:
            return 0.0, "no urgency signals"
        return score, "; ".join(reasons)

    @staticmethod
    def _score_for_priority(priority: str) -> float:
        """Return the minimum score that represents ``priority``."""

        return {
            "critical": _CRITICAL_SCORE,
            "high": _HIGH_SCORE,
            "normal": _LOW_CEILING,
            "low": 0.0,
        }.get(priority, 0.0)

    # -- AI opinion --------------------------------------------------------

    def _ask_ai(
        self,
        title: str,
        text: str,
        due: datetime | None,
        urgent_flag: bool,
        important_flag: bool,
    ) -> tuple[str | None, bool, str]:
        """Ask the model for a verdict, returning ``(priority, urgent, reason)``.

        A ``None`` priority means the AI step was skipped or failed.
        """

        client = self._resolve_client()
        if client is None:
            return None, False, ""
        prompt = _AI_PROMPT.format(
            title=_one_line(title),
            text=_one_line(text, limit=400),
            deadline=due.isoformat() if due is not None else "none",
            urgent_flag=str(bool(urgent_flag)).lower(),
            important_flag=str(bool(important_flag)).lower(),
        )
        try:
            raw = client.complete(prompt)  # type: ignore[attr-defined]
        except Exception:
            return None, False, ""
        if self.usage is not None:
            self._record_usage(prompt, raw)
        parsed = parse_ai_verdict(raw)
        if parsed is None:
            return None, False, ""
        priority, urgent, reason = parsed
        return priority, urgent, reason

    def _record_usage(self, prompt: str, answer: object) -> None:
        """Meter one AI verdict; a metering failure never affects triage."""

        if self.usage is None:
            return
        tokens_out = len(answer) // 4 if isinstance(answer, str) else 0
        try:
            self.usage.record(
                0, 0, "urgency", len(prompt) // 4, tokens_out
            )
        except Exception:  # noqa: BLE001 - metering must never break triage
            return

    def _resolve_client(self) -> object | None:
        """Return the injected client or lazily build a Rayu client."""

        if self._client_resolved:
            return self._client
        self._client_resolved = True
        if not self.settings.rayu_api_key:
            self._client = None
            return None
        try:
            from src.announcement_summary import RayuClient

            self._client = RayuClient(
                api_key=self.settings.rayu_api_key,
                base_url=self.settings.rayu_base_url,
                model=self.settings.rayu_model,
            )
        except Exception:
            self._client = None
        return self._client


def _one_line(text: str, limit: int = 200) -> str:
    """Collapse whitespace and cap ``text`` for prompt embedding."""

    collapsed = " ".join(str(text or "").split())
    if len(collapsed) <= limit:
        return collapsed
    return collapsed[: limit - 3].rstrip() + "..."


def _extract_json_object(raw: str) -> dict[str, object] | None:
    """Return the first JSON object embedded in ``raw``, or ``None``.

    Code fences are stripped and the scan starts at the first ``{`` so models
    that prepend a sentence still parse.
    """

    if not isinstance(raw, str):
        return None
    cleaned = _FENCE_RE.sub(" ", raw)
    start = cleaned.find("{")
    if start < 0:
        return None
    depth = 0
    for index in range(start, len(cleaned)):
        char = cleaned[index]
        if char == "{":
            depth += 1
        elif char == "}":
            depth -= 1
            if depth == 0:
                chunk = cleaned[start : index + 1]
                try:
                    value = json.loads(chunk)
                except (TypeError, ValueError):
                    return None
                return value if isinstance(value, dict) else None
    return None


def parse_ai_verdict(raw: str) -> tuple[str, bool, str] | None:
    """Parse a model reply into ``(priority, urgent, reason)``.

    Unknown priorities and missing fields make the whole reply unusable, which
    the caller treats as an AI failure. This function never raises.
    """

    payload = _extract_json_object(raw)
    if payload is None:
        return None
    priority = payload.get("priority")
    if not isinstance(priority, str):
        return None
    normalized = priority.strip().lower()
    if normalized not in PRIORITIES:
        return None
    urgent_value = payload.get("urgent", False)
    if isinstance(urgent_value, str):
        urgent = urgent_value.strip().lower() in {"1", "true", "yes"}
    else:
        urgent = bool(urgent_value)
    reason_value = payload.get("reason", "")
    reason = " ".join(str(reason_value).split()) if reason_value else ""
    if len(reason) > 160:
        reason = reason[:157].rstrip() + "..."
    return normalized, urgent, reason
