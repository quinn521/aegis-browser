"""真实运行嵌套会话，验证停止、强制停止以及不误伤其他进程。"""
from pathlib import Path
import fcntl
import json
import os
import signal
import subprocess  # nosec B404 - 使用参数数组且不启用 shell。
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

from build_processes import drain_owned_workers, processes, run_owned_process, signal_group, stop_process_tree


class BuildProcessesTest(unittest.TestCase):
    @unittest.skipUnless(os.name == 'posix', 'POSIX inherited file descriptors')
    def test_run_owned_process_forwards_inherited_site_lock_descriptor(self):
        with tempfile.TemporaryDirectory() as directory:
            lock_path = Path(directory) / '.aegis-cipd.lock'
            out_path = Path(directory) / 'fd-stat.txt'
            lock_path.touch()
            with lock_path.open('rb') as lock_handle:
                fd_num = lock_handle.fileno()
                os.set_inheritable(fd_num, True)
                probe = (
                    'import os, sys; from pathlib import Path; '
                    'st = os.fstat(int(os.environ["AEGIS_CHROMIUM_SITE_LOCK_FD"])); '
                    'Path(sys.argv[1]).write_text(f"{st.st_ino}\\n")'
                )
                with patch.dict(os.environ, {'AEGIS_CHROMIUM_SITE_LOCK_FD': str(fd_num)}):
                    rc = run_owned_process([sys.executable, '-c', probe, str(out_path)])
                self.assertEqual(rc, 0)
                self.assertEqual(int(out_path.read_text().strip()), lock_path.stat().st_ino)

    def test_failed_launcher_drains_workers_in_its_session(self):
        self.check_failed_launcher_drains_workers('setpgrp')

    def test_successful_launcher_allows_session_worker_to_finish(self):
        with tempfile.TemporaryDirectory() as directory:
            marker = Path(directory) / 'complete'
            worker = ('import time, sys; from pathlib import Path; time.sleep(0.3); '
                      'Path(sys.argv[1]).touch()')
            launcher = ('import subprocess, sys; '
                        'subprocess.Popen([sys.executable, "-c", sys.argv[1], sys.argv[2]])')
            self.assertEqual(run_owned_process([sys.executable, '-c', launcher, worker, str(marker)]), 0)
            self.assertTrue(marker.is_file())

    def test_termination_timeout_only_starts_when_workers_must_stop(self):
        with (patch('build_processes.os.waitpid', side_effect=[(0, 0), (22, 0), ChildProcessError]),
              patch('build_processes.processes') as census, patch('build_processes.time.sleep'),
              patch('build_processes.time.monotonic', side_effect=[0, 120, 240, 360])):
            self.assertEqual(drain_owned_workers(-1, True, timeout=15, wait_for_exit=lambda: True), 0)
            census.assert_not_called()

    def test_successful_launcher_reports_timeout_after_signalling_its_worker(self):
        with (patch('build_processes.os.waitpid', return_value=(0, 0)),
              patch('build_processes.adopted_worker_state', side_effect=[({22}, 0), (set(), 0)]),
              patch('build_processes.signal_worker') as send, patch('build_processes.time.sleep'),
              patch('build_processes.time.monotonic', side_effect=[0, 1, 11, 11])):
            self.assertNotEqual(drain_owned_workers(-1, True, wait_for_exit=lambda: True, completion_timeout=10), 0)
            self.assertEqual([args.args for args in send.call_args_list], [(22, signal.SIGTERM), (22, signal.SIGCONT)])

    @unittest.skipUnless(sys.platform == 'linux', 'requires Linux subreaper and procfs')
    def test_live_launcher_observes_adopted_worker_reaped_and_status_retained(self):
        launcher = """
import subprocess, sys, time
from pathlib import Path
pid_file = Path(sys.argv[1])
worker = 'import os, sys; from pathlib import Path; Path(sys.argv[1]).write_text(str(os.getpid())); sys.exit(23)'
parent = 'import os, subprocess, sys; subprocess.Popen([sys.executable, "-c", *sys.argv[1:]]); os._exit(0)'
subprocess.run([sys.executable, '-c', parent, worker, str(pid_file)], check=True)
deadline = time.monotonic() + 5
while time.monotonic() < deadline:
    if pid_file.exists() and pid_file.read_text() and not (Path('/proc') / pid_file.read_text()).exists():
        sys.exit(0)
    time.sleep(0.02)
sys.exit(91)
"""
        with tempfile.TemporaryDirectory() as directory:
            self.assertEqual(run_owned_process([sys.executable, '-c', launcher, str(Path(directory) / 'pid')]), 23)

    @unittest.skipUnless(sys.platform == 'linux', 'detached worker adoption uses the Linux subreaper')
    def test_failed_launcher_drains_workers_in_a_nested_session(self):
        self.check_failed_launcher_drains_workers('setsid')

    @unittest.skipUnless(sys.platform == 'linux', 'detached worker adoption uses the Linux subreaper')
    def test_successful_launcher_reports_failure_of_an_already_exited_adopted_worker(self):
        with tempfile.TemporaryDirectory() as path:
            launcher = """
import os, subprocess, sys, time
from pathlib import Path
ready = Path(sys.argv[1]) / 'ready'
worker = 'from pathlib import Path; import sys; Path(sys.argv[1]).touch(); sys.exit(23)'
child = subprocess.Popen([sys.executable, '-c', worker, str(ready)], start_new_session=True)
deadline = time.monotonic() + 4
while not ready.exists() and time.monotonic() < deadline:
    time.sleep(0.02)
time.sleep(0.1)
os._exit(0 if ready.exists() else 91)
"""
            self.assertEqual(run_owned_process([sys.executable, '-c', launcher, path]), 23)

    @unittest.skipUnless(sys.platform == 'linux', 'requires Linux subreaper')
    def test_cancel_drains_worker_adopted_while_launcher_remains_live(self):
        worker = """
from pathlib import Path
import signal, sys, time
root = Path(sys.argv[1])
def stop(*_):
    (root / 'worker-stopped').touch()
    sys.exit()
signal.signal(signal.SIGTERM, stop)
(root / 'worker-started').touch()
time.sleep(30)
"""
        launcher = """
from pathlib import Path
import subprocess, sys, time
root = Path(sys.argv[1])
intermediate = 'import subprocess, sys; subprocess.Popen([sys.executable, "-c", *sys.argv[1:]])'
subprocess.run([sys.executable, '-c', intermediate, sys.argv[2], str(root)], check=True)
(root / 'intermediate-exited').touch()
time.sleep(30)
"""
        with tempfile.TemporaryDirectory() as name:
            root = Path(name)
            # nosemgrep: python.lang.security.audit.dangerous-subprocess-use-audit.dangerous-subprocess-use-audit
            with subprocess.Popen(
                    [sys.executable, '-B', str(Path(__file__).with_name('build_processes.py')),
                     sys.executable, '-c', launcher, name, worker]) as supervisor:  # nosec B603
                deadline = time.monotonic() + 5
                while not all((root / marker).exists() for marker in ('worker-started', 'intermediate-exited')):
                    self.assertLess(time.monotonic(), deadline, 'launcher fixture did not start')
                    time.sleep(0.02)
                supervisor.terminate()
                self.assertEqual(supervisor.wait(timeout=5), 143)
                self.assertTrue((root / 'worker-stopped').exists())

    @unittest.skipUnless(sys.platform == 'linux', 'requires Linux subreaper')
    def test_cancellation_signals_a_nested_worker_while_wrapper_waits(self):
        worker = """
from pathlib import Path
import signal, sys, time
root = Path(sys.argv[1])
def stop(*_):
    (root / 'nested-worker-stopped').touch()
    sys.exit()
signal.signal(signal.SIGTERM, stop)
(root / 'nested-worker-started').touch()
time.sleep(30)
"""
        launcher = """
from pathlib import Path
import signal, subprocess, sys, time
child = subprocess.Popen([sys.executable, '-c', sys.argv[2], sys.argv[1]], start_new_session=True)
def stop(*_):
    child.wait()
    sys.exit()
signal.signal(signal.SIGTERM, stop)
(Path(sys.argv[1]) / 'launcher-ready').touch()
time.sleep(30)
"""
        with tempfile.TemporaryDirectory() as name:
            root = Path(name)
            # nosemgrep: python.lang.security.audit.dangerous-subprocess-use-audit.dangerous-subprocess-use-audit
            with subprocess.Popen(
                    [sys.executable, '-B', str(Path(__file__).with_name('build_processes.py')),
                     sys.executable, '-c', launcher, name, worker]) as supervisor:  # nosec B603
                deadline = time.monotonic() + 5
                while not all((root / name).exists() for name in ('launcher-ready', 'nested-worker-started')):
                    self.assertLess(time.monotonic(), deadline, 'nested worker fixture did not start')
                    time.sleep(0.02)
                supervisor.terminate()
                self.assertEqual(supervisor.wait(timeout=5), 143)
                self.assertTrue((root / 'nested-worker-stopped').exists())

    def test_signal_during_final_worker_drain_overrides_success(self):
        def cancel_during_drain(*_, **_kwargs):
            signal.raise_signal(signal.SIGTERM)
            return 0

        with patch('build_processes.drain_owned_workers', side_effect=cancel_during_drain) as drain:
            self.assertEqual(run_owned_process([sys.executable, '-c', 'pass']), 143)
            drain.assert_called_once()

    def test_worker_inherits_background_priority(self):
        code = (
            'import os, sys; from build_processes import run_owned_process; '
            'limit = min(19, os.nice(0) + 10); '
            'worker = f"import os; assert os.nice(0) >= {limit}"; '
            'sys.exit(run_owned_process([sys.executable, "-c", worker]))'
        )
        # nosemgrep: python.lang.security.audit.dangerous-subprocess-use-audit.dangerous-subprocess-use-audit, python_exec_rule-subprocess-call-array
        subprocess.run([sys.executable, '-B', '-c', code], cwd=Path(__file__).resolve().parent,
                       env={**os.environ, 'NINJA_BUILD_IN_BACKGROUND': '1'}, check=True, timeout=5)  # nosec B603

    def check_failed_launcher_drains_workers(self, detach):
        with tempfile.TemporaryDirectory() as path:
            root = Path(path)
            child = """
import fcntl, os, signal, sys, time
from pathlib import Path
root = Path(sys.argv[1])
getattr(os, sys.argv[2])()
def stop(*_):
    time.sleep(0.1)
    (root / 'stopped').touch()
    sys.exit(0)
signal.signal(signal.SIGTERM, stop)
with (root / 'lifetime').open('rb') as lifetime:
    (root / 'ready').write_text(str(os.getpid()))
    fcntl.flock(lifetime, fcntl.LOCK_SH)
"""
            launcher = """
import subprocess, sys, time
from pathlib import Path
subprocess.Popen([sys.executable, '-c', sys.argv[2], sys.argv[1], sys.argv[3]])
ready = Path(sys.argv[1]) / 'ready'
deadline = time.monotonic() + 4
while not ready.exists() and time.monotonic() < deadline:
    time.sleep(0.02)
sys.exit(17 if ready.exists() else 91)
"""
            # A slow process census must still find a live worker. Closing the
            # lock also releases the fixture if its test process exits early.
            with (root / 'lifetime').open('wb') as lifetime:
                fcntl.flock(lifetime, fcntl.LOCK_EX)
                self.assertEqual(run_owned_process([sys.executable, '-c', launcher, str(root), child, detach]), 17)
            self.assertTrue((root / 'stopped').is_file())
            child_pid = int((root / 'ready').read_text())
            self.assertFalse(any(pid == child_pid and not state.startswith('Z') for pid, _, _, state in processes()))

    def test_owned_worker_inherits_the_hard_descriptor_limit(self):
        code = (
            'import resource, sys; from build_processes import run_owned_process; '
            'resource.setrlimit(resource.RLIMIT_NOFILE, (64, 128)); '
            'sys.exit(run_owned_process([sys.executable, "-c", '
            '"import resource; assert resource.getrlimit(resource.RLIMIT_NOFILE) == (128, 128)"]))'
        )
        # nosemgrep: python.lang.security.audit.dangerous-subprocess-use-audit.dangerous-subprocess-use-audit, python_exec_rule-subprocess-call-array
        subprocess.run([sys.executable, '-B', '-c', code], cwd=Path(__file__).resolve().parent,
                       check=True, timeout=5)  # nosec B603

    def test_nested_session_and_unrelated_process(self):
        with tempfile.TemporaryDirectory() as path:
            ready = Path(path) / 'ready.json'
            child_code = ('import signal,time,sys,os,json; from pathlib import Path; '
                          'signal.signal(signal.SIGTERM, signal.SIG_IGN); '
                          'Path(sys.argv[1]).write_text(json.dumps({"child":os.getpid()})); time.sleep(60)')
            parent_code = ('import subprocess,sys,json,time; from pathlib import Path; '
                           'p=subprocess.Popen([sys.executable,"-c",sys.argv[2],sys.argv[1]],start_new_session=True); '
                           'p.wait()')
            # 已审计：固定工具或测试解释器的 argv；无 shell，无外部命令文本。
            # nosemgrep: python.lang.security.audit.dangerous-subprocess-use-audit.dangerous-subprocess-use-audit, python_exec_rule-subprocess-call-array
            other = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'], start_new_session=True)  # nosec B603
            # 已审计：固定工具或测试解释器的 argv；无 shell，无外部命令文本。
            # nosemgrep: python.lang.security.audit.dangerous-subprocess-use-audit.dangerous-subprocess-use-audit, python_exec_rule-subprocess-call-array
            root = subprocess.Popen([sys.executable, '-c', parent_code, str(ready), child_code], start_new_session=True)  # nosec B603
            child = None
            try:
                deadline = time.monotonic() + 5
                while not ready.exists() and time.monotonic() < deadline:
                    time.sleep(0.05)
                child = json.loads(ready.read_text())['child']
                result = stop_process_tree(root.pid, timeout=0.3)
                self.assertEqual(set(result['groups']), {root.pid, child})
                self.assertIn(child, result['forcedGroups'])
                self.assertNotEqual(root.wait(timeout=3), 0)
                deadline = time.monotonic() + 3
                while any(p == child and not state.startswith('Z') for p, _, _, state in processes()) and time.monotonic() < deadline:
                    time.sleep(0.05)
                self.assertFalse(any(p == child and not state.startswith('Z') for p, _, _, state in processes()))
                self.assertIsNone(other.poll())
            finally:
                for pid in [root.pid, child, other.pid]:
                    if pid:
                        signal_group(pid, signal.SIGKILL)
                root.wait()
                other.wait()

    def test_nonisolated_child_is_refused_and_kept_alive(self):
        # 已审计：固定工具或测试解释器的 argv；无 shell，无外部命令文本。
        # nosemgrep: python.lang.security.audit.dangerous-subprocess-use-audit.dangerous-subprocess-use-audit, python_exec_rule-subprocess-call-array
        child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'])  # nosec B603
        try:
            with self.assertRaises(ValueError):
                stop_process_tree(child.pid)
            self.assertIsNone(child.poll())
        finally:
            child.terminate()
            child.wait()

    def test_finished_child_is_a_noop(self):
        # 已审计：固定工具或测试解释器的 argv；无 shell，无外部命令文本。
        # nosemgrep: python.lang.security.audit.dangerous-subprocess-use-audit.dangerous-subprocess-use-audit, python_exec_rule-subprocess-call-array
        child = subprocess.Popen([sys.executable, '-c', 'pass'], start_new_session=True)  # nosec B603
        child.wait()
        self.assertEqual(stop_process_tree(child.pid), {'groups': [], 'forcedGroups': []})

    def test_permission_error_with_live_process_is_not_hidden(self):
        with patch('build_processes.os.killpg', side_effect=PermissionError), \
                patch('build_processes.processes', return_value=[(23, 1, 23, 'S')]):
            with self.assertRaises(PermissionError):
                signal_group(23, signal.SIGCONT)

    def test_permission_error_after_group_exit_is_a_noop(self):
        for rows in [[], [(23, 1, 23, 'Z')]]:
            with self.subTest(rows=rows), \
                    patch('build_processes.os.killpg', side_effect=PermissionError), \
                    patch('build_processes.processes', return_value=rows):
                signal_group(23, signal.SIGCONT)

    def test_permission_error_recheck_failure_is_not_hidden(self):
        with patch('build_processes.os.killpg', side_effect=PermissionError), \
                patch('build_processes.processes', side_effect=OSError):
            with self.assertRaises(OSError):
                signal_group(23, signal.SIGCONT)


if __name__ == '__main__':
    unittest.main()
