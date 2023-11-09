import argparse
import signal
import socket
import threading
import time


def handle_client(client, address, delay=0, stop=None):
    try:
        client.settimeout(2)
        deadline = time.monotonic() + 2
        header = bytearray()
        while b"\r\n\r\n" not in header:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return
            client.settimeout(remaining)
            chunk = client.recv(1024)
            if not chunk:
                return  # An empty client closes only its own connection.
            header.extend(chunk)
            if len(header) > 8192:
                return
        first = bytes(header).split(b"\r\n", 1)[0].split()
        if len(first) != 3 or first[0] != b"GET":
            return
        health = first[1] == b"/health"
        if delay and not health:
            if (stop or threading.Event()).wait(delay):
                return
        body = b"up" if health else f"hello from {address[0]}:{address[1]}".encode()
        client.sendall(
            f"HTTP/1.1 200 OK\r\nContent-Length: {len(body)}\r\nConnection: close\r\n\r\n".encode()
            + body
        )
    except OSError:
        pass
    finally:
        client.close()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("port", type=int, nargs="?", default=5001)
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--delay", type=float, default=0)
    args = parser.parse_args()
    stop = threading.Event()
    for sig in (signal.SIGINT, signal.SIGTERM):
        signal.signal(sig, lambda *_: stop.set())
    workers = {}
    lock = threading.Lock()

    def run(client, address):
        try:
            handle_client(client, address, args.delay, stop)
        finally:
            with lock:
                workers.pop(threading.current_thread(), None)

    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as listener:
        listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        listener.bind((args.host, args.port))
        listener.listen(64)
        listener.settimeout(0.1)
        while not stop.is_set():
            try:
                client, _ = listener.accept()
            except socket.timeout:
                continue
            with lock:
                if len(workers) >= 64:
                    client.close()
                    continue
                thread = threading.Thread(
                    target=run, args=(client, listener.getsockname()), daemon=True
                )
                workers[thread] = client
                try:
                    thread.start()
                except BaseException:
                    workers.pop(thread)
                    client.close()
                    raise
    with lock:
        remaining = list(workers.items())
    for _, client in remaining:
        try:
            client.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass
    deadline = time.monotonic() + 2.1
    for thread, _ in remaining:
        thread.join(max(0, deadline - time.monotonic()))


if __name__ == "__main__":
    main()
