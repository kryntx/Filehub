/**
 * Shared whole-site task center: upload engine + task store + rendering.
 *
 * Tasks are owned by the server registry and mirrored here over SSE; local
 * uploads additionally carry an XHR (pause/resume is only possible from the
 * tab that holds the source file). Closing the upload modal never aborts
 * transfers — this module is completely independent of the modal lifecycle.
 */

import State from './state.js';
import { clientId, on as realtimeOn, onStatus } from './realtime.js';
import * as api from './api.js';
import { escapeHtml, formatSize } from './utils.js';
import * as toast from './components/toast.js';
import { prompt } from './components/modals/password.js';

const MAX_CONCURRENT_UPLOADS = 3;

const listEl = document.getElementById('taskList');
const fabEl = document.getElementById('taskIndicator');
const fabText = document.getElementById('taskIndicatorText');

const _tasks = [];   // insertion order preserved
const _byId = new Map();
let _uploadSlots = 0;
let _syncTimer = null;
let _localSettledCb = null;   // called after local uploads reach a terminal state
let _terminalToastPending = new Map(); // id -> setTimeout, debounce done toasts

/* ---- Task helpers ---- */

function makeTask(partial) {
    return Object.assign({
        id: '', kind: 'upload', status: 'pending', name: '', dir: '',
        file: null, creatorId: '', total: 0, done: 0, error: null,
        url: null,
        // local-only fields
        mine: false, fileRef: null, offset: 0, serverName: '', xhr: null,
        speed: 0, _lastDone: null, _lastT: 0,
    }, partial);
}

/* ---- Speed / ETA estimation ----
   Local uploads are measured from XHR progress events (fine-grained);
   everything else (URL downloads, other people's uploads) is measured
   from throttled SSE progress updates. Monotonic `done` + wall clock
   deltas feed a small EMA so the number stays readable. */

function measureSpeed(t) {
    const now = performance.now();
    const dt = now - t._lastT;
    if (t._lastDone != null && dt > 150) {
        const instant = (t.done - t._lastDone) * 1000 / dt;
        if (instant >= 0) {
            t.speed = t.speed > 0 ? t.speed * 0.5 + instant * 0.5 : instant;
        }
    }
    t._lastDone = t.done;
    t._lastT = now;
}

function resetSpeed(t) {
    t.speed = 0;
    t._lastDone = null;
    t._lastT = 0;
}

function formatSpeed(bps) {
    if (bps >= 1024 * 1024) return (bps / (1024 * 1024)).toFixed(1) + ' MB/s';
    if (bps >= 1024) return Math.round(bps / 1024) + ' KB/s';
    return Math.round(bps) + ' B/s';
}

function formatEta(seconds) {
    if (seconds < 60) return Math.max(1, Math.round(seconds)) + '秒';
    const m = Math.floor(seconds / 60);
    const s = Math.round(seconds % 60);
    if (m < 60) return s > 0 ? m + '分' + s + '秒' : m + '分';
    const h = Math.floor(m / 60);
    return h + '小时' + (m % 60) + '分';
}

function upsert(partial) {
    let t = _byId.get(partial.id);
    if (!t) {
        t = makeTask(partial);
        _tasks.push(t);
        _byId.set(t.id, t);
    } else {
        Object.assign(t, partial);
    }
    return t;
}

function findById(id) { return _byId.get(id) || null; }

function removeById(id) {
    removeLocal(id);
    render();
}

function removeLocal(id) {
    const t = _byId.get(id);
    if (!t) return;
    // A live XHR frees its upload slot from the async abort event.
    if (t.xhr) { try { t.xhr.abort(); } catch {} }
    _byId.delete(id);
    const i = _tasks.indexOf(t);
    if (i >= 0) _tasks.splice(i, 1);
}

function genId() {
    try { return crypto.randomUUID(); } catch {}
    return 't' + Math.random().toString(36).slice(2) + Date.now().toString(36);
}

function pct(task) {
    if (!task.total) return null;
    return Math.min(100, Math.round((task.done / task.total) * 100));
}

function isActive(task) {
    return task.status === 'pending' || task.status === 'running'
        || task.status === 'paused';
}

/* ---- Server sync (SSE + initial fetch) ---- */

