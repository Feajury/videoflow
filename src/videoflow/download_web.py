"""Independent Flask web UI for Bilibili video download.

Runs on port 5002 by default, separate from the management backend.
"""

import asyncio
import json
import os
import threading
import time
import uuid
from datetime import datetime
from pathlib import Path

from flask import Flask, jsonify, render_template_string, request, send_from_directory
from loguru import logger

from .downloader import (
    BiliDownloader,
    Credential,
    DownloadError,
    find_ffmpeg,
    parse_video_info,
)

# ── Config ──────────────────────────────────────────────────────────

# golive Cookie 路径
_GOLIVE_COOKIE_PATH = os.path.abspath(
    os.path.join(os.path.dirname(__file__), "..", "..", "..", "golive", "cookies.json")
)

# 默认下载目录
_DEFAULT_DOWNLOAD_DIR = os.path.expanduser("~/Downloads/Bilibili")

# 任务存储
_tasks: dict[str, dict] = {}

app = Flask(__name__)


def _load_golive_cookies() -> dict:
    """从 golive 项目读取 B站 Cookie"""
    if not os.path.isfile(_GOLIVE_COOKIE_PATH):
        return {}
    try:
        with open(_GOLIVE_COOKIE_PATH) as f:
            return json.load(f)
    except Exception:
        return {}


def _make_credential() -> Credential:
    """Create Credential from golive cookies."""
    cookies = _load_golive_cookies()
    return Credential(
        sessdata=cookies.get("SESSDATA", ""),
        bili_jct=cookies.get("bili_jct", ""),
        buvid3=cookies.get("buvid3", ""),
        buvid4=cookies.get("buvid4", ""),
    )


# ── HTML Template ───────────────────────────────────────────────────

