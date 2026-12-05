"""The private runtime's receipt, checked before anything runs the runtime's Python, and the
one place that builds the runtime.

install() (setup.sh, which guided setup from the menu, the settings window and `video-trans
setup` all run) holds an exclusive lock for the whole build, reads requirements.lock once into a
private read-only snapshot, deletes the old receipt and runtime, installs exactly that snapshot
and writes the receipt from the snapshot's SHA256. The receipt names that SHA256, the exact
CPython version and the runtime folder, and the setup policy (SETUP_POLICY); the runtime's
bin/python must lead into its own interpreter folder (interpreters()). verified() accepts the runtime only when the receipt is
a regular file of this user, read without following a link, whose text is exactly that line for
the current lock; an old, partly built or foreign runtime, or one built from a lock that changed
meanwhile, never runs. Without it, setup and status run on the system Python (SYSTEM_PYTHON);
the caption controller and its worker need the verified runtime.

Standard library only and no imports from this folder, so `/usr/bin/python3 -I runtime_check.py`
works before the runtime exists:
  check            exit 0 when the runtime is verified, else 1
  install          (setup.sh) build the runtime unless it is verified; exit 4 when another
                   setup holds the lock
  exec SCRIPT ...  run SCRIPT on the verified runtime's Python; exit 3 when it is not verified

Long-running processes (the caption controller, its speech worker) never start a runtime process
with their own, possibly outdated copy of this module: they start it through command(), a fresh
`exec` of this file as it is on disk. The controller also refuses a worker start when the
installed code differs from the code it started with (code_fingerprint()).
"""
import fcntl
import hashlib
import os
from pathlib import Path
import shutil
import stat
import subprocess
import sys
import tempfile

PYTHON_VERSION = '3.12.14'
# The setup policy the receipt names. 2 (1.3.8; Omarchy Video Trans 0.7.10, which shares this
# runtime folder and writes the same receipt): uv runs in the allowlisted uv_env() and the
# interpreter is downloaded into the runtime's own interpreter folder (interpreters()), never
# reused from uv's shared one. A receipt of an older policy (or none) never matches.
SETUP_POLICY = 2
SYSTEM_PYTHON = '/usr/bin/python3'
ROOT = Path(__file__).resolve().parent
LOCK = ROOT / 'requirements.lock'
RECEIPT = '.verified-runtime'
RECEIPT_LIMIT = 4096
SETUP_LOCK = '.setup.lock'   # in the runtime's parent folder, shared by every setup
NEEDS_SETUP = 'Maprisma Video Translator needs its one-time setup first. Press Set up now, or run video-trans setup.'
SETUP_RUNNING = 'Maprisma Video Translator setup is already running (window or terminal). Wait until it has finished, then try again.'
NOT_VERIFIED = 'The runtime was installed but its receipt could not be verified; run setup again.'
INSTALL_FAILED = 'Installing the runtime failed: {}'
LOCK_CHANGED = ('requirements.lock changed while setup was running (app update?). '
                'The runtime was not accepted for the new lock; run setup again.')
# Minimal allowlist of inherited variables for `uv`. Every UV_*, PIP_*, PYTHON*, VIRTUAL_ENV,
# CONDA_*, LD_* and other override is stripped so inherited variables (for example
# UV_PYTHON_DOWNLOADS_JSON_URL, UV_PYTHON_INSTALL_MIRROR, UV_INDEX_URL, UV_CONFIG_FILE,
# UV_INSECURE_HOST or UV_NO_VERIFY_HASHES) cannot replace uv's embedded CPython metadata/digests
# or bypass package hash verification.
UV_ENV_ALLOW = frozenset((
    'HOME', 'USER', 'LOGNAME', 'LANG', 'PATH', 'TERM', 'TMPDIR',
    'XDG_CACHE_HOME', 'XDG_CONFIG_HOME', 'XDG_DATA_HOME', 'XDG_RUNTIME_DIR',
    'SSL_CERT_FILE', 'SSL_CERT_DIR',
    'HTTP_PROXY', 'HTTPS_PROXY', 'NO_PROXY', 'ALL_PROXY',
    'http_proxy', 'https_proxy', 'no_proxy', 'all_proxy',
))