function syncFromServer() {
    api.fetchTasks().then(({ tasks = [] }) => {
        tasks.forEach(d => mergeServer(d, true));
        render();
    }).catch(() => {});
}

function mergeServer(d, silent) {
    if (!d || !d.id) return;
    if (d.op === 'removed') {
        removeLocal(d.id);
        releaseSlot();
        render();
        return;
    }
    const prev = findById(d.id);
    const oldStatus = prev ? prev.status : null;
    const t = upsert({
        id: d.id,
        kind: d.kind,
        status: d.status,
        name: d.name,
        dir: d.dir,
        file: d.file,
        creatorId: d.creatorId || '',
        total: d.total || 0,
        error: d.error || null,
        mine: (d.creatorId || '') === clientId,
    });
    if (d.done != null) t.done = Math.max(t.done || 0, d.done);
    t.mine = t.creatorId === clientId;
    // Speed for server-driven tasks (URL downloads, remote uploads); local
    // uploads with a live XHR are measured from their own progress events.
    if (d.done != null && !(t.kind === 'upload' && t.mine && t.xhr)
        && t.status === 'running') {
        measureSpeed(t);
    }
    if (!silent && oldStatus && oldStatus !== t.status && !isActive(t)) {
        queueTerminalToast(t, oldStatus);
    }
    render();
}

function queueTerminalToast(task, oldStatus) {
    const key = task.id;
    const existing = _terminalToastPending.get(key);
    if (existing) clearTimeout(existing);
    _terminalToastPending.set(key, setTimeout(() => {
        _terminalToastPending.delete(key);
        notifyTerminal(task);
    }, 300));
}

function notifyTerminal(task) {
    const kind = task.kind === 'url' ? '下载' : '上传';
    const who = task.mine ? '' : '（他人）';
    switch (task.status) {
        case 'done':
            toast.show(`${kind}完成：${task.name || ''} ${who}`);
            break;
        case 'error':
            toast.show(`${kind}失败：${task.name || ''} ${task.error || ''}`, 'error');
            break;
        case 'canceled':
            if (task.mine && task.kind === 'upload') {
                toast.show(`上传已取消：${task.name || ''}`, 'warning');
            } else {
                toast.show(`${kind}已取消：${task.name || ''} ${who}`, 'warning');
            }
            break;
    }
}

/* ---- Upload engine ---- */

function pump() {
    // Start pending uploads while slots are free (3 concurrent max).
    const waiting = _tasks.filter(t =>
        t.kind === 'upload' && t.status === 'pending' && t.fileRef);
    while (_uploadSlots < MAX_CONCURRENT_UPLOADS && waiting.length) {
        const t = waiting.shift();
        startXhr(t);
    }
    render();
}

function releaseSlot() {
    if (_uploadSlots < 0) _uploadSlots = 0;
    if (_uploadSlots >= MAX_CONCURRENT_UPLOADS) return;
    // Next pending task (if any) takes the freed slot.
    const next = _tasks.find(t =>
        t.kind === 'upload' && t.status === 'pending' && t.fileRef);
    if (next) startXhr(next);
    render();
}

