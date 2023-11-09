from algo import Algo
from backend.BackendServer import BackendServer


class LeastConnection(Algo):
    def __init__(self):
        self.idx = 0

    def next(self, servers: list[BackendServer]) -> BackendServer | None:
        if not servers:
            return None
        candidates = []
        for offset in range(len(servers)):
            index = (self.idx + offset) % len(servers)
            if servers[index].is_alive:
                candidates.append((index, servers[index]))
        if not candidates:
            return None
        index, server = min(candidates, key=lambda item: item[1].num_connections)
        self.idx = (index + 1) % len(servers)
        return server
