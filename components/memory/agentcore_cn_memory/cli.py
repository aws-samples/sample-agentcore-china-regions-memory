"""Entry point: ``agentcore-cn-memory api|worker|migrate``."""

from __future__ import annotations

import argparse
import logging

from .config import Settings


def _components(settings: Settings):
    from .db import Database
    from .engine import RecordStore, build_mem0

    db = Database(settings.database_url)
    db.migrate()
    return db, RecordStore(build_mem0(settings), settings)


def configure_logging() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    # httpx logs every request URL at INFO. The caller-identity check fetches the caller's presigned STS URL, which is a
    # short-lived bearer credential, so it must never reach the logs.
    for name in ("httpx", "httpcore", "httpx2"):  # httpx2: HTTP client used by newer openai releases
        logging.getLogger(name).setLevel(logging.WARNING)


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(prog="agentcore-cn-memory")
    parser.add_argument("command", choices=["api", "worker", "migrate"])
    args = parser.parse_args(argv)
    configure_logging()
    settings = Settings()

    if args.command == "migrate":
        from .db import Database

        Database(settings.database_url, max_size=1).migrate()
        return

    missing = settings.missing_model_settings()
    if missing:
        raise SystemExit(f"set {', '.join(missing)}: any OpenAI-compatible chat and embedding endpoint")
    if not settings.auth_disabled and not settings.allowed_principals:
        logging.getLogger(__name__).warning(
            "MEMORY_ALLOWED_PRINCIPALS is empty: every request will be denied (fail closed)")
    db, records = _components(settings)
    if args.command == "api":
        import uvicorn

        from .app import create_app
        from .auth import Authenticator
        from .service import MemoryService

        app = create_app(MemoryService(db, records, settings), Authenticator(settings))
        uvicorn.run(app, host=settings.host, port=settings.port, log_level="info")
    else:
        from .llm import build_chat
        from .worker import ExtractionWorker

        ExtractionWorker(db, records, build_chat(settings), settings).run_forever()


if __name__ == "__main__":
    main()
