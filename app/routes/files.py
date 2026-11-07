"""Public read-only routes: list, download, preview, download-zip, storage."""

import json
import mimetypes
import os
import queue as _queue
import re
import threading
import time
import urllib.parse
import zipfile

from flask import Blueprint, Response, current_app, jsonify, request

from app.errors import BadRequestError, NotFoundError
from app.utils.filesystem import disk_free_bytes, quota_used, resolve

bp = Blueprint('files', __name__)

# Hidden/internal entries excluded from listings and zips
SKIP_NAMES = frozenset({'.chunks', '.filehub_order'})

# Downloads stream in large chunks: yields go straight to the socket, so a
# big read quantum keeps syscall/Python overhead negligible.
DOWNLOAD_CHUNK = 512 * 1024
ZIP_CHUNK = 512 * 1024

# Each folder download owns one archive thread for its whole duration
# (slow links can hold one for hours), so cap concurrent workers; excess
# requests wait in gevent instead of piling up native threads.
_ZIP_SLOTS = threading.BoundedSemaphore(8)


def _is_hidden(name: str) -> bool:
    return name in SKIP_NAMES or name.startswith('.filehub')

TEXT_EXTS: set[str] = {
    '.txt', '.md', '.json', '.js', '.jsx', '.ts', '.tsx',
    '.py', '.rb', '.go', '.rs', '.java', '.c', '.cpp', '.h', '.hpp',
    '.css', '.scss', '.less', '.html', '.htm', '.xml', '.yaml', '.yml', '.toml',
    '.ini', '.cfg', '.conf', '.sh', '.bash', '.zsh', '.fish',
    '.bat', '.cmd', '.ps1', '.env', '.gitignore', '.dockerignore',
    '.sql', '.r', '.m', '.swift', '.kt', '.log', '.csv', '.tsv',
    '.pl', '.pm', '.lua', '.vim', '.tex', '.rst', '.php',
    '.vue', '.svelte', '.coffee', '.diff', '.patch',
}


@bp.route('/api/files')
def list_files():
    sub = (request.args.get('path') or '').strip()
    base = current_app.config['UPLOAD_DIR']
    fp = resolve(base, sub)
    if fp is None:
        raise BadRequestError('非法路径')
    if not os.path.exists(fp):
        raise NotFoundError('目录不存在')
    if not os.path.isdir(fp):
        raise BadRequestError('不是目录')

    items: list[dict] = []
    for f in os.listdir(fp):
        if _is_hidden(f):
            continue
        full = os.path.join(fp, f)
        if not os.path.exists(full):
            continue
        is_dir = os.path.isdir(full)
        stat = os.stat(full)
        _, ext = os.path.splitext(f)
        items.append({
            'name': f,
            'type': 'dir' if is_dir else 'file',
            'size': stat.st_size if not is_dir else 0,
            'mtime': time.strftime('%Y-%m-%dT%H:%M:%S', time.localtime(stat.st_mtime)),
            'ext': ext.lower() or '',
        })

    # Check for custom order file
    order_file = os.path.join(fp, '.filehub_order')
    order_map: dict[str, int] = {}
    if os.path.exists(order_file):
        try:
            with open(order_file, 'r', encoding='utf-8') as f:
                order_list = json.load(f)
                order_map = {name: i for i, name in enumerate(order_list)}
        except (json.JSONDecodeError, OSError):
            pass

    if order_map:
        def sort_key(x):
            pos = order_map.get(x['name'])
            if pos is not None:
                return (1, pos)
            # 新文件（不在自定义排序中）排在最前
            return (0, 0 if x['type'] == 'dir' else 1, x['name'].lower())
    else:
        def sort_key(x):
            return (0 if x['type'] == 'dir' else 1, x['name'].lower())

    items.sort(key=sort_key)
    return jsonify({'files': items, 'path': sub})


