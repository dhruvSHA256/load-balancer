import asyncio
import logging

LOG = logging.getLogger(__name__)


async def close_writer(writer):
    writer.close()
    try:
        await asyncio.wait_for(writer.wait_closed(), 0.5)
    except (OSError, asyncio.TimeoutError):
        writer.transport.abort()


class BackendServer:
    def __init__(self, id_, host, port):
        self.id = id_
        self.host = host
        self.port = port
        self.is_alive = False
        self.num_connections = 0
        self.total_connections = 0
        self.connect_failures = 0
        self.stream_failures = 0
        self.bytes_up = 0
        self.bytes_down = 0

    def update_health_status(self, is_alive):
        if self.is_alive != is_alive:
            LOG.info("backend=%s healthy=%s", self.id, is_alive)
        self.is_alive = is_alive

    async def connect(self, timeout=2):
        return await asyncio.wait_for(
            asyncio.open_connection(self.host, self.port),
            timeout=timeout,
        )

    async def reverse_proxy(
        self, client_reader, client_writer, connect_timeout=2, idle_timeout=60
    ):
        backend_writer = None
        tasks = []
        loop = asyncio.get_running_loop()
        last_activity = loop.time()

        async def pump(reader, writer, direction):
            nonlocal last_activity
            while True:
                data = await reader.read(65536)
                if not data:
                    writer.write_eof()
                    await writer.drain()
                    return
                last_activity = loop.time()
                writer.write(data)
                await writer.drain()
                last_activity = loop.time()
                if direction == "up":
                    self.bytes_up += len(data)
                else:
                    self.bytes_down += len(data)

        async def watch_idle():
            while True:
                remaining = idle_timeout - (loop.time() - last_activity)
                if remaining <= 0:
                    raise asyncio.TimeoutError("session idle deadline exceeded")
                await asyncio.sleep(remaining)

        try:
            try:
                backend_reader, backend_writer = await self.connect(connect_timeout)
            except (OSError, asyncio.TimeoutError):
                self.connect_failures += 1
                self.update_health_status(False)
                LOG.debug("backend=%s connect failed", self.id, exc_info=True)
                return
            last_activity = loop.time()
            tasks = [
                asyncio.create_task(pump(client_reader, backend_writer, "up")),
                asyncio.create_task(pump(backend_reader, client_writer, "down")),
            ]
            if idle_timeout:
                tasks.append(asyncio.create_task(watch_idle()))
            pending_pumps = set(tasks[:2])
            while pending_pumps:
                done, _ = await asyncio.wait(
                    pending_pumps | set(tasks[2:]), return_when=asyncio.FIRST_COMPLETED
                )
                for task in done:
                    task.result()
                pending_pumps.difference_update(done)
        except (OSError, asyncio.TimeoutError):
            self.stream_failures += 1
            LOG.debug("backend=%s stream error/deadline", self.id, exc_info=True)
        finally:
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            client_writer.close()
            if backend_writer is not None:
                backend_writer.close()
            await asyncio.gather(
                *(
                    close_writer(w)
                    for w in (client_writer, backend_writer)
                    if w is not None
                )
            )
