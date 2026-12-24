"""Apply migrations/*.sql in order. Usage: python -m gateway.migrate"""

import asyncio
import os
from pathlib import Path

import asyncpg

MIGRATIONS = Path(__file__).parent.parent / "migrations"


async def migrate(database_url: str) -> list[str]:
    conn = await asyncpg.connect(database_url)
    try:
        # Two instances starting together must not run the same DDL at once.
        await conn.execute("SELECT pg_advisory_lock(727001)")
        applied = []
        for path in sorted(MIGRATIONS.glob("*.sql")):
            await conn.execute(path.read_text())
            applied.append(path.name)
        return applied
    finally:
        await conn.close()


if __name__ == "__main__":
    url = os.getenv("DATABASE_URL", "postgresql://gateway:gateway@localhost:5433/gateway")
    print("applied:", ", ".join(asyncio.run(migrate(url))) or "nothing")
