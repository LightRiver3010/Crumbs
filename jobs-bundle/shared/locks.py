"""Cross-process lock for serializing local dbt and warehouse mutations."""
from contextlib import contextmanager
import os
from pathlib import Path
import tempfile

from shared.settings import validate_identifier

try:
    import fcntl
except ImportError:  # Windows
    fcntl = None
    import msvcrt


@contextmanager
def warehouse_mutation_lock(name="crumbs_warehouse_mutation"):
    """Serialize manual CLI replays/dbt runs alongside Airflow's one-slot pool."""
    safe_name = validate_identifier(name, "lock_name")
    lock_dir = Path(os.getenv("CRUMBS_LOCK_DIR", tempfile.gettempdir()))
    lock_dir.mkdir(parents=True, exist_ok=True)
    lock_path = lock_dir / f"{safe_name}.lock"
    with open(lock_path, "a+", encoding="utf-8") as handle:
        if fcntl is not None:
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
        else:
            handle.seek(0)
            if handle.tell() == 0:
                handle.write(" ")
                handle.flush()
            handle.seek(0)
            msvcrt.locking(handle.fileno(), msvcrt.LK_LOCK, 1)
        try:
            yield lock_path
        finally:
            if fcntl is not None:
                fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
            else:
                handle.seek(0)
                msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
