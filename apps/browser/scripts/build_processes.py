"""停止本次构建的完整进程树，包括链接封装另建的进程组。"""
import os
import signal
import shutil
import subprocess  # nosec B404 - 使用参数数组且不启用 shell。
import sys
import time


def processes():
    executable = shutil.which('ps')
    if not executable:
        raise OSError('找不到 ps 进程读取工具')
    # 已审计：固定工具或测试解释器的 argv；无 shell，无外部命令文本。
    # nosemgrep: python.lang.security.audit.dangerous-subprocess-use-audit.dangerous-subprocess-use-audit
    rows = subprocess.check_output([executable, '-axo', 'pid=,ppid=,pgid=,stat='], text=True)  # nosec B603
    return [(int(pid), int(parent), int(group), state)
            for pid, parent, group, state in (row.split() for row in rows.splitlines())]


def signal_group(group, sig):
    try:
        os.killpg(group, sig)
    except ProcessLookupError:
        pass
    except PermissionError:
        # macOS对仅剩僵尸或已消失的进程组也可能返回EPERM；活进程的拒绝不能忽略。
        if any(g == group and not state.startswith('Z')
               for _, _, g, state in processes()):
            raise


def stop_process_tree(pid, timeout=15):
    """仅接收以start_new_session创建的直接子进程；冻结后核对组成员再停止。"""
    rows = processes()
    root = next((row for row in rows if row[0] == pid), None)
    if root is None or root[3].startswith('Z'):
        return {'groups': [], 'forcedGroups': []}
    if root[1] != os.getpid() or root[2] != pid or pid == os.getpgrp():
        raise ValueError('停止目标必须是本进程创建的独立会话子进程')
    groups = set()
    completed = False
    os.kill(pid, signal.SIGSTOP)
    try:
        # 先冻结调度器；再逐轮冻结它已有的子组，收敛冻结期间刚创建的后代。
        for _ in range(16):
            rows = processes()
            owned = {pid} | {p for p, _, g, _ in rows if g in groups}
            while True:
                children = {p for p, parent, _, _ in rows if parent in owned} - owned
                if not children:
                    break
                owned |= children
            found = {g for p, _, g, _ in rows if p in owned}
            if os.getpgrp() in found or any(p not in owned for p, _, g, _ in rows if g in found):
                raise ValueError('构建进程组混入其他进程，拒绝整组停止')
            new_groups = found - groups
            if not new_groups:
                break
            for group in new_groups:
                signal_group(group, signal.SIGSTOP)
            groups |= new_groups
        else:
            raise RuntimeError('构建进程树未能稳定冻结')
        for group in groups:
            signal_group(group, signal.SIGTERM)
            signal_group(group, signal.SIGCONT)
        deadline = time.monotonic() + timeout
        while True:
            live = {g for _, _, g, state in processes()
                    if g in groups and not state.startswith('Z')}
            if not live or time.monotonic() >= deadline:
                break
            time.sleep(0.1)
        for group in live:
            signal_group(group, signal.SIGKILL)
        completed = True
        return {'groups': sorted(groups), 'forcedGroups': sorted(live)}
    finally:
        if not completed:
            for group in groups:
                signal_group(group, signal.SIGCONT)
            try:
                os.kill(pid, signal.SIGCONT)
            except ProcessLookupError:
                pass


def live_session_groups(session):
    groups = set()
    for pid, _, group, state in processes():
        if state.startswith('Z'):
            continue
        try:
            if os.getsid(pid) == session:
                groups.add(group)
        except ProcessLookupError:
            pass
    return groups


def enable_linux_subreaper():
    import ctypes

    # Adopt detached and double-forked descendants after their launcher exits.
    libc = ctypes.CDLL(None, use_errno=True)
    zero = ctypes.c_ulong(0)

    def set_or_get(option, value):
        if libc.prctl(option, value, zero, zero, zero) != 0:
            error = ctypes.get_errno()
            raise OSError(error, os.strerror(error))

    previous = ctypes.c_int()
    set_or_get(37, ctypes.byref(previous))  # PR_GET_CHILD_SUBREAPER
    set_or_get(36, ctypes.c_ulong(1))  # PR_SET_CHILD_SUBREAPER
    return lambda: set_or_get(36, ctypes.c_ulong(previous.value))


