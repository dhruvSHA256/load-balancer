import abc
from typing import List
from backend.BackendServer import BackendServer
import threading


class Algo(metaclass=abc.ABCMeta):
    def __init__(self):
        self.lock = threading.Lock()

    @abc.abstractmethod
    def next(self, servers: List[BackendServer]) -> BackendServer | None:
        """Load in the data set"""
        raise NotImplementedError


def select_server(algo: Algo, servers: List[BackendServer]) -> BackendServer | None:
    with algo.lock:
        for _ in range(len(servers) + 1):
            server = algo.next(servers)
            if server is None:
                return None
            with server.lock:
                if server.is_alive:
                    server.num_connections += 1
                    server.total_connections += 1
                    return server
        return None
