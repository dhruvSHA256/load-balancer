from algo import Algo
from backend.BackendServer import BackendServer


class RoundRobin(Algo):
    def __init__(self):
        self.idx = 0

    def next(self, servers: list[BackendServer]) -> BackendServer | None:
        if not servers:
            return None
        for offset in range(len(servers)):
            index = (self.idx + offset) % len(servers)
            if servers[index].is_alive:
                self.idx = (index + 1) % len(servers)
                return servers[index]
        return None
