import asyncio
import logging

from gateway.auth import DB_ERRORS

log = logging.getLogger("gateway")
EXPIRED = [
    "DELETE FROM request_payloads WHERE expires_at < now()",
    "DELETE FROM cache_entries WHERE expires_at < now()",
]


async def clean_once(db) -> None:
    for statement in EXPIRED:
        await db.execute(statement)


async def clean_forever(db, every_s: float = 3600) -> None:
    while True:
        try:
            await clean_once(db)
        except DB_ERRORS as exc:
            log.error("cleanup failed, will retry: %s", type(exc).__name__)
        await asyncio.sleep(every_s)
