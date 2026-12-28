"""Entry point: python -m awards_bot"""

from __future__ import annotations

import sys

from .bot import run_bot
from .config import ConfigError, load_settings
from .logging_setup import configure_logging


def main() -> int:
    try:
        from dotenv import load_dotenv

        load_dotenv(override=False)
    except ImportError:  # pragma: no cover
        pass

    try:
        settings = load_settings()
    except ConfigError as exc:
        print(f"Configurazione non valida: {exc}", file=sys.stderr)
        return 2

    configure_logging(settings.log_level, settings.secret_values())
    try:
        run_bot(settings)
    except KeyboardInterrupt:
        return 0
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
