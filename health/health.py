import http.client
import socket
import threading
import time
from threading import Thread
from typing import List

from backend.BackendServer import shutdown_socket


def get_server_heart_beat(server, settings):
    """TCP connect success, or HTTP(S) status 200; response bodies are ignored."""
    deadline = time.monotonic() + settings["health_check_timeout"]
    conn = None
    timer = None
    try:
        if settings["health_check_type"] == "tcp":
            with socket.create_connection(
                (server.host, server.port), timeout=settings["health_check_timeout"]
            ):
                return time.monotonic() < deadline

        connection = (
            http.client.HTTPSConnection
            if settings["health_check_type"] == "https"
            else http.client.HTTPConnection
        )
        # HTTPSConnection verifies certificate trust and hostname by default.
        conn = connection(
            server.host, server.port, timeout=settings["health_check_timeout"]
        )
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return False
        conn.timeout = remaining
        conn.connect()
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return False
        conn.sock.settimeout(remaining)
        # A per-read timeout alone can be defeated by trickling header bytes.
        watchdog = threading.Timer(remaining, shutdown_socket, args=(conn.sock,))
        watchdog.name = f"lb-health-deadline-{server.id}"
        watchdog.daemon = True
        watchdog.start()
        timer = watchdog
        endpoint = "/" + settings["health_endpoint"].lstrip("/")
        conn.request("GET", endpoint, headers={"Connection": "close"})
        with conn.getresponse() as response:
            return response.status == 200 and time.monotonic() < deadline
    except (OSError, http.client.HTTPException, ValueError):
        return False
    finally:
        if timer is not None:
            timer.cancel()
            timer.join()
        if conn is not None:
            conn.close()


def update_heartbeat(server, settings, stop):
    while not stop.wait(settings["health_check_delay"]):
        server.update_health_status(get_server_heart_beat(server, settings))


def check_health(servers, settings, stop) -> List[Thread]:
    threads = []
    for server in servers:
        thread = threading.Thread(
            target=update_heartbeat,
            args=(server, settings, stop),
            name=f"lb-health-{server.id}",
            daemon=True,
        )
        thread.start()
        threads.append(thread)
    return threads
