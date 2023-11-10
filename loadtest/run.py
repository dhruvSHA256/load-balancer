import argparse
import asyncio
from collections import Counter
from contextlib import asynccontextmanager
from datetime import datetime, timezone
import json
import hashlib
import math
import os
from pathlib import Path
import platform
import resource
import socket
import subprocess
import sys
import tempfile
import time
import uuid

ROOT = Path(__file__).resolve().parents[1]
if __package__ in (None, ""):
    sys.path.insert(0, str(ROOT))


def payload(token, size):
    return (token.encode() + b"\x00\xff\r\n") * (size // 36 + 1)


async def fixture(port):
    """Concurrent backend in its own process, independent of the load generator."""
    healthy = True

    async def handle(reader, writer):
        nonlocal healthy
        try:
            while True:
                header = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), 10)
                target = header.split(b" ")[1].decode()
                status = "200 OK"
                if target == "/health":
                    status = "200 OK" if healthy else "503 Service Unavailable"
                    body = b"up" if healthy else b"down"
                elif target in ("/control/up", "/control/down"):
                    healthy = target.endswith("/up")
                    body = b"ok"
                else:
                    _, mode, token, size = target.split("/")
                    if mode == "eof":
                        await asyncio.wait_for(reader.read(), 10)
                    body = payload(token, int(size))[:int(size)]
                writer.write(
                    f"HTTP/1.1 {status}\r\nContent-Length: {len(body)}\r\n"
                    f"X-Backend: {writer.get_extra_info('sockname')[1]}\r\n\r\n".encode()
                    + body
                )
                await writer.drain()
                if b"Connection: close" in header:
                    break
        except (OSError, ValueError, asyncio.TimeoutError, asyncio.IncompleteReadError):
            pass
        finally:
            writer.close()
            try:
                await writer.wait_closed()
            except OSError:
                pass

    server = await asyncio.start_server(handle, "127.0.0.1", port, backlog=1024)
    print(server.sockets[0].getsockname()[1], flush=True)
    async with server:
        await server.serve_forever()


async def exchange(port, size, timeout, mode="data", path=None):
    start = time.perf_counter()
    token = uuid.uuid4().hex
    writer = None
    first_byte = None
    backend = None
    error = None

    async def request():
        nonlocal writer, first_byte, backend
        reader, writer = await asyncio.open_connection("127.0.0.1", port)
        target = path or f"/{mode}/{token}/{size}"
        writer.write(f"GET {target} HTTP/1.1\r\nHost: localhost\r\nConnection: close\r\n\r\n".encode())
        await writer.drain()
        if mode == "eof":
            writer.write_eof()
        first = await reader.readexactly(1)
        first_byte = (time.perf_counter() - start) * 1000
        header = first + await reader.readuntil(b"\r\n\r\n")
        lines = header.split(b"\r\n")
        if lines[0] != b"HTTP/1.1 200 OK":
            raise ValueError("http_status")
        headers = dict(line.split(b": ", 1) for line in lines[1:] if b": " in line)
        try:
            length = int(headers[b"Content-Length"])
        except (KeyError, ValueError):
            raise ValueError("malformed_response_header") from None
        if length < 0:
            raise ValueError("malformed_response_header")
        if length > max(size, 16):
            raise ValueError("unexpected_length")
        body = await reader.readexactly(length)
        backend = headers.get(b"X-Backend", b"unknown").decode()
        expected = payload(token, size)[:size] if path is None else None
        if expected is not None and body != expected:
            raise ValueError("payload_mismatch")

    try:
        await asyncio.wait_for(request(), timeout)
    except asyncio.TimeoutError:
        error = "timeout"
    except asyncio.IncompleteReadError:
        error = "incomplete_response"
    except asyncio.LimitOverrunError:
        error = "malformed_response_header"
    except ValueError as exc:
        error = str(exc)
    except OSError as exc:
        error = type(exc).__name__
    finally:
        if writer is not None:
            writer.close()
            try:
                await asyncio.wait_for(writer.wait_closed(), .2)
            except (OSError, asyncio.TimeoutError):
                pass
    return {"latency_ms": (time.perf_counter() - start) * 1000,
            "ttfb_ms": first_byte, "error": error, "backend": backend}


