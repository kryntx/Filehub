"""Password-protected upload routes + shared task-center workers.

Disk model: every transfer first lands in a hidden `.filehub_part_<task>`
temp file and is atomically renamed to its final name on success. There is
no fixed upload size cap — free disk space (site quota + OS margin) is the
limit, checked before and during every transfer. Interrupted transfers
leave only temp files behind, which are cleaned on restart.
"""

import os
import re
import urllib.parse
import urllib.request
import uuid

from flask import Blueprint, current_app, jsonify, request
from gevent import spawn
from gevent.lock import Semaphore

from app import taskcenter
from app.decorators import require_password
from app.errors import BadRequestError
from app.utils.filesystem import (disk_free_bytes, fit_check, quota_used,
                                  resolve, safe_name)

bp = Blueprint('upload', __name__)

CHUNK_SIZE = 65536  # 64KB
TEMP_PREFIX = '.filehub_part_'
DISK_CHECK_INTERVAL = 8 * 1024 * 1024  # re-check free space every 8 MB


def temp_path(fp: str, task_id: str) -> str:
    return os.path.join(fp, f'{TEMP_PREFIX}{task_id}')


def _unique_target(fp: str, safe: str) -> tuple[str, str]:
    """Find a unique filename in fp, returning (full_path, basename)."""
    root, ext = os.path.splitext(safe)
    target = os.path.join(fp, safe)
    counter = 1
    while os.path.exists(target) and counter < 10000:
        target = os.path.join(fp, f'{root}_{counter}{ext}')
        counter += 1
    return target, os.path.basename(target)


def _rollback(path: str | None) -> None:
    """Delete a temp file left behind by a canceled/failed transfer."""
    if not path:
        return
    try:
        if os.path.exists(path):
            os.remove(path)
    except OSError:
        pass


def _disk_pressure(upload_dir: str, quota: int, safe_margin: int) -> bool:
    """True when the disk must not accept more bytes (fill-up guard)."""
    if disk_free_bytes(upload_dir) <= safe_margin:
        return True
    return quota_used(upload_dir) >= quota


def _stream_to_file(stream, target, mode, task_id='', total=0, base=0,
                    upload_dir='', quota=0, safe_margin=0):
    """Chunked write with task progress + cancellation + disk guard.

    Returns ('ok'|'canceled'|'space', written). 'space' means the disk
    filled up mid-transfer; the caller cleans the temp file.
    """
    written = 0
    since_check = 0
    with open(target, mode) as fh:
        while True:
            if task_id and taskcenter.is_canceled(task_id):
                return 'canceled', written
            chunk = stream.read(CHUNK_SIZE)
            if not chunk:
                break
            fh.write(chunk)
            written += len(chunk)
            since_check += len(chunk)
            if task_id:
                taskcenter.touch(task_id, base + written)
            if since_check >= DISK_CHECK_INTERVAL and upload_dir:
                since_check = 0
                if _disk_pressure(upload_dir, quota, safe_margin):
                    return 'space', written
    return 'ok', written