function startXhr(t) {
    _uploadSlots++;
    t.status = 'running';
    t.error = null;
    t.xhr = null;
    resetSpeed(t);
    const xhr = new XMLHttpRequest();
    t.xhr = xhr;
    xhr.timeout = 3600000; // 1h: large files on slow links

    const params = new URLSearchParams();
    if (t.dir) params.set('path', t.dir);
    params.set('filename', t.serverName || t.name);
    if (t.offset > 0) params.set('offset', String(t.offset));
    xhr.open('POST', '/api/upload?' + params.toString());
    xhr.setRequestHeader('Content-Type', 'application/octet-stream');
    xhr.setRequestHeader('X-Upload-Filename', encodeURIComponent(t.serverName || t.name));
    xhr.setRequestHeader('X-Upload-Task', t.id);
    xhr.setRequestHeader('X-Upload-Creator', clientId);
    xhr.setRequestHeader('X-Upload-Size', String(t.total));
    if (t.offset > 0) xhr.setRequestHeader('X-Upload-Offset', String(t.offset));
    if (State.password) xhr.setRequestHeader('x-upload-password', State.password);

    xhr.upload.onprogress = e => {
        if (!e.lengthComputable) return;
        t.done = Math.min(t.total, t.offset + e.loaded);
        measureSpeed(t);
        render();
    };

    // Lifecycle events are mutually exclusive; exactly one frees the slot.
    xhr.onload = () => {
        t.xhr = null;
        _uploadSlots--;
        if (xhr.status === 200) {
            let rel = '';
            try { rel = JSON.parse(xhr.responseText).file || ''; } catch {}
            if (rel) t.serverName = rel.split('/').pop();
            t.done = t.total;
            t.status = 'done';
            render();
            notifyTerminal(t);
            if (_localSettledCb) _localSettledCb();
        } else if (xhr.status === 409) {
            t.status = 'canceled';
            render();
            toast.show(`上传已取消：${t.name}`, 'warning');
        } else {
            handleUploadInterrupt(t, xhr);
        }
        releaseSlot();
    };

    xhr.onerror = () => { t.xhr = null; _uploadSlots--; failPaused(t, '网络错误'); releaseSlot(); };
    xhr.ontimeout = () => { t.xhr = null; _uploadSlots--; failPaused(t, '上传超时'); releaseSlot(); };
    xhr.onabort = () => {
        t.xhr = null;
        _uploadSlots--;
        if (t.status !== 'canceled') t.status = 'paused';
        releaseSlot();
        render();
    };

    try {
        xhr.send(t.fileRef.slice(t.offset));
    } catch (e) {
        if (t.xhr) { t.xhr = null; _uploadSlots--; }
        t.status = 'error';
        t.error = '发送失败';
        render();
        releaseSlot();
    }
    render();
}

function handleUploadInterrupt(t, xhr) {
    // 400: stream ended before the declared size (client vanished mid-put).
    let msg = '传输中断，可续传';
    try {
        const d = JSON.parse(xhr.responseText);
        if (d.error) msg = d.error;
    } catch {}
    if (xhr.status === 403) {
        State.password = '';
        document.cookie = 'uploadPassword=; expires=Thu, 01 Jan 1970 00:00:00 GMT; path=/; SameSite=Lax';
        t.status = 'error';
        t.error = '密码失效，请重新上传';
        render();
        toast.show(t.error, 'error');
        return;
    }
    t.status = 'paused';
    t.error = msg;
    render();
    toast.show(`${t.name}：${msg}`, 'warning');
}

function failPaused(t, msg) {
    if (t.status === 'canceled') return;
    t.status = 'paused';
    t.error = msg;
    render();
    toast.show(`${t.name}：${msg}，已暂停可重试`, 'warning');
}

/* ---- Public API for the modal UI ---- */

export function addFiles(fileList) {
    const files = Array.from(fileList || []);
    if (!files.length) return;
    for (const file of files) {
        // Same-name + same-size paused upload (e.g. after a page refresh we
        // no longer hold the File): re-binding it continues the transfer.
        const prev = _tasks.find(t =>
            t.kind === 'upload' && t.status === 'paused'
            && !t.fileRef && t.dir === State.currentPath
            && t.name === file.name && t.total === file.size);
        if (prev) {
            prev.fileRef = file;
            toast.show(`检测到未完成的上传，已续传：${file.name}`);
            resumeTask(prev.id);   // calibrates offset against the server
            continue;
        }
        upsert(makeTask({
            id: genId(),
            kind: 'upload',
            status: 'pending',
            name: file.name,
            dir: State.currentPath,
            total: file.size,
            creatorId: clientId,
            mine: true,
            fileRef: file,
            serverName: file.name,
        }));
    }
    toast.show('已加入后台任务，可关闭弹窗继续浏览');
    pump();
}

export async function startUrl(url) {
    const task = upsert(makeTask({
        id: genId(),
        kind: 'url',
        status: 'pending',
        name: '获取链接信息…',
        dir: State.currentPath,
        total: 0,
        done: 0,
        creatorId: clientId,
        mine: true,
        url,
    }));
    render();
    toast.show('已加入后台下载队列');
    try {
        await api.startUrlTask({
            url,
            path: State.currentPath,
            taskId: task.id,
            creatorId: clientId,
        });
        // Progress follows via SSE task events.
    } catch (e) {
        task.status = 'error';
        task.error = e.message || '启动失败';
        render();
        toast.show(`下载任务失败：${e.message || ''}`, 'error');
    }
}