_HTML = r"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>B站视频下载</title>
<style>
  *{box-sizing:border-box;margin:0;padding:0}
  body{font-family:-apple-system,"Segoe UI",system-ui,sans-serif;background:#f0f2f5;color:#222;font-size:14px;min-height:100vh}
  .header{background:linear-gradient(135deg,#fb7299,#00a1d6);color:#fff;padding:20px 24px;text-align:center}
  .header h1{font-size:22px;font-weight:700;margin-bottom:4px}
  .header p{font-size:13px;opacity:.85}
  .container{max-width:900px;margin:0 auto;padding:20px 16px}
  .card{background:#fff;border-radius:10px;padding:20px;box-shadow:0 1px 4px rgba(0,0,0,.08);margin-bottom:16px}
  .card h2{font-size:15px;font-weight:600;margin-bottom:12px;color:#333}
  .input-group{display:flex;gap:8px}
  .input-group input{flex:1;padding:10px 14px;font-size:14px;border:1px solid #d0d5dd;border-radius:8px;outline:none}
  .input-group input:focus{border-color:#00a1d6;box-shadow:0 0 0 2px rgba(0,161,214,.15)}
  .btn{display:inline-flex;align-items:center;gap:6px;padding:9px 18px;font-size:14px;font-weight:500;border:none;border-radius:8px;cursor:pointer;transition:all .15s;white-space:nowrap}
  .btn-primary{background:#00a1d6;color:#fff}
  .btn-primary:hover{background:#0088b3}
  .btn-primary:disabled{opacity:.5;cursor:not-allowed}
  .btn-success{background:#fb7299;color:#fff}
  .btn-success:hover{background:#e65c82}
  .btn-success:disabled{opacity:.5;cursor:not-allowed}
  .btn-danger{background:#dc3545;color:#fff}
  .btn-danger:hover{background:#c82333}
  .btn-sm{padding:6px 12px;font-size:12px}
  .msg{padding:10px 14px;border-radius:8px;font-size:13px;margin-bottom:12px}
  .msg-info{background:#e6f4ff;color:#0050b3;border:1px solid #b7e3fa}
  .msg-error{background:#fef0ef;color:#c41e1e;border:1px solid #fccdcc}
  .msg-success{background:#e6f7ee;color:#1a7d3a;border:1px solid #b7ebc8}
  .text-muted{color:#888;font-size:12px}
  .mt-12{margin-top:12px}
  .mb-12{margin-bottom:12px}
  .ml-8{margin-left:8px}
  .flex{display:flex;gap:8px;flex-wrap:wrap;align-items:center}
  .field{margin-bottom:12px}
  .field label{display:block;font-size:12px;font-weight:500;color:#555;margin-bottom:4px}
  .field input,.field select{width:100%;padding:8px 12px;font-size:13px;border:1px solid #d0d5dd;border-radius:6px;outline:none}
  .field input:focus,.field select:focus{border-color:#00a1d6;box-shadow:0 0 0 2px rgba(0,161,214,.15)}
  .field select{background:#fff}
  .field .hint{font-size:11px;color:#999;margin-top:2px}
  .video-info{display:flex;gap:16px;padding:12px;background:#f8f9fa;border-radius:8px;margin-bottom:12px}
  .video-info .cover{flex:0 0 160px}
  .video-info .cover img{width:100%;border-radius:6px;display:block}
  .video-info .details{flex:1;min-width:0}
  .video-info .details .title{font-size:15px;font-weight:600;margin-bottom:6px;line-height:1.4}
  .video-info .details .meta{font-size:12px;color:#666;margin-bottom:4px}
  .page-list{max-height:300px;overflow-y:auto;border:1px solid #eee;border-radius:6px;margin-bottom:12px}
  .page-item{display:flex;align-items:center;gap:8px;padding:8px 12px;border-bottom:1px solid #f0f0f0;font-size:13px}
  .page-item:last-child{border-bottom:none}
  .page-item:hover{background:#f8f9fa}
  .page-item input[type=checkbox]{width:16px;height:16px;accent-color:#00a1d6}
  .page-item .page-num{color:#999;font-size:11px;min-width:28px}
  .page-item .page-title{flex:1;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
  .task-list{display:flex;flex-direction:column;gap:8px}
  .task-item{background:#f8f9fa;border-radius:8px;padding:12px 16px;border:1px solid #eee}
  .task-item .task-header{display:flex;justify-content:space-between;align-items:flex-start;margin-bottom:6px}
  .task-item .task-title{font-size:13px;font-weight:500;flex:1;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
  .task-item .task-status{font-size:11px;padding:2px 8px;border-radius:10px;white-space:nowrap}
  .task-item .task-status.downloading{background:#cce5ff;color:#004085}
  .task-item .task-status.done{background:#d4edda;color:#155724}
  .task-item .task-status.failed{background:#f8d7da;color:#721c24}
  .task-item .task-status.cancelled{background:#e2e3e5;color:#383d41}
  .task-item .task-status.waiting{background:#fff3cd;color:#856404}
  .task-item .progress-bar{height:4px;background:#e0e0e0;border-radius:2px;overflow:hidden;margin-bottom:4px}
  .task-item .progress-bar .fill{height:100%;background:linear-gradient(90deg,#00a1d6,#fb7299);border-radius:2px;transition:width .3s}
  .task-item .progress-text{font-size:11px;color:#888}
  .task-item .task-actions{margin-top:6px;display:flex;gap:6px}
  .quality-select{display:flex;gap:8px;flex-wrap:wrap;margin-bottom:12px}
  .quality-select label{display:flex;align-items:center;gap:4px;padding:6px 12px;border:1px solid #d0d5dd;border-radius:6px;cursor:pointer;font-size:13px;transition:all .15s}
  .quality-select label:hover{border-color:#00a1d6}
  .quality-select input[type=radio]{accent-color:#00a1d6}
  .quality-select label.selected{border-color:#00a1d6;background:#e6f4ff}
  .switch-row{display:flex;align-items:center;gap:8px;margin-bottom:12px}
  .switch{position:relative;display:inline-block;width:40px;height:22px}
  .switch input{opacity:0;width:0;height:0}
  .switch .slider{position:absolute;cursor:pointer;inset:0;background:#ccc;border-radius:22px;transition:.3s}
  .switch .slider:before{content:"";position:absolute;height:16px;width:16px;left:3px;bottom:3px;background:#fff;border-radius:50%;transition:.3s}
  .switch input:checked+.slider{background:#00a1d6}
  .switch input:checked+.slider:before{transform:translateX(18px)}
  .empty-state{text-align:center;padding:40px 20px;color:#999}
  .empty-state .icon{font-size:48px;margin-bottom:12px}
  .empty-state p{font-size:13px}
  .loading{display:inline-block;width:16px;height:16px;border:2px solid #ccc;border-top-color:#00a1d6;border-radius:50%;animation:spin .6s linear infinite}
  @keyframes spin{to{transform:rotate(360deg)}}
  .badge{display:inline-block;padding:2px 8px;border-radius:10px;font-size:11px;font-weight:500}
  .badge-info{background:#cce5ff;color:#004085}
  .badge-success{background:#d4edda;color:#155724}
  .badge-warning{background:#fff3cd;color:#856404}
  .badge-danger{background:#f8d7da;color:#721c24}
  @media(max-width:600px){
    .header{padding:16px}
    .header h1{font-size:18px}
    .container{padding:12px}
    .card{padding:14px}
    .input-group{flex-direction:column}
    .btn{width:100%;justify-content:center}
    .video-info{flex-direction:column}
    .video-info .cover{flex:0 0 auto;max-width:120px}
    .quality-select{flex-direction:column}
    .quality-select label{width:100%}
    .page-item{padding:6px 10px;font-size:12px}
    .task-item{padding:10px 12px}
  }
</style>
</head>
<body>

<div class="header">
  <h1>📥 B站视频下载</h1>
  <p>粘贴链接，一键下载，自动去水印</p>
</div>

<div class="container" id="app"></div>

<script>
const app = document.getElementById('app');

function render(html){app.innerHTML=html}

function e(tag,attrs={},...children){
  const el=document.createElement(tag);
  for(const[k,v]of Object.entries(attrs))typeof v==='function'?el.addEventListener(k.slice(2),v):el.setAttribute(k,v);
  for(const c of children)el.append(typeof c==='string'?document.createTextNode(c):c);
  return el
}

async function api(method,url,body){
  const opts={method,headers:{}};
  if(body){opts.headers['Content-Type']='application/json';opts.body=JSON.stringify(body)}
  const r=await fetch(url,opts);
  return r.json()
}

function fmtSize(s){if(!s)return'-';const u=['B','KB','MB','GB'];let i=0;let n=s;while(n>=1024&&i<3){n/=1024;i++}return n.toFixed(1)+u[i]}
function fmtTs(s){if(!s)return'0:00';const m=Math.floor(s/60),sec=Math.floor(s%60);return m+':'+String(sec).padStart(2,'0')}
function fmtDate(d){if(!d)return'-';return new Date(d).toLocaleString('zh-CN')}

// ── State ──
let _parsedInfo = null;
let _selectedPages = [];
let _selectedQuality = null;
let _removeWatermark = true;
let _pollTimers = {};

// ── Main View ──
function renderMain(){
  render(`
    <div class="card">
      <h2>🔗 粘贴B站链接</h2>
      <div class="input-group">
        <input id="urlInput" type="url" placeholder="支持：BV号、b23.tv/xxx、合集链接、番剧链接..." autofocus
               onkeydown="if(event.key==='Enter')parseUrl()">
        <button class="btn btn-primary" id="parseBtn" onclick="parseUrl()">🔍 解析</button>
      </div>
      <div id="parseResult" class="mt-12"></div>
    </div>
    <div id="infoSection"></div>
    <div class="card">
      <h2>📋 下载任务</h2>
      <div id="taskList"></div>
    </div>
  `);
  refreshTasks();
}

// ── Parse URL ──
async function parseUrl(){
  const url = document.getElementById('urlInput').value.trim();
  if(!url){alert('请输入B站链接');return}
  const btn = document.getElementById('parseBtn');
  btn.disabled = true;
  btn.innerHTML = '<span class="loading"></span> 解析中...';
  document.getElementById('parseResult').innerHTML = '';

  const r = await api('POST','/api/parse',{url});
  btn.disabled = false;
  btn.textContent = '🔍 解析';

  if(r.error){
    document.getElementById('parseResult').innerHTML = `<div class="msg msg-error">${r.error}</div>`;
    return;
  }

  _parsedInfo = r;
  _selectedPages = r.pages.map(p => p.index);
  _selectedQuality = r.available_qualities.length > 0 ? r.available_qualities[0].quality : null;
  renderInfo(r);
}

// ── Render Video Info ──
function renderInfo(info){
  const section = document.getElementById('infoSection');
  if(!section) return;

  const typeLabels = {video:'视频',bangumi:'番剧',cheese:'课程',interactive:'互动视频',series:'合集'};
  const typeLabel = typeLabels[info.type] || info.type;

  let html = `<div class="card">
    <h2>📺 ${info.title}</h2>
    <div class="video-info">
      <div class="cover">
        <img src="${info.cover || '/api/placeholder'}" alt="封面" onerror="this.src='data:image/svg+xml,<svg xmlns=%22http://www.w3.org/2000/svg%22 width=%22160%22 height=%22100%22><rect fill=%22%23eee%22 width=%22160%22 height=%22100%22/><text x=%2280%22 y=%2255%22 text-anchor=%22middle%22 fill=%22%23999%22 font-size=%2212%22>无封面</text></svg>'">
      </div>
      <div class="details">
        <div class="title">${info.title}</div>
        <div class="meta">类型：${typeLabel}</div>
        ${info.bvid ? `<div class="meta">BV号：${info.bvid}</div>` : ''}
        <div class="meta">分P数：${info.pages.length}</div>
      </div>
    </div>`;

  // Quality selection
  if(info.available_qualities.length > 0){
    html += `<div class="field"><label>画质选择</label>
      <div class="quality-select" id="qualitySelect">`;
    for(const q of info.available_qualities){
      const checked = q.quality === _selectedQuality ? 'checked' : '';
      html += `<label class="${checked?'selected':''}" onclick="selectQuality(${q.quality},this)">
        <input type="radio" name="quality" value="${q.quality}" ${checked}> ${q.name}
      </label>`;
    }
    html += `</div></div>`;
  }

  // Page selection
  if(info.pages.length > 0){
    html += `<div class="field">
      <label>选择分P/视频 <span class="text-muted">（共${info.pages.length}个）</span></label>
      <div style="margin-bottom:6px">
        <label style="font-size:12px;cursor:pointer">
          <input type="checkbox" onchange="toggleAllPages(this.checked)" checked> 全选/取消全选
        </label>
      </div>
      <div class="page-list" id="pageList">`;
    for(const p of info.pages){
      html += `<div class="page-item">
        <input type="checkbox" data-index="${p.index}" onchange="togglePage(${p.index})" checked>
        <span class="page-num">#${p.index+1}</span>
        <span class="page-title">${p.title}</span>
      </div>`;
    }
    html += `</div></div>`;
  }

  // Watermark toggle
  html += `<div class="switch-row">
    <label class="switch">
      <input type="checkbox" onchange="_removeWatermark=this.checked" ${_removeWatermark?'checked':''}>
      <span class="slider"></span>
    </label>
    <span style="font-size:13px">自动去水印（右下角B站水印）</span>
  </div>`;

  // Download directory
  html += `<div class="field">
    <label>下载目录</label>
    <input id="downloadDir" value="${info.download_dir || '${_DEFAULT_DOWNLOAD_DIR}'}" placeholder="${_DEFAULT_DOWNLOAD_DIR}">
    <div class="hint">留空使用默认目录</div>
  </div>`;

  // Download button
  html += `<button class="btn btn-success" id="downloadBtn" onclick="startDownload()">⬇️ 开始下载 (${_selectedPages.length}个)</button>
  <div id="downloadResult" class="mt-12"></div>`;

  html += `</div>`;
  section.innerHTML = html;
}

function selectQuality(q, el){
  _selectedQuality = q;
  document.querySelectorAll('#qualitySelect label').forEach(l => l.classList.remove('selected'));
  el.classList.add('selected');
  el.querySelector('input').checked = true;
}

function togglePage(index){
  const cb = document.querySelector(`.page-item input[data-index="${index}"]`);
  if(cb.checked){
    if(!_selectedPages.includes(index)) _selectedPages.push(index);
  }else{
    _selectedPages = _selectedPages.filter(i => i !== index);
  }
  _selectedPages.sort((a,b)=>a-b);
  const btn = document.getElementById('downloadBtn');
  if(btn) btn.textContent = `⬇️ 开始下载 (${_selectedPages.length}个)`;
}

function toggleAllPages(checked){
  document.querySelectorAll('.page-item input[type=checkbox]').forEach(cb => {
    cb.checked = checked;
    const idx = parseInt(cb.dataset.index);
    if(checked){
      if(!_selectedPages.includes(idx)) _selectedPages.push(idx);
    }else{
      _selectedPages = _selectedPages.filter(i => i !== idx);
    }
  });
  _selectedPages.sort((a,b)=>a-b);
  const btn = document.getElementById('downloadBtn');
  if(btn) btn.textContent = `⬇️ 开始下载 (${_selectedPages.length}个)`;
}

// ── Start Download ──
async function startDownload(){
  if(!_parsedInfo || _selectedPages.length === 0){
    alert('请先选择要下载的视频');
    return;
  }

  const btn = document.getElementById('downloadBtn');
  btn.disabled = true;
  btn.innerHTML = '<span class="loading"></span> 准备中...';

  const dir = document.getElementById('downloadDir')?.value.trim() || '';

  const r = await api('POST','/api/download',{
    url: document.getElementById('urlInput').value.trim(),
    pages: _selectedPages,
    quality: _selectedQuality,
    remove_watermark: _removeWatermark,
    download_dir: dir,
  });

  btn.disabled = false;
  btn.textContent = `⬇️ 开始下载 (${_selectedPages.length}个)`;

  if(r.error){
    document.getElementById('downloadResult').innerHTML = `<div class="msg msg-error">${r.error}</div>`;
    return;
  }

  document.getElementById('downloadResult').innerHTML = `<div class="msg msg-success">已添加下载任务，共 ${r.task_count} 个文件</div>`;
  refreshTasks();
}

// ── Task List ──
async function refreshTasks(){
  const el = document.getElementById('taskList');
  if(!el) return;

  const r = await api('GET','/api/tasks');
  const tasks = r.tasks || [];

  if(tasks.length === 0){
    el.innerHTML = `<div class="empty-state">
      <div class="icon">📥</div>
      <p>暂无下载任务</p>
      <p class="text-muted">粘贴B站链接开始下载</p>
    </div>`;
    return;
  }

  let html = '<div class="task-list">';
  for(const t of tasks){
    const statusClass = t.status;
    const statusLabel = {downloading:'下载中',done:'已完成',failed:'失败',cancelled:'已取消',waiting:'等待中'}[t.status] || t.status;
    const progress = t.progress || 0;
    const speed = t.speed ? fmtSize(t.speed) + '/s' : '';
    const eta = t.eta ? fmtTs(t.eta) : '';

    html += `<div class="task-item" id="task-${t.id}">
      <div class="task-header">
        <span class="task-title" title="${t.title}">${t.title}</span>
        <span class="task-status ${statusClass}">${statusLabel}</span>
      </div>
      ${t.status === 'downloading' ? `
        <div class="progress-bar"><div class="fill" style="width:${progress*100}%"></div></div>
        <div class="progress-text">${(progress*100).toFixed(1)}% ${speed ? '| '+speed : ''} ${eta ? '| 剩余 '+eta : ''}</div>
      ` : ''}
      ${t.status === 'done' ? `<div class="progress-text">✅ 完成于 ${fmtDate(t.completed_at)}</div>` : ''}
      ${t.status === 'failed' ? `<div class="progress-text">❌ ${t.error || '下载失败'}</div>` : ''}
      <div class="task-actions">
        ${t.status === 'downloading' || t.status === 'waiting' ? `<button class="btn btn-danger btn-sm" onclick="cancelTask('${t.id}')">取消</button>` : ''}
        ${t.status === 'done' ? `<button class="btn btn-sm" style="background:#eee" onclick="openFile('${t.file_path}')">📂 打开文件</button>` : ''}
        ${t.status === 'failed' ? `<button class="btn btn-primary btn-sm" onclick="retryTask('${t.id}')">🔄 重试</button>` : ''}
      </div>
    </div>`;
  }
  html += '</div>';
  el.innerHTML = html;

  // Start polling for downloading tasks
  for(const t of tasks){
    if(t.status === 'downloading' || t.status === 'waiting'){
      if(!_pollTimers[t.id]){
        _pollTimers[t.id] = setTimeout(() => pollTask(t.id), 1000);
      }
    }else{
      if(_pollTimers[t.id]){
        clearTimeout(_pollTimers[t.id]);
        delete _pollTimers[t.id];
      }
    }
  }
}

async function pollTask(taskId){
  const r = await api('GET','/api/task/'+taskId);
  if(r.task){
    const el = document.getElementById('task-'+taskId);
    if(el){
      const t = r.task;
      const statusClass = t.status;
      const statusLabel = {downloading:'下载中',done:'已完成',failed:'失败',cancelled:'已取消',waiting:'等待中'}[t.status] || t.status;
      const progress = t.progress || 0;
      const speed = t.speed ? fmtSize(t.speed) + '/s' : '';
      const eta = t.eta ? fmtTs(t.eta) : '';

      el.querySelector('.task-status').textContent = statusLabel;
      el.querySelector('.task-status').className = 'task-status ' + statusClass;

      if(t.status === 'downloading'){
        let pb = el.querySelector('.progress-bar');
        if(!pb){
          pb = document.createElement('div');
          pb.className = 'progress-bar';
          pb.innerHTML = '<div class="fill"></div>';
          el.insertBefore(pb, el.querySelector('.progress-text'));
        }
        pb.querySelector('.fill').style.width = (progress*100)+'%';
        let pt = el.querySelector('.progress-text');
        if(!pt){
          pt = document.createElement('div');
          pt.className = 'progress-text';
          el.appendChild(pt);
        }
        pt.textContent = `${(progress*100).toFixed(1)}% ${speed ? '| '+speed : ''} ${eta ? '| 剩余 '+eta : ''}`;
      }

      if(t.status === 'done' || t.status === 'failed' || t.status === 'cancelled'){
        if(_pollTimers[taskId]){
          clearTimeout(_pollTimers[taskId]);
          delete _pollTimers[taskId];
        }
        // Update actions
        const actions = el.querySelector('.task-actions');
        if(actions){
          if(t.status === 'done'){
            actions.innerHTML = `<button class="btn btn-sm" style="background:#eee" onclick="openFile('${t.file_path}')">📂 打开文件</button>`;
          }else if(t.status === 'failed'){
            actions.innerHTML = `<button class="btn btn-primary btn-sm" onclick="retryTask('${t.id}')">🔄 重试</button>`;
          }else{
            actions.innerHTML = '';
          }
        }
        if(t.status === 'done'){
          el.querySelector('.progress-text')?.remove();
          const pb = el.querySelector('.progress-bar');
          if(pb) pb.remove();
          const pt = document.createElement('div');
          pt.className = 'progress-text';
          pt.textContent = '✅ 完成于 ' + fmtDate(t.completed_at);
          el.appendChild(pt);
        }else if(t.status === 'failed'){
          const pt = el.querySelector('.progress-text');
          if(pt) pt.textContent = '❌ ' + (t.error || '下载失败');
        }
      }else{
        _pollTimers[taskId] = setTimeout(() => pollTask(taskId), 1000);
      }
    }else{
      delete _pollTimers[taskId];
    }
  }else{
    delete _pollTimers[taskId];
  }
}

async function cancelTask(taskId){
  await api('POST','/api/task/'+taskId+'/cancel');
  refreshTasks();
}

async function retryTask(taskId){
  await api('POST','/api/task/'+taskId+'/retry');
  refreshTasks();
}

function openFile(filePath){
  if(!filePath) return;
  // Try to open the containing folder
  api('POST','/api/open-folder',{path: filePath}).catch(()=>{});
}

// ── Auto-refresh task list ──
setInterval(() => {
  const el = document.getElementById('taskList');
  if(el) refreshTasks();
}, 5000);

// ── Init ──
renderMain();
</script>
</body>
</html>"""


# ── API Routes ──────────────────────────────────────────────────────


@app.route("/")
def index():
    return render_template_string(_HTML)


@app.route("/api/placeholder")
def placeholder():
    """Return a 1x1 transparent pixel as placeholder."""
    return b"", 204


@app.route("/api/parse", methods=["POST"])
def api_parse():
    """Parse a Bilibili URL and return video info."""
    data = request.get_json(force=True) or {}
    url = data.get("url", "").strip()

    if not url:
        return jsonify({"error": "链接不能为空"})

    try:
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
        try:
            cred = _make_credential()
            info = loop.run_until_complete(parse_video_info(url, cred))
            info["download_dir"] = _DEFAULT_DOWNLOAD_DIR
            return jsonify(info)
        finally:
            loop.close()
    except DownloadError as e:
        return jsonify({"error": str(e)})
    except Exception as e:
        logger.error(f"解析失败: {e}")
        return jsonify({"error": f"解析失败: {str(e)}"})


@app.route("/api/download", methods=["POST"])
def api_download():
    """Start a download task."""
    data = request.get_json(force=True) or {}
    url = data.get("url", "").strip()
    pages = data.get("pages", None)
    quality = data.get("quality", None)
    remove_watermark = data.get("remove_watermark", True)
    download_dir = data.get("download_dir", "").strip()

    if not url:
        return jsonify({"error": "链接不能为空"})

    output_dir = download_dir or _DEFAULT_DOWNLOAD_DIR
    os.makedirs(output_dir, exist_ok=True)

    try:
        cred = _make_credential()

        # Parse to get info
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
        try:
            info = loop.run_until_complete(parse_video_info(url, cred))
        finally:
            loop.close()

        if pages is None:
            pages = [p["index"] for p in info["pages"]]

        # Create a task group
        task_group_id = str(uuid.uuid4())
        task_count = len(pages)

        _tasks[task_group_id] = {
            "id": task_group_id,
            "url": url,
            "title": info["title"],
            "status": "waiting",
            "progress": 0,
            "speed": 0,
            "eta": 0,
            "pages": pages,
            "quality": quality,
            "remove_watermark": remove_watermark,
            "download_dir": output_dir,
            "created_at": datetime.now().isoformat(),
            "completed_at": None,
            "error": None,
            "file_path": None,
            "task_count": task_count,
            "completed_count": 0,
            "sub_tasks": [],
        }

        # Start download in background thread
        t = threading.Thread(
            target=_run_download,
            args=(task_group_id, url, cred, output_dir, pages, quality, remove_watermark),
            daemon=True,
        )
        t.start()

        return jsonify({
            "ok": True,
            "task_id": task_group_id,
            "task_count": task_count,
        })

    except Exception as e:
        logger.error(f"启动下载失败: {e}")
        return jsonify({"error": f"启动下载失败: {str(e)}"})


def _run_download(
    task_id: str,
    url: str,
    cred: Credential,
    output_dir: str,
    pages: list[int],
    quality: int | None,
    remove_watermark: bool,
):
    """Run download in a background thread."""
    task = _tasks.get(task_id)
    if not task:
        return

    ffmpeg_path = find_ffmpeg()
    downloader = BiliDownloader(
        output_dir=output_dir,
        credential=cred,
        ffmpeg_path=ffmpeg_path,
        remove_watermark=remove_watermark,
    )

    task["status"] = "downloading"
    start_time = time.time()
    last_progress = 0
    last_time = start_time

    def on_progress(status):
        nonlocal last_progress, last_time
        if task_id not in _tasks:
            downloader.cancel()
            return

        t = _tasks[task_id]
        if status["type"] == "progress":
            now = time.time()
            p = status["value"]
            t["progress"] = p
            # Calculate speed
            dt = now - last_time
            if dt > 0.5:
                dp = p - last_progress
                if dp > 0 and t.get("total_size"):
                    t["speed"] = int(t["total_size"] * dp / dt)
                elif dp > 0:
                    # Estimate from download rate
                    t["speed"] = int(dp * 1024 * 1024 / dt)  # rough estimate
                # ETA
                if t.get("speed", 0) > 0 and t.get("total_size"):
                    remaining = t["total_size"] * (1 - p)
                    t["eta"] = int(remaining / t["speed"])
                last_progress = p
                last_time = now
        elif status["type"] == "status":
            t["message"] = status["message"]

    try:
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
        try:
            results = loop.run_until_complete(
                downloader.download(
                    url=url,
                    page_indices=pages,
                    quality=quality,
                    on_progress=on_progress,
                )
            )
        finally:
            loop.close()

        task["status"] = "done"
        task["progress"] = 1.0
        task["completed_at"] = datetime.now().isoformat()
        task["completed_count"] = len(results)
        if results:
            task["file_path"] = results[0]["file"]
        task["sub_tasks"] = results

    except DownloadError as e:
        task["status"] = "failed"
        task["error"] = str(e)
        task["completed_at"] = datetime.now().isoformat()
    except Exception as e:
        task["status"] = "failed"
        task["error"] = str(e)
        task["completed_at"] = datetime.now().isoformat()
        logger.error(f"下载任务 {task_id} 失败: {e}")


@app.route("/api/tasks")
def api_tasks():
    """Return all download tasks."""
    tasks_list = []
    for t in _tasks.values():
        tasks_list.append({
            "id": t["id"],
            "title": t["title"],
            "status": t["status"],
            "progress": t["progress"],
            "speed": t.get("speed", 0),
            "eta": t.get("eta", 0),
            "error": t.get("error"),
            "file_path": t.get("file_path"),
            "completed_at": t.get("completed_at"),
            "created_at": t.get("created_at"),
            "task_count": t.get("task_count", 0),
            "completed_count": t.get("completed_count", 0),
        })
    # Sort by creation time descending
    tasks_list.sort(key=lambda t: t.get("created_at", ""), reverse=True)
    return jsonify({"tasks": tasks_list})


@app.route("/api/task/<task_id>")
def api_task(task_id):
    """Return a single task status."""
    t = _tasks.get(task_id)
    if not t:
        return jsonify({"error": "任务不存在"}), 404
    return jsonify({
        "task": {
            "id": t["id"],
            "title": t["title"],
            "status": t["status"],
            "progress": t["progress"],
            "speed": t.get("speed", 0),
            "eta": t.get("eta", 0),
            "error": t.get("error"),
            "file_path": t.get("file_path"),
            "completed_at": t.get("completed_at"),
            "created_at": t.get("created_at"),
            "task_count": t.get("task_count", 0),
            "completed_count": t.get("completed_count", 0),
        }
    })


@app.route("/api/task/<task_id>/cancel", methods=["POST"])
def api_cancel_task(task_id):
    """Cancel a download task."""
    t = _tasks.get(task_id)
    if not t:
        return jsonify({"error": "任务不存在"}), 404
    t["status"] = "cancelled"
    t["completed_at"] = datetime.now().isoformat()
    return jsonify({"ok": True})


@app.route("/api/task/<task_id>/retry", methods=["POST"])
def api_retry_task(task_id):
    """Retry a failed download task."""
    t = _tasks.get(task_id)
    if not t:
        return jsonify({"error": "任务不存在"}), 404
    if t["status"] != "failed":
        return jsonify({"error": "只能重试失败的任务"})

    # Reset and restart
    t["status"] = "waiting"
    t["progress"] = 0
    t["speed"] = 0
    t["eta"] = 0
    t["error"] = None
    t["completed_at"] = None

    cred = _make_credential()
    thread = threading.Thread(
        target=_run_download,
        args=(
            task_id, t["url"], cred, t["download_dir"],
            t["pages"], t["quality"], t["remove_watermark"],
        ),
        daemon=True,
    )
    thread.start()

    return jsonify({"ok": True})


@app.route("/api/open-folder", methods=["POST"])
def api_open_folder():
    """Open the folder containing a file (macOS only)."""
    data = request.get_json(force=True) or {}
    path = data.get("path", "")
    if path and os.path.exists(path):
        folder = os.path.dirname(path)
        import subprocess
        subprocess.Popen(["open", "-R", path])
        return jsonify({"ok": True})
    return jsonify({"error": "文件不存在"})


# ── Entry point ─────────────────────────────────────────────────────


def run(host: str = "127.0.0.1", port: int = 5002, debug: bool = True):
    print(f"📥 B站视频下载: http://{host}:{port}")
    print(f"📂 默认下载目录: {_DEFAULT_DOWNLOAD_DIR}")
    app.run(host=host, port=port, debug=debug)
