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


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(prog="agentcore-cn-memory")
    parser.add_argument("command", choices=["api", "worker", "migrate"])
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    settings = Settings()

    if args.command == "migrate":
        from .db import Database

        Database(settings.database_url, max_size=1).migrate()
        return

    db, records = _components(settings)
    if args.command == "api":
        import uvicorn

        from .app import create_app
        from .auth import Authenticator
        from .service import MemoryService

        app = create_app(MemoryService(db, records, settings), Authenticator(settings))
        uvicorn.run(app, host="0.0.0.0", port=settings.port, log_level="info")
    else:
        from .llm import build_chat
        from .worker import ExtractionWorker

        ExtractionWorker(db, records, build_chat(settings), settings).run_forever()


if __name__ == "__main__":
    main()
