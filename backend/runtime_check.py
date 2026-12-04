"""The private runtime's receipt, checked before anything runs the runtime's Python.

setup.sh writes the receipt (write_receipt) only after a complete hashed install into a fresh
runtime. It names the current requirements.lock's SHA256, the exact CPython version and the
runtime folder. verified() accepts the runtime only when the receipt is a regular file of this
user, read without following a link, whose text is exactly that line for the current lock; an
old, partly built or foreign runtime never runs. Without it, setup and status run on the system
Python (SYSTEM_PYTHON); the caption controller and its worker need the verified runtime.

Standard library only and no imports from this folder, so `/usr/bin/python3 -I runtime_check.py`
works before the runtime exists:
  check            exit 0 when the runtime is verified, else 1
  python-version   the CPython version setup.sh installs
  write-receipt    (setup.sh) write the receipt for the runtime just built, then check it
  exec SCRIPT ...  run SCRIPT on the verified runtime's Python; exit 3 when it is not verified
"""
import hashlib
import os
from pathlib import Path
import stat
import sys
import tempfile

PYTHON_VERSION = '3.12.14'
SYSTEM_PYTHON = '/usr/bin/python3'
ROOT = Path(__file__).resolve().parent
LOCK = ROOT / 'requirements.lock'
RECEIPT = '.verified-runtime'
RECEIPT_LIMIT = 4096
NEEDS_SETUP = 'Maprisma Video Translator needs its one-time setup first. Press Set up now, or run video-trans setup.'


def runtime():
    """~/.local/share/video-trans/runtime (an empty XDG_DATA_HOME counts as unset, as in bash)."""
    return Path(os.environ.get('XDG_DATA_HOME') or Path.home() / '.local/share') / 'video-trans/runtime'


def python(root=None):
    return (root or runtime()) / 'bin/python'


def expected(root=None):
    """The receipt line for the current lock, interpreter version and runtime folder."""
    digest = hashlib.sha256(LOCK.read_bytes()).hexdigest()
    return f'video-trans-runtime lock={digest} python={PYTHON_VERSION} path={root or runtime()}\n'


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


def verified(root=None):
    """The runtime folder is a real folder of this user, its receipt matches the current lock
    exactly and its interpreter is executable. Nothing of the runtime is executed here."""
    root = root or runtime()
    try:
        info = os.lstat(root)
        if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid():
            return False
        data = read_receipt(root)
        if data is None or data != expected(root).encode():
            return False
        exe = python(root)
        return exe.is_file() and os.access(exe, os.X_OK)
    except OSError:
        return False


def write_receipt(root=None):
    """Written by setup.sh after `uv pip sync` succeeded: a fresh private file renamed into place."""
    root = root or runtime()
    fd, temporary = tempfile.mkstemp(prefix=RECEIPT + '.', dir=root)
    try:
        with os.fdopen(fd, 'w') as handle:
            handle.write(expected(root))
        os.replace(temporary, root / RECEIPT)
    except BaseException:
        try:
            os.unlink(temporary)
        except OSError:
            pass
        raise


def main(argv):
    args = argv[1:]
    if args == ['check']:
        return 0 if verified() else 1
    if args == ['python-version']:
        print(PYTHON_VERSION)
        return 0
    if args == ['write-receipt']:
        write_receipt()
        return 0 if verified() else 1
    if len(args) >= 2 and args[0] == 'exec':
        if not verified():
            print(NEEDS_SETUP, file=sys.stderr)
            return 3
        exe = str(python())
        os.execv(exe, [exe, *args[1:]])
    print('usage: runtime_check.py check | python-version | write-receipt | exec SCRIPT [ARGS...]', file=sys.stderr)
    return 2


if __name__ == '__main__':
    sys.exit(main(sys.argv))