def percentiles(values):
    ordered = sorted(values)
    if not ordered:
        return {key: None for key in ("mean", "p50", "p95", "p99", "max")}
    return {"mean": sum(ordered) / len(ordered),
            **{f"p{p}": ordered[max(0, math.ceil(p / 100 * len(ordered)) - 1)]
               for p in (50, 95, 99)}, "max": ordered[-1]}


def process_stats(pid):
    """Linux /proc metrics for the target process only, not the driver."""
    try:
        base = Path(f"/proc/{pid}")
        status = dict(line.split(":", 1) for line in (base / "status").read_text().splitlines())
        stat = (base / "stat").read_text().rsplit(")", 1)[1].split()
        return {"rss_kib": int(status["VmRSS"].split()[0]),
                "threads": int(status["Threads"]), "fds": len(list((base / "fd").iterdir())),
                "cpu_seconds": (int(stat[11]) + int(stat[12])) / os.sysconf("SC_CLK_TCK")}
    except (OSError, KeyError):
        return None


def process_tree_stats(pid):
    """Include supervised workers rather than reporting only a mostly idle parent."""
    pending = [pid]
    seen = set()
    stats = []
    while pending:
        current = pending.pop()
        if current in seen:
            continue
        seen.add(current)
        value = process_stats(current)
        if value is not None:
            stats.append(value)
        try:
            pending.extend(map(int, Path(f"/proc/{current}/task/{current}/children").read_text().split()))
        except OSError:
            pass
    if not stats:
        return None
    return {**{key: sum(item[key] for item in stats) for key in ("rss_kib", "threads", "fds", "cpu_seconds")},
            "processes": len(stats)}


async def measure(port, concurrency, duration, timeout, size, pid):
    records = []
    samples = []
    start = time.perf_counter()
    deadline = start + duration
    before = process_stats(pid)
    done = asyncio.Event()

    async def worker():
        while time.perf_counter() < deadline:
            records.append(await exchange(port, size, timeout))

    async def sample():
        while not done.is_set():
            stats = process_stats(pid)
            if stats:
                samples.append(stats)
            try:
                await asyncio.wait_for(done.wait(), .1)
            except asyncio.TimeoutError:
                pass

    sampler = asyncio.create_task(sample())
    try:
        await asyncio.gather(*(worker() for _ in range(concurrency)))
    finally:
        done.set()
        await sampler
    elapsed = time.perf_counter() - start
    after = process_stats(pid)
    good = [r for r in records if r["error"] is None]
    stats = {"concurrency": concurrency, "issue_window_seconds": duration,
             "elapsed_including_drain_seconds": elapsed, "attempts": len(records),
             "successful": len(good), "errors": dict(Counter(r["error"] for r in records if r["error"])),
             "error_percent": 100 * (len(records) - len(good)) / max(1, len(records)),
             "successful_rps": len(good) / elapsed, "attempt_rps": len(records) / elapsed,
             "successful_latency_ms": percentiles([r["latency_ms"] for r in good]),
             "all_attempt_latency_ms": percentiles([r["latency_ms"] for r in records]),
             "successful_ttfb_ms": percentiles([r["ttfb_ms"] for r in good]),
             "successful_body_mib_per_second": len(good) * size / elapsed / 1024 ** 2,
             "backend_distribution": dict(Counter(r["backend"] for r in good))}
    if samples and before and after:
        stats["target_resources"] = {
            "before": before, "after": after,
            "peak_sampled": {key: max(s[key] for s in samples) for key in ("rss_kib", "threads", "fds")},
            "cpu_percent_one_core": 100 * (after["cpu_seconds"] - before["cpu_seconds"]) / elapsed}
    return stats


async def stop_process(proc):
    if proc.returncode is None:
        proc.terminate()
        try:
            await asyncio.wait_for(proc.wait(), 3)
        except asyncio.TimeoutError:
            proc.kill()
            await proc.wait()


@asynccontextmanager
async def backend_process(log, cpus=None):
    with log.open("wb") as output:
        from loadtest.placement import cpu_command, process_affinity
        proc = await asyncio.create_subprocess_exec(
            *cpu_command([sys.executable, str(Path(__file__).resolve()), "--fixture", "0"], cpus),
            stdout=asyncio.subprocess.PIPE, stderr=output)
        try:
            line = await asyncio.wait_for(proc.stdout.readline(), 5)
            if not line:
                raise RuntimeError(f"Backend failed to start; inspect {log}")
            port = int(line)
            if cpus is not None:
                process_affinity(proc.pid, cpus)
            yield port, proc
        finally:
            await stop_process(proc)