def adopted_worker_state(launcher=None):
    failure = 0
    while True:
        workers = set()
        rows = processes()
        for pid, parent, _, _ in rows:
            if parent != os.getpid():
                continue
            if launcher is not None and pid == launcher.pid:
                if launcher.poll() is None:
                    workers.add(pid)
                continue
            try:
                waited, status = os.waitpid(pid, os.WNOHANG)
            except ChildProcessError:
                continue
            if waited == 0:
                workers.add(pid)
            elif status and not failure:
                failure = os.waitstatus_to_exitcode(status)
        if workers:
            while True:
                children = {pid for pid, parent, _, state in rows
                            if parent in workers and not state.startswith('Z')} - workers
                if not children:
                    return workers, failure
                workers.update(children)
        # A parent can exit during the census and leave newly adopted children.
        try:
            waited, status = os.waitpid(-1, os.WNOHANG)
        except ChildProcessError:
            return set(), failure
        if waited and status and not failure:
            failure = os.waitstatus_to_exitcode(status)


def reap_exited_workers(launcher_pid):
    """Collect adopted children without consuming the Popen launcher's wait status."""
    failure = 0
    while True:
        try:
            exited = os.waitid(os.P_ALL, 0, os.WEXITED | os.WNOHANG | os.WNOWAIT)
        except ChildProcessError:
            return failure
        if exited is None or exited.si_pid == launcher_pid:
            return failure
        _, status = os.waitpid(exited.si_pid, 0)
        if status and not failure:
            code = os.waitstatus_to_exitcode(status)
            failure = code if code >= 0 else 128 - code


def signal_worker(pid, sig):
    try:
        os.kill(pid, sig)
    except ProcessLookupError:
        pass


def drain_owned_workers(session, adopts_orphans, timeout=15, *, launcher=None, wait_for_exit=None, completion_timeout=21600):
    if session == os.getsid(0):
        raise ValueError('不能停止本进程所在的会话')
    send = signal_worker if adopts_orphans else signal_group
    wait_started = time.monotonic()
    kill_deadline = None
    stopped = set()
    failure = 0
    while True:
        # Once the Linux launcher has been reaped, waitpid sees every surviving
        # subtree through its adopted root, including subsequent adoptions.
        if (adopts_orphans and launcher is None and kill_deadline is None and not failure and
                wait_for_exit and wait_for_exit() and time.monotonic() - wait_started < completion_timeout):
            try:
                pid, status = os.waitpid(-1, os.WNOHANG)
            except ChildProcessError:
                return 0
            if pid:
                failure = os.waitstatus_to_exitcode(status)
            else:
                time.sleep(0.05)
            continue
        live, status = adopted_worker_state(launcher) if adopts_orphans else (live_session_groups(session), 0)
        failure = failure or status
        if not live:
            return (128 - failure if failure < 0 else failure) or int(bool(stopped))
        now = time.monotonic()
        if kill_deadline is None:
            if not adopts_orphans and not failure and wait_for_exit and wait_for_exit() and now - wait_started < completion_timeout:
                time.sleep(0.05)
                continue
            kill_deadline = now + timeout
        if now >= kill_deadline:
            for worker in live:
                send(worker, signal.SIGKILL)
        else:
            for worker in live - stopped:
                send(worker, signal.SIGTERM)
                send(worker, signal.SIGCONT)
        stopped.update(live)
        time.sleep(0.05)


def lock_source_fd(descriptor):
    """Lock the source directory inode, including across Linux bind mounts."""
    import fcntl
    fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)


