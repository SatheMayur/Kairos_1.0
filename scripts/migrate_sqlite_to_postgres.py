"""One-time data migration: local SQLite recruitment.db → Postgres.

Copies every table defined in app.models, preserving primary keys, then resets
the Postgres sequences so new inserts continue after the migrated IDs.

Usage (from the repo root):
    python scripts/migrate_sqlite_to_postgres.py "postgresql://kairos:PASS@localhost:5432/kairos" --no-ssl
    python scripts/migrate_sqlite_to_postgres.py "postgresql://user:pass@HOST/neondb"            # Neon (TLS on)

Options:
    --source PATH   SQLite file to read (default ./recruitment.db)
    --no-ssl        target Postgres has no TLS (local docker)
    --force         truncate non-empty target tables before copying

The target schema is created automatically (same create_all the app runs).
Safe to re-run: without --force it refuses to write into non-empty tables.
"""
from __future__ import annotations

import argparse
import asyncio
import re
import sys
from pathlib import Path

# repo root importable when run as "python scripts/..."
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from sqlalchemy import func, select, text  # noqa: E402
from sqlalchemy.ext.asyncio import create_async_engine  # noqa: E402

from app.database import Base, _import_models  # noqa: E402

BATCH = 500


def _target_url(raw: str) -> str:
    url = re.sub(r"^postgres(ql)?://", "postgresql+asyncpg://", raw)
    return re.sub(r"[?&]sslmode=[^&]*", "", url).rstrip("?")


async def migrate(source_db: str, target_dsn: str, use_ssl: bool, force: bool) -> None:
    _import_models()
    tables = Base.metadata.sorted_tables  # FK-safe insert order

    src = create_async_engine(f"sqlite+aiosqlite:///{source_db}", connect_args={"timeout": 30})
    tgt = create_async_engine(
        _target_url(target_dsn),
        connect_args={"ssl": "require"} if use_ssl else {},
    )

    async with tgt.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)

    total_rows = 0
    async with src.connect() as sconn:
        # Only copy tables that actually exist in the SQLite file
        existing = {
            row[0]
            for row in (
                await sconn.exec_driver_sql(
                    "SELECT name FROM sqlite_master WHERE type='table'"
                )
            ).fetchall()
        }

        for table in tables:
            if table.name not in existing:
                print(f"  skip   {table.name:<24} (not in source)")
                continue

            rows = [dict(r) for r in (await sconn.execute(select(table))).mappings()]

            async with tgt.begin() as tconn:
                count = (await tconn.execute(select(func.count()).select_from(table))).scalar()
                if count and not force:
                    print(f"  ABORT  {table.name} already has {count} rows on target. "
                          f"Re-run with --force to truncate and overwrite.")
                    raise SystemExit(1)
                if count and force:
                    await tconn.execute(text(f'TRUNCATE TABLE "{table.name}" CASCADE'))

                for i in range(0, len(rows), BATCH):
                    batch = rows[i : i + BATCH]
                    if batch:
                        await tconn.execute(table.insert(), batch)

            total_rows += len(rows)
            print(f"  copied {table.name:<24} {len(rows)} rows")

    # Reset sequences so the next INSERT doesn't collide with migrated IDs
    async with tgt.begin() as conn:
        for table in tables:
            pk = [c for c in table.primary_key.columns if c.autoincrement is not False]
            for col in pk:
                await conn.execute(
                    text(
                        "SELECT setval(pg_get_serial_sequence(:t, :c), "
                        f'COALESCE((SELECT MAX("{col.name}") FROM "{table.name}"), 0) + 1, false)'
                    ),
                    {"t": table.name, "c": col.name},
                )

    await src.dispose()
    await tgt.dispose()
    print(f"\nDone — {total_rows} rows migrated across {len(tables)} tables.")


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("target", help="Postgres DSN, e.g. postgresql://kairos:PASS@host:5432/kairos")
    ap.add_argument("--source", default="./recruitment.db", help="SQLite file (default ./recruitment.db)")
    ap.add_argument("--no-ssl", action="store_true", help="target Postgres has no TLS (local docker)")
    ap.add_argument("--force", action="store_true", help="truncate non-empty target tables first")
    args = ap.parse_args()

    if not Path(args.source).exists():
        raise SystemExit(f"Source SQLite file not found: {args.source}")

    asyncio.run(migrate(args.source, args.target, use_ssl=not args.no_ssl, force=args.force))


if __name__ == "__main__":
    main()