def uv_env(environ=None):
    """A clean allowlisted environment for every `uv` subprocess (LC_* kept, uv's own config,
    project discovery and non-managed interpreters switched off)."""
    source = os.environ if environ is None else environ
    env = {k: v for k, v in source.items() if k in UV_ENV_ALLOW or k.startswith('LC_')}
    env['UV_NO_CONFIG'] = '1'
    env['UV_NO_PROJECT'] = '1'
    env['UV_MANAGED_PYTHON'] = '1'
    return env


def runtime():
    """~/.local/share/video-trans/runtime (an empty XDG_DATA_HOME counts as unset, as in bash)."""
    return Path(os.environ.get('XDG_DATA_HOME') or Path.home() / '.local/share') / 'video-trans/runtime'


def python(root=None):
    return (root or runtime()) / 'bin/python'


def interpreters(root=None):
    """The runtime's own CPython folder (next to it: ~/.local/share/video-trans/python). Setup
    deletes it and lets uv download the interpreter into it again on every rebuild (uv checks the
    download against the SHA256 it ships), so no interpreter installed earlier, under an older
    policy or by another tool, is ever reused."""
    return (root or runtime()).parent / 'python'


def current_digest():
    """SHA256 of requirements.lock as it is now (what the startup checks compare against)."""
    return hashlib.sha256(LOCK.read_bytes()).hexdigest()


def expected(root=None, digest=None):
    """The receipt line for the setup policy, a lock digest (default: the current lock), the
    interpreter version and the runtime folder."""
    digest = digest or current_digest()
    return (f'video-trans-runtime policy={SETUP_POLICY} lock={digest} python={PYTHON_VERSION} '
            f'path={root or runtime()}\n')


def read_receipt(root=None):
    """The receipt's bytes: a regular file of this user, opened without following a link or
    blocking on a FIFO, at most RECEIPT_LIMIT bytes; None for anything else."""
    try:
        fd = os.open(str((root or runtime()) / RECEIPT), os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC)
    except OSError:
        return None
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_size > RECEIPT_LIMIT:
            return None
        data = os.read(fd, RECEIPT_LIMIT + 1)
        return None if len(data) > RECEIPT_LIMIT else data
    except OSError:
        return None
    finally:
        os.close(fd)


def verified(root=None, digest=None):
    """The runtime folder is a real folder of this user, its receipt matches the lock (default:
    the current one) exactly and its interpreter is executable. Nothing of the runtime is
    executed here."""
    root = root or runtime()
    try:
        info = os.lstat(root)
        if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid():
            return False
        data = read_receipt(root)
        if data is None or data != expected(root, digest).encode():
            return False
        exe = python(root)
        if not (exe.is_file() and os.access(exe, os.X_OK)):
            return False
        # the interpreter is the one setup downloaded into the runtime's own folder: a real
        # folder of this user (a link there, e.g. to uv's shared folder, never counts) holding a
        # regular file of this user
        folder = interpreters(root)
        info = os.lstat(folder)
        if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid():
            return False
        own, real = os.path.realpath(folder), os.path.realpath(exe)
        if not real.startswith(own + os.sep):
            return False
        target = os.stat(real)
        return stat.S_ISREG(target.st_mode) and target.st_uid == os.getuid()
    except OSError:
        return False


def write_receipt(digest, root=None):
    """Written by install() after `uv pip sync` of the snapshot with this digest succeeded: a
    fresh private file renamed into place."""
    root = root or runtime()
    fd, temporary = tempfile.mkstemp(prefix=RECEIPT + '.', dir=root)
    try:
        with os.fdopen(fd, 'w') as handle:
            handle.write(expected(root, digest))
        os.replace(temporary, root / RECEIPT)
    except BaseException:
        try:
            os.unlink(temporary)
        except OSError:
            pass
        raise


