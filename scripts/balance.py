"""Share TCP connections between the instances of a service: python -m scripts.balance gateway:8000 8000

shortcut: no TLS, health checks or access log. Use your platform's load balancer or nginx in production.
"""

import asyncio
import itertools
import socket
import sys


async def pump(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
    try:
        while data := await reader.read(65536):
            writer.write(data)
            await writer.drain()
    except OSError:
        pass
    finally:
        # When one side leaves, so must the other: the gateway then stops paying for the answer.
        writer.close()


async def serve(host: str, port: int, listen: int) -> asyncio.Server:
    turn = itertools.count()

    async def handle(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            # Docker's DNS returns one address per running instance.
            found = await asyncio.get_running_loop().getaddrinfo(host, port, type=socket.SOCK_STREAM)
            addresses = sorted({address[4][0] for address in found})
        except OSError:
            addresses = []
        start = next(turn)
        for n in range(len(addresses)):
            address = addresses[(start + n) % len(addresses)]
            try:
                async with asyncio.timeout(2):
                    upstream = await asyncio.open_connection(address, port)
            except OSError:  # includes TimeoutError
                continue
            await asyncio.gather(pump(reader, upstream[1]), pump(upstream[0], writer))
            return
        writer.close()

    return await asyncio.start_server(handle, port=listen)


async def main(target: str, listen: str) -> None:
    host, port = target.rsplit(":", 1)
    async with await serve(host, int(port), int(listen)) as server:
        await server.serve_forever()


if __name__ == "__main__":
    asyncio.run(main(*sys.argv[1:]))
