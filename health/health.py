import asyncio
import ssl

from backend.BackendServer import close_writer


async def get_server_heart_beat(server, settings):
    async def probe():
        context = ssl.create_default_context() if settings['health_check_type'] == 'https' else None
        reader, writer = await asyncio.open_connection(server.host, server.port, ssl=context, limit=8192)
        try:
            if settings['health_check_type'] == 'tcp':
                return True
            host = f'[{server.host}]' if ':' in server.host else server.host
            endpoint = '/' + settings['health_endpoint'].lstrip('/')
            writer.write(f'GET {endpoint} HTTP/1.1\r\nHost: {host}:{server.port}\r\nConnection: close\r\n\r\n'.encode())
            await writer.drain()
            header = await reader.readuntil(b'\r\n\r\n')
            status = header.split(b'\r\n', 1)[0].split()
            return len(status) >= 2 and status[0].startswith(b'HTTP/1.') and status[1] == b'200'
        finally:
            await close_writer(writer)

    try:
        return await asyncio.wait_for(probe(), settings['health_check_timeout'])
    except (OSError, ValueError, asyncio.TimeoutError, asyncio.IncompleteReadError, asyncio.LimitOverrunError):
        return False


async def update_heartbeat(server, settings, stop):
    while not stop.is_set():
        server.update_health_status(await get_server_heart_beat(server, settings))
        try:
            await asyncio.wait_for(stop.wait(), settings['health_check_delay'])
        except asyncio.TimeoutError:
            pass


def check_health(servers, settings, stop):
    return [asyncio.create_task(update_heartbeat(server, settings, stop)) for server in servers]