class SetupBusy(RuntimeError):
    pass


def setup_lock(root):
    """Exclusive, non-blocking flock on <runtime parent>/.setup.lock, a private regular file of
    this user in a real folder of this user. Returns the open descriptor; raises SetupBusy.
    The Video Trans plugin uses the same runtime folder and lock, so its setup and this app's
    never build the runtime at the same time either."""
    parent = root.parent
    parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    info = os.lstat(parent)
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid():
        raise RuntimeError(f'Refusing {parent}: not a folder of this user.')
    fd = os.open(str(parent / SETUP_LOCK), os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC, 0o600)
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid():
            raise RuntimeError('Refusing a setup lock that is not a private regular file.')
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        os.close(fd)
        raise SetupBusy(SETUP_RUNNING)
    except BaseException:
        os.close(fd)
        raise
    return fd


def command(*args):
    """The argv that starts ARGS on the runtime's Python through a FRESH `runtime_check.py exec`
    on the system Python. Every start of a runtime process (controller, worker, Whisper download
    child) uses it, so the receipt is always checked by runtime_check.py as it is on disk at that
    moment (current SETUP_POLICY, current requirements.lock), never by a copy loaded earlier into
    a long-running process that may predate an app update."""
    return [SYSTEM_PYTHON, '-I', str(ROOT / 'runtime_check.py'), 'exec', *map(str, args)]


def code_fingerprint(root=None):
    """SHA256 over the installed backend as it is on disk now: every top-level *.py and
    requirements.lock. A long-running process takes it at start and compares it before it starts
    a runtime process; a difference means the app was updated under it. None when a file cannot
    be read (counts as changed, e.g. an AppImage whose mount is gone)."""
    root = Path(root or ROOT)
    digest = hashlib.sha256()
    try:
        for path in sorted(root.glob('*.py')) + [root / 'requirements.lock']:
            data = path.read_bytes()
            digest.update(path.name.encode() + b'\0' + str(len(data)).encode() + b'\0' + data)
    except OSError:
        return None
    return digest.hexdigest()


UPDATED_WHILE_RUNNING = ('Maprisma Video Translator was updated while it was running: press Stop to close it, '
                         'then start it again (the new version checks its runtime first).')


def changed_since(started):
    """True when the installed code differs from STARTED (a code_fingerprint() taken when the
    process started), or either cannot be read."""
    return started is None or code_fingerprint() != started


def worker_gate(started, worker_running, idle):
    """What a controller does with a new action for its speech worker (start, models, suggest,
    download, outputs), checked before anything else, also while a worker is already running.
    None while the installed code is still the code it started with (STARTED). After an update:
    'stop' when a pre-update worker runs idle (no captions, startup or download in progress): it is
    stopped so it gets no more work; 'refuse' otherwise (no worker, or a running session, which
    goes on until Stop). The action itself is never sent in either case."""
    if not changed_since(started):
        return None
    return 'stop' if worker_running and idle else 'refuse'


def snapshot_lock(folder):
    """requirements.lock read exactly once: its bytes go to a read-only file in a private folder
    and its SHA256 is taken from the same bytes. Returns (snapshot path, digest)."""
    data = LOCK.read_bytes()
    path = Path(folder) / 'requirements.lock'
    fd = os.open(str(path), os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC, 0o400)
    with os.fdopen(fd, 'wb') as handle:
        handle.write(data)
    return path, hashlib.sha256(data).hexdigest()


def _remove(path):
    """A folder with everything in it, or a link or file itself (never followed); nothing if absent."""
    try:
        info = os.lstat(path)
    except FileNotFoundError:
        return
    if stat.S_ISDIR(info.st_mode):
        shutil.rmtree(path)
    else:
        os.unlink(path)


