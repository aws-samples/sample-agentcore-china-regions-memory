"""Service settings, read once from environment variables (see README for the full list)."""

from __future__ import annotations

import os
from dataclasses import dataclass, field


def _env(name: str, default: str | None = None) -> str | None:
    value = os.environ.get(name)
    return value if value not in (None, "") else default


def _bool(name: str, default: bool = False) -> bool:
    return (_env(name, str(default)) or "").lower() in ("1", "true", "yes")


def _database_url() -> str:
    """DATABASE_URL, or one built from PG* variables (ECS injects the Aurora secret fields separately)."""
    url = _env("DATABASE_URL")
    if url:
        return url
    if _env("PGHOST"):
        from urllib.parse import quote

        user, password = quote(_env("PGUSER", "postgres"), safe=""), quote(_env("PGPASSWORD", ""), safe="")
        return f"postgresql://{user}:{password}@{_env('PGHOST')}:{_env('PGPORT', '5432')}/{_env('PGDATABASE', 'agentcore_memory')}"
    return "postgresql://postgres:postgres@localhost:5432/agentcore_memory"


def _list(name: str) -> list[str]:
    return [item.strip() for item in (_env(name, "") or "").split(",") if item.strip()]


@dataclass(frozen=True)
class Settings:
    database_url: str = field(default_factory=_database_url)
    region: str = field(default_factory=lambda: _env("AWS_REGION", "cn-north-1"))
    account_id: str = field(default_factory=lambda: _env("MEMORY_ACCOUNT_ID", "000000000000"))
    # Loopback by default; the container image sets HOST=0.0.0.0 so the internal ALB can reach the task.
    host: str = field(default_factory=lambda: _env("HOST", "127.0.0.1"))
    port: int = field(default_factory=lambda: int(_env("PORT", "8080")))

    auth_disabled: bool = field(default_factory=lambda: _bool("MEMORY_AUTH_DISABLED"))
    allowed_principals: list[str] = field(default_factory=lambda: _list("MEMORY_ALLOWED_PRINCIPALS"))

    llm_provider: str = field(default_factory=lambda: _env("LLM_PROVIDER", "openai"))
    llm_base_url: str | None = field(default_factory=lambda: _env("LLM_BASE_URL"))
    llm_api_key: str | None = field(default_factory=lambda: _env("LLM_API_KEY"))
    llm_model: str | None = field(default_factory=lambda: _env("LLM_MODEL"))
    embedding_provider: str = field(default_factory=lambda: _env("EMBEDDING_PROVIDER", _env("LLM_PROVIDER", "openai")))
    embedding_base_url: str | None = field(default_factory=lambda: _env("EMBEDDING_BASE_URL", _env("LLM_BASE_URL")))
    embedding_api_key: str | None = field(default_factory=lambda: _env("EMBEDDING_API_KEY", _env("LLM_API_KEY")))
    embedding_model: str | None = field(default_factory=lambda: _env("EMBEDDING_MODEL"))
    embedding_dims: int = field(default_factory=lambda: int(_env("EMBEDDING_DIMS", "1024")))
    # Sent to the LLM only when set: newer models (e.g. Claude Sonnet 5.x) reject `temperature`.
    llm_temperature: float | None = field(default_factory=lambda: float(v) if (v := _env("LLM_TEMPERATURE")) else None)

    def __post_init__(self) -> None:
        # Only OpenAI-compatible endpoints are supported. Global-region Bedrock would need long-term access keys in
        # the China Regions, which this sample does not use.
        for name in ("llm_provider", "embedding_provider"):
            if getattr(self, name) != "openai":
                raise ValueError(f"{name.upper()}={getattr(self, name)!r} is not supported; use 'openai' "
                                 "(any OpenAI-compatible endpoint reachable from the VPC)")

    def missing_model_settings(self) -> list[str]:
        """Model settings the api / worker need. No vendor is assumed: endpoint and model names are always explicit."""
        required = {"LLM_BASE_URL": self.llm_base_url, "LLM_MODEL": self.llm_model,
                    "EMBEDDING_BASE_URL (or LLM_BASE_URL)": self.embedding_base_url, "EMBEDDING_MODEL": self.embedding_model}
        return [name for name, value in required.items() if not value]

    mem0_collection: str = field(default_factory=lambda: _env("MEM0_COLLECTION", "agentcore_memory_records"))
    list_scan_limit: int = field(default_factory=lambda: int(_env("MEMORY_LIST_SCAN_LIMIT", "10000")))
    # "prefix" (botocore API docs) or "exact" (what recent bedrock-agentcore SDK docstrings describe for `namespace`)
    namespace_match: str = field(default_factory=lambda: _env("MEMORY_NAMESPACE_MATCH", "prefix"))
    search_threshold: float = field(default_factory=lambda: float(_env("MEMORY_SEARCH_THRESHOLD", "0.0")))

    extraction_delay_seconds: float = field(default_factory=lambda: float(_env("EXTRACTION_DELAY_SECONDS", "5")))
    worker_poll_seconds: float = field(default_factory=lambda: float(_env("WORKER_POLL_SECONDS", "2")))
    worker_max_attempts: int = field(default_factory=lambda: int(_env("WORKER_MAX_ATTEMPTS", "3")))
    # Expired-event cleanup (eventExpiryDuration): run interval and rows deleted per transaction.
    housekeeping_seconds: float = field(default_factory=lambda: float(_env("HOUSEKEEPING_SECONDS", "600")))
    expiry_batch_size: int = field(default_factory=lambda: int(_env("EXPIRY_BATCH_SIZE", "1000")))

    @property
    def partition(self) -> str:
        return "aws-cn" if self.region.startswith("cn-") else "aws"

    def memory_arn(self, memory_id: str) -> str:
        return f"arn:{self.partition}:bedrock-agentcore:{self.region}:{self.account_id}:memory/{memory_id}"
