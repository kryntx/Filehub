/** Unified API client. All server communication goes through here. */

import State from './state.js';

class ApiError extends Error {
    constructor(message, status) {
        super(message);
        this.status = status;
    }
}

async function request(method, url, { body = null, auth = false, raw = false } = {}) {
    const headers = {};
    if (body && !raw) headers['Content-Type'] = 'application/json';
    if (auth) headers['x-upload-password'] = State.password;

    const opts = { method, headers };
    if (body) {
        opts.body = raw ? body : JSON.stringify(body);
    }

    const res = await fetch(url, opts);
    const data = await res.json();

    if (!res.ok) {
        // Wrong password — clear so next action re-prompts
        if (auth && res.status === 403) {
            State.password = '';
            document.cookie = 'uploadPassword=; expires=Thu, 01 Jan 1970 00:00:00 GMT; path=/; SameSite=Lax';
        }
        throw new ApiError(data.error || '请求失败', res.status);
    }
    return data;
}

/* ---- Public read-only ---- */

export function fetchFiles(path = '') {
    const q = path ? '?path=' + encodeURIComponent(path) : '';
    return request('GET', '/api/files' + q);
}

export function fetchStorageStats() {
    return request('GET', '/api/storage');
}

export function downloadUrl(path) {
    return '/download/' + encodeURIComponent(path);
}

export function previewUrl(filename) {
    return '/api/preview/' + encodeURIComponent(filename);
}

export function fetchPreview(filename) {
    return request('GET', '/api/preview/' + encodeURIComponent(filename));
}

export function downloadZipUrl(path) {
    const q = path ? '?path=' + encodeURIComponent(path) : '';
    return '/api/download-zip' + q;
}

/* ---- Shared task center ---- */

export function fetchTasks() {
    return request('GET', '/api/tasks');
}

export function fetchUploadOffset(path, taskId) {
    const q = new URLSearchParams();
    if (path) q.set('path', path);
    q.set('taskId', taskId);
    return request('GET', '/api/upload-offset?' + q.toString(), { auth: true });
}

export function cancelTask(taskId) {
    return request('POST', `/api/tasks/${encodeURIComponent(taskId)}/cancel`,
                   { auth: true });
}

export function deleteTask(taskId) {
    return request('DELETE', `/api/tasks/${encodeURIComponent(taskId)}`,
                   { auth: true });
}

export function startUrlTask(body) {
    return request('POST', '/api/upload-url', { body, auth: true });
}

/* ---- Auth-required write operations ---- */

export function createFolder(path, name) {
    return request('POST', '/api/mkdir', { body: { path, name }, auth: true });
}

export function createFile(path, name) {
    return request('POST', '/api/newfile', { body: { path, name }, auth: true });
}

export function renameItem(path, name, newName) {
    return request('PUT', '/api/rename', { body: { path, name, newName }, auth: true });
}

export function saveFile(path, name, content) {
    return request('PUT', '/api/save', { body: { path, name, content }, auth: true });
}

export function saveOrder(path, order) {
    return request('PUT', '/api/order', { body: { path, order } });
}

export function deleteItem(path, name) {
    return request('DELETE', '/api/delete', { body: { path, name }, auth: true });
}

export { ApiError };
