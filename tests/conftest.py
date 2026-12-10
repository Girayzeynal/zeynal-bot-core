"""Test-only cleanup compatibility for Android UserLAnd/proot filesystems.

Retries only ENOTEMPTY while removing directories created beneath the system
temporary directory. Production modules and application cleanup are untouched.
"""
import errno
import os
import shutil
import stat
import tempfile
import time
from pathlib import Path


_ORIGINAL_RMTREE = shutil.rmtree
_TEMP_ROOT = Path(tempfile.gettempdir()).absolute()


def _is_test_temp_tree(value):
    try:
        path = Path(os.fsdecode(value)).absolute()
        return path != _TEMP_ROOT and _TEMP_ROOT in path.parents
    except (TypeError, ValueError, OSError):
        return False


def _repair_readonly_temp_entries(root):
    """Restore owner write/search bits only inside an owned temporary tree."""
    root = Path(root)
    for current, dirs, files in os.walk(root, topdown=False, followlinks=False):
        for name in files + dirs:
            path = Path(current) / name
            try:
                info = path.lstat()
                if stat.S_ISLNK(info.st_mode):
                    continue
                if info.st_uid != os.geteuid():
                    continue
                needed = stat.S_IWUSR
                if stat.S_ISDIR(info.st_mode):
                    needed |= stat.S_IXUSR
                mode = stat.S_IMODE(info.st_mode)
                if mode & needed != needed:
                    path.chmod(mode | needed, follow_symlinks=False)
            except (OSError, NotImplementedError):
                pass


def _proot_safe_rmtree(path, *args, **kwargs):
    if not _is_test_temp_tree(path):
        return _ORIGINAL_RMTREE(path, *args, **kwargs)

    last_error = None
    for attempt in range(8):
        try:
            return _ORIGINAL_RMTREE(path, *args, **kwargs)
        except OSError as exc:
            if exc.errno == errno.EACCES and attempt == 0:
                _repair_readonly_temp_entries(path)
                last_error = exc
                continue
            if exc.errno != errno.ENOTEMPTY:
                raise
            last_error = exc
            # proot/FUSE may report a directory non-empty while a concurrent
            # unlink is still settling. Retry the same bounded temp-tree delete.
            time.sleep(0.025 * (attempt + 1))
    raise last_error


# tempfile.TemporaryDirectory delegates to tempfile._shutil.rmtree; shutil and
# tempfile._shutil normally reference the same module, but assign explicitly
# to make the behavior stable if either alias was rebound by the runtime.
shutil.rmtree = _proot_safe_rmtree
tempfile._shutil.rmtree = _proot_safe_rmtree