@bp.route('/api/upload', methods=['POST'])
@require_password
def upload():
    sub = (request.form.get('path') or request.args.get('path') or '').strip()
    base = current_app.config['UPLOAD_DIR']
    fp = resolve(base, sub)
    if fp is None:
        raise BadRequestError('非法路径')
    os.makedirs(fp, exist_ok=True)
    quota = current_app.config['STORAGE_QUOTA']
    margin = current_app.config['DISK_SAFE_MARGIN']

    offset_str = request.headers.get('X-Upload-Offset') or request.args.get('offset') or '0'
    try:
        offset = int(offset_str) if offset_str else 0
    except (ValueError, TypeError):
        offset = 0

    raw_filename = (
        request.args.get('filename')
        or request.headers.get('X-Upload-Filename')
        or ''
    )

    task_id = (request.headers.get('X-Upload-Task') or '').strip()
    creator = (request.headers.get('X-Upload-Creator') or '').strip()
    size_hdr = (request.headers.get('X-Upload-Size') or '').strip()
    total = int(size_hdr) if size_hdr.isdigit() else 0

    # Pre-flight: free disk space (not a fixed size cap) decides whether a
    # declared-size upload may start at all. Resumed transfers already hold
    # `offset` bytes in the temp file, so only the remainder must still fit
    # on disk; the quota still accounts for the file's full final size.
    if total:
        resumed = 0
        if offset > 0 and task_id and os.path.exists(temp_path(fp, task_id)):
            resumed = offset
        ok, reason = fit_check(base, quota, margin, total, resumed=resumed)
        if not ok:
            raise BadRequestError(reason)

    def _run_stream(stream_, target_, mode_, base_):
        """Wrap the chunked write so abrupt client disconnects pause the
        task (keeping partial bytes for resume) instead of a 500."""
        try:
            return _stream_to_file(stream_, target_, mode_,
                                   task_id=task_id, total=total, base=base_,
                                   upload_dir=base, quota=quota,
                                   safe_margin=margin)
        except Exception:
            if task_id:
                taskcenter.set_status(task_id, 'paused')
            raise BadRequestError('传输中断，可续传')

    temp = None
    result = 'ok'
    written = 0
    rel = ''

    if 'file' in request.files and request.files['file'].filename:
        # Legacy FormData upload (no task tracking): stage in a temp file
        # too, so a crash never leaves a half-written file under a real name.
        f = request.files['file']
        safe = safe_name(f.filename)
        temp = temp_path(fp, 'legacy-' + uuid.uuid4().hex)
        f.save(temp)
        with _finalize_lock:
            target, basename = _unique_target(fp, safe)
            os.replace(temp, target)
        temp = None
        rel = os.path.join(sub, basename).replace('\\', '/')
    else:
        # Raw binary upload (task center, resume via same task id).
        if not raw_filename:
            raise BadRequestError('请选择文件')
        safe = safe_name(urllib.parse.unquote(raw_filename))
        temp = temp_path(fp, task_id or ('legacy-' + uuid.uuid4().hex))

        if offset > 0:
            if not task_id:
                raise BadRequestError('续传缺少任务标识')
            if not os.path.exists(temp):
                raise BadRequestError('续传文件不存在')
            if os.path.getsize(temp) != offset:
                # Defense in depth: the client is expected to sync via
                # /api/upload-offset first; never write overlapping bytes.
                return jsonify({'error': '续传偏移不一致', 'offset': os.path.getsize(temp)}), 409
            mode = 'ab'
        else:
            mode = 'wb'

        if task_id:
            taskcenter.register(
                task_id, kind='upload', name=safe, dir=sub,
                total=total or (os.path.getsize(temp) if os.path.exists(temp) else 0),
                creator_id=creator, pre_size=0, target_abs=temp)
        result, written = _run_stream(request.stream, temp, mode, offset)

        if result == 'canceled':
            _rollback(temp)
            taskcenter.set_status(task_id, 'canceled')
            return jsonify({'error': '任务已被取消'}), 409

        if result == 'space':
            _rollback(temp)
            taskcenter.set_status(task_id, 'error',
                                  error='磁盘空间不足，上传已中断并清理临时数据')
            return jsonify({'error': '磁盘空间不足，上传已中断'}), 507

        if task_id:
            if total and offset + written < total:
                # Stream ended before the declared size: paused / interrupted.
                # Temp bytes are kept so the client can resume with an offset.
                taskcenter.set_status(task_id, 'paused')
                return jsonify({'error': '传输中断，可续传'}), 400

        with _finalize_lock:
            target, basename = _unique_target(fp, safe)
            os.replace(temp, target)
        temp = None
        rel = os.path.join(sub, basename).replace('\\', '/')
        if task_id:
            taskcenter.set_status(task_id, 'done', file=rel, name=basename)

    return jsonify({'success': True, 'file': rel})


@bp.route('/api/upload-offset', methods=['GET'])
@require_password
def upload_offset():
    """Authoritative resume position for a paused upload temp file."""
    sub = (request.args.get('path') or '').strip()
    task_id = (request.args.get('taskId') or '').strip()
    if not task_id:
        raise BadRequestError('缺少任务标识')
    base = current_app.config['UPLOAD_DIR']
    fp = resolve(base, sub)
    if fp is None:
        raise BadRequestError('非法路径')
    temp = temp_path(fp, task_id)
    if not os.path.exists(temp):
        return jsonify({'offset': 0})
    return jsonify({'offset': os.path.getsize(temp)})


