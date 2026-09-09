import os
import re
import shutil
import time


def resolve(base_dir: str, subpath: str = '') -> str | None:
    """Resolve a subpath under base_dir. Returns None if path traversal detected."""
    if not subpath:
        return base_dir
    p = os.path.normpath(os.path.join(base_dir, subpath.lstrip('/')))
    norm_base = os.path.normpath(base_dir) + os.sep
    if not p.startswith(norm_base) and p != os.path.normpath(base_dir):
        return None
    return p


def safe_name(name: str) -> str:
    """Sanitize a filename by replacing path separators and null bytes."""
    return re.sub(r'[/\\\0]', '_', name)


_usage_cache: dict = {'at': 0.0, 'used': 0}
_USAGE_TTL = 5.0  # seconds


def quota_used(upload_dir: str) -> int:
    """Total bytes under the upload dir (site usage), short-lived cache."""
    now = time.time()
    if now - _usage_cache['at'] < _USAGE_TTL:
        return _usage_cache['used']
    used = 0
    for dirpath, _dirnames, filenames in os.walk(upload_dir):
        for f in filenames:
            if f.startswith('.filehub'):
                continue
            try:
                used += os.path.getsize(os.path.join(dirpath, f))
            except OSError:
                pass
    _usage_cache.update(at=now, used=used)
    return used


def disk_free_bytes(path: str) -> int:
    return shutil.disk_usage(path).free


def fit_check(upload_dir: str, quota: int, safe_margin: int, size: int) -> tuple[bool, str]:
    """Can `size` bytes fit without breaking the quota or filling the disk?

    Returns (ok, reason). Free space on the OS partition is the hard limit;
    the site quota is the softer budget the user configured.
    """
    free = disk_free_bytes(upload_dir) - safe_margin
    quota_left = quota - quota_used(upload_dir)
    if size <= 0:
        ok = free > 0 and quota_left > 0
    else:
        ok = free >= size and quota_left >= size
    if ok:
        return True, ''
    avail = min(free, quota_left)
    return False, f'磁盘空间不足（当前可用约 {max(avail, 0) / (1024 * 1024):.0f}MB）'
