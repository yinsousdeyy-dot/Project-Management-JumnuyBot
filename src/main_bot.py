"""Process entrypoint for the live JumnuyBot (SCRUM-46).

Run it from the repository root with ``python -m src.main_bot``. The token is
read from ``TELEGRAM_BOT_TOKEN`` (or ``.env``) when the bot starts, never at
import time, and is never printed.
"""

from __future__ import annotations

import logging
import sys

from src.config import load_settings
from src.health import start_health_server
from src.logging_setup import JsonFormatter, configure_logging
from src.telegram_bot import missing_token_message, run

__all__ = ["main"]

logger = logging.getLogger(__name__)


def _stderr_is_json() -> bool:
    """Return whether ``configure_logging`` installed a JSON stderr handler.

    A JSON shipper reads stderr line by line, so a bare plain-text message
    would corrupt the stream; the human-readable fallback is therefore only
    printed when the installed handler is not a :class:`JsonFormatter`.
    """

    return any(
        isinstance(handler.formatter, JsonFormatter)
        for handler in logging.getLogger().handlers
    )


def main() -> int:
    """Start long polling and return the process exit code.

    The token is validated before the health server is started, so a
    misconfigured install never binds a port. Failures are reported as one
    log line (and, outside JSON mode, the same line on stderr) instead of a
    traceback. Neither path can print the token.

    Returns:
        ``0`` after a clean shutdown, ``1`` when the runner fails, ``2`` when
        ``TELEGRAM_BOT_TOKEN`` is missing.
    """

    configure_logging(level=logging.INFO)
    settings = load_settings()

    message = missing_token_message(settings)
    if message is not None:
        logger.error("%s", message)
        if not _stderr_is_json():
            print(message, file=sys.stderr)
        return 2

    health_server = start_health_server(settings)
    try:
        run()
    except KeyboardInterrupt:
        # Ctrl-C is a normal way to stop long polling; let it propagate so the
        # caller (and the interpreter) still report the interrupt as usual.
        raise
    except Exception as exc:  # noqa: BLE001 - one clean line, never a traceback
        logger.error("%s", exc)
        return 1
    finally:
        if health_server is not None:
            health_server.shutdown()
            health_server.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
