"""An HTTPS-only route from an offline model sandbox to the provider."""

from __future__ import annotations

import asyncio
import contextlib
import sys
from collections.abc import AsyncIterator
from pathlib import Path

_SOCKET = "/run/model-proxy.sock"
_PROVIDER = b"api.anthropic.com:443"
_LISTEN = 18080


async def _copy(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
    while data := await reader.read(65536):
        writer.write(data)
        await writer.drain()
    writer.write_eof()


async def _tunnel(
    reader: asyncio.StreamReader,
    writer: asyncio.StreamWriter,
    upstream: asyncio.StreamReader,
    downstream: asyncio.StreamWriter,
) -> None:
    try:
        async with asyncio.TaskGroup() as group:
            group.create_task(_copy(reader, downstream))
            group.create_task(_copy(upstream, writer))
    except* OSError:
        pass
    finally:
        downstream.close()


async def _connect_provider(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
    try:
        async with asyncio.timeout(10):
            request = await reader.readuntil(b"\r\n\r\n")
            line = request.split(b"\r\n", 1)[0].split()
            if line not in ([b"CONNECT", _PROVIDER, b"HTTP/1.0"], [b"CONNECT", _PROVIDER, b"HTTP/1.1"]):
                writer.write(b"HTTP/1.1 403 Forbidden\r\nConnection: close\r\n\r\n")
                await writer.drain()
                return
            upstream, downstream = await asyncio.open_connection("api.anthropic.com", 443)
        writer.write(b"HTTP/1.1 200 Connection Established\r\n\r\n")
        await _tunnel(reader, writer, upstream, downstream)
    except (OSError, TimeoutError, asyncio.IncompleteReadError, asyncio.LimitOverrunError):
        pass
    finally:
        writer.close()


@contextlib.asynccontextmanager
async def provider_proxy(socket: Path) -> AsyncIterator[None]:
    """Allow only the native model endpoint through the sandbox's Unix socket."""
    if sys.platform == "win32":
        raise OSError("Council proxy requires Unix-domain sockets")
    clients: set[asyncio.Task[None]] = set()

    def accept(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        task = asyncio.create_task(_connect_provider(reader, writer))
        clients.add(task)
        task.add_done_callback(clients.discard)

    server = await asyncio.start_unix_server(accept, path=socket, limit=8192)
    try:
        yield
    finally:
        server.close()
        for task in clients:
            task.cancel()
        await asyncio.gather(*clients, return_exceptions=True)
        await server.wait_closed()


async def _forward(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
    if sys.platform == "win32":
        raise OSError("Council proxy requires Unix-domain sockets")
    try:
        upstream, downstream = await asyncio.open_unix_connection(_SOCKET)
        await _tunnel(reader, writer, upstream, downstream)
    except OSError:
        pass
    finally:
        writer.close()


async def _run(argv: list[str]) -> int:
    server = await asyncio.start_server(_forward, "127.0.0.1", _LISTEN)
    async with server:
        process = await asyncio.create_subprocess_exec(*argv)
        return await process.wait()


if __name__ == "__main__":
    sys.exit(asyncio.run(_run(sys.argv[1:])))
