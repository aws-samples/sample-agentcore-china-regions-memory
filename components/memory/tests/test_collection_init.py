"""Several replicas starting at once must not race on creating mem0's pgvector table."""
import dataclasses
from concurrent.futures import ThreadPoolExecutor

import psycopg


def test_concurrent_build_creates_collection_once(stack, postgres_url):
    from agentcore_cn_memory.config import Settings
    from agentcore_cn_memory.engine import build_mem0

    settings = dataclasses.replace(Settings(), mem0_collection="race_test_records")
    with ThreadPoolExecutor(max_workers=4) as pool:
        list(pool.map(lambda _: build_mem0(settings), range(4)))   # raises if any replica fails

    with psycopg.connect(postgres_url) as conn:
        assert conn.execute("SELECT to_regclass('race_test_records')").fetchone()[0] is not None
