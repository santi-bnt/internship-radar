"""Create a schema-only PostgreSQL dump without placing the Neon URL in argv/logs."""

from __future__ import annotations

import argparse
import os
import subprocess
from pathlib import Path

from sqlalchemy.engine import make_url

from app.core.config import settings
from app.db.url import normalize_database_url


LIBPQ_ENV = {
    "sslmode": "PGSSLMODE",
    "sslrootcert": "PGSSLROOTCERT",
    "sslcert": "PGSSLCERT",
    "sslkey": "PGSSLKEY",
    "connect_timeout": "PGCONNECT_TIMEOUT",
    "application_name": "PGAPPNAME",
    "options": "PGOPTIONS",
    "target_session_attrs": "PGTARGETSESSIONATTRS",
    "channel_binding": "PGCHANNELBINDING",
}


def libpq_environment(database_url: str) -> dict[str, str]:
    url = make_url(normalize_database_url(database_url))
    if url.get_backend_name() != "postgresql":
        raise SystemExit("DATABASE_URL must target PostgreSQL; refusing schema dump.")
    environment = os.environ.copy()
    for key, value in {
        "PGHOST": url.host,
        "PGPORT": str(url.port or 5432),
        "PGDATABASE": url.database,
        "PGUSER": url.username,
        "PGPASSWORD": url.password,
    }.items():
        if value is not None:
            environment[key] = value
    for key, env_name in LIBPQ_ENV.items():
        value = url.query.get(key)
        if value is not None:
            environment[env_name] = str(value)
    return environment


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", required=True, type=Path)
    args = parser.parse_args(argv)
    environment = libpq_environment(settings.database_url)
    try:
        result = subprocess.run(
            [
                "pg_dump",
                "--schema-only",
                "--schema=public",
                "--no-owner",
                "--no-privileges",
                "--no-comments",
                "--file",
                str(args.output),
            ],
            env=environment,
            capture_output=True,
            text=True,
            check=False,
        )
    except OSError as error:
        raise SystemExit(f"Unable to launch pg_dump ({type(error).__name__}); no credentials emitted.")
    if result.returncode:
        raise SystemExit(f"Schema-only Neon dump failed with pg_dump exit code {result.returncode}.")
    if not args.output.is_file() or args.output.stat().st_size == 0:
        raise SystemExit("Schema-only Neon dump is empty; refusing clone validation.")
    print("Created a schema-only dump; no table rows or connection credentials were emitted.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
