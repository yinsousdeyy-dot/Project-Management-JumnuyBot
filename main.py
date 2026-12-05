"""JumnuyBot entry point and offline-safe application wiring (SCRUM-38).

This module never contacts Telegram or the Rayu gateway. It only assembles
settings and the initialized SQLite database, then attaches feature modules
that happen to be importable. That keeps ``main.py`` useful in CI and on a
machine without credentials.
"""

from __future__ import annotations

import importlib
from typing import Any

from src.config import Database, Settings, load_settings
from src.personal_assistant import MENU_BUTTONS

# (app key, module path, class name, constructor args in contract order)
_OPTIONAL_MODULES: tuple[tuple[str, str, str, tuple[Any, ...]], ...] = (
    ("access_controller", "src.access_control", "AccessController", (None, None)),
    ("assignment_manager", "src.assignment_manager", "AssignmentManager", (None, None)),
    ("group_connector", "src.group_connector", "GroupConnector", (None, None)),
    ("message_ingestor", "src.message_ingestion", "MessageIngestor", (None,)),
    ("message_search", "src.message_search", "MessageSearch", (None,)),
    ("study_assistant", "src.study_assistant", "StudyAssistant", (None, None)),
    ("summarizer", "src.announcement_summary", "AnnouncementSummarizer", (None, None)),
    ("urgency", "src.urgency", "UrgencyAnalyzer", (None,)),
    ("calls", "src.call_escalation", "CallEscalator", (None,)),
    ("digest", "src.conversation_digest", "ConversationDigest", (None, None)),
)

#: Modules that depend on other modules, built only when their inputs exist.
_ASSISTANT_KEY = "personal_assistant"


def _build_optional_modules(
    settings: Settings, db: Database
) -> dict[str, Any]:
    """Instantiate feature modules that exist, silently skipping the rest.

    Each constructor takes either ``(settings, db)``, ``(db, settings)`` or
    ``(db,)``. The first argument placeholder is replaced per module below.
    """

    built: dict[str, Any] = {}
    argument_map: dict[str, tuple[Any, ...]] = {
        "access_controller": (settings, db),
        "assignment_manager": (db, settings),
        "group_connector": (db, settings),
        "message_ingestor": (db,),
        "message_search": (db,),
        "study_assistant": (db, settings),
        "summarizer": (settings, db),
        "urgency": (settings,),
        "calls": (settings,),
        "digest": (db, settings),
    }
    for key, module_name, class_name, _ in _OPTIONAL_MODULES:
        try:
            module = importlib.import_module(module_name)
            component = getattr(module, class_name)
            built[key] = component(*argument_map[key])
        except Exception:
            # The module may not exist yet, may require optional dependencies,
            # or may fail to import while other workers are still landing code.
            continue

    built.update(_build_assistant(settings, db, built))
    return built


def _build_assistant(
    settings: Settings, db: Database, built: dict[str, Any]
) -> dict[str, Any]:
    """Build the private-chat assistant once its dependencies exist.

    The assistant needs ingestion, search, urgency and call escalation, so it
    is constructed after the flat module pass and skipped when any input is
    missing. This keeps ``main.py`` runnable while modules are still landing.
    """

    required = ("message_ingestor", "message_search", "urgency", "calls")
    if any(key not in built for key in required):
        return {}
    try:
        module = importlib.import_module("src.personal_assistant")
        assistant = module.PersonalAssistant(
            settings,
            db,
            built["message_ingestor"],
            built["message_search"],
            built["urgency"],
            built["calls"],
        )
    except Exception:
        return {}
    return {_ASSISTANT_KEY: assistant}


def build_app(settings: Settings | None = None) -> dict[str, Any]:
    """Build the offline application container.

    Args:
        settings: Optional pre-built settings; loaded from the environment
            when omitted.

    Returns:
        A dictionary with ``settings``, an initialized ``db``, and any feature
        modules that could be constructed without network access.
    """

    resolved = settings or load_settings()
    db = Database(resolved.database_path)
    db.initialize()
    app: dict[str, Any] = {"settings": resolved, "db": db}
    app.update(_build_optional_modules(resolved, db))
    return app


def _calls_configured(app: dict[str, Any]) -> bool:
    """Return whether call escalation has every credential it needs."""

    calls = app.get("calls")
    try:
        return bool(calls is not None and calls.enabled())
    except Exception:
        return False


def main() -> int:
    """Print a short offline status report and return an exit code."""

    settings = load_settings()
    app = build_app(settings)
    db: Database = app["db"]

    tables = db.query(
        "SELECT name FROM sqlite_master "
        "WHERE type = 'table' AND name NOT LIKE 'sqlite_%' ORDER BY name"
    )
    names = [row["name"] for row in tables]
    extras = sorted(key for key in app if key not in {"settings", "db"})

    print("JumnuyBot - Sprint 3 foundation (SCRUM-38)")
    print(f"  bot username: @{settings.bot_username}")
    print(f"  database: {settings.database_path}")
    print(f"  tables ({len(names)}): {', '.join(names)}")
    print(f"  optional modules: {', '.join(extras) if extras else 'none'}")
    print("  assistant keyboard: " + (
        f"{len(MENU_BUTTONS)} buttons" if _ASSISTANT_KEY in app else "unavailable"
    ))
    print("  call escalation: " + ("configured" if _calls_configured(app) else "dry-run"))
    print("  conversation digest: " + ("available" if "digest" in app else "unavailable"))
    print("  mode: offline (no Telegram or Rayu network calls made)")

    db.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