export async function pauseTask(id) {
    const t = findById(id);
    if (!t || !t.mine || t.kind !== 'upload' || t.status !== 'running' || !t.xhr) return;
    t.status = 'paused';
    try { t.xhr.abort(); } catch {}
    render();
    // The async abort event frees the upload slot; the server marks the
    // task paused once the socket closes, keeping partial bytes for resume.
}

export async function resumeTask(id) {
    const t = findById(id);
    if (!t || !t.mine || t.kind !== 'upload' || t.status !== 'paused') return;
    if (!t.fileRef) {
        toast.show('页面已刷新，请重新拖入同名文件自动续传', 'warning');
        return;
    }
    if (!State.password) {
        await prompt('继续上传', '请输入上传密码以继续');
        if (!State.password) return;
    }
    t.status = 'pending';
    t.error = null;
    render();
    // Ask the server where its partial file actually ends, then continue.
    try {
        const { offset, name } = await api.fetchUploadOffset(t.dir, t.id);
        if (offset >= t.total) {
            t.status = 'done';
            t.done = t.total;
            render();
            notifyTerminal(t);
            if (_localSettledCb) _localSettledCb();
            return;
        }
        if (name) t.serverName = name;
        t.offset = offset;
        pump();
    } catch (e) {
        t.status = 'paused';
        t.error = e.message || '获取续传点失败';
        render();
        toast.show(t.error, 'error');
    }
}

export async function cancelTask(id) {
    const t = findById(id);
    if (!t) return;
    try {
        await api.cancelTask(id);
    } catch (e) {
        if (e.status === 403) toast.show('密码错误或已失效', 'error');
        else toast.show(e.message || '取消失败', 'error');
        return;
    }
    // Mark first so the async abort handler won't flip it back to paused.
    t.status = 'canceled';
    if (t.xhr) {
        try { t.xhr.abort(); } catch {}
    }
    render();
    toast.show(t.kind === 'url' ? '下载任务已取消' : `上传已取消：${t.name}`, 'warning');
}

export async function deleteTask(id) {
    const t = findById(id);
    if (!t) return;
    const live = isActive(t);
    if (live) {
        const ok = window.confirm(
            t.kind === 'url'
                ? '取消该下载任务？（未完成的文件将被清理）'
                : '取消该上传任务？（已上传的部分数据将被清理）');
        if (!ok) return;
    }
    try {
        await api.deleteTask(id);
    } catch (e) {
        if (e.status === 403) toast.show('密码错误或已失效', 'error');
        else toast.show(e.message || '删除失败', 'error');
        return;
    }
    removeById(id);
}

/* ---- Rendering ---- */

function statusText(t) {
    switch (t.status) {
        case 'pending': return '排队中';
        case 'running': return '传输中';
        case 'paused': return '已暂停';
        case 'done': return '已完成';
        case 'error': return '失败';
        case 'canceled': return '已取消';
        default: return '';
    }
}

function runningText(t) {
    let s = '传输中';
    if (t.speed > 0) s += ' · ' + formatSpeed(t.speed);
    if (t.speed > 2048 && t.total > t.done) {
        const eta = (t.total - t.done) / t.speed;
        if (eta >= 3) s += ' · 剩' + formatEta(eta);
    }
    return s;
}

function sizeText(t) {
    const p = pct(t);
    if (t.status === 'done') return formatSize(t.total);
    if (p != null) return `${p}% · ${formatSize(Math.min(t.done, t.total))}/${formatSize(t.total)}`;
    return formatSize(t.done);
}

function render() {
    if (!listEl) return;
    const overlay = document.getElementById('uploadModal');
    if (!overlay || !overlay.classList.contains('active')) {
        // Background mode: skip DOM churn, keep the badge fresh.
        renderFab();
        return;
    }
    const visible = _tasks;
    if (!visible.length) {
        listEl.innerHTML = '<div class="task-empty">暂无任务。选择文件或粘贴下载链接开始。</div>';
    } else {
        listEl.innerHTML = visible.map(taskHtml).join('');
    }
    renderFab();
}

