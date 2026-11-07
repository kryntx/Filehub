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


def _internal(name: str) -> bool:
    """Internal bookkeeping entries that never count toward site usage.
    Mirrors routes/files.py's exclusion list so the quota bar, the upload
    gate and listings all agree."""
    return (name == '.chunks' or name == '.filehub_order'
            or name.startswith('.filehub'))


def quota_used(upload_dir: str) -> int:
    """Total bytes under the upload dir (site usage), short-lived cache."""
    now = time.time()
    if now - _usage_cache['at'] < _USAGE_TTL:
        return _usage_cache['used']
    used = 0
    for dirpath, dirnames, filenames in os.walk(upload_dir):
        dirnames[:] = [d for d in dirnames if not _internal(d)]
        for f in filenames:
            if _internal(f):
                continue
            try:
                used += os.path.getsize(os.path.join(dirpath, f))
            except OSError:
                pass
    _usage_cache.update(at=now, used=used)
    return used


def disk_free_bytes(path: str) -> int:
    return shutil.disk_usage(path).free


def _fmt(n: int) -> str:
    if n >= 1024 * 1024 * 1024:
        return f'{n / (1024 * 1024 * 1024):.1f}GB'
    return f'{max(n, 0) / (1024 * 1024):.0f}MB'


def fit_check(upload_dir: str, quota: int, safe_margin: int, size: int,
              *, resumed: int = 0) -> tuple[bool, str]:
    """Can an upload of `size` bytes (with `resumed` bytes already on disk)
    fit without breaking the quota or filling the disk?

    Returns (ok, reason). Disk space on the OS partition is the hard limit
    and only needs the bytes still to be written; the site quota must cover
    the file's final full size, because temp bytes count toward it once the
    transfer is atomically renamed into place.
    """
    free = disk_free_bytes(upload_dir) - safe_margin
    quota_left = quota - quota_used(upload_dir)
    need_disk = max(0, size - resumed)
    if size <= 0:
        ok = free > 0 and quota_left > 0
        if ok:
            return True, ''
        if quota_left <= 0:
            return False, '存储配额已用完，请先清理文件再上传'
        return False, f'服务器磁盘空间不足（可用约 {_fmt(free)}）'
    if free >= need_disk and quota_left >= size:
        return True, ''
    if quota_left < size:
        return False, (f'存储配额不足（剩余 {_fmt(quota_left)}，'
                       f'还需 {_fmt(size - quota_left)}）')
    return False, f'服务器磁盘空间不足（可用约 {_fmt(free)}）'
