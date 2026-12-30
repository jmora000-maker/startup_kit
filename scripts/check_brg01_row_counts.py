"""Manual, one-off read-only row-count verification script for BRG-01 Cloud SQL tables.

This script is intended to be executed ONLY as a manual Cloud Run Job inside
`cloudrun-vpc` (since `pg16-private` is private-IP-only). It is never invoked
automatically by the Streamlit app, `facts.py`, deploy scripts, or container
startup.

Checks performed (strictly read-only):
1. Connect via the shared `src.storage.cloud_sql_client` engine/connector
   (`pg8000` + IAM auth + private IP to `pg16-private`).
2. Run `SELECT COUNT(*)` against all five BRG-01 tables:
   `project_baselines`, `schedule_rows`, `schedule_row_predecessors`,
   `deck_snapshots`, `change_log`.
3. Run `SELECT run_id, created_at FROM project_baselines ORDER BY created_at DESC LIMIT 5`
   to display the most recent run(s).
"""

from __future__ import annotations

import logging
import sys
from pathlib import Path
from typing import Any, List, Optional, Tuple

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from sqlalchemy import Engine, text

from src.storage.cloud_sql_client import (
    close_cloud_sql_connector,
    get_cloud_sql_engine,
)

logger = logging.getLogger("brg01_row_counts")
BRG01_TABLES = (
    "project_baselines",
    "schedule_rows",
    "schedule_row_predecessors",
    "deck_snapshots",
    "change_log",
)
RECENT_RUNS_LIMIT = 5
RECENT_RUNS_QUERY = text(
    f"SELECT run_id, created_at FROM project_baselines "
    f"ORDER BY created_at DESC LIMIT {RECENT_RUNS_LIMIT}"
)


def _ensure_info_logging() -> None:
    """Ensure INFO logs from this script and root logger are not suppressed."""
    logger.disabled = False
    logger.setLevel(logging.INFO)
    root_logger = logging.getLogger()
    if root_logger.level == logging.NOTSET or root_logger.level > logging.INFO:
        root_logger.setLevel(logging.INFO)


def _flush_logs() -> None:
    """Flush all active logging handlers and stderr so Cloud Run captures final lines."""
    for handler in logging.getLogger().handlers:
        try:
            handler.flush()
        except Exception:
            pass
    for handler in logger.handlers:
        try:
            handler.flush()
        except Exception:
            pass
    sys.stderr.flush()


def fetch_table_row_counts(
    engine: Engine,
    tables: tuple[str, ...] = BRG01_TABLES,
) -> dict[str, int]:
    """Query `SELECT COUNT(*)` for each BRG-01 table using a read-only connection."""
    counts: dict[str, int] = {}
    with engine.connect() as connection:
        for table_name in tables:
            count = int(connection.execute(text(f"SELECT COUNT(*) FROM {table_name}")).scalar_one())
            counts[table_name] = count
            logger.info("Row count for %s: %d", table_name, count)
    return counts


def fetch_recent_runs(
    engine: Engine,
    limit: int = RECENT_RUNS_LIMIT,
) -> List[Tuple[Any, Any]]:
    """Query the most recent `project_baselines` rows ordered by `created_at DESC`."""
    query = RECENT_RUNS_QUERY if limit == RECENT_RUNS_LIMIT else text(
        "SELECT run_id, created_at FROM project_baselines "
        "ORDER BY created_at DESC LIMIT :limit"
    )
    params = None if limit == RECENT_RUNS_LIMIT else {"limit": limit}
    with engine.connect() as connection:
        if params is None:
            rows = connection.execute(query).all()
        else:
            rows = connection.execute(query, params).all()
    results = [(row[0], row[1]) for row in rows]
    logger.info(
        "Recent project_baselines runs (limit %d): %d row(s) returned.",
        limit,
        len(results),
    )
    for run_id, created_at in results:
        logger.info("Recent run: run_id=%s, created_at=%s", run_id, created_at)
    return results


def main(argv: Optional[List[str]] = None) -> int:
    """Connect read-only via the shared Cloud SQL connector and log row counts + recent runs."""
    del argv  # Reserved for CLI compatibility; no arguments are currently accepted.
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s [%(name)s] %(message)s",
    )
    _ensure_info_logging()

    current_step = "initialization"
    engine: Optional[Engine] = None
    try:
        current_step = "connect to Cloud SQL"
        logger.info("Starting BRG-01 read-only row-count check.")
        engine = get_cloud_sql_engine(pool_size=1, max_overflow=0)

        current_step = "query table row counts"
        fetch_table_row_counts(engine)

        current_step = "query recent project_baselines runs"
        fetch_recent_runs(engine)

        logger.info("BRG-01 row-count verification completed successfully.")
        return 0
    except Exception:
        logger.exception("BRG-01 row-count verification failed during step: %s", current_step)
        return 1
    finally:
        if engine is not None:
            engine.dispose()
        close_cloud_sql_connector()
        _flush_logs()


if __name__ == "__main__":
    code = main()
    logging.shutdown()
    sys.stderr.flush()
    sys.exit(code)
