import asyncio
import socket

from scripts.balance import serve


def entry_port(server) -> int:
    # Port 0 gives IPv4 and IPv6 a different port each, and the tests connect over IPv4.
    return next(s.getsockname()[1] for s in server.sockets if s.family == socket.AF_INET)


async def test_connections_are_shared_and_dead_instances_skipped(monkeypatch):
    dialled = []
    connect = asyncio.open_connection

    async def echo(reader, writer):
        writer.write(await reader.read(100))
        writer.close()

    async def dial(address, port):  # 10.0.0.2 is down, the others lead to the echo server
        dialled.append(address)
        if address == "10.0.0.2":
            raise ConnectionRefusedError
        return await connect("127.0.0.1", port)

    async def resolve(host, port, **_):
        return [(0, 0, 0, "", (f"10.0.0.{n}", port)) for n in (1, 2, 3)]

    source = await asyncio.start_server(echo, "127.0.0.1", 0)
    async with await serve("gateway", source.sockets[0].getsockname()[1], 0) as balancer:
        entry = entry_port(balancer)
        monkeypatch.setattr(asyncio.get_running_loop(), "getaddrinfo", resolve)
        monkeypatch.setattr(asyncio, "open_connection", dial)
        for _ in range(3):
            reader, writer = await connect("127.0.0.1", entry)
            writer.write(b"hello")
            assert await asyncio.wait_for(reader.read(), 3) == b"hello"
            writer.close()
    source.close()
    assert dialled == ["10.0.0.1", "10.0.0.2", "10.0.0.3", "10.0.0.3"]


async def test_closing_the_client_closes_the_upstream():
    closed = asyncio.Event()

    async def upstream(reader, writer):
        await reader.read()
        closed.set()
        writer.close()

    source = await asyncio.start_server(upstream, "127.0.0.1", 0)
    port = source.sockets[0].getsockname()[1]
    async with await serve("127.0.0.1", port, 0) as balancer:
        _, writer = await asyncio.open_connection("127.0.0.1", entry_port(balancer))
        writer.close()
        await asyncio.wait_for(closed.wait(), 3)
    source.close()