function taskHtml(t) {
    const p = pct(t);
    const prog = p != null ? p : 0;
    const cls = t.status === 'done' ? 'completed' : t.status === 'error' ? 'error'
        : t.status === 'canceled' ? 'canceled' : t.status === 'paused' ? 'paused' : '';
    const isMine = t.mine;
    const showPause = isMine && t.kind === 'upload' && t.status === 'running';
    const showResume = isMine && t.kind === 'upload' && t.status === 'paused';
    const canCancel = isActive(t);
    const title = t.kind === 'url' && t.url ? t.url : t.name;
    const nameShown = t.kind === 'url'
        ? (t.name || '链接下载') + (t.url ? '' : '')
        : t.name;
    const dirShown = t.dir ? (t.dir === '/' ? '根目录' : t.dir) : '根目录';
    const icon = t.kind === 'url' ? '⤓' : '↥';
    const err = t.error
        ? `<div class="task-error">${escapeHtml(t.error)}</div>` : '';
    const statusShown = t.status === 'running' ? runningText(t) : statusText(t);

    return `
    <div class="upload-file-item task-item ${cls}" data-id="${t.id}">
        <div class="upload-file-info">
            <span class="task-icon">${icon}</span>
            <span class="upload-file-name" title="${escapeHtml(title)}">${escapeHtml(nameShown)}</span>
            <span class="task-owner ${isMine ? 'mine' : ''}">${isMine ? '我' : '他人'}</span>
            <span class="upload-file-size">${sizeText(t)}</span>
            <button class="upload-del-btn task-action" data-act="${canCancel ? 'cancel' : 'remove'}"
                    title="${canCancel ? '取消（清理未完成数据）' : '删除记录'}" data-pwd="1">&times;</button>
        </div>
        <div class="task-meta">目录：${escapeHtml(dirShown)}</div>
        ${err}
        <div class="upload-file-bottom">
            <div class="upload-file-progress">
                <div class="progress-bar"><div class="progress-fill" style="width:${prog}%"></div></div>
            </div>
            <span class="upload-file-status ${cls}">${statusShown}</span>
            ${showPause ? '<button class="btn btn-secondary btn-sm task-pause">暂停</button>' : ''}
            ${showResume ? '<button class="btn btn-primary btn-sm task-resume">继续</button>' : ''}
        </div>
    </div>`;
}

function renderFab() {
    if (!fabEl) return;
    const active = _tasks.filter(isActive);
    if (!active.length) {
        fabEl.style.display = 'none';
        fabText.textContent = '';
        return;
    }
    const doneSum = active.reduce((s, t) => s + (t.done || 0), 0);
    const totalSum = active.reduce((s, t) => s + (t.total || 0), 0);
    const p = totalSum ? Math.round((doneSum / totalSum) * 100) : null;
    fabText.textContent = p != null ? `${active.length} · ${p}%` : `${active.length}`;
    fabEl.style.display = '';
}

listEl.addEventListener('click', async e => {
    const row = e.target.closest('.task-item');
    if (!row) return;
    const t = findById(row.dataset.id);
    if (!t) return;

    if (e.target.closest('.task-pause')) {
        if (!t.mine) return;
        pauseTask(t.id);
    } else if (e.target.closest('.task-resume')) {
        if (!t.mine) return;
        resumeTask(t.id);
    } else if (e.target.closest('.task-action')) {
        const act = e.target.dataset.act || 'remove';
        if (!State.password) {
            await prompt('操作任务', '请输入上传密码以继续');
            if (!State.password) return;  // dialog closed without password
        }
        if (act === 'cancel') await cancelTask(t.id);
        else await deleteTask(t.id);
    }
});

/* ---- Init ---- */

export function init() {
    syncFromServer();
    onStatus(({ connected }) => {
        if (connected) {
            clearTimeout(_syncTimer);
            _syncTimer = setTimeout(syncFromServer, 300);
        }
    });
    realtimeOn('task', d => mergeServer(d, false));
    render();
}

export function onLocalSettled(cb) {
    _localSettledCb = cb;
}

export function open() {
    render();
}

export function renderAll() { render(); }
