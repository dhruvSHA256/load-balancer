import socket
import logging
from threading import Thread
from typing import Dict, List, Tuple
from backend.BackendServer import BackendServer, shutdown_socket
from algo import Algo, select_server
from algo.roundrobin import RoundRobin
from algo.leastconnection import LeastConnection
from health.health import check_health, get_server_heart_beat
import threading
import argparse
import signal
import time
import json
from config.config import CONFIG_FILE, load_config, validate_config

LOG = logging.getLogger(__name__)


class LoadBalancer:
    def __init__(self, settings):
        self.settings = validate_config(settings)
        self.servers = [
            BackendServer(s["id"], s["host"], s["port"])
            for s in self.settings["server"]
        ]
        self.algo = (
            RoundRobin() if self.settings["algo"] == "RoundRobin" else LeastConnection()
        )
        self.stop = threading.Event()
        self.cancel_sessions = threading.Event()
        self.sessions = {}  # Only live session threads and their client sockets.
        self.sessions_lock = threading.Lock()
        self.close_lock = threading.Lock()
        self.health_threads = []
        self.listener = None
        self.rejected_connections = 0

    def start(self):
        listener = socket.socket(
            socket.AF_INET6 if ":" in self.settings["host"] else socket.AF_INET
        )
        self.listener = listener
        try:
            listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            listener.bind((self.settings["host"], self.settings["port"]))
            listener.listen(self.settings["backlog"])
            listener.settimeout(0.1)
            for server in self.servers:
                server.update_health_status(
                    get_server_heart_beat(server, self.settings)
                )
            self.health_threads = check_health(self.servers, self.settings, self.stop)
        except BaseException:
            self.close()
            raise
        return self

    def accept(self, client):
        with self.sessions_lock:
            if (
                self.stop.is_set()
                or len(self.sessions) >= self.settings["max_connections"]
            ):
                self.rejected_connections += 1
                client.close()
                return
            backend = select_server(self.algo, self.servers)
            if backend is None:
                self.rejected_connections += 1
                client.close()
                return
            thread = threading.Thread(
                target=self._session,
                args=(backend, client),
                name="lb-session",
                daemon=True,
            )
            self.sessions[thread] = client
            try:
                thread.start()
            except BaseException:
                del self.sessions[thread]
                backend.release()
                client.close()
                raise

    def _session(self, backend, client):
        try:
            backend.reverse_proxy(
                client,
                self.settings["connect_timeout"],
                self.settings["idle_timeout"],
                self.cancel_sessions,
            )
        except Exception:
            LOG.exception("unexpected session failure")
        finally:
            client.close()
            backend.release()
            with self.sessions_lock:
                self.sessions.pop(threading.current_thread(), None)

    def serve_forever(self):
        try:
            if self.listener is None:
                self.start()
            while not self.stop.is_set():
                try:
                    client, _ = self.listener.accept()
                except socket.timeout:
                    continue
                except OSError:
                    if self.stop.is_set():
                        break
                    raise
                self.accept(client)
        finally:
            self.close()

    def close(self):
        with self.close_lock:
            self.stop.set()
            if self.listener is not None:
                self.listener.close()
            with self.sessions_lock:
                sessions = list(self.sessions.items())
            deadline = time.monotonic() + self.settings["shutdown_timeout"]
            for thread, _ in sessions:
                thread.join(max(0, deadline - time.monotonic()))
            self.cancel_sessions.set()
            for thread, client in sessions:
                if thread.is_alive():
                    shutdown_socket(client)
            cleanup_deadline = (
                time.monotonic() + self.settings["health_check_timeout"] + 0.5
            )
            for thread in [*(t for t, _ in sessions), *self.health_threads]:
                thread.join(max(0, cleanup_deadline - time.monotonic()))
            LOG.info("shutdown metrics=%s", json.dumps(self.metrics()))

    def metrics(self):
        with self.sessions_lock:
            active = len(self.sessions)
            rejected = self.rejected_connections
        backends = []
        for server in self.servers:
            with server.lock:
                backends.append(
                    {
                        key: getattr(server, key)
                        for key in (
                            "id",
                            "is_alive",
                            "num_connections",
                            "total_connections",
                            "connect_failures",
                            "stream_failures",
                            "bytes_up",
                            "bytes_down",
                        )
                    }
                )
        return {
            "active_sessions": active,
            "rejected_connections": rejected,
            "backends": backends,
            "remaining_health_threads": sum(t.is_alive() for t in self.health_threads),
        }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("port", type=int, nargs="?")
    parser.add_argument("--host")
    parser.add_argument("--config", default=str(CONFIG_FILE))
    parser.add_argument("--verbose", action="store_true")
    args = parser.parse_args()
    logging.basicConfig(level=logging.DEBUG if args.verbose else logging.INFO)
    try:
        settings = load_config(args.config)
        if args.port is not None:
            settings["port"] = args.port
        if args.host is not None:
            settings["host"] = args.host
        balancer = LoadBalancer(settings)
        for sig in (signal.SIGINT, signal.SIGTERM):
            signal.signal(sig, lambda *_: balancer.stop.set())
        balancer.start()
        LOG.info(
            "listening=%s algorithm=%s",
            balancer.listener.getsockname(),
            settings["algo"],
        )
        balancer.serve_forever()
    except (OSError, ValueError) as exc:
        parser.exit(1, f"load balancer: {exc}\n")


if __name__ == "__main__":
    main()
