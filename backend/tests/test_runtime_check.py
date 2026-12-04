"""The runtime receipt: no entry point runs the private runtime's Python unless setup.sh's receipt
matches the current lock (runtime_check.py, bridge.sh, setup.sh, bridge.py, gui.py).
Every test uses a temporary HOME/XDG_DATA_HOME with a fake runtime whose "python" only leaves a
marker file, so nothing real is started. Runs on the system Python."""
import hashlib
import os
from pathlib import Path
import stat
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
import bridge
import runtime_check

FAKE_PYTHON = '#!/bin/sh\nprintf "%s\\n" "$*" > "$MARKER"\n'


class Fixture(unittest.TestCase):
    def setUp(self):
        self.folder = tempfile.TemporaryDirectory()
        self.home = Path(self.folder.name)
        self.data = self.home / 'data'
        self.runtime = self.data / 'video-trans/runtime'
        self.marker = self.home / 'ran'
        self.env = dict(os.environ, HOME=str(self.home), XDG_DATA_HOME=str(self.data), MARKER=str(self.marker))
        self.environ = patch.dict(os.environ, HOME=str(self.home), XDG_DATA_HOME=str(self.data), MARKER=str(self.marker))
        self.environ.start()

    def tearDown(self):
        self.environ.stop()
        self.folder.cleanup()

    def build_runtime(self, receipt=True):
        (self.runtime / 'bin').mkdir(parents=True, exist_ok=True)
        python = self.runtime / 'bin/python'
        python.write_text(FAKE_PYTHON)
        python.chmod(0o755)
        if receipt:
            runtime_check.write_receipt()
        return python

    def run_script(self, *args, path=None):
        env = dict(self.env, **({'PATH': path} if path else {}))
        return subprocess.run(['bash', *args], cwd=self.home, env=env, capture_output=True, text=True, timeout=60)


class ReceiptTests(Fixture):
    def test_missing_receipt_is_not_verified(self):
        self.build_runtime(receipt=False)
        self.assertFalse(runtime_check.verified())

    def test_valid_receipt_is_verified(self):
        self.build_runtime()
        self.assertTrue(runtime_check.verified())
        self.assertEqual(stat.S_IMODE((self.runtime / runtime_check.RECEIPT).stat().st_mode) & 0o077, 0)

    def test_stale_receipts_are_not_verified(self):
        self.build_runtime()
        line = runtime_check.expected()
        digest = hashlib.sha256(runtime_check.LOCK.read_bytes()).hexdigest()
        receipt = self.runtime / runtime_check.RECEIPT
        for stale in (digest + '\n',                                      # 0.7.5's lock-hash-only record
                      line.replace(digest, '0' * 64),                     # an older lock
                      line.replace(runtime_check.PYTHON_VERSION, '3.12.13'),
                      line.replace(str(self.runtime), str(self.home / 'elsewhere')),
                      line + 'extra\n', ''):
            receipt.write_text(stale)
            self.assertFalse(runtime_check.verified(), stale)

    def test_partly_built_runtime_without_python_is_not_verified(self):
        self.build_runtime()
        (self.runtime / 'bin/python').unlink()
        self.assertFalse(runtime_check.verified())

    def test_receipt_or_runtime_behind_a_link_is_refused(self):
        self.build_runtime()
        receipt = self.runtime / runtime_check.RECEIPT
        real = self.home / 'receipt'
        real.write_bytes(receipt.read_bytes())
        receipt.unlink()
        receipt.symlink_to(real)
        self.assertFalse(runtime_check.verified())
        receipt.unlink()
        runtime_check.write_receipt()
        moved = self.home / 'moved-runtime'
        self.runtime.rename(moved)
        self.runtime.symlink_to(moved)
        self.assertFalse(runtime_check.verified())

    def test_foreign_or_oversized_receipt_is_refused(self):
        self.build_runtime()
        real_fstat = os.fstat
        foreign = lambda fd: os.stat_result((*real_fstat(fd)[:4], os.getuid() + 1, *real_fstat(fd)[5:]))
        with patch.object(runtime_check.os, 'fstat', side_effect=foreign):
            self.assertFalse(runtime_check.verified())
        (self.runtime / runtime_check.RECEIPT).write_bytes(b'x' * (runtime_check.RECEIPT_LIMIT + 1))
        self.assertFalse(runtime_check.verified())


