"""Transient user scope. The helper is run with -IB before exec of Bubblewrap."""

import os
from pathlib import Path
import secrets
import sys


def limits(config):
    values = (config.get('budgets.worker_memory_gib'), config.get('budgets.worker_cpus'),
              config.get('budgets.worker_tasks'))
    if not all(type(n) is int and 0 < n <= cap for n, cap in zip(values, (8, 4, 256))):
        raise ValueError('missing or unsafe worker limits')
    memory, cpus, tasks = values
    return memory * 2**30, cpus, tasks


def scoped_command(command, budget):
    memory, cpus, tasks = budget
    unit = 'nightshift-' + secrets.token_hex(12) + '.scope'
    # --scope leaves the child under the calling process, unlike a service.
    # The user manager may not expand dollars in argv or acceptance commands.
    return ['/usr/bin/systemd-run', '--user', '--scope', '--quiet', '--collect',
            '--no-ask-password', '--expand-environment=no', '--unit=' + unit,
            '-p', f'MemoryMax={memory}', '-p', 'MemorySwapMax=0',
            '-p', f'CPUQuota={100 * cpus}%', '-p', f'TasksMax={tasks}',
            '/usr/bin/python3', '-IB', str(Path(__file__).resolve()),
            unit, str(memory), str(cpus), str(tasks), *command]


def verify_limits(membership, root, unit, memory, cpus, tasks):
    entries = [line[3:] for line in membership.splitlines() if line.startswith('0::/')]
    if len(entries) != 1:
        raise ValueError('expected unified cgroup membership')
    relative = Path(entries[0]).relative_to('/')
    if '..' in relative.parts or relative.name != unit:
        raise ValueError('not in requested scope')
    group = root / relative
    if group.resolve(strict=True) != group:
        raise ValueError('invalid cgroup path')
    for key, bound in [('memory.max', memory), ('memory.swap.max', 0), ('pids.max', tasks)]:
        value = (group / key).read_text().strip()
        if not value.isdecimal() or not (int(bound > 0) <= int(value) <= bound):
            raise ValueError('invalid ' + key)
    quota, period = (group / 'cpu.max').read_text().split()
    if not quota.isdecimal() or not period.isdecimal() or not 0 < int(quota) <= cpus * int(period):
        raise ValueError('invalid cpu.max')


def main(unit, memory, cpus, tasks, binary, *args):
    if binary != '/usr/bin/bwrap':
        raise ValueError('expected Bubblewrap')
    verify_limits(Path('/proc/self/cgroup').read_text(), Path('/sys/fs/cgroup'), unit,
                  int(memory), int(cpus), int(tasks))
    os.execve(binary, [binary, *args], {'PATH': '/usr/bin:/bin', 'LANG': 'C'})


if __name__ == '__main__':
    try:
        main(*sys.argv[1:])
    except (OSError, ValueError, TypeError) as error:
        sys.exit(f'worker scope refused: {error}')
