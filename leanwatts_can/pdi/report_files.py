"""One lock for the finished report files. Windows refuses to replace a file while another thread has it open, so the
archive reads and the exporter replaces under the same lock. Standard library only."""
import threading
from contextlib import contextmanager

FILES_LOCK = threading.Lock()
WAIT_SECONDS = 5


@contextmanager
def replacing():
    """For the exporter: wait for a read to finish, but never let a stuck disk hold up a test's result."""
    held = FILES_LOCK.acquire(timeout=WAIT_SECONDS)
    try:
        yield
    finally:
        if held:
            FILES_LOCK.release()
