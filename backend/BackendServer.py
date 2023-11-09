import threading
import time
import socket


def shutdown_socket(sock, how=socket.SHUT_RDWR):
    if sock is not None:
        try:
            sock.shutdown(how)
        except OSError:
            pass


class BackendServer:
    def __init__(self, id_, host, port):
        self.id = id_
        self.host = host
        self.port = port
        self.is_alive = False
        self.lock = threading.Lock()
        self.num_connections = self.total_connections = 0
        self.connect_failures = self.stream_failures = 0
        self.bytes_up = self.bytes_down = 0

    def connect(self, timeout=2):
        backend_conn = socket.create_connection((self.host, self.port), timeout=timeout)
        backend_conn.settimeout(None)
        return backend_conn

    def update_health_status(self, is_alive):
        with self.lock:
            self.is_alive = bool(is_alive)

    def status(self):
        with self.lock:
            return self.is_alive, self.num_connections

    def release(self):
        with self.lock:
            if self.num_connections <= 0:
                raise RuntimeError("session reservation released twice")
            self.num_connections -= 1

    def count(self, name, amount=1):
        with self.lock:
            setattr(self, name, getattr(self, name) + amount)

    # client_conn -> lb <- backend_conn
    def reverse_proxy(
        self, client_conn, connection_timeout=2, idle_timeout=60, stop=None
    ):
        backend_conn = None
        pumps = []
        abort = threading.Event()
        changed = threading.Condition()
        last_activity = time.monotonic()
        completed = 0
        failed = False

        def fail():
            nonlocal failed
            with changed:
                failed = True
                abort.set()
                changed.notify_all()
            shutdown_socket(client_conn)
            shutdown_socket(backend_conn)

        def update_last_activity():
            nonlocal last_activity
            with changed:
                last_activity = time.monotonic()
                changed.notify_all()

        def forward_request(source, destination, direction):
            nonlocal completed
            try:
                while not abort.is_set():
                    data = source.recv(65536)
                    if not data:
                        destination.shutdown(socket.SHUT_WR)
                        return
                    update_last_activity()
                    destination.sendall(data)
                    update_last_activity()
                    self.count(
                        "bytes_up" if direction == "up" else "bytes_down", len(data)
                    )
            except OSError:
                if not abort.is_set():
                    fail()
            finally:
                with changed:
                    completed += 1
                    changed.notify_all()

        try:
            try:
                backend_conn = self.connect(connection_timeout)
            except OSError:
                self.count("connect_failures")
                self.update_health_status(False)
                return
            if stop is not None and stop.is_set():
                return
            update_last_activity()
            up_thread = threading.Thread(
                target=forward_request,
                args=(client_conn, backend_conn, "up"),
                name="lb-pump-up",
                daemon=True,
            )
            up_thread.start()
            pumps.append(up_thread)
            down_thread = threading.Thread(
                target=forward_request,
                args=(backend_conn, client_conn, "down"),
                name="lb-pump-down",
                daemon=True,
            )
            down_thread.start()
            pumps.append(down_thread)
            while True:
                expired = False
                with changed:
                    if completed == 2 or abort.is_set():
                        break
                    if stop is not None and stop.is_set():
                        break
                    remaining = (
                        idle_timeout - (time.monotonic() - last_activity)
                        if idle_timeout
                        else 0.1
                    )
                    if remaining <= 0:
                        expired = True
                    else:
                        changed.wait(min(0.1, remaining))
                if expired:
                    fail()
                    break

        finally:
            abort.set()
            shutdown_socket(client_conn)
            shutdown_socket(backend_conn)
            for thread in pumps:
                thread.join()
            client_conn.close()
            if backend_conn is not None:
                backend_conn.close()
            if failed:
                self.count("stream_failures")