@asynccontextmanager
async def proxy_process(algorithm, ports, log, source_root=ROOT, cpus=None):
    # A temporary working directory isolates config without changing the user's config.json.
    with tempfile.TemporaryDirectory(prefix="lb-loadtest-") as directory, log.open("wb") as output:
        with socket.socket() as reservation:
            reservation.bind(("127.0.0.1", 0))
            port = reservation.getsockname()[1]
        config = {"host": "127.0.0.1", "port": port, "algo": algorithm,
                  "health_endpoint": "health", "health_check_delay": .2,
                  "server": [{"id": n, "host": "127.0.0.1", "port": p} for n, p in enumerate(ports)]}
        Path(directory, "config.json").write_text(json.dumps(config))
        from loadtest.placement import cpu_command, process_affinity
        proc = await asyncio.create_subprocess_exec(
            *cpu_command([sys.executable, "-u", str(source_root / "loadbalancer.py"), "--config", str(Path(directory, "config.json"))], cpus), cwd=directory,
            stdout=output, stderr=asyncio.subprocess.STDOUT)
        try:
            # Check listener in /proc, avoiding a readiness connection that leaks in this application.
            for _ in range(100):
                if proc.returncode is not None:
                    raise RuntimeError(f"Proxy exited; inspect {log}")
                lines = Path("/proc/net/tcp").read_text().splitlines()[1:]
                if any(line.split()[1].endswith(f":{port:04X}") and line.split()[3] == "0A" for line in lines):
                    break
                await asyncio.sleep(.05)
            else:
                raise RuntimeError(f"Proxy did not listen; inspect {log}")
            await asyncio.sleep(.5)  # Allow initial health checks to finish.
            # A supervisor only reports readiness after every child passed initial health.
            if '"--workers"' in (source_root / "loadbalancer.py").read_text():
                for _ in range(200):
                    if proc.returncode is not None:
                        raise RuntimeError(f"Worker supervisor exited; inspect {log}")
                    if "listening=" in log.read_text():
                        break
                    await asyncio.sleep(.05)
                else:
                    raise RuntimeError(f"Worker pool did not become ready; inspect {log}")
            if cpus is not None:
                process_affinity(proc.pid, cpus)
            yield port, proc
        finally:
            await stop_process(proc)


async def probes(algorithm, ports, output, timeout):
    results = {}
    async with proxy_process(algorithm, ports, output / f"{algorithm}-half-close.log") as (port, _):
        results["direct_half_close"] = await exchange(ports[0], 1024, timeout, mode="eof")
        results["proxy_half_close"] = await exchange(port, 1024, timeout, mode="eof")
    # Isolate protocol behavior from routing checks, including against old versions.
    async with proxy_process(algorithm, ports, output / f"{algorithm}-probes.log") as (port, proc):
        for p in ports[-1:]:
            await exchange(p, 0, timeout, path="/control/down")
        try:
            await asyncio.sleep(.7)
            results["one_unhealthy"] = await measure(port, 1, 1, timeout, 1024, proc.pid)
            for p in ports:
                await exchange(p, 0, timeout, path="/control/down")
            await asyncio.sleep(.7)
            results["all_unhealthy"] = await exchange(port, 1024, timeout)
        finally:
            for p in ports:
                await exchange(p, 0, timeout, path="/control/up")
        await asyncio.sleep(.7)
        results["recovered"] = await exchange(port, 1024, timeout)
    return results


def markdown(report):
    rows = ["# Local load-test results", "", f"Run: {report['started_utc']}; commit: `{report['commit']}`.", "",
            "Successful RPS counts only complete, byte-validated responses. Latencies include TCP connection setup.",
            "Rates use elapsed time including the final drain. Each request uses a fresh TCP connection.", "",
            "| Target | Clients | Success RPS | Errors | p50 ms | p95 ms | p99 ms |",
            "|---|---:|---:|---:|---:|---:|---:|"]
    def fmt(value):
        return "n/a" if value is None else f"{value:.2f}"
    for run in report["runs"]:
        latency = run["successful_latency_ms"]
        rows.append(f"| {run['target']} | {run['concurrency']} | {run['successful_rps']:.1f} | "
                    f"{run['error_percent']:.2f}% | {fmt(latency['p50'])} | {fmt(latency['p95'])} | {fmt(latency['p99'])} |")
    rows += ["", "Percentiles describe successful requests only; JSON also includes all-attempt latency, errors, TTFB,",
             "backend distribution, body throughput, target CPU, sampled RSS, threads and file descriptors.", "",
             "This is a closed-loop, single-host loopback test using synthetic backends. Driver, backends and proxy",
             "share hardware. It is not a production capacity estimate or an open-loop overload measurement.",
             "Proxy logging is retained and redirected to files. Each measured proxy case starts a new process.", ""]
    return "\n".join(rows)


