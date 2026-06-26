"""Flask web UI for video management system."""

import os

from flask import Flask, Response, jsonify, render_template_string, request

from . import scanner, processor
from .config import (
    load_game_types, save_game_types,
    load_config, save_config,
    load_raw_videos, load_segments, save_segments,
    load_global_tags, save_global_tags,
)
from ..publish.bilibili import Credential, upload_video_sync, get_zone_tree, get_available_topics_sync, type2_to_tid

# golive Cookie 路径
_GOLIVE_COOKIE_PATH = os.path.join(os.path.dirname(__file__), "..", "..", "..", "..", "golive", "cookies.json")


def _load_golive_cookies():
    """从 golive 项目读取 B站 Cookie"""
    path = os.path.abspath(_GOLIVE_COOKIE_PATH)
    if not os.path.isfile(path):
        return {}
    try:
        import json
        with open(path) as f:
            return json.load(f)
    except Exception:
        return {}


app = Flask(__name__)




# ── HTML template ───────────────────────────────────────────────────

_HTML = r"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>VideoFlow 管理</title>
<style>
  *{box-sizing:border-box;margin:0;padding:0}
  body{font-family:-apple-system,"Segoe UI",system-ui,sans-serif;background:#f0f2f5;color:#222;font-size:14px}
  .nav{background:#1a1a2e;color:#fff;padding:0 24px;display:flex;align-items:center;height:52px;gap:32px}
  .nav h1{font-size:17px;font-weight:600}
  .nav a{color:#a0aec0;text-decoration:none;font-size:13px;padding:4px 10px;border-radius:4px}
  .nav a:hover{color:#fff;background:rgba(255,255,255,.1)}
  .nav a.active{color:#fff;background:rgba(255,255,255,.15)}
  .container{max-width:1200px;margin:0 auto;padding:24px 16px}
  .page-title{font-size:20px;font-weight:600;margin-bottom:16px}
  .stats{display:grid;grid-template-columns:repeat(auto-fit,minmax(140px,1fr));gap:12px;margin-bottom:24px}
  .stat-card{background:#fff;border-radius:8px;padding:16px;box-shadow:0 1px 3px rgba(0,0,0,.08)}
  .stat-card .num{font-size:28px;font-weight:700;color:#1a1a2e}
  .stat-card .label{font-size:12px;color:#888;margin-top:2px}
  .card{background:#fff;border-radius:8px;padding:20px;box-shadow:0 1px 3px rgba(0,0,0,.08);margin-bottom:16px}
  .card h2{font-size:15px;font-weight:600;margin-bottom:12px}
  table{width:100%;border-collapse:collapse;font-size:13px}
  th,td{padding:8px 10px;text-align:left;border-bottom:1px solid #eee}
  th{font-weight:600;color:#555;font-size:12px}
  tr:hover{background:#f8f9fa}
  .badge{display:inline-block;padding:2px 8px;border-radius:10px;font-size:11px;font-weight:500}
  .badge-pending{background:#fff3cd;color:#856404}
  .badge-processing{background:#cce5ff;color:#004085}
  .badge-done,.badge-ready{background:#d4edda;color:#155724}
  .badge-draft{background:#e2e3e5;color:#383d41}
  .badge-uploading{background:#cce5ff;color:#004085}
  .badge-uploaded{background:#d4edda;color:#155724}
  .badge-failed{background:#f8d7da;color:#721c24}
  .btn{display:inline-flex;align-items:center;gap:4px;padding:6px 14px;font-size:13px;font-weight:500;border:none;border-radius:6px;cursor:pointer;transition:background .15s}
  .btn-primary{background:#00a1d6;color:#fff}
  .btn-primary:hover{background:#0088b3}
  .btn-primary:disabled{opacity:.5;cursor:not-allowed}
  .btn-success{background:#28a745;color:#fff}
  .btn-success:hover{background:#218838}
  .btn-danger{background:#dc3545;color:#fff}
  .btn-danger:hover{background:#c82333}
  .btn-sm{padding:4px 10px;font-size:12px}
  .mb-12{margin-bottom:12px}
  .mt-12{margin-top:12px}
  .ml-8{margin-left:8px}
  .flex{display:flex;gap:8px;flex-wrap:wrap}
  .field{margin-bottom:12px}
  .field label{display:block;font-size:12px;font-weight:500;color:#555;margin-bottom:3px}
  .field input,.field textarea,.field select{width:100%;padding:7px 10px;font-size:13px;border:1px solid #d0d5dd;border-radius:6px;outline:none;font-family:inherit}
  .field input:focus,.field textarea:focus,.field select:focus{border-color:#00a1d6;box-shadow:0 0 0 2px rgba(0,161,214,.15)}
  .field textarea{resize:vertical;min-height:50px}
  .row{display:flex;gap:12px}
  .row .field{flex:1}
  .msg{padding:10px 14px;border-radius:6px;font-size:13px;margin-bottom:12px;white-space:pre-wrap}
  .msg-success{background:#e6f7ee;color:#1a7d3a;border:1px solid #b7ebc8}
  .msg-error{background:#fef0ef;color:#c41e1e;border:1px solid #fccdcc}
  .msg-info{background:#e6f4ff;color:#0050b3;border:1px solid #b7e3fa}
  .log-box{background:#1e1e1e;color:#d4d4d4;font-family:"Cascadia Code","Fira Code",monospace;font-size:12px;padding:12px;border-radius:6px;max-height:300px;overflow-y:auto;white-space:pre-wrap;word-break:break-all;margin-top:8px;display:none}
  .modal-overlay{display:none;position:fixed;inset:0;background:rgba(0,0,0,.4);z-index:999;justify-content:center;align-items:center}
  .modal-overlay.open{display:flex}
  .modal{background:#fff;border-radius:10px;padding:24px;max-width:520px;width:90%;max-height:80vh;overflow-y:auto}
  .modal h2{font-size:16px;font-weight:600;margin-bottom:16px}
  .tag-list{display:flex;flex-wrap:wrap;gap:4px;margin-top:4px}
  .tag{display:inline-block;padding:2px 8px;background:#e8f4fd;color:#005c8a;border-radius:4px;font-size:11px}
  .action-group{margin-top:16px;padding-top:12px;border-top:1px solid #eee}
  .text-muted{color:#888;font-size:12px}
  .full-name{font-size:15px;font-weight:600;color:#1a1a2e;padding:6px 10px;background:#f0f4ff;border-radius:6px;margin-top:8px}
</style>
</head>
<body>

<div class="nav">
  <h1>🎬 VideoFlow</h1>
  <a href="/" class="active">工作台</a>
  <a href="/raw-videos">待剪辑</a>
  <a href="/segments">待发布</a>
  <a href="/published">已发布</a>
  <a href="/game-types">游戏管理</a>
  <a href="/settings">设置</a>
</div>

<div class="container" id="app"></div>

<script>
const $ = id=>document.getElementById(id);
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

function badge(text,cls){return `<span class="badge badge-${cls}">${text}</span>`}

function fmtSize(s){if(!s)return'-';const u=['B','KB','MB','GB'];let i=0;let n=s;while(n>=1024&&i<3){n/=1024;i++}return n.toFixed(1)+u[i]}
function fmtDur(s){if(!s)return'-';const m=Math.floor(s/60),sec=Math.floor(s%60);return m+':'+String(sec).padStart(2,'0')}
function fmtDate(d){if(!d)return'-';return new Date(d).toLocaleString('zh-CN')}

// ── Router ──
async function route(){
  const path=location.pathname;
  if(path==='/')return renderDashboard();
  if(path==='/raw-videos')return renderRawVideos();
  if(path==='/segments')return renderSegments();
  if(path==='/published')return renderPublished();
  if(path==='/game-types')return renderGameTypes();
  if(path==='/settings')return renderSettings();
}

// ── Dashboard ──
async function renderDashboard(){
  const d=await api('GET','/api/stats');
  render(`
    <div class="page-title">工作台</div>
    <div class="stats">
      <div class="stat-card"><div class="num">${d.raw_pending}</div><div class="label">待剪辑</div></div>
      <div class="stat-card"><div class="num">${d.raw_processing}</div><div class="label">剪辑中</div></div>
      <div class="stat-card"><div class="num">${d.seg_draft}</div><div class="label">待发布草稿</div></div>
      <div class="stat-card"><div class="num">${d.seg_ready}</div><div class="label">待上传</div></div>
      <div class="stat-card"><div class="num">${d.seg_uploaded}</div><div class="label">已发布</div></div>
    </div>
    <div class="card">
      <h2>快速操作</h2>
      <div class="flex">
        <button class="btn btn-primary" onclick="scanAndRefresh()">📂 扫描待剪辑</button>
        <button class="btn btn-success" onclick="location.href='/raw-videos'">✂️ 开始剪辑</button>
        <button class="btn btn-primary" onclick="location.href='/segments'">📤 去发布</button>
      </div>
      <div id="scanResult" class="mt-12"></div>
    </div>
    <div class="card">
      <h2>最近剪辑</h2>
      <div id="recentRaw">${renderRecentRaw(d.raw_recent)}</div>
    </div>
    <div class="card">
      <h2>最近发布</h2>
      <div id="recentPub">${renderRecentPub(d.seg_recent)}</div>
    </div>
  `);
}

function renderRecentRaw(list){
  if(!list||!list.length)return'<span class="text-muted">暂无</span>';
  return list.map(v=>`<div style="padding:4px 0;font-size:13px"><a href="javascript:void(0)" class="video-link" data-path="${v.file_path}">${v.file_name}</a> ${badge(v.status,v.status)}</div>`).join('');
}
function renderRecentPub(list){
  if(!list||!list.length)return'<span class="text-muted">暂无</span>';
  return list.map(v=>`<div style="padding:4px 0;font-size:13px"><a href="javascript:void(0)" class="video-link" data-path="${v.file_path}">${v.full_name||v.file_name}</a> ${badge(v.status,v.status)}</div>`).join('');
}

// ── Raw Videos ──
let _pollRawTimer = null;
let _processingId = null;
let _processingPoll = null;

async function renderRawVideos(){
  const d=await api('GET','/api/raw-videos');
  const games=await api('GET','/api/game-types');
  const gameNames=Object.keys(games);
  const hasProcessing = d.some(v=>v.status==='processing');
  render(`
    <div class="page-title">待剪辑视频</div>
    <div class="mb-12 flex">
      <button class="btn btn-primary" onclick="scanAndRefresh()">📂 扫描新视频</button>
    </div>
    <div id="scanResult" class="mb-12"></div>
    <div class="card">
      <table>
        <thead><tr><th>文件名</th><th>游戏</th><th>大小</th><th>发现时间</th><th>状态</th><th>操作</th></tr></thead>
        <tbody>
          ${d.map(v=>`<tr>
            <td><a href="javascript:void(0)" class="video-link" data-path="${v.file_path}">${v.file_name}</a></td>
            <td>${v.game_type||'-'}</td>
            <td>${fmtSize(v.file_size)}</td>
            <td>${fmtDate(v.discovered_at)}</td>
            <td>${badge(v.status,v.status)}</td>
            <td>
              ${v.status==='pending'?
                `<button class="btn btn-success btn-sm" onclick="processVideo('${v.id}')">✂️ 剪辑</button>`
              :v.status==='processing'?
                `<button class="btn btn-primary btn-sm" onclick="showLog('${v.id}')">📋 查看日志</button>`
              :v.status==='done'?
                `<span class="text-muted">已完成</span> <button class="btn btn-sm" style="background:#eee" onclick="showLog('${v.id}')">📋 日志</button>`
              :''}
              <button class="btn btn-primary btn-sm" onclick="showBindGame('${v.id}','${(v.game_type||'').replace(/'/g,"\\'")}')">🎮 绑定游戏</button>
            </td>
          </tr>`).join('')}
        </tbody>
      </table>
      ${d.length===0?'<div class="text-muted" style="padding:12px 0">没有视频，点击扫描按钮发现新视频</div>':''}
    </div>
    <div id="processLog" class="log-box"></div>
  `);

  // Auto-refresh if processing (but not during active processing by user)
  if(_pollRawTimer) clearTimeout(_pollRawTimer);
  if(hasProcessing && !_processingId){
    _pollRawTimer = setTimeout(()=>renderRawVideos(), 3000);
  }
}

// ── Bind Game Modal ──
function showBindGame(videoId, currentGame){
  api('GET','/api/game-types').then(games=>{
    const gameNames=Object.keys(games);
    const m=document.getElementById('gameModal');
    const gameOpts=gameNames.map(g=>`<option value="${g}" ${g===currentGame?'selected':''}>${g}</option>`).join('');
    m.innerHTML=`
      <div class="modal">
        <h2>🎮 绑定游戏</h2>
        <div class="field">
          <label>游戏类型</label>
          <select id="bindGameType">${gameOpts}<option value="">-- 选择游戏 --</option></select>
        </div>
        <div class="field">
          <label>自定义标题（可选）</label>
          <input id="bindGameTitle" placeholder="留空则使用文件名">
        </div>
        <div class="flex" style="margin-top:16px">
          <button class="btn btn-primary" onclick="doBindGame('${videoId}')">保存</button>
          <button class="btn" style="background:#eee" onclick="closeGameModal()">取消</button>
        </div>
      </div>
    `;
    m.classList.add('open');
  });
}

async function doBindGame(videoId){
  const gameType=document.getElementById('bindGameType').value;
  const title=document.getElementById('bindGameTitle').value.trim();
  if(!gameType){alert('请选择游戏类型');return}
  const r=await api('POST','/api/raw-video/'+videoId+'/bind',{game_type:gameType,title:title});
  if(r.ok){
    closeGameModal();
    renderRawVideos();
  }else{
    alert('绑定失败：'+r.error);
  }
}

async function showLog(id){
  const raw=await api('GET','/api/task-log/'+id);
  const m=document.getElementById('gameModal');
  m.innerHTML=`
    <div class="modal" style="max-width:700px">
      <h2>处理日志</h2>
      <div class="log-box" style="display:block;max-height:400px">${(raw.log||'(无日志)').replace(/</g,'&lt;')}</div>
      <div class="flex" style="margin-top:12px">
        <button class="btn" style="background:#eee" onclick="closeGameModal()">关闭</button>
        <button class="btn btn-primary" onclick="showLog('${id}')">刷新</button>
      </div>
    </div>
  `;
  m.classList.add('open');
}

// ── Segments ──
async function renderSegments(){
  const d=await api('GET','/api/segments');
  const games=await api('GET','/api/game-types');
  render(`
    <div class="page-title">待发布片段</div>
    <div class="card">
      <table>
        <thead><tr><th>片段</th><th>来源</th><th>时长</th><th>大小</th><th>游戏</th><th>编号</th><th>标题</th><th>全名</th><th>状态</th><th>操作</th></tr></thead>
        <tbody>
          ${d.map(v=>`<tr>
            <td style="max-width:200px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap"><a href="javascript:void(0)" class="video-link" data-path="${v.file_path}">${v.file_name}</a></td>
            <td style="max-width:100px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap">${v.raw_video_name||'-'}</td>
            <td>${fmtDur(v.duration)}</td>
            <td>${fmtSize(v.file_size)}</td>
            <td>${v.game_type||'-'}</td>
            <td>${v.number||'-'}</td>
            <td style="max-width:120px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap">${v.title||'-'}</td>
            <td style="max-width:160px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap">${v.full_name||'-'}</td>
            <td>${badge(v.status,v.status)}</td>
            <td>
              ${v.status==='draft'||v.status==='ready'?`<button class="btn btn-primary btn-sm" onclick="editSegment('${v.id}')">✏️ 编辑</button>`:''}
              ${v.status==='ready'||v.status==='draft'?`<button class="btn btn-success btn-sm" onclick="showUpload('${v.id}')">📤 上传</button>`:''}
              ${v.status==='uploaded'?`<span class="text-muted">已发布</span>`:''}
              ${v.status==='uploading'?'上传中…':''}
            </td>
          </tr>`).join('')}
        </tbody>
      </table>
      ${d.length===0?'<div class="text-muted" style="padding:12px 0">暂无片段，请先剪辑视频</div>':''}
    </div>
  `);
}

// ── Published ──
async function renderPublished(){
  const d=await api('GET','/api/published');
  render(`
    <div class="page-title">已发布</div>
    <div class="card">
      <table>
        <thead><tr><th>全名</th><th>文件</th><th>游戏</th><th>编号</th><th>发布时间</th><th>BVID</th></tr></thead>
        <tbody>
          ${d.map(v=>`<tr>
            <td><a href="javascript:void(0)" class="video-link" data-path="${v.file_path}">${v.full_name||v.file_name}</a></td>
            <td style="max-width:160px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap"><a href="javascript:void(0)" class="video-link" data-path="${v.file_path}">${v.file_name}</a></td>
            <td>${v.game_type||'-'}</td>
            <td>${v.number||'-'}</td>
            <td>${v.upload_result?fmtDate(v.upload_result.uploaded_at):'-'}</td>
            <td>${v.upload_result&&v.upload_result.bvid?`<a href="https://www.bilibili.com/video/${v.upload_result.bvid}" target="_blank">${v.upload_result.bvid}</a>`:'-'}</td>
          </tr>`).join('')}
        </tbody>
      </table>
      ${d.length===0?'<div class="text-muted" style="padding:12px 0">暂无已发布的视频</div>':''}
    </div>
  `);
}

// ── Game Types ──
async function renderGameTypes(){
  const d=await api('GET','/api/game-types');
  const list=Object.entries(d).map(([name,info])=>({name,...info}));
  render(`
    <div class="page-title">游戏类型管理</div>
    <div class="card">
      <div class="mb-12">
        <button class="btn btn-primary" onclick="showAddGame()">+ 添加游戏</button>
      </div>
      <table>
        <thead><tr><th>游戏名称</th><th>默认标签</th><th>当前编号</th><th>操作</th></tr></thead>
        <tbody>
          ${list.map(g=>`<tr>
            <td><strong>${g.name}</strong></td>
            <td><div class="tag-list">${(g.default_tags||[]).map(t=>`<span class="tag">${t}</span>`).join('')}</div></td>
            <td>${g.last_number}</td>
            <td><button class="btn btn-primary btn-sm" onclick="editGame('${g.name}')">编辑</button></td>
          </tr>`).join('')}
        </tbody>
      </table>
      ${list.length===0?'<div class="text-muted" style="padding:12px 0">暂无游戏类型</div>':''}
    </div>
  `);
}

function showAddGame(){
  const m=document.getElementById('gameModal');
  m.innerHTML=`
    <div class="modal">
      <h2>添加游戏</h2>
      <div class="field"><label>游戏名称</label><input id="gameName" placeholder="如 明日方舟"></div>
      <div class="field"><label>默认标签（英文逗号分隔）</label><input id="gameTags" placeholder="标签1,标签2,标签3"></div>
      <div class="field"><label>起始编号</label><input id="gameNumber" type="number" value="1"></div>
      <div class="flex" style="margin-top:16px">
        <button class="btn btn-primary" onclick="saveGame()">保存</button>
        <button class="btn" style="background:#eee" onclick="closeGameModal()">取消</button>
      </div>
    </div>
  `;
  m.classList.add('open');
}

function editGame(name){
  api('GET','/api/game-types').then(d=>{
    const info=d[name];
    const m=document.getElementById('gameModal');
    m.innerHTML=`
      <div class="modal">
        <h2>编辑游戏</h2>
        <div class="field"><label>游戏名称</label><input id="gameName" value="${name}"></div>
        <div class="field"><label>默认标签（英文逗号分隔）</label><input id="gameTags" value="${(info.default_tags||[]).join(',')}"></div>
        <div class="field"><label>当前编号</label><input id="gameNumber" type="number" value="${info.last_number}"></div>
        <div class="flex" style="margin-top:16px">
          <button class="btn btn-primary" onclick="saveGame('${name}')">保存</button>
          <button class="btn btn-danger" onclick="deleteGame('${name}')">删除</button>
          <button class="btn" style="background:#eee" onclick="closeGameModal()">取消</button>
        </div>
      </div>
    `;
    m.classList.add('open');
  });
}

function closeGameModal(){document.getElementById('gameModal').classList.remove('open')}

async function saveGame(oldName){
  const name=document.getElementById('gameName').value.trim();
  const tags=document.getElementById('gameTags').value.split(',').map(s=>s.trim()).filter(Boolean);
  const number=parseInt(document.getElementById('gameNumber').value)||0;
  if(!name){alert('请输入游戏名称');return}
  await api('POST','/api/game-types',{old_name:oldName||'',name,tags,last_number:number});
  closeGameModal();
  renderGameTypes();
}

async function deleteGame(name){
  if(!confirm('确认删除游戏类型「'+name+'」？'))return;
  await api('DELETE','/api/game-types',{name});
  closeGameModal();
  renderGameTypes();
}

// ── Settings ──
async function renderSettings(){
  const cfg=await api('GET','/api/config');
  const globalTags=await api('GET','/api/global-tags');
  render(`
    <div class="page-title">设置</div>
    <div class="card">
      <h2>路径配置</h2>
      <div class="field"><label>待剪辑目录</label><input id="watchDir" value="${cfg.watch_dir}"></div>
      <div class="field"><label>已剪辑输出目录</label><input id="outputDir" value="${cfg.output_dir}"></div>
      <div class="field"><label>本地缓存目录 (SSD)</label><input id="localWorkDir" value="${cfg.local_work_dir}"></div>
    </div>
    <div class="card">
      <h2>剪辑默认参数</h2>
      <div class="row">
        <div class="field"><label>分段时长 (秒)</label><input id="segDur" type="number" value="${cfg.trim_defaults.segment_duration}"></div>
        <div class="field"><label>静帧阈值 (秒)</label><input id="freezeDur" type="number" value="${cfg.trim_defaults.freeze_duration}"></div>
      </div>
      <div class="row">
        <div class="field"><label>黑屏阈值 (秒)</label><input id="blackDur" type="number" value="${cfg.trim_defaults.black_duration}"></div>
        <div class="field"><label>白屏阈值 (秒)</label><input id="whiteDur" type="number" value="${cfg.trim_defaults.white_duration}"></div>
      </div>
      <div class="row">
        <div class="field"><label>低动态阈值 (秒)</label><input id="lowMotionDur" type="number" value="${cfg.trim_defaults.low_motion_duration}"></div>
        <div class="field"><label>低动态噪声</label><input id="lowMotionNoise" type="number" step="0.001" value="${cfg.trim_defaults.low_motion_noise}"></div>
      </div>
      <div class="field"><label>FFmpeg 路径</label><input id="ffmpegPath" value="${cfg.trim_defaults.ffmpeg_path}"></div>
      <button class="btn btn-primary" onclick="saveSettings()">保存设置</button>
      <div id="settingsResult" class="mt-12"></div>
    </div>
    <div class="card">
      <h2>全局默认标签</h2>
      <p class="text-muted" style="margin-bottom:8px">所有视频发布时自动附加这些标签</p>
      <div class="field"><label>标签（英文逗号分隔）</label><input id="globalTags" value="${(globalTags||[]).join(',')}"></div>
      <button class="btn btn-primary" onclick="saveGlobalTags()">保存全局标签</button>
      <div id="globalTagsResult" class="mt-12"></div>
    </div>
  `);
}

async function saveSettings(){
  const body={
    watch_dir: document.getElementById('watchDir').value.trim(),
    output_dir: document.getElementById('outputDir').value.trim(),
    local_work_dir: document.getElementById('localWorkDir').value.trim(),
    trim_defaults:{
      segment_duration: parseFloat(document.getElementById('segDur').value)||180,
      freeze_duration: parseFloat(document.getElementById('freezeDur').value)||5,
      black_duration: parseFloat(document.getElementById('blackDur').value)||3,
      white_duration: parseFloat(document.getElementById('whiteDur').value)||3,
      low_motion_duration: parseFloat(document.getElementById('lowMotionDur').value)||5,
      low_motion_noise: parseFloat(document.getElementById('lowMotionNoise').value)||0.01,
      ffmpeg_path: document.getElementById('ffmpegPath').value.trim()||'ffmpeg',
    }
  };
  const r=await api('POST','/api/config',body);
  document.getElementById('settingsResult').innerHTML=r.ok?`<div class="msg msg-success">设置已保存</div>`:`<div class="msg msg-error">保存失败</div>`;
}

async function saveGlobalTags(){
  const tags=document.getElementById('globalTags').value.split(',').map(s=>s.trim()).filter(Boolean);
  const r=await api('POST','/api/global-tags',{tags});
  document.getElementById('globalTagsResult').innerHTML=r.ok?`<div class="msg msg-success">全局标签已保存</div>`:`<div class="msg msg-error">保存失败</div>`;
}

// ── Video Player ──

function playVideo(path){
  const m=document.getElementById('gameModal');
  m.innerHTML=`
    <div class="modal" style="max-width:800px;width:90%">
      <video controls autoplay style="width:100%;max-height:70vh;border-radius:4px;background:#000">
        <source src="/api/video/play?path=${encodeURIComponent(path)}">
      </video>
      <div style="margin-top:12px;text-align:right">
        <button class="btn" style="background:#eee" onclick="closeGameModal()">关闭</button>
      </div>
    </div>
  `;
  m.classList.add('open');
}

// Delegated click for all video-link elements
document.addEventListener('click',function(e){
  var el=e.target.closest('.video-link');
  if(el&&el.dataset.path){
    e.preventDefault();
    playVideo(el.dataset.path);
  }
});

// ── Actions ──

async function scanAndRefresh(){
  const r=await api('POST','/api/scan');
  const el=document.getElementById('scanResult');
  if(r.new&&r.new.length){
    el.innerHTML=`<div class="msg msg-success">发现 ${r.new.length} 个新视频：${r.new.map(v=>v.file_name).join('、')}</div>`;
  }else{
    el.innerHTML=`<div class="msg msg-info">没有新视频</div>`;
  }
  route();
}

async function processVideo(id){
  // Check if video has a game binding first
  const videoInfo=await api('GET','/api/raw-video/'+id);
  if(!videoInfo.game_type){
    // No game bound — ask user to choose one first
    const games=await api('GET','/api/game-types');
    const gameNames=Object.keys(games);
    if(gameNames.length===0){
      alert('请先在「游戏管理」中添加游戏类型后再剪辑');
      return;
    }
    const m=document.getElementById('gameModal');
    const gameOpts=gameNames.map(g=>`<option value="${g}">${g}</option>`).join('');
    m.innerHTML=`
      <div class="modal">
        <h2>🎮 请先绑定游戏</h2>
        <p class="text-muted" style="margin-bottom:12px">该视频未绑定游戏，剪辑后将自动继承游戏信息</p>
        <div class="field">
          <label>游戏类型</label>
          <select id="bindGameType">${gameOpts}</select>
        </div>
        <div class="field">
          <label>自定义标题（可选）</label>
          <input id="bindGameTitle" placeholder="留空则使用文件名">
        </div>
        <div class="flex" style="margin-top:16px">
          <button class="btn btn-success" onclick="bindAndProcess('${id}')">绑定并剪辑</button>
          <button class="btn" style="background:#eee" onclick="closeGameModal()">取消</button>
        </div>
      </div>
    `;
    m.classList.add('open');
    return;
  }

  _processingId = id;
  const m=document.getElementById('gameModal');
  m.innerHTML=`
    <div class="modal" style="max-width:700px">
      <h2>✂️ 正在剪辑...</h2>
      <div class="log-box" style="display:block;max-height:400px" id="processLogModal"></div>
      <div class="flex" style="margin-top:12px">
        <button class="btn" style="background:#eee" onclick="closeGameModal();_processingId=null">后台运行</button>
      </div>
    </div>
  `;
  m.classList.add('open');

  await api('POST','/api/process/'+id);
  if(_processingPoll) clearInterval(_processingPoll);
  _processingPoll = setInterval(async()=>{
    const logEl=document.getElementById('processLogModal');
    if(!logEl){clearInterval(_processingPoll);return}
    const raw=await api('GET','/api/task-log/'+id);
    logEl.textContent=raw.log||'(等待开始...)';
    logEl.scrollTop=logEl.scrollHeight;
    if(raw.status==='done'){
      clearInterval(_processingPoll);
      _processingId=null;
      logEl.textContent+='\n[✓] 处理成功！';
      setTimeout(()=>{
        closeGameModal();
        route();
      },2000);
    }else if(raw.status==='failed'){
      clearInterval(_processingPoll);
      _processingId=null;
      logEl.textContent+='\n[✗] 处理失败';
      setTimeout(()=>{
        closeGameModal();
        route();
      },2000);
    }
  },1000);
}

async function bindAndProcess(id){
  const gameType=document.getElementById('bindGameType').value;
  const title=document.getElementById('bindGameTitle').value.trim();
  if(!gameType){alert('请选择游戏类型');return}
  const r=await api('POST','/api/raw-video/'+id+'/bind',{game_type:gameType,title:title});
  if(!r.ok){alert('绑定失败：'+r.error);return}
  closeGameModal();
  processVideo(id);
}

// ── Topic Search Filter ──
function filterTopics(){
  const input = document.getElementById('segTopicSearch');
  const select = document.getElementById('segTopic');
  if(!input || !select) return;
  const q = input.value.trim().toLowerCase();
  for(const opt of select.options){
    if(!opt.value){ continue; } // skip placeholder
    const match = !q || opt.text.toLowerCase().includes(q);
    opt.style.display = match ? '' : 'none';
  }
}

// ── Zone / Topic helpers ──
let _zoneTree = null;
let _cachedCred = null;

async function getZoneTree(){
  if(_zoneTree) return _zoneTree;
  _zoneTree = await api('GET','/api/zones');
  return _zoneTree;
}

function renderZoneOptions(zones, selectedTypeId){
  let html = '<option value="">-- 选择分区 --</option>';
  for(const zone of zones){
    html += `<option value="${zone.type_id}" ${zone.type_id===selectedTypeId?'selected':''}>${zone.name}</option>`;
  }
  return html;
}

async function onZoneChange(){
  const typeId = parseInt(document.getElementById('segTypeId').value);
  const topicSelect = document.getElementById('segTopic');
  const selectedTopicId = parseInt(topicSelect.dataset.currentTopic || '0');
  topicSelect.innerHTML = '<option value="">加载中…</option>';
  topicSelect.disabled = true;

  if(!typeId){
    topicSelect.innerHTML = '<option value="">-- 请先选择分区 --</option>';
    topicSelect.disabled = true;
    return;
  }

  // Try to load topics from API (auto uses golive cookies on backend)
  try{
    const topics = await api('GET','/api/topics?type_id='+typeId);
    if(topics && topics.length && !topics.error){
      let html = '<option value="">-- 不选择话题 --</option>';
      for(const t of topics){
        const sel = t.topic_id === selectedTopicId ? 'selected' : '';
        html += `<option value="${t.topic_id}" ${sel}>${t.topic_name}</option>`;
      }
      topicSelect.innerHTML = html;
      topicSelect.disabled = false;
      // Show search input and clear previous filter
      const searchInput = document.getElementById('segTopicSearch');
      if(searchInput){
        searchInput.style.display = '';
        searchInput.value = '';
        filterTopics();
      }
      return;
    }
  }catch(e){}

  topicSelect.innerHTML = '<option value="">-- 暂无可用话题 --</option>';
  topicSelect.disabled = true;
}

// ── Edit Segment Modal ──
async function editSegment(id){
  const segs=await api('GET','/api/segments');
  const seg=segs.find(s=>s.id===id);
  if(!seg)return;
  const games=await api('GET','/api/game-types');
  const gameNames=Object.keys(games);
  const zones=await getZoneTree();
  const m=document.getElementById('gameModal');
  const gameOpts=gameNames.map(g=>`<option value="${g}" ${seg.game_type===g?'selected':''}>${g}</option>`).join('');
  const zoneOpts=renderZoneOptions(zones, seg.type_id||1008);

  // Check if game_type was inherited from raw video
  const inheritedNote = seg.game_type ? `<div class="msg msg-info" style="font-size:12px">🎮 游戏信息来自原始视频，可手动修改</div>` : '';

  m.innerHTML=`
    <div class="modal" style="max-width:560px">
      <h2>编辑发布信息</h2>
      ${inheritedNote}
      <div class="field">
        <label>游戏类型</label>
        <select id="segGameType" onchange="onGameChange()">${gameOpts}<option value="">-- 自定义 --</option></select>
      </div>
      <div class="row">
        <div class="field"><label>编号</label><input id="segNumber" type="number" value="${seg.number||''}"></div>
        <div class="field"><label>标题</label><input id="segTitle" value="${seg.title||''}" placeholder="如 绝杀" oninput="onSegTitleChange()"></div>
      </div>
      <div class="field"><label>标签（英文逗号分隔）</label><input id="segTags" value="${(seg.tags||[]).join(',')}"></div>
      <div class="field">
        <label>B站分区</label>
        <select id="segTypeId" onchange="onZoneChange()">${zoneOpts}</select>
      </div>
      <div class="field">
        <label>活动/话题</label>
        <input id="segTopicSearch" type="text" placeholder="搜索话题..." style="display:none;margin-bottom:4px;width:100%" oninput="filterTopics()">
        <select id="segTopic" data-current-topic="${seg.topic_id||0}" disabled><option value="">-- 请先选择分区 --</option></select>
      </div>
      <div class="full-name" id="fullNamePreview">${seg.full_name||''}</div>
      <div class="flex" style="margin-top:16px">
        <button class="btn btn-primary" onclick="saveSegment('${id}')">保存</button>
        <button class="btn" style="background:#eee" onclick="closeGameModal()">取消</button>
      </div>
    </div>
  `;
  m.classList.add('open');
  if(!seg.game_type&&gameNames.length) onGameChange();
  // Load topics after modal is shown
  setTimeout(()=>onZoneChange(), 100);
}

async function onGameChange(){
  const sel=document.getElementById('segGameType');
  const game=sel.value;
  if(!game)return;
  const games=await api('GET','/api/game-types');
  const info=games[game];
  if(!info)return;
  const nextNum=await api('GET','/api/next-number?game_type='+encodeURIComponent(game));
  document.getElementById('segNumber').value=nextNum;
  document.getElementById('segTags').value=(info.default_tags||[]).join(',');
  onSegTitleChange();
}

function onSegTitleChange(){
  const game=document.getElementById('segGameType').value;
  const num=document.getElementById('segNumber').value;
  const title=document.getElementById('segTitle').value;
  const preview=document.getElementById('fullNamePreview');
  const padded=num?String(num).padStart(2,'0'):'';
  if(game&&padded&&title){
    preview.textContent=game+padded+'：'+title;
  }else if(game&&padded){
    preview.textContent=game+padded+'：';
  }else{
    preview.textContent='';
  }
}

async function saveSegment(id){
  const gameType=document.getElementById('segGameType').value;
  const number=parseInt(document.getElementById('segNumber').value)||0;
  const title=document.getElementById('segTitle').value.trim();
  const tags=document.getElementById('segTags').value.split(',').map(s=>s.trim()).filter(Boolean);
  const typeId=parseInt(document.getElementById('segTypeId').value)||1008;
  const topicSelect=document.getElementById('segTopic');
  const topicId=topicSelect.value?parseInt(topicSelect.value):null;
  if(!title){alert('请输入标题');return}
  await api('POST','/api/segment/'+id,{game_type:gameType,number,title,tags,type_id:typeId,topic_id:topicId});
  closeGameModal();
  route();
}

// ── Upload Modal ──
async function showUpload(id){
  const segs=await api('GET','/api/segments');
  const seg=segs.find(s=>s.id===id);
  if(!seg)return;
  const zones=await getZoneTree();
  // Find zone name
  let zoneName = '游戏（默认）';
  const typeId = seg.type_id || 1008;
  for(const z of zones){
    if(z.type_id===typeId) { zoneName = z.name; break; }
  }
  const topicInfo = seg.topic_id ? `（话题ID: ${seg.topic_id}）` : '';
  const m=document.getElementById('gameModal');
  m.innerHTML=`
    <div class="modal">
      <h2>上传到B站</h2>
      <div class="msg msg-info">即将上传：${seg.full_name||seg.file_name}</div>
      <div class="msg msg-info" style="font-size:12px">📺 分区：${zoneName} (type_id=${typeId}) ${topicInfo}</div>
      <div class="msg msg-info" style="font-size:12px">🔑 使用 golive 已保存的 B站登录凭证</div>
      <div id="uploadResult"></div>
      <div class="flex" style="margin-top:16px">
        <button class="btn btn-success" onclick="doUpload('${id}')">开始上传</button>
        <button class="btn" style="background:#eee" onclick="closeGameModal()">取消</button>
      </div>
    </div>
  `;
  m.classList.add('open');
}

async function doUpload(id){
  const btn=document.querySelector('#gameModal .btn-success');
  btn.disabled=true;
  btn.textContent='上传中…';
  // 不传 sessdata/bili_jct，由后端自动从 golive cookies.json 读取
  const body={
    segment_id: id,
  };
  const r=await api('POST','/api/upload',body);
  const el=document.getElementById('uploadResult');
  if(r.ok){
    el.innerHTML=`<div class="msg msg-success">上传成功！BVID: ${r.bvid}</div>`;
    setTimeout(()=>{closeGameModal();route()},1500);
  }else{
    el.innerHTML=`<div class="msg msg-error">上传失败：${r.error}</div>`;
    btn.disabled=false;
    btn.textContent='开始上传';
  }
}

// ── Init ──
route();
window.addEventListener('popstate',route);
</script>
<div id="gameModal" class="modal-overlay"></div>
</body>
</html>"""


# ── API routes ──────────────────────────────────────────────────────

@app.route("/")
def index():
    return render_template_string(_HTML)


# Redirect for SPA
@app.route("/raw-videos")
@app.route("/segments")
@app.route("/published")
@app.route("/game-types")
@app.route("/settings")
def spa_fallback():
    return render_template_string(_HTML)


# ── API: Stats ──────────────────────────────────────────────────────

@app.route("/api/stats")
def api_stats():
    raws = load_raw_videos()
    segs = load_segments()
    raw_pending = sum(1 for v in raws if v["status"] == "pending")
    raw_processing = sum(1 for v in raws if v["status"] == "processing")
    seg_draft = sum(1 for s in segs if s["status"] == "draft")
    seg_ready = sum(1 for s in segs if s["status"] == "ready")
    seg_uploaded = sum(1 for s in segs if s["status"] == "uploaded")
    raw_recent = sorted(raws, key=lambda v: v.get("discovered_at", ""), reverse=True)[:5]
    seg_recent = sorted(segs, key=lambda s: s.get("created_at", ""), reverse=True)[:5]
    return jsonify({
        "raw_pending": raw_pending,
        "raw_processing": raw_processing,
        "seg_draft": seg_draft,
        "seg_ready": seg_ready,
        "seg_uploaded": seg_uploaded,
        "raw_recent": raw_recent,
        "seg_recent": seg_recent,
    })


# ── API: Scan ───────────────────────────────────────────────────────

@app.route("/api/scan", methods=["POST"])
def api_scan():
    try:
        new = scanner.scan_raw_folder()
        return jsonify({"ok": True, "new": new})
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)})


# ── API: Raw Videos ─────────────────────────────────────────────────

@app.route("/api/raw-videos")
def api_raw_videos():
    return jsonify(load_raw_videos())


@app.route("/api/raw-video/<video_id>")
def api_raw_video(video_id):
    """Get a single raw video by ID."""
    raws = load_raw_videos()
    for v in raws:
        if v["id"] == video_id:
            return jsonify(v)
    return jsonify({"ok": False, "error": "视频不存在"}), 404


@app.route("/api/raw-video/<video_id>/bind", methods=["POST"])
def api_raw_video_bind(video_id):
    """Bind a game type to a raw video."""
    data = request.get_json(force=True) or {}
    game_type = data.get("game_type", "").strip()
    title = data.get("title", "").strip()

    if not game_type:
        return jsonify({"ok": False, "error": "游戏类型不能为空"})

    updated = scanner.bind_game(video_id, game_type, title)
    if updated:
        return jsonify({"ok": True, "video": updated})
    return jsonify({"ok": False, "error": "视频不存在"}), 404


# ── API: Process ────────────────────────────────────────────────────

@app.route("/api/process/<video_id>", methods=["POST"])
def api_process(video_id):
    raws = load_raw_videos()
    raw = None
    for v in raws:
        if v["id"] == video_id:
            raw = v
            break
    if not raw:
        return jsonify({"ok": False, "error": "视频不存在"})
    if raw["status"] != "pending":
        return jsonify({"ok": False, "error": f"当前状态无法处理: {raw['status']}"})

    processor.process_raw_video_async(raw)
    return jsonify({"ok": True})


@app.route("/api/task-log/<video_id>")
def api_task_log(video_id):
    log = processor.read_log(video_id)
    status = processor.get_task_status(video_id)
    return jsonify({"log": log, "status": status})


# ── API: Segments ───────────────────────────────────────────────────

@app.route("/api/segments")
def api_segments():
    segs = load_segments()
    return jsonify(segs)


@app.route("/api/segment/<segment_id>", methods=["POST"])
def api_update_segment(segment_id):
    data = request.get_json(force=True) or {}
    game_type = data.get("game_type", "")
    title = data.get("title", "").strip()
    tags = data.get("tags", [])
    number = data.get("number")
    type_id = data.get("type_id")
    topic_id = data.get("topic_id")
    mission_id = data.get("mission_id")

    if not title:
        return jsonify({"ok": False, "error": "标题不能为空"})

    try:
        seg = processor.assign_segment_info(
            segment_id=segment_id,
            game_type=game_type,
            title=title,
            tags=tags,
            number=number,
        )
        if seg:
            # Save zone/topic info separately
            segs = load_segments()
            for s in segs:
                if s["id"] == segment_id:
                    if type_id is not None:
                        s["type_id"] = type_id
                    if topic_id is not None:
                        s["topic_id"] = topic_id
                    if mission_id is not None:
                        s["mission_id"] = mission_id
                    save_segments(segs)
                    break
            return jsonify({"ok": True, "segment": seg})
        return jsonify({"ok": False, "error": "片段不存在"})
    except ValueError as e:
        return jsonify({"ok": False, "error": str(e)})


# ── API: Next number ────────────────────────────────────────────────

@app.route("/api/next-number")
def api_next_number():
    game_type = request.args.get("game_type", "")
    n = processor.get_next_number(game_type)
    return jsonify(n)


# ── API: Published ───────────────────────────────────────────────────

@app.route("/api/published")
def api_published():
    segs = load_segments()
    published = [s for s in segs if s["status"] == "uploaded"]
    published.sort(key=lambda s: s.get("upload_result", {}).get("uploaded_at", ""), reverse=True)
    return jsonify(published)


# ── API: Upload ─────────────────────────────────────────────────────

@app.route("/api/upload", methods=["POST"])
def api_upload():
    data = request.get_json(force=True) or {}
    segment_id = data.get("segment_id", "")

    # 优先使用请求中传入的凭证，否则从 golive cookies.json 读取
    sessdata = (data.get("sessdata") or "").strip()
    bili_jct = (data.get("bili_jct") or "").strip()
    buvid3 = (data.get("buvid3") or "").strip()

    if not sessdata or not bili_jct:
        golive_cookies = _load_golive_cookies()
        sessdata = golive_cookies.get("SESSDATA", "")
        bili_jct = golive_cookies.get("bili_jct", "")
        buvid3 = golive_cookies.get("buvid3", "")

    if not sessdata or not bili_jct:
        return jsonify({"ok": False, "error": "SESSDATA 和 BILI_JCT 不能为空，请先通过 golive 登录 B站"})

    segs = load_segments()
    seg = None
    for s in segs:
        if s["id"] == segment_id:
            seg = s
            break
    if not seg:
        return jsonify({"ok": False, "error": "片段不存在"})
    if seg["status"] not in ("ready", "draft"):
        return jsonify({"ok": False, "error": f"当前状态无法上传: {seg['status']}"})

    file_path = seg["file_path"]
    if not os.path.isfile(file_path):
        return jsonify({"ok": False, "error": f"视频文件不存在: {file_path}"})

    title = seg.get("full_name") or seg.get("file_name", "untitled")
    tags = seg.get("tags", [])
    if not tags:
        return jsonify({"ok": False, "error": "至少需要一个标签，请先编辑"})

    type_id = seg.get("type_id", 1008)
    topic_id = seg.get("topic_id")
    mission_id = seg.get("mission_id")
    # 转换为传统 tid 供 bilibili_api 使用
    upload_tid = type2_to_tid(type_id)

    cred = Credential(sessdata=sessdata, bili_jct=bili_jct, buvid3=buvid3)
    seg["status"] = "uploading"
    save_segments(segs)

    try:
        result = upload_video_sync(
            cred=cred,
            file_path=file_path,
            title=title,
            desc=title,
            tid=upload_tid,
            tags=tags,
            topic_id=topic_id,
            mission_id=mission_id,
        )
        seg["status"] = "uploaded"
        seg["upload_result"] = {
            "bvid": result.get("bvid", ""),
            "aid": result.get("aid", ""),
            "uploaded_at": __import__("datetime").datetime.now().isoformat(),
        }
        save_segments(segs)
        return jsonify({"ok": True, "bvid": seg["upload_result"]["bvid"], "aid": seg["upload_result"]["aid"]})
    except Exception as e:
        seg["status"] = "ready"
        save_segments(segs)
        return jsonify({"ok": False, "error": str(e)})


# ── API: Zone / Topic ──────────────────────────────────────────────

@app.route("/api/zones")
def api_zones():
    """Return the Bilibili zone/tid tree."""
    return jsonify(get_zone_tree())


@app.route("/api/topics")
def api_topics():
    """Get available topics for a given tid.
    Uses golive saved cookies automatically.
    """
    type_id = request.args.get("type_id", type=int)
    if not type_id:
        return jsonify([])

    # Auto-load credentials from golive cookies.json
    golive_cookies = _load_golive_cookies()
    sessdata = golive_cookies.get("SESSDATA", "")
    bili_jct = golive_cookies.get("bili_jct", "")
    if not sessdata or not bili_jct:
        return jsonify({"ok": False, "error": "请先通过 golive 登录 B站"})

    try:
        cred = Credential(sessdata=sessdata, bili_jct=bili_jct)
        # 话题按父级分类查询
        if type_id >= 10000:
            parent_type_id = type_id // 10
        else:
            parent_type_id = type_id
        tid = type2_to_tid(parent_type_id)
        topics = get_available_topics_sync(tid, cred)
        return jsonify(topics)
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)})


# ── API: Game Types ─────────────────────────────────────────────────

@app.route("/api/game-types", methods=["GET", "POST", "DELETE"])
def api_game_types():
    if request.method == "GET":
        return jsonify(load_game_types())

    data = request.get_json(force=True) or {}

    if request.method == "POST":
        old_name = data.get("old_name", "")
        name = data.get("name", "").strip()
        tags = data.get("tags", [])
        last_number = int(data.get("last_number", 0))

        if not name:
            return jsonify({"ok": False, "error": "名称不能为空"})

        types = load_game_types()
        if old_name and old_name != name:
            types.pop(old_name, None)
        types[name] = {"default_tags": tags, "last_number": last_number}
        save_game_types(types)
        return jsonify({"ok": True})

    if request.method == "DELETE":
        name = data.get("name", "")
        types = load_game_types()
        types.pop(name, None)
        save_game_types(types)
        return jsonify({"ok": True})


# ── API: Config ─────────────────────────────────────────────────────

@app.route("/api/config", methods=["GET", "POST"])
def api_config():
    if request.method == "GET":
        cfg = load_config()
        return jsonify({
            "watch_dir": cfg.watch_dir,
            "output_dir": cfg.output_dir,
            "local_work_dir": cfg.local_work_dir,
            "trim_defaults": {
                "segment_duration": cfg.trim_defaults.segment_duration,
                "freeze_duration": cfg.trim_defaults.freeze_duration,
                "black_duration": cfg.trim_defaults.black_duration,
                "white_duration": cfg.trim_defaults.white_duration,
                "low_motion_duration": cfg.trim_defaults.low_motion_duration,
                "low_motion_noise": cfg.trim_defaults.low_motion_noise,
                "ffmpeg_path": cfg.trim_defaults.ffmpeg_path,
            },
        })

    data = request.get_json(force=True) or {}
    td = data.get("trim_defaults", {})
    cfg = load_config()
    cfg.watch_dir = data.get("watch_dir", cfg.watch_dir)
    cfg.output_dir = data.get("output_dir", cfg.output_dir)
    cfg.local_work_dir = data.get("local_work_dir", cfg.local_work_dir)
    cfg.trim_defaults.segment_duration = float(td.get("segment_duration", cfg.trim_defaults.segment_duration))
    cfg.trim_defaults.freeze_duration = float(td.get("freeze_duration", cfg.trim_defaults.freeze_duration))
    cfg.trim_defaults.black_duration = float(td.get("black_duration", cfg.trim_defaults.black_duration))
    cfg.trim_defaults.white_duration = float(td.get("white_duration", cfg.trim_defaults.white_duration))
    cfg.trim_defaults.low_motion_duration = float(td.get("low_motion_duration", cfg.trim_defaults.low_motion_duration))
    cfg.trim_defaults.low_motion_noise = float(td.get("low_motion_noise", cfg.trim_defaults.low_motion_noise))
    cfg.trim_defaults.ffmpeg_path = td.get("ffmpeg_path", cfg.trim_defaults.ffmpeg_path)
    save_config(cfg)
    return jsonify({"ok": True})


# ── API: Global Tags ────────────────────────────────────────────────

@app.route("/api/global-tags", methods=["GET", "POST"])
def api_global_tags():
    if request.method == "GET":
        return jsonify(load_global_tags())

    data = request.get_json(force=True) or {}
    tags = data.get("tags", [])
    save_global_tags(tags)
    return jsonify({"ok": True})


# ── API: Video Play ─────────────────────────────────────────────────

@app.route("/api/video/play")
def api_video_play():
    """Stream a video file with Range support for browser playback."""
    video_path = request.args.get("path", "")

    # Security: only serve files under /Volumes/test/
    if not video_path.startswith("/Volumes/test/"):
        return jsonify({"error": "Forbidden"}), 403

    if not os.path.isfile(video_path):
        return jsonify({"error": "File not found"}), 404

    file_size = os.path.getsize(video_path)
    range_header = request.headers.get("Range", "")

    if range_header:
        # Parse Range header: "bytes=start-end"
        byte_range = range_header.strip().split("=")[1]
        start_str, end_str = byte_range.split("-", 1)
        start = int(start_str) if start_str else 0
        end = int(end_str) if end_str else file_size - 1
        length = end - start + 1

        def _stream_range():
            with open(video_path, "rb") as f:
                f.seek(start)
                remaining = length
                while remaining > 0:
                    chunk = f.read(min(65536, remaining))
                    if not chunk:
                        break
                    remaining -= len(chunk)
                    yield chunk

        resp = Response(_stream_range(), status=206, mimetype="video/mp4")
        resp.headers["Content-Range"] = f"bytes {start}-{end}/{file_size}"
        resp.headers["Accept-Ranges"] = "bytes"
        resp.headers["Content-Length"] = str(length)
        resp.headers["Cache-Control"] = "no-cache"
        return resp

    # Full file (no Range header)
    def _stream_full():
        with open(video_path, "rb") as f:
            while True:
                chunk = f.read(65536)
                if not chunk:
                    break
                yield chunk

    resp = Response(_stream_full(), status=200, mimetype="video/mp4")
    resp.headers["Content-Length"] = str(file_size)
    resp.headers["Accept-Ranges"] = "bytes"
    resp.headers["Cache-Control"] = "no-cache"
    return resp


# ── Entry point ─────────────────────────────────────────────────────

def run(host: str = "127.0.0.1", port: int = 5001, debug: bool = True):
    print(f"VideoFlow 管理系统: http://{host}:{port}")
    app.run(host=host, port=port, debug=debug)