def run_owned_process(argv):
    """Forward cancellation to the owned session and return after its workers stop."""
    completion_timeout = int(os.environ.get('AEGIS_WORKER_COMPLETION_TIMEOUT_SECONDS', '21600'))
    if completion_timeout <= 0:
        raise ValueError('AEGIS_WORKER_COMPLETION_TIMEOUT_SECONDS must be positive')
    interrupted = 0
    restore_subreaper = None

    def cancel(signum, _frame):
        nonlocal interrupted
        interrupted = interrupted or signum

    previous = {sig: signal.signal(sig, cancel)
                for sig in (signal.SIGHUP, signal.SIGINT, signal.SIGTERM)}
    try:
        adopts_orphans = sys.platform == 'linux'
        if adopts_orphans:
            restore_subreaper = enable_linux_subreaper()
        if os.environ.get('NINJA_BUILD_IN_BACKGROUND') == '1':
            os.nice(10)
        # Match depot_tools/autoninja before spawning the pinned Ninja binary.
        import resource
        soft, hard = resource.getrlimit(resource.RLIMIT_NOFILE)
        if soft != hard:
            try:
                resource.setrlimit(resource.RLIMIT_NOFILE, (hard, hard))
            except (OSError, ValueError):
                pass
        inherited_fds = []
        for fd_var in ('AEGIS_CHROMIUM_SITE_LOCK_FD', 'BASH_XTRACEFD', 'KCOV_BASH_XTRACEFD'):
            raw_fd = os.environ.get(fd_var, '')
            if raw_fd.isascii() and raw_fd.isdecimal():
                fd_num = int(raw_fd)
                if fd_num > 2 and fd_num not in inherited_fds:
                    try:
                        os.fstat(fd_num)
                    except OSError:
                        continue
                    inherited_fds.append(fd_num)
        popen_kwargs = {'pass_fds': tuple(inherited_fds)} if inherited_fds else {}
        # The caller supplies Chromium's pinned build tool and literal argv.
        # nosemgrep: python.lang.security.audit.dangerous-subprocess-use-audit.dangerous-subprocess-use-audit
        with subprocess.Popen(argv, start_new_session=True, shell=False, **popen_kwargs) as process:  # nosec B603
            worker_failure = 0
            while not interrupted:
                try:
                    code = process.wait(timeout=0.1)
                except subprocess.TimeoutExpired:
                    if adopts_orphans:
                        status = reap_exited_workers(process.pid)
                        worker_failure = worker_failure or status
                    continue
                worker_status = drain_owned_workers(process.pid, adopts_orphans,
                                                    wait_for_exit=lambda: code == 0 and not (interrupted or worker_failure),
                                                    completion_timeout=completion_timeout)
                result = (code if code >= 0 else 128 - code) or worker_failure or worker_status
                break
            else:
                if adopts_orphans:
                    # Drain direct children, including the live launcher, then any workers it orphans.
                    # The launcher must be reaped by its Popen object to retain its exit status.
                    drain_owned_workers(process.pid, True, launcher=process)
                    process.wait()
                else:
                    try:
                        groups = stop_process_tree(process.pid)['groups']
                    except ProcessLookupError:
                        groups = []
                    process.wait()
                    drain_owned_workers(process.pid, False)
                    while groups and any(g in groups and not state.startswith('Z') for _, _, g, state in processes()):
                        time.sleep(0.05)
                result = process.returncode
    finally:
        for sig, handler in previous.items():
            signal.signal(sig, handler)
        if restore_subreaper:
            restore_subreaper()
    return 128 + interrupted if interrupted else result


if __name__ == '__main__':
    if sys.argv[1:] == ['--check-supervisor']:
        if sys.platform == 'linux':
            restore = enable_linux_subreaper()
            restore()
        sys.exit(0)
    try:
        if sys.argv[1] == '--lock-source-fd':
            lock_source_fd(int(sys.argv[2]))
            sys.exit(0)
        if sys.argv[1] == '--lock-source':
            descriptor = os.open(sys.argv[2], os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
            try:
                lock_source_fd(descriptor)
                sys.exit(run_owned_process(sys.argv[3:]))
            finally:
                os.close(descriptor)
    except BlockingIOError:
        sys.exit(f'Another Chromium operation holds the source directory: {sys.argv[3] if sys.argv[1] == "--lock-source-fd" else sys.argv[2]}')
    sys.exit(run_owned_process(sys.argv[1:]))
