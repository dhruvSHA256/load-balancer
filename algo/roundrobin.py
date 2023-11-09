from typing import List
from algo import Algo
from backend.BackendServer import BackendServer


class RoundRobin(Algo):
    def __init__(self):
        super().__init__()
        self.idx = 0

    def next(self, servers: List[BackendServer]) -> BackendServer | None:
        healthy = [s for s in servers if s.status()[0]]
        if not healthy:
            return None
        server = healthy[self.idx % len(healthy)]
        self.idx = (self.idx + 1) % len(healthy)
        return server