@bp.route('/api/upload-url', methods=['POST'])
@require_password
def upload_url():
    data = request.get_json(silent=True) or {}
    url = (data.get('url') or '').strip()
    sub = (data.get('path') or '').strip()
    if not url:
        raise BadRequestError('请输入下载链接')

    base = current_app.config['UPLOAD_DIR']
    fp = resolve(base, sub)
    if fp is None:
        raise BadRequestError('非法路径')
    os.makedirs(fp, exist_ok=True)

    task_id = (data.get('taskId') or '').strip()
    if not task_id:
        task_id = 'url-' + uuid.uuid4().hex
    creator = (data.get('creatorId') or '').strip()

    existing = taskcenter.get(task_id)
    if existing and existing['status'] in ('pending', 'running'):
        return jsonify({'taskId': task_id, 'status': existing['status'],
                        'existing': True}), 202
    if existing:  # terminal state with reused id: start over
        taskcenter.remove(task_id)

    taskcenter.register(task_id, kind='url', name=url, dir=sub,
                        total=0, creator_id=creator, target_abs=None)
    # The greenlet runs after this request context is gone; wrap it in an
    # explicit app context so current_app stays valid inside the worker.
    app_obj = current_app._get_current_object()

    def _run_url_worker():
        with app_obj.app_context():
            _url_download_worker(task_id, url, fp, sub)

    spawn(_run_url_worker)

    return jsonify({'taskId': task_id, 'status': 'pending'}), 202


_url_sem: Semaphore | None = None
_finalize_lock = Semaphore(1)


def _url_semaphore() -> Semaphore:
    global _url_sem
    if _url_sem is None:
        _url_sem = Semaphore(
            current_app.config.get('URL_DOWNLOAD_MAX_CONCURRENT', 3))
    return _url_sem


def _url_download_worker(task_id: str, url: str, fp: str, sub: str) -> None:
    """Stream a remote URL to disk in the background (task center worker)."""
    cfg = current_app.config
    timeout = cfg['URL_DOWNLOAD_TIMEOUT']
    temp = temp_path(fp, task_id)
    written = 0
    try:
        with _url_semaphore():
            if taskcenter.is_canceled(task_id):
                return
            taskcenter.set_status(task_id, 'running')
            req = urllib.request.Request(url, headers={'User-Agent': 'Mozilla/5.0'})
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                length = resp.headers.get('Content-Length')
                if length and length.isdigit():
                    total_size = int(length)
                    ok, reason = fit_check(fp, cfg['STORAGE_QUOTA'],
                                           cfg['DISK_SAFE_MARGIN'], total_size)
                    if not ok:
                        taskcenter.set_status(task_id, 'error', error=reason)
                        return
                    taskcenter.set_status(task_id, 'running', total=total_size)

                filename = None
                cd = resp.headers.get('Content-Disposition')
                if cd:
                    m = re.search(
                        r'filename\*?=(?:UTF-8\'\')?["\']?([^"\';\n]+)["\']?', cd)
                    if m:
                        filename = urllib.parse.unquote(m.group(1))
                if not filename:
                    filename = os.path.basename(urllib.parse.urlparse(url).path)
                if not filename:
                    filename = 'download'
                taskcenter.set_status(task_id, 'running', name=filename)

                since_check = 0
                with open(temp, 'wb') as fh:
                    while True:
                        if taskcenter.is_canceled(task_id):
                            _rollback(temp)
                            taskcenter.set_status(task_id, 'canceled')
                            return
                        chunk = resp.read(CHUNK_SIZE)
                        if not chunk:
                            break
                        written += len(chunk)
                        since_check += len(chunk)
                        if since_check >= DISK_CHECK_INTERVAL:
                            since_check = 0
                            if _disk_pressure(fp, cfg['STORAGE_QUOTA'],
                                              cfg['DISK_SAFE_MARGIN']):
                                _rollback(temp)
                                taskcenter.set_status(
                                    task_id, 'error',
                                    error='磁盘空间不足，下载已中断并清理临时数据')
                                return
                        fh.write(chunk)
                        taskcenter.touch(task_id, written)

            safe = safe_name(filename)
            with _finalize_lock:
                target, basename = _unique_target(fp, safe)
                os.replace(temp, target)
            done_rel = os.path.join(sub, basename).replace('\\', '/')
            taskcenter.set_status(task_id, 'done', file=done_rel, name=basename)
    except Exception as e:
        if not taskcenter.is_canceled(task_id):
            _rollback(temp)
            taskcenter.set_status(task_id, 'error', error=f'下载失败: {e}')