def discard(root):
    """Receipt first, then the runtime, then its interpreter folder: a runtime being rebuilt is
    never certified, and its interpreter is downloaded again. A link or file where either belongs
    is removed itself, never followed."""
    try:
        info = os.lstat(root)
    except FileNotFoundError:
        info = None
    if info is not None and stat.S_ISDIR(info.st_mode):
        try:
            os.unlink(root / RECEIPT)
        except FileNotFoundError:
            pass
    _remove(root)
    _remove(interpreters(root))


def install(root=None, uv='uv'):
    """Builds the runtime unless it is verified for the lock snapshot, under the setup lock.
    Returns 0 (ready), 1 (failed or the lock changed meanwhile); raises SetupBusy."""
    root = root or runtime()
    lock_fd = setup_lock(root)
    try:
        with tempfile.TemporaryDirectory(prefix='video-trans-setup-') as private:
            snapshot, digest = snapshot_lock(private)
            if not verified(root, digest):
                discard(root)
                # The children inherit the lock, so it stays held while any of them still runs,
                # and run in a minimal allowlisted environment inside the private temp folder, so
                # inherited UV_* / PIP_* / PYTHON* variables or project files in the caller's cwd
                # cannot change interpreter download metadata, mirrors, indexes or hash checks.
                target = Path(os.path.abspath(root))
                # The interpreter goes into the runtime's own, freshly emptied folder (discard()
                # above), downloaded through a private cache: uv's shared interpreters, possibly
                # installed under an older policy, are never found or reused; no links in
                # ~/.local/bin, no registry entries.
                env = uv_env()
                env.update(UV_PYTHON_INSTALL_DIR=str(interpreters(target)),
                           UV_PYTHON_CACHE_DIR=str(Path(private) / 'python-cache'),
                           UV_PYTHON_INSTALL_BIN='0', UV_PYTHON_INSTALL_REGISTRY='0')
                run = dict(check=True, stdin=subprocess.DEVNULL, pass_fds=(lock_fd,),
                           cwd=private, env=env)
                # Exact interpreter, uv-managed only (--managed-python): uv installs this CPython
                # build only after checking it against the SHA256 it ships for that download.
                subprocess.run([uv, 'venv', '--managed-python', '--python', PYTHON_VERSION,
                                '--no-config', '--no-project', str(target)], **run)
                # Exactly the snapshot's files (sha256 checked), wheels only, nothing else installed.
                subprocess.run([uv, 'pip', 'sync', '--python', str(python(target)), '--no-config',
                                '--require-hashes', '--only-binary', ':all:', '--reinstall', str(snapshot)], **run)
                write_receipt(digest, root)
                if not verified(root, digest):
                    print(NOT_VERIFIED, file=sys.stderr)
                    return 1
        if not verified(root):
            print(LOCK_CHANGED, file=sys.stderr)
            return 1
        return 0
    finally:
        os.close(lock_fd)


def main(argv):
    args = argv[1:]
    if args == ['check']:
        return 0 if verified() else 1
    if args == ['install']:
        try:
            return install()
        except SetupBusy as exc:
            print(exc, file=sys.stderr)
            return 4
        except subprocess.CalledProcessError as exc:
            step = 'uv pip sync' if exc.cmd[1] == 'pip' else 'uv venv'
            print(INSTALL_FAILED.format(f'{step} exited with {exc.returncode}.'), file=sys.stderr)
            return 1
        except (OSError, RuntimeError) as exc:
            print(INSTALL_FAILED.format(exc), file=sys.stderr)
            return 1
    if len(args) >= 2 and args[0] == 'exec':
        if not verified():
            print(NEEDS_SETUP, file=sys.stderr)
            return 3
        exe = str(python())
        os.execv(exe, [exe, *args[1:]])
    print('usage: runtime_check.py check | install | exec SCRIPT [ARGS...]', file=sys.stderr)
    return 2


if __name__ == '__main__':
    sys.exit(main(sys.argv))
