"""Linux CPU placement for benchmark subprocesses."""
import os
from pathlib import Path
import shutil


def cpu_command(command, cpus=None):
    if cpus is None:
        return list(command)
    mask = sorted(set(cpus))
    if not mask or any(not isinstance(cpu, int) or cpu < 0 for cpu in mask):
        raise ValueError('CPU mask must contain nonnegative CPU IDs')
    executable = shutil.which('taskset')
    if executable is None:
        raise RuntimeError('CPU-placement calibration requires Linux taskset')
    return [executable, '--cpu-list', ','.join(map(str, mask)), *command]


def process_affinity(pid, expected=None):
    threads = {}
    for path in Path(f'/proc/{pid}/task').iterdir():
        try:
            threads[path.name] = sorted(os.sched_getaffinity(int(path.name)))
        except ProcessLookupError:
            continue
    if not threads:
        raise RuntimeError(f'No live threads for process {pid}')
    if expected is not None and any(mask != sorted(set(expected)) for mask in threads.values()):
        raise RuntimeError(f'Affinity mismatch for process {pid}: {threads}, expected {sorted(set(expected))}')
    return {'pid': pid, 'threads': threads, 'expected': sorted(set(expected)) if expected is not None else None}
