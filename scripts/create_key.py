"""Create an API key.

Usage: python -m scripts.create_key team-a [--models fast,best] [--rpm 60] [--tpm 100000]
"""

import argparse
import asyncio

import asyncpg

from gateway.auth import create_key
from gateway.config import Settings


async def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("tenant")
    parser.add_argument("--models", type=lambda s: s.split(","))
    parser.add_argument("--rpm", type=int, default=60)
    parser.add_argument("--tpm", type=int, default=100_000)
    args = parser.parse_args()
    conn = await asyncpg.connect(Settings().database_url)
    try:
        key = await create_key(conn, args.tenant, args.rpm, args.tpm, args.models)
    finally:
        await conn.close()
    print(f"tenant_id {key['tenant_id']}\nAPI key (shown once): {key['api_key']}")


if __name__ == "__main__":
    asyncio.run(main())
