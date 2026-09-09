"""Public read-only routes: list, download, preview, download-zip, storage."""

import json
import os
import tempfile
import time
import zipfile

from flask import Blueprint, after_this_request, current_app, jsonify, request, send_file
from gevent.threadpool import ThreadPool

from app.errors import BadRequestError, NotFoundError
from app.utils.filesystem import disk_free_bytes, fit_check, resolve

bp = Blueprint('files', __name__)

# Hidden/internal entries excluded from listings and zips
SKIP_NAMES = frozenset({'.chunks', '.filehub_order'})

# Zip assembly runs on a real thread pool: gevent's single OS thread must
# not be blocked by disk-bound archiving, otherwise every request freezes.
_ZIP_POOL = ThreadPool(2)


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
    # Walk all files under upload dir and sum sizes (skip internal temp files)
    used = 0
    for dirpath, dirnames, filenames in os.walk(base):
        dirnames[:] = [d for d in dirnames if not _is_hidden(d)]
        for f in filenames:
            if _is_hidden(f):
                continue
            try:
                fp = os.path.join(dirpath, f)
                used += os.path.getsize(fp)
            except OSError:
                pass
    total = current_app.config['STORAGE_QUOTA']
    return jsonify({'used': used, 'total': total, 'percent': round(used / total * 100, 1)})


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
    return send_file(target, as_attachment=True, download_name=safe)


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

    # Estimate archive size (STORED ≈ folder bytes) and refuse early if the
    # disk cannot hold it on top of everything already there.
    dir_size = 0
    for root, _dirs, files in os.walk(fp):
        for f in files:
            if not _is_hidden(f):
                try:
                    dir_size += os.path.getsize(os.path.join(root, f))
                except OSError:
                    pass
    ok, reason = fit_check(os.path.dirname(fp),
                           current_app.config['STORAGE_QUOTA'],
                           current_app.config['DISK_SAFE_MARGIN'],
                           dir_size)
    if not ok:
        raise BadRequestError(reason)

    # Assemble the archive on disk (never in memory: folders can be several
    # GB) inside the thread pool, ZIP_STORED to avoid burning the 2-core CPU
    # recompressing already-compressed media/archives.
    tmp = tempfile.NamedTemporaryFile(
        prefix='filehub_zip_', suffix='.zip', delete=False)
    tmp_path = tmp.name
    tmp.close()
    margin = current_app.config['DISK_SAFE_MARGIN']

    def build_zip() -> None:
        with zipfile.ZipFile(tmp_path, 'w', zipfile.ZIP_STORED,
                             allowZip64=True) as zf:
            parent = os.path.dirname(fp)
            for root, dirs, files in os.walk(fp):
                dirs[:] = [d for d in dirs if not _is_hidden(d)]
                for f in files:
                    if _is_hidden(f):
                        continue
                    if disk_free_bytes(os.path.dirname(tmp_path)) <= margin:
                        raise RuntimeError('disk full while archiving')
                    full = os.path.join(root, f)
                    zf.write(full, os.path.relpath(full, parent))

    try:
        _ZIP_POOL.spawn(build_zip).get()
    except Exception:
        try:
            os.remove(tmp_path)
        except OSError:
            pass
        raise BadRequestError('打包失败：磁盘空间不足或文件被占用，请稍后重试')

    @after_this_request
    def _cleanup(resp):
        try:
            os.remove(tmp_path)
        except OSError:
            pass
        return resp

    return send_file(tmp_path, as_attachment=True,
                     download_name=f'{folder_name}.zip',
                     mimetype='application/zip')
