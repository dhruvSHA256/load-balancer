import argparse
import asyncio
from backend.BackendServer import close_writer


async def handle_client(reader, writer, delay=0):
    try:
        header = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), 5)
        request = header.split(b"\r\n", 1)[0].split()
        if len(request) != 3 or request[0] != b"GET":
            status, body = "400 Bad Request", b"expected a GET request"
        elif request[1] == b"/health":
            status, body = "200 OK", b"up"
        else:
            host, port = writer.get_extra_info("sockname")[:2]
            status, body = "200 OK", f"hello from {host}:{port}".encode()
            if delay:
                await asyncio.sleep(delay)
        writer.write(
            f"HTTP/1.1 {status}\r\nContent-Length: {len(body)}\r\nConnection: close\r\n\r\n".encode()
            + body
        )
        await writer.drain()
    except (
        OSError,
        asyncio.TimeoutError,
        asyncio.IncompleteReadError,
        asyncio.LimitOverrunError,
    ):
        pass
    finally:
        await close_writer(writer)


async def serve(host, port, delay):
    server = await asyncio.start_server(
        lambda r, w: handle_client(r, w, delay), host, port
    )
    print(f"Listening on {server.sockets[0].getsockname()}", flush=True)
    async with server:
        await server.serve_forever()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("port", nargs="?", type=int, default=5001)
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument(
        "--delay", type=float, default=0, help="Application response delay in seconds"
    )
    args = parser.parse_args()
    if not 0 <= args.port <= 65535 or not 0 <= args.delay < float("inf"):
        parser.error("port must be 0..65535 and delay must be finite and nonnegative")
    try:
        asyncio.run(serve(args.host, args.port, args.delay))
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