class EntryPointTests(Fixture):
    def test_exec_runs_the_runtime_only_with_a_valid_receipt(self):
        self.build_runtime(receipt=False)
        result = subprocess.run(['/usr/bin/python3', '-I', str(ROOT / 'runtime_check.py'), 'exec', 'x.py', 'a'],
                                env=self.env, capture_output=True, text=True, timeout=30)
        self.assertEqual(result.returncode, 3)
        self.assertIn('one-time setup', result.stderr)
        self.assertFalse(self.marker.exists())
        runtime_check.write_receipt()
        result = subprocess.run(['/usr/bin/python3', '-I', str(ROOT / 'runtime_check.py'), 'exec', 'x.py', 'a'],
                                env=self.env, capture_output=True, text=True, timeout=30)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.marker.read_text(), 'x.py a\n')

    def test_bridge_sh_never_runs_the_runtime(self):
        self.build_runtime()   # even a verified runtime: the bridge is the system Python's
        result = self.run_script(str(ROOT / 'bridge.sh'), '--socket-path')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue(result.stdout.strip().endswith('.sock'))
        self.assertFalse(self.marker.exists())

    def test_bridge_starts_the_controller_only_on_a_verified_runtime(self):
        self.build_runtime(receipt=False)
        with patch.object(bridge, 'request', side_effect=FileNotFoundError), \
             patch.object(bridge.subprocess, 'Popen') as popen:
            with self.assertRaisesRegex(RuntimeError, 'one-time setup'):
                bridge.send(dict(action='start'))
            popen.assert_not_called()
            runtime_check.write_receipt()
            with patch.object(bridge.time, 'monotonic', side_effect=[0, 100]), self.assertRaises(RuntimeError):
                bridge.send(dict(action='start'))
        self.assertEqual(popen.call_args.args[0][0], str(self.runtime / 'bin/python'))

    def fake_tools(self):
        """uv, ffmpeg, pactl and quickshell stubs; `uv venv` makes a fake runtime, `uv pip sync` succeeds."""
        fake_bin = self.home / 'bin'; fake_bin.mkdir(exist_ok=True)
        log = self.home / 'uv.log'
        for name in ('ffmpeg', 'pactl', 'quickshell'):
            (fake_bin / name).write_text('#!/bin/sh\nexit 0\n'); (fake_bin / name).chmod(0o755)
        (fake_bin / 'uv').write_text(
            '#!/bin/bash\nprintf "%s\\n" "$*" >> ' + str(log) + '\n'
            'if [[ $1 == venv ]]; then dir="${@: -1}"; mkdir -p "$dir/bin"; '
            "printf '#!/bin/sh\\nexit 0\\n' > \"$dir/bin/python\"; chmod 755 \"$dir/bin/python\"; fi\n")
        (fake_bin / 'uv').chmod(0o755)
        return f'{fake_bin}:/usr/bin', log

    def test_setup_rebuilds_an_unverified_runtime_without_running_it(self):
        path, log = self.fake_tools()
        self.build_runtime(receipt=False)   # old or partly built: its python would leave the marker
        result = self.run_script(str(ROOT / 'setup.sh'), path=path)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse(self.marker.exists())
        self.assertIn('venv --managed-python --python 3.12.14', log.read_text())
        self.assertTrue(runtime_check.verified())
        log.unlink()
        result = self.run_script(str(ROOT / 'setup.sh'), path=path)   # verified: kept as it is
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse(log.exists())

    def test_failed_install_leaves_no_receipt(self):
        path, log = self.fake_tools()
        uv = self.home / 'bin/uv'
        uv.write_text(uv.read_text() + 'if [[ $1 == pip ]]; then exit 1; fi\n')
        result = self.run_script(str(ROOT / 'setup.sh'), path=path)
        self.assertNotEqual(result.returncode, 0)
        self.assertFalse((self.runtime / runtime_check.RECEIPT).exists())
        self.assertFalse(runtime_check.verified())


if __name__ == '__main__':
    unittest.main()
