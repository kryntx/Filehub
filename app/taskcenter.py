"""In-memory shared task registry (uploads & URL downloads).

Single source of truth for the whole-site task center. Every mutation
happens under a short critical section; progress updates are throttled
so SSE fan-out never floods the server. Task state is lost on restart,
which is accepted: in-flight XHRs simply reconnect/retry from the client.

Imported by routes only. The broadcaster (SSE fan-out) is injected by
app/routes/realtime.py to avoid a circular import.
"""

import os
import threading
import time

TASK_TERMINAL = frozenset({'done', 'error', 'canceled'})
UPLOAD_PROGRESS_CHUNK = 256 * 1024  # 256 KB
PROGRESS_INTERVAL = 0.2  # seconds

_tasks: dict[str, dict] = {}
_lock = threading.RLock()
_broadcaster = None  # fn(payload: dict) -> None, injected by realtime module
_broadcast_lock = threading.Lock()


def set_broadcaster(fn):
    global _broadcaster
    _broadcaster = fn


def _emit(payload: dict) -> None:
    fn = _broadcaster
    if fn is None:
        return
    # Broadcast queue is capped (1024) and shared across the site; serialize
    # emission so bursts from parallel uploads stay orderly.
    try:
        with _broadcast_lock:
            fn(payload)
    except Exception:
        pass


def _snapshot(task: dict) -> dict:
    return {
        'id': task['id'],
        'kind': task['kind'],
        'status': task['status'],
        'name': task['name'],
        'dir': task['dir'],
        'file': task.get('file'),
        'creatorId': task.get('creatorId', ''),
        'total': task['total'],
        'done': task['done'],
        'error': task.get('error'),
        'createdAt': task.get('createdAt'),
        'updatedAt': task.get('updatedAt'),
    }


def register(task_id: str, *, kind: str, name: str, dir: str, total: int,
             creator_id: str = '', pre_size: int = 0,
             target_abs: str | None = None) -> dict:
    """Create a task, or return the existing one with same id (resume)."""
    with _lock:
        task = _tasks.get(task_id)
        if task is not None:
            return task
        now = time.time()
        task = {
            'id': task_id,
            'kind': kind,
            'status': 'pending' if kind == 'url' else 'running',
            'name': name or '',
            'dir': dir,
            'file': None,
            'creatorId': creator_id,
            'total': total,
            'done': 0,
            'preSize': pre_size,
            'targetAbs': target_abs,
            'error': None,
            'createdAt': now,
            'updatedAt': now,
            'lastSent': 0.0,
            'lastSentDone': -1,
            'canceled': False,
        }
        _tasks[task_id] = task
        prune_locked()
        snap = _snapshot(task)
    _emit({'type': 'task', 'op': 'update', 'data': snap})
    return task


def get(task_id: str) -> dict | None:
    with _lock:
        task = _tasks.get(task_id)
        return dict(task) if task else None


def list_public() -> list[dict]:
    with _lock:
        return [_snapshot(t) for t in _tasks.values()]


def is_canceled(task_id: str) -> bool:
    """True when the task was canceled OR removed from the registry.

    Worker loops poll this at every chunk checkpoint; a removed task must
    also abort so DELETE works against running uploads/downloads.
    """
    with _lock:
        task = _tasks.get(task_id)
        return task is None or task['canceled']


def request_cancel(task_id: str) -> str | None:
    """Mark task canceled. Returns None on success, else error message.

    Live (running) tasks abort at their next chunk checkpoint and roll
    back themselves; idle tasks (pending/paused) are settled here directly.
    """
    rollback = None
    with _lock:
        task = _tasks.get(task_id)
        if task is None:
            return '任务不存在'
        if task['status'] in TASK_TERMINAL and not task['canceled']:
            return '任务已结束，无需取消'
        task['canceled'] = True
        if task['status'] in ('pending', 'paused'):
            task['status'] = 'canceled'
            task['updatedAt'] = time.time()
            # No live worker exists for paused uploads: roll back the file.
            if task['targetAbs']:
                rollback = (task['targetAbs'], task['preSize'])
        snap = _snapshot(task)
    if rollback:
        try:
            abs_path, pre_size = rollback
            if pre_size > 0:
                os.truncate(abs_path, pre_size)
            elif os.path.exists(abs_path):
                os.remove(abs_path)
        except OSError:
            pass
    _emit({'type': 'task', 'op': 'update', 'data': snap})
    return None


def touch(task_id: str, done: int, *, force: bool = False) -> None:
    """Update completed bytes; emit throttled progress event."""
    now = time.time()
    with _lock:
        task = _tasks.get(task_id)
        if task is None or task['canceled']:
            return
        task['done'] = done
        task['updatedAt'] = now
        if not force and (
            done - task['lastSentDone'] < UPLOAD_PROGRESS_CHUNK
            or now - task['lastSent'] < PROGRESS_INTERVAL
        ):
            return
        task['lastSent'] = now
        task['lastSentDone'] = done
        snap = _snapshot(task)
    _emit({'type': 'task', 'op': 'update', 'data': snap})


def set_status(task_id: str, status: str, *, error: str | None = None,
               file: str | None = None, name: str | None = None,
               done: int | None = None, total: int | None = None) -> None:
    """Transition task to a new status and force-broadcast."""
    with _lock:
        task = _tasks.get(task_id)
        if task is None:
            return
        task['status'] = status
        task['updatedAt'] = time.time()
        if error is not None:
            task['error'] = error
        if file is not None:
            task['file'] = file
        if name is not None:
            task['name'] = name
        if done is not None:
            task['done'] = done
        if total is not None:
            task['total'] = total
        snap = _snapshot(task)
    _emit({'type': 'task', 'op': 'update', 'data': snap})


def remove(task_id: str) -> bool:
    with _lock:
        task = _tasks.pop(task_id, None)
        if task is None:
            return False
        # Paused uploads have no live worker to clean up; roll back here.
        if task['status'] == 'paused' and task['targetAbs']:
            try:
                if task['preSize'] > 0:
                    os.truncate(task['targetAbs'], task['preSize'])
                elif os.path.exists(task['targetAbs']):
                    os.remove(task['targetAbs'])
            except OSError:
                pass
        snap = _snapshot(task)
    _emit({'type': 'task', 'op': 'removed', 'data': snap})
    return True


def prune_locked() -> None:
    """Drop oldest finished tasks beyond TASK_MAX. Caller holds _lock."""
    max_tasks = 500
    finished = [t for t in _tasks.values() if t['status'] in TASK_TERMINAL]
    overflow = len(_tasks) - max_tasks
    if overflow <= 0:
        return
    finished.sort(key=lambda t: t['updatedAt'])
    for t in finished[:overflow]:
        _tasks.pop(t['id'], None)
