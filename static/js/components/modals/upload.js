/**
 * Upload modal — thin view over the shared task center.
 *
 * Closing this modal never aborts transfers: the task center keeps running
 * in the background, re-openable any time from the header task badge.
 */

import { initModal } from './base.js';
import State from '../../state.js';
import { prompt } from './password.js';
import * as taskCenter from '../../taskCenter.js';

const modal = initModal('uploadModal', {
    onClose() {
        // Background transfers continue; only reset the picker.
        document.getElementById('fileInput').value = '';
    },
});

const zone = document.getElementById('uploadZone');
const fileInput = document.getElementById('fileInput');
const urlInput = document.getElementById('urlInput');
const urlBtn = document.getElementById('urlDownloadBtn');
const urlError = document.getElementById('urlError');

export function open() {
    taskCenter.renderAll();
    modal.open();
}

function showUrlError(msg) {
    urlError.textContent = msg;
    urlError.style.display = 'block';
}

async function ensureAuth() {
    if (State.password) return true;
    await prompt('上传验证', '请输入上传密码以继续');
    return !!State.password;
}

function addPickedFiles(files) {
    if (!files || !files.length) return;
    ensureAuth().then(ok => {
        if (!ok) return;
        taskCenter.addFiles(files);
        fileInput.value = '';
    });
}

/* ---- File picking / drag & drop ---- */

fileInput.addEventListener('change', () => {
    addPickedFiles(fileInput.files);
});

zone.addEventListener('dragover', e => {
    e.preventDefault();
    zone.classList.add('dragover');
});

zone.addEventListener('dragleave', () => zone.classList.remove('dragover'));

zone.addEventListener('drop', e => {
    e.preventDefault();
    zone.classList.remove('dragover');
    if (e.dataTransfer && e.dataTransfer.files) {
        addPickedFiles(e.dataTransfer.files);
    }
});

/* ---- URL download ---- */

urlBtn.addEventListener('click', async () => {
    const url = urlInput.value.trim();
    if (!url) {
        showUrlError('请输入下载链接');
        return;
    }
    if (!/^https?:\/\//i.test(url)) {
        showUrlError('链接需以 http:// 或 https:// 开头');
        return;
    }
    urlError.style.display = 'none';
    if (!await ensureAuth()) return;
    urlInput.value = '';
    taskCenter.startUrl(url);
});

urlInput.addEventListener('keydown', e => { if (e.key === 'Enter') urlBtn.click(); });
