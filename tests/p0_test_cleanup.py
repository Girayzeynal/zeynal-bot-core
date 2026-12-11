"""Strict cleanup of newly allocated synthetic test roots only.

No runtime archive is ever supplied to this helper. Do not hide ENOTEMPTY:
retry a bounded number of times, then expose the residual paths and fail.
"""
import errno
import os
from pathlib import Path
import stat
import tempfile
import time


class SyntheticDirectory:
    def __init__(self):
        self.parent = Path(tempfile.gettempdir()).resolve()
        self.name = tempfile.mkdtemp(prefix="zeynal-p0-test-", dir=self.parent)
        self.root = Path(self.name)
        s = self.root.lstat()
        self.identity = (s.st_dev,s.st_ino)
        self.closed = False

    def cleanup(self):
        if self.closed:
            return
        root = self.root
        s = root.lstat()
        if (root.parent != self.parent or root.resolve()!=root or
                not root.name.startswith("zeynal-p0-test-") or
                not stat.S_ISDIR(s.st_mode) or (s.st_dev,s.st_ino)!=self.identity):
            raise RuntimeError("P0_TEST_CLEANUP_ROOT_REFUSED")
        def remove(path):
            s=path.lstat()
            if stat.S_ISDIR(s.st_mode):
                path.chmod(0o700)
                for child in list(path.iterdir()):
                    remove(child)
                path.rmdir()
            elif stat.S_ISLNK(s.st_mode):
                path.unlink()
            elif stat.S_ISREG(s.st_mode):
                # Never chmod a shared hard-link inode.
                if s.st_nlink==1:
                    path.chmod(0o600)
                path.unlink()
            else:
                raise RuntimeError("P0_TEST_CLEANUP_UNEXPECTED_ENTRY")
        for attempt in range(5):
            try:
                remove(root)
                self.closed=True
                return
            except OSError as exc:
                if exc.errno not in (errno.ENOTEMPTY,errno.EBUSY,errno.ENOENT):
                    raise
                if not root.exists():
                    self.closed=True
                    return
                if attempt==4:
                    raise RuntimeError("P0_TEST_CLEANUP_BLOCKED: "+str(root)+
                                       " entries="+repr(list(root.iterdir()))) from exc
                time.sleep(0.05*(attempt+1))
