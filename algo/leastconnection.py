from typing import List
from algo import Algo
from backend.BackendServer import BackendServer


class LeastConnection(Algo):
    def next(self, servers: List[BackendServer]) -> BackendServer | None:
        min_conn_count = -1
        server_with_min_count = None
        for server in servers:
            healthy, conn_count = server.status()
            if not healthy:
                continue
            if min_conn_count == -1 or conn_count < min_conn_count:
                min_conn_count = conn_count
                server_with_min_count = server
        return server_with_min_count