async def run(args):
    output = Path(args.output).resolve()
    output.mkdir(parents=True, exist_ok=False)
    report = {"started_utc": datetime.now(timezone.utc).isoformat(),
              "commit": subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=ROOT, text=True).strip(),
              "environment": {"python": sys.version, "platform": platform.platform(),
                              "logical_cpus": os.cpu_count(), "fd_limit": resource.getrlimit(resource.RLIMIT_NOFILE)},
              "settings": vars(args), "runs": [], "probes": {}}
    report["source_sha256"] = {str(path.relative_to(ROOT)): hashlib.sha256(path.read_bytes()).hexdigest()
                               for pattern in ("loadbalancer.py", "backend/*.py", "algo/*.py", "health/*.py", "config/*.py", "loadtest/run.py")
                               for path in sorted(ROOT.glob(pattern))}
    from contextlib import AsyncExitStack
    async with AsyncExitStack() as stack:
        backends = [await stack.enter_async_context(backend_process(output / f"backend-{n}.log")) for n in range(3)]
        ports = [p for p, _ in backends]
        for concurrency in args.concurrency:
            await measure(ports[0], concurrency, args.warmup, args.timeout, args.size, backends[0][1].pid)
            result = await measure(ports[0], concurrency, args.duration, args.timeout, args.size, backends[0][1].pid)
            result["target"] = "direct"
            report["runs"].append(result)
            print(f"direct c={concurrency}: {result['successful_rps']:.1f} good RPS, {result['error_percent']:.1f}% errors", flush=True)
            for algorithm in args.algorithms:
                async with proxy_process(algorithm, ports, output / f"{algorithm}-c{concurrency}.log") as (port, proc):
                    await measure(port, concurrency, args.warmup, args.timeout, args.size, proc.pid)
                    result = await measure(port, concurrency, args.duration, args.timeout, args.size, proc.pid)
                    result["target"] = algorithm
                    report["runs"].append(result)
                    print(f"{algorithm} c={concurrency}: {result['successful_rps']:.1f} good RPS, {result['error_percent']:.1f}% errors", flush=True)
            (output / "results.json").write_text(json.dumps(report, indent=2) + "\n")
        if not args.skip_probes:
            for algorithm in args.algorithms:
                report["probes"][algorithm] = await probes(algorithm, ports, output, args.timeout)
                print(f"{algorithm}: failure/recovery and half-close probes complete", flush=True)
    (output / "results.json").write_text(json.dumps(report, indent=2) + "\n")
    (output / "results.md").write_text(markdown(report))
    print(f"Results: {output / 'results.md'}", flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--fixture", type=int, help=argparse.SUPPRESS)
    parser.add_argument("--duration", type=float, default=10)
    parser.add_argument("--warmup", type=float, default=1)
    parser.add_argument("--timeout", type=float, default=1)
    parser.add_argument("--size", type=int, default=1024, help="Response body bytes")
    parser.add_argument("--concurrency", type=int, nargs="+", default=[1, 8, 32])
    parser.add_argument("--algorithms", nargs="+", choices=["RoundRobin", "LeastConnection"], default=["RoundRobin", "LeastConnection"])
    parser.add_argument("--output", default=f"loadtest/results/run-{datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%S%fZ')}")
    parser.add_argument("--skip-probes", action="store_true")
    args = parser.parse_args()
    if args.duration <= 0 or args.warmup < 0 or args.timeout <= 0 or args.size <= 0 or min(args.concurrency) <= 0:
        parser.error("Duration, timeout, size and concurrency must be positive; warmup must be nonnegative")
    try:
        asyncio.run(fixture(args.fixture) if args.fixture is not None else run(args))
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
