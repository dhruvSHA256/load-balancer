import argparse
import asyncio
import json
import logging
import signal

from algo import select_server
from algo.roundrobin import RoundRobin
from algo.leastconnection import LeastConnection
from backend.BackendServer import BackendServer
from config.config import CONFIG_FILE, load_config, validate_config
from health.health import check_health, get_server_heart_beat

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
        self.sessions = set()
        self.health_tasks = []
        self.stop = asyncio.Event()
        self.listener = None
        self.rejected_connections = 0

    async def start(self):
        self.listener = await asyncio.start_server(
            self.accept,
            self.settings["host"],
            self.settings["port"],
            backlog=self.settings["backlog"],
            start_serving=False,
        )
        try:
            statuses = await asyncio.gather(
                *(get_server_heart_beat(s, self.settings) for s in self.servers)
            )
            for server, status in zip(self.servers, statuses):
                server.update_health_status(status)
            self.health_tasks = check_health(self.servers, self.settings, self.stop)
            await self.listener.start_serving()
        except BaseException:
            await self.close()
            raise
        LOG.info(
            "listening=%s algorithm=%s max_connections=%s",
            self.listener.sockets[0].getsockname(),
            self.settings["algo"],
            self.settings["max_connections"],
        )

    def accept(self, reader, writer):
        if self.stop.is_set() or len(self.sessions) >= self.settings["max_connections"]:
            self.rejected_connections += 1
            writer.close()
            return
        backend = select_server(self.algo, self.servers)
        if backend is None:
            self.rejected_connections += 1
            writer.close()
            return
        task = asyncio.create_task(
            backend.reverse_proxy(
                reader,
                writer,
                self.settings["connect_timeout"],
                self.settings["idle_timeout"],
            )
        )
        self.sessions.add(task)
        task.add_done_callback(
            lambda completed: self.session_done(completed, backend, writer)
        )

    def session_done(self, task, backend, writer):
        self.sessions.discard(task)
        backend.num_connections -= 1
        writer.close()  # Also handles a task cancelled before its first instruction.
        if not task.cancelled() and task.exception() is not None:
            error = task.exception()
            LOG.error(
                "unexpected proxy session error",
                exc_info=(type(error), error, error.__traceback__),
            )

    async def close(self):
        self.stop.set()
        if self.listener is not None:
            self.listener.close()
        for task in self.health_tasks:
            task.cancel()
        await asyncio.gather(*self.health_tasks, return_exceptions=True)
        self.health_tasks.clear()
        if self.sessions:
            _, pending = await asyncio.wait(
                self.sessions, timeout=self.settings["shutdown_timeout"]
            )
            for task in pending:
                task.cancel()
            await asyncio.gather(*pending, return_exceptions=True)
        if self.listener is not None:
            await self.listener.wait_closed()
        LOG.info("shutdown metrics=%s", json.dumps(self.metrics()))

    def metrics(self):
        return {
            "active_sessions": len(self.sessions),
            "rejected_connections": self.rejected_connections,
            "backends": [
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
                for server in self.servers
            ],
        }


async def serve(settings):
    balancer = LoadBalancer(settings)
    loop = asyncio.get_running_loop()
    signals = (signal.SIGINT, signal.SIGTERM)
    for sig in signals:
        loop.add_signal_handler(sig, balancer.stop.set)
    try:
        await balancer.start()
        await balancer.stop.wait()
    finally:
        await balancer.close()
        for sig in signals:
            loop.remove_signal_handler(sig)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "port", nargs="?", type=int, help="Override configured listener port"
    )
    parser.add_argument("--config", default=str(CONFIG_FILE))
    parser.add_argument("--host", help="Override configured listener host")
    parser.add_argument("--verbose", action="store_true")
    args = parser.parse_args()
    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s %(message)s",
    )
    try:
        settings = load_config(args.config)
        if args.port is not None:
            settings["port"] = args.port
        if args.host is not None:
            settings["host"] = args.host
        asyncio.run(serve(validate_config(settings)))
    except (OSError, ValueError) as exc:
        parser.exit(1, f"load balancer: {exc}\n")


if __name__ == "__main__":
    main()