@bp.route('/api/storage')
def storage_stats():
    base = current_app.config['UPLOAD_DIR']
    used = quota_used(base)
    total = current_app.config['STORAGE_QUOTA']
    # Real upload headroom = whatever the upload gate itself would accept:
    # min(site quota left, free OS disk minus the safety margin).
    avail_quota = max(total - used, 0)
    avail_disk = max(disk_free_bytes(base)
                     - current_app.config['DISK_SAFE_MARGIN'], 0)
    return jsonify({'used': used, 'total': total,
                    'percent': round(used / total * 100, 1),
                    'available': min(avail_quota, avail_disk)})


def _attachment_header(filename: str) -> str:
    """Content-Disposition with an ASCII fallback plus RFC 5987 UTF-8 name."""
    ascii_name = re.sub(r'["\\]', '_',
                        filename.encode('ascii', 'ignore').decode()).strip(' .') or 'download'
    quoted = urllib.parse.quote(filename)
    return f"attachment; filename=\"{ascii_name}\"; filename*=UTF-8''{quoted}"


def _range_bounds(header: str | None, size: int):
    """Parse a single-range Range header.

    Returns (start, end) inclusive, 'unsat' for an unsatisfiable range, or
    None when the request is not a simple single range (serve 200 full).
    """
    if not header or size <= 0:
        return None
    if ',' in header:  # multi-range: fall back to the full body
        return None
    m = re.fullmatch(r'\s*bytes=(\d*)-(\d*)\s*', header)
    if not m:
        return None
    start_s, end_s = m.group(1), m.group(2)
    if not start_s:
        # Suffix range: last N bytes
        n = int(end_s)
        if n <= 0:
            return 'unsat'
        return (max(size - n, 0), size - 1)
    start = int(start_s)
    if start >= size:
        return 'unsat'
    end = size - 1 if not end_s else min(int(end_s), size - 1)
    if end < start:
        return 'unsat'
    return (start, end)


@bp.route('/download/<path:filename>')
def download(filename):
    base = current_app.config['UPLOAD_DIR']
    fp = resolve(base, os.path.dirname(filename))
    if fp is None:
        raise BadRequestError('非法路径')
    safe = os.path.basename(filename)
    target = os.path.join(fp, safe)
    if not os.path.exists(target) or not os.path.isfile(target):
        raise NotFoundError('文件不存在')

    size = os.path.getsize(target)
    status = 200
    start, end = 0, size - 1
    headers = {'Accept-Ranges': 'bytes'}
    if size > 0:
        rng = _range_bounds(request.headers.get('Range'), size)
        if rng == 'unsat':
            return Response('', status=416,
                            headers={**headers,
                                     'Content-Range': f'bytes */{size}'})
        if rng is not None:
            start, end = rng
            status = 206
            headers['Content-Range'] = f'bytes {start}-{end}/{size}'
    length = end - start + 1
    headers['Content-Length'] = str(length)
    headers['Content-Disposition'] = _attachment_header(safe)
    ctype = mimetypes.guess_type(safe)[0] or 'application/octet-stream'

    def gen():
        with open(target, 'rb') as fh:
            fh.seek(start)
            remaining = length
            while remaining > 0:
                chunk = fh.read(min(DOWNLOAD_CHUNK, remaining))
                if not chunk:
                    break
                remaining -= len(chunk)
                yield chunk

    return Response(gen(), status=status, mimetype=ctype,
                    headers=headers, direct_passthrough=True)


@bp.route('/api/preview/<path:filename>')
def preview(filename):
    base = current_app.config['UPLOAD_DIR']
    fp = resolve(base, os.path.dirname(filename))
    if fp is None:
        raise BadRequestError('非法路径')
    safe = os.path.basename(filename)
    target = os.path.join(fp, safe)
    if not os.path.exists(target) or not os.path.isfile(target):
        raise NotFoundError('文件不存在')

    _, ext = os.path.splitext(safe)
    if ext.lower() not in TEXT_EXTS:
        raise BadRequestError('不支持预览该文件类型')

    stat = os.stat(target)
    truncated = stat.st_size > current_app.config['PREVIEW_MAX']
    try:
        with open(target, 'r', encoding='utf-8', errors='replace') as f:
            content = f.read(current_app.config['PREVIEW_MAX'])
    except Exception:
        raise BadRequestError('无法读取文件')

    return jsonify({'content': content, 'truncated': truncated, 'size': stat.st_size})


