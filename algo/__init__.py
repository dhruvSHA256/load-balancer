import abc
from backend.BackendServer import BackendServer


class Algo(metaclass=abc.ABCMeta):
    @abc.abstractmethod
    def next(self, servers: list[BackendServer]) -> BackendServer | None:
        """Load in the data set"""
        raise NotImplementedError


def select_server(algo: Algo, servers: list[BackendServer]) -> BackendServer | None:
    server = algo.next(servers)
    if server is not None:
        server.num_connections += 1
        server.total_connections += 1
    return server
