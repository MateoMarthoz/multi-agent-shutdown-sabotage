"""One executable controller across calibration/production; ledger remains the budget authority."""

import fcntl
import json
import os
from contextlib import contextmanager
from datetime import UTC, datetime


@contextmanager
def controller_lease(path):
    fd = os.open(path, os.O_RDWR | os.O_CREAT, 0o600)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as e:
            raise ValueError("Another audit controller holds the execution lease") from e
        os.ftruncate(fd, 0)
        os.write(fd, json.dumps({"pid": os.getpid(), "at": datetime.now(UTC).isoformat()}).encode())
        os.fsync(fd)
        yield
    finally:
        fcntl.flock(fd, fcntl.LOCK_UN)
        os.close(fd)