class _ZipSink:
    """File-like target for zipfile that forwards bytes in fixed-size
    chunks to a bounded queue, which the WSGI greenlet drains and sends.
    Never buffers an entire archive in memory."""

    def __init__(self, q: _queue.Queue, abort: threading.Event):
        self._q = q
        self._abort = abort
        self._buf = bytearray()

    def _drain(self) -> None:
        if not self._buf:
            return
        chunk = bytes(self._buf)
        self._buf.clear()
        while True:
            if self._abort.is_set():
                raise RuntimeError('download aborted')
            try:
                self._q.put(chunk, timeout=0.5)
                return
            except _queue.Full:
                continue

    def write(self, data) -> int:
        self._buf += data
        if len(self._buf) >= ZIP_CHUNK:
            self._drain()
        return len(data)

    def flush(self) -> None:
        self._drain()


def _zip_entry_info(arcname: str, full: str) -> zipfile.ZipInfo:
    zi = zipfile.ZipInfo(arcname)
    try:
        st = os.stat(full)
        zi.date_time = time.localtime(st.st_mtime)[:6]
        # zipfile decides ZIP64 (which cannot be fixed up later on a
        # non-seekable stream) from the declared size at entry open time.
        zi.file_size = st.st_size
    except OSError:
        pass
    return zi


def _zip_worker(q: _queue.Queue, abort: threading.Event,
                entries: list[tuple[str, str]]) -> None:
    """Build the archive on a real thread (blocking disk reads + CRC must
    not stall gevent's hub); the sink hands finished chunks to the queue."""
    try:
        sink = _ZipSink(q, abort)
        with zipfile.ZipFile(sink, 'w', zipfile.ZIP_STORED,
                             allowZip64=True) as zf:
            for full, arcname in entries:
                if abort.is_set():
                    return
                if not os.path.isfile(full):
                    continue
                with open(full, 'rb') as src, \
                        zf.open(_zip_entry_info(arcname, full), 'w') as dst:
                    while True:
                        chunk = src.read(ZIP_CHUNK)
                        if not chunk:
                            break
                        dst.write(chunk)
        q.put(None)
    except BaseException as e:  # noqa: BLE001 - forwarded to the response
        try:
            q.put(e)
        except _queue.Full:
            pass


@bp.route('/api/download-zip')
def download_zip():
    sub = (request.args.get('path') or '').strip()
    base = current_app.config['UPLOAD_DIR']
    fp = resolve(base, sub)
    if fp is None:
        raise BadRequestError('非法路径')
    if not os.path.isdir(fp):
        raise BadRequestError('不是文件夹')

    folder_name = os.path.basename(sub) if sub else 'download'

    # Snapshot the file list first (traversal errors then surface before any
    # byte is streamed); archive contents stream out of a worker thread, so
    # no temp file and no extra disk space are needed.
    entries: list[tuple[str, str]] = []
    parent = os.path.dirname(fp)
    for root, dirs, files in os.walk(fp):
        dirs[:] = [d for d in dirs if not _is_hidden(d)]
        for f in files:
            if _is_hidden(f):
                continue
            full = os.path.join(root, f)
            entries.append((full, os.path.relpath(full, parent)))

    q: _queue.Queue = _queue.Queue(maxsize=16)
    abort = threading.Event()
    _ZIP_SLOTS.acquire()
    t = threading.Thread(target=_zip_worker, args=(q, abort, entries),
                         daemon=True)
    t.start()

    def stream():
        try:
            while True:
                item = q.get()
                if item is None:
                    return
                if isinstance(item, BaseException):
                    raise item
                yield item
        finally:
            # Client gone or stream done: stop the worker and unblock it in
            # case it is stuck putting into the full queue, then free its
            # worker slot for the next queued archive.
            abort.set()
            try:
                while q.get_nowait() is not None:
                    pass
            except _queue.Empty:
                pass
            _ZIP_SLOTS.release()

    return Response(stream(), mimetype='application/zip', headers={
        'Content-Disposition': _attachment_header(folder_name + '.zip'),
    })
