"""Manual, one-off migration runner for BRG-01 Cloud SQL (PostgreSQL 16) setup.

This script is intended to be executed ONLY as a manual Cloud Run Job inside
`cloudrun-vpc` (since `pg16-private` is private-IP-only). It is never invoked
automatically by the Streamlit app, `facts.py`, deploy scripts, or container
startup.

Steps performed:
1. Run `alembic upgrade head` programmatically via Alembic's Python API so errors
   surface as real Python exceptions/tracebacks.
2. Execute the documented PostgreSQL `GRANT` statements using the shared
   `src.storage.cloud_sql_client` engine/connector (`pg8000` + IAM auth + private IP).

Both `alembic upgrade head` and PostgreSQL `GRANT` / `ALTER DEFAULT PRIVILEGES`
statements are idempotent, so re-running this script is safe and intentional.
"""

from __future__ import annotations

import logging
import sys
from pathlib import Path
from typing import List, Optional

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from alembic import command
from alembic.config import Config
from sqlalchemy import Engine, text

from src.storage.cloud_sql_client import (
    close_cloud_sql_connector,
    get_cloud_sql_engine,
    resolve_iam_user,
)

logger = logging.getLogger("brg01_migration")
ALEMBIC_INI_PATH = REPO_ROOT / "alembic.ini"


def build_grant_statements(iam_user: str) -> List[str]:
    """Build the idempotent BRG-01 PostgreSQL GRANT statements for `iam_user`."""
    quoted_user = '"' + iam_user.replace('"', '""') + '"'
    # PostgreSQL GRANT and ALTER DEFAULT PRIVILEGES ... GRANT are idempotent,
    # so re-running these statements after subsequent runs is safe.
    return [
        f"GRANT USAGE ON SCHEMA public TO {quoted_user}",
        f"GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA public TO {quoted_user}",
        f"GRANT USAGE, SELECT ON ALL SEQUENCES IN SCHEMA public TO {quoted_user}",
        f"ALTER DEFAULT PRIVILEGES IN SCHEMA public GRANT SELECT, INSERT, UPDATE, DELETE ON TABLES TO {quoted_user}",
        f"ALTER DEFAULT PRIVILEGES IN SCHEMA public GRANT USAGE, SELECT ON SEQUENCES TO {quoted_user}",
    ]


def run_alembic_upgrade(alembic_ini_path: Path = ALEMBIC_INI_PATH, revision: str = "head") -> None:
    """Run Alembic migrations programmatically to `revision`."""
    logger.info("Step 1/2: Running Alembic upgrade to '%s' using %s", revision, alembic_ini_path)
    alembic_cfg = Config(str(alembic_ini_path))
    try:
        command.upgrade(alembic_cfg, revision)
    finally:
        # alembic/env.py invokes logging.config.fileConfig(), which defaults to
        # disable_existing_loggers=True and would otherwise silence this logger.
        logger.disabled = False
    logger.info("Step 1/2: Alembic upgrade to '%s' succeeded.", revision)


def apply_iam_grants(engine: Engine, iam_user: str) -> List[str]:
    """Execute the idempotent IAM GRANT statements via the shared SQLAlchemy engine."""
    statements = build_grant_statements(iam_user)
    logger.info(
        "Step 2/2: Applying %d idempotent GRANT statement(s) for IAM user '%s'",
        len(statements),
        iam_user,
    )
    with engine.begin() as connection:
        for stmt in statements:
            logger.info("Executing: %s", stmt)
            connection.execute(text(stmt))
    logger.info("Step 2/2: GRANT statements succeeded for IAM user '%s'.", iam_user)
    return statements


def main(argv: Optional[List[str]] = None) -> int:
    """Run Alembic upgrade head followed by idempotent IAM GRANT statements."""
    del argv  # Reserved for CLI compatibility; no arguments are currently accepted.
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s [%(name)s] %(message)s",
    )

    current_step = "initialization"
    engine: Optional[Engine] = None
    try:
        current_step = "alembic upgrade head"
        run_alembic_upgrade()

        current_step = "apply IAM grants"
        iam_user = resolve_iam_user()
        engine = get_cloud_sql_engine(pool_size=1, max_overflow=0)
        apply_iam_grants(engine, iam_user)

        logger.info("BRG-01 migration runner completed successfully.")
        return 0
    except Exception:
        logger.exception("BRG-01 migration runner failed during step: %s", current_step)
        return 1
    finally:
        if engine is not None:
            engine.dispose()
        close_cloud_sql_connector()


if __name__ == "__main__":
    sys.exit(main())
