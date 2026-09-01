"""Flask web UI for video management system."""

import asyncio
import json
import logging
import logging.handlers
import os
import random
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from datetime import datetime, timedelta
from pathlib import Path

from flask import Flask, Response, jsonify, render_template_string, request
from loguru import logger

from . import scanner, processor
from .config import (
    DATA_DIR,
    load_game_types, save_game_types,
    load_config, save_config,
    load_raw_videos, save_raw_videos, load_segments, save_segments,
    load_global_tags, save_global_tags,
)
from bilibili_api import Credential as BiliCredential
from ..publish.bilibili import Credential as LocalCredential, upload_video_sync, get_zone_tree, get_available_topics_v2_sync, search_topics_sync, type2_to_tid, generate_screenshots
from ..downloader import BiliDownloader, DownloadError, find_ffmpeg, parse_video_info, _remove_bilibili_watermark
from .side_data import POSTINGS_DATA

# golive Cookie 路径
_GOLIVE_COOKIE_PATH = os.path.join(os.path.dirname(__file__), "..", "..", "..", "..", "golive", "cookies.json")
_SCREENSHOTS_DIR = os.path.join(DATA_DIR, "screenshots")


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


# ── Download metadata ──────────────────────────────────────────────────

_DOWNLOADED_META_PATH = os.path.join(DATA_DIR, "downloaded_videos.json")


def _load_downloaded_videos() -> list[dict]:
    """Load downloaded video metadata."""
    if not os.path.isfile(_DOWNLOADED_META_PATH):
        return []
    with open(_DOWNLOADED_META_PATH, encoding="utf-8") as f:
        return json.load(f)


def _save_downloaded_videos(videos: list[dict]):
    """Save downloaded video metadata."""
    os.makedirs(os.path.dirname(_DOWNLOADED_META_PATH), exist_ok=True)
    with open(_DOWNLOADED_META_PATH, "w", encoding="utf-8") as f:
        json.dump(videos, f, indent=2, ensure_ascii=False)


def _add_downloaded_video(file_path: str, title: str, source_url: str, quality: str = ""):
    """Add a downloaded video to metadata."""
    videos = _load_downloaded_videos()
    # Check if already exists
    for v in videos:
        if v["file_path"] == file_path:
            return
    videos.append({
        "file_name": os.path.basename(file_path),
        "file_path": file_path,
        "size": os.path.getsize(file_path) if os.path.isfile(file_path) else 0,
        "downloaded_at": datetime.now().isoformat(),
        "source_url": source_url,
        "quality": quality,
        "title": title,
    })
    _save_downloaded_videos(videos)


# ── Download task storage ───────────────────────────────────────────

_download_tasks: dict[str, dict] = {}


def _make_credential() -> BiliCredential:
    """Create bilibili_api.Credential from golive cookies."""
    cookies = _load_golive_cookies()
    return BiliCredential(
        sessdata=cookies.get("SESSDATA", "") or None,
        bili_jct=cookies.get("bili_jct", "") or None,
        buvid3=cookies.get("buvid3", "") or None,
        buvid4=cookies.get("buvid4", "") or None,
    )


# ── Upload file logger ────────────────────────────────────────────────

_upload_logger = logging.getLogger("videoflow.upload")
_upload_logger.setLevel(logging.DEBUG)
_upload_log_handler = logging.handlers.RotatingFileHandler(
    os.path.join(DATA_DIR, "logs", "upload.log"),
    maxBytes=10 * 1024 * 1024,  # 10 MB
    backupCount=5,
    encoding="utf-8",
)
_upload_log_handler.setFormatter(
    logging.Formatter("[%(asctime)s] %(levelname)s  %(message)s", datefmt="%Y-%m-%d %H:%M:%S")
)
_upload_logger.addHandler(_upload_log_handler)
_upload_logger.propagate = False  # 不传播到 root logger


def _log_upload(msg: str, level: str = "info"):
    """Write a message to the upload file log."""
    getattr(_upload_logger, level, _upload_logger.info)(msg)


# ── Download log file (loguru) ─────────────────────────────────────────

_DOWNLOAD_LOG_PATH = os.path.join(DATA_DIR, "logs", "download.log")
logger.add(
    _DOWNLOAD_LOG_PATH,
    format="{time:HH:mm:ss} | {level:<7} | {message}",
    level="DEBUG",
    encoding="utf-8",
    rotation="10 MB",
    retention=5,
    enqueue=True,
)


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
  .dl-page-list{max-height:240px;overflow-y:auto;border:1px solid #e0e0e0;border-radius:4px}
  .dl-page-item{display:flex;align-items:center;gap:6px;padding:4px 8px;border-bottom:1px solid #f0f0f0;font-size:12px}
  .dl-page-item:last-child{border-bottom:none}
  .dl-page-item:hover{background:#f8f9fa}
  .dl-page-item input[type=checkbox]{width:14px;height:14px;accent-color:#00a1d6;flex-shrink:0}
  .dl-page-num{color:#999;min-width:24px;flex-shrink:0}
  .dl-page-label{flex:1;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
  .stats{display:grid;grid-template-columns:repeat(auto-fit,minmax(140px,1fr));gap:12px;margin-bottom:24px}
  .stat-card{background:#fff;border-radius:8px;padding:16px;box-shadow:0 1px 3px rgba(0,0,0,.08)}
  .stat-card .num{font-size:28px;font-weight:700;color:#1a1a2e}
  .stat-card .label{font-size:12px;color:#888;margin-top:2px}
  .stat-card.clickable{cursor:pointer;transition:transform .1s,box-shadow .15s;border:1px solid transparent}
  .stat-card.clickable:hover{transform:translateY(-2px);box-shadow:0 4px 12px rgba(0,0,0,.12);border-color:#00a1d6}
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
  .badge-scheduled{display:inline-block;font-size:11px;padding:2px 6px;border-radius:4px;background:#e8f4fd;color:#0066cc;white-space:nowrap;margin-top:2px}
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
  .modal-actions{position:sticky;bottom:0;z-index:2;display:flex;gap:8px;margin-top:16px;padding-top:12px;border-top:1px solid #eee;background:#fff}
  .modal h2{font-size:16px;font-weight:600;margin-bottom:16px}
  .tag-list{display:flex;flex-wrap:wrap;gap:4px;margin-top:4px}
  .tag{display:inline-block;padding:2px 8px;background:#e8f4fd;color:#005c8a;border-radius:4px;font-size:11px}
  .action-group{margin-top:16px;padding-top:12px;border-top:1px solid #eee}
  .text-muted{color:#888;font-size:12px}
  .full-name{font-size:15px;font-weight:600;color:#1a1a2e;padding:6px 10px;background:#f0f4ff;border-radius:6px;margin-top:8px}
  .combo-wrap{position:relative}
  .combo-trigger{display:flex;align-items:center;justify-content:space-between;width:100%;padding:7px 10px;font-size:13px;border:1px solid #d0d5dd;border-radius:6px;background:#fff;cursor:pointer;user-select:none;min-height:34px}
  .combo-trigger:hover{border-color:#00a1d6}
  .combo-trigger.disabled{background:#f5f5f5;cursor:not-allowed;color:#999}
  .combo-arrow{font-size:10px;color:#999;margin-left:6px;transition:transform .15s}
  .combo-dropdown{position:absolute;top:100%;left:0;right:0;z-index:100;background:#fff;border:1px solid #d0d5dd;border-radius:6px;box-shadow:0 4px 12px rgba(0,0,0,.12);margin-top:2px;max-height:250px;display:flex;flex-direction:column}
  .combo-dropdown .search{padding:8px 8px 0}
  .combo-dropdown input{width:100%;padding:6px 8px;font-size:13px;border:1px solid #d0d5dd;border-radius:4px;outline:none;font-family:inherit;box-sizing:border-box}
  .combo-dropdown input:focus{border-color:#00a1d6}
  .combo-options{overflow-y:auto;max-height:200px;padding:4px}
  .combo-option{padding:6px 10px;font-size:13px;border-radius:4px;cursor:pointer;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
  .combo-option:hover{background:#e8f4fd;color:#005c8a}
  .combo-option.selected{background:#00a1d6;color:#fff}
  .combo-option.hidden{display:none}
  .cover-grid{display:grid;grid-template-columns:repeat(4,1fr);gap:6px;padding:4px 0;max-width:100%}
  .cover-item{position:relative;box-sizing:border-box;border:2px solid transparent;border-radius:6px;cursor:pointer;overflow:hidden;transition:border-color .15s}
  .cover-item:hover{border-color:#00a1d6}
  .cover-item.selected{border-color:#00a1d6;box-shadow:0 0 0 3px #00a1d666,0 0 10px 2px rgba(0,161,214,.4);z-index:2}
  .cover-item.selected img{filter:brightness(.78) saturate(1.15)}
  .cover-item.selected::after{content:'✓';position:absolute;top:3px;right:3px;width:20px;height:20px;font-size:13px;line-height:20px;text-align:center;color:#fff;font-weight:700;background:#00a1d6;border-radius:50%;box-shadow:0 1px 4px rgba(0,0,0,.45)}
  .cover-item img{width:100%;height:68px;object-fit:cover;display:block;border-radius:4px}
  .cover-item .ts{position:absolute;bottom:2px;left:2px;font-size:10px;color:#fff;background:rgba(0,0,0,.6);padding:1px 4px;border-radius:3px;line-height:1.4}
  .cover-item.custom{height:68px;display:flex;align-items:center;justify-content:center;font-size:11px;color:#999;background:#f5f5f5;border-radius:4px}
  .lightbox{position:fixed;top:0;left:0;right:0;bottom:0;background:rgba(0,0,0,.92);display:none;align-items:center;justify-content:center;z-index:10000}
  .lightbox img{max-width:92vw;max-height:88vh;object-fit:contain;border-radius:6px;box-shadow:0 4px 30px rgba(0,0,0,.6)}
  .lightbox .lb-arrow{position:absolute;top:50%;transform:translateY(-50%);font-size:44px;color:#fff;background:rgba(255,255,255,.12);border:none;border-radius:50%;width:52px;height:52px;cursor:pointer;line-height:1;user-select:none}
  .lightbox .lb-arrow:hover{background:rgba(255,255,255,.3)}
  .lightbox .lb-prev{left:18px}
  .lightbox .lb-next{right:18px}
  .lightbox .lb-close{position:absolute;top:16px;right:22px;font-size:32px;color:#fff;background:none;border:none;cursor:pointer}
  .lightbox .lb-counter{position:absolute;bottom:18px;left:50%;transform:translateX(-50%);color:#fff;font-size:14px;background:rgba(0,0,0,.6);padding:5px 16px;border-radius:20px}
  .nav-toggle{display:none;background:none;border:none;color:#fff;font-size:22px;cursor:pointer;padding:0;line-height:1}
  @media(max-width:768px){
    .nav{flex-wrap:wrap;gap:0;padding:0 16px;height:auto;min-height:52px}
    .nav h1{flex:1;padding:14px 0}
    .nav a{width:100%;padding:12px 16px;border-radius:0;border-top:1px solid rgba(255,255,255,.06)}
    .nav a:hover{background:rgba(255,255,255,.08)}
    .nav a.active{background:rgba(255,255,255,.12)}
    .nav-links{display:none;width:100%}
    .nav-links.open{display:block}
    .nav-toggle{display:block}
    .container{padding:16px 12px}
    .page-title{font-size:18px}
    .stats{grid-template-columns:repeat(2,1fr);gap:8px}
    .stat-card{padding:12px}
    .stat-card .num{font-size:22px}
    .card{padding:14px;overflow-x:auto}
    .card h2{font-size:14px}
    table{font-size:12px}
    th,td{padding:6px 8px}
    .table-wrap{overflow-x:auto;-webkit-overflow-scrolling:touch}
    .row{flex-direction:column;gap:0}
    .modal{padding:16px}
    .cover-item img{height:52px}
    .cover-item.custom{height:52px}
    .full-name{font-size:13px;padding:4px 8px}
    .btn{font-size:12px;padding:5px 10px}
    .log-box{font-size:11px;max-height:200px}
    .combo-dropdown{position:fixed;top:auto;left:12px;right:12px;bottom:12px;max-height:60vh;border-radius:10px}
    .msg{font-size:12px;padding:8px 12px}
    .tier-row{flex-wrap:wrap;gap:4px!important;padding:10px 8px!important}
    .tier-row input[type="number"]{width:46px!important;font-size:11px!important;padding:5px 6px!important}
    .tier-row .tier-name{width:100%!important;margin-bottom:4px}
    .tier-fields-normal,.tier-fields-periodic{flex-wrap:wrap;gap:4px}
    /* Download page mobile */
    .dl-page-list{max-height:180px;font-size:11px}
    .dl-page-item{padding:3px 6px;gap:4px}
    .dl-page-item input[type=checkbox]{width:13px;height:13px}
    .dl-page-num{min-width:20px;font-size:10px}
    .dl-page-label{font-size:11px}
    /* Download input stack on mobile */
    .card table tr{display:block;margin-bottom:8px}
    .card table td{display:block;width:100%!important;padding:4px 0!important}
    .card table td:first-child{font-size:12px;color:#666}
  }
  @media(max-width:480px){
    .dl-page-list{max-height:150px}
    .dl-page-item{padding:3px 4px;gap:3px;font-size:10px}
    .dl-page-label{font-size:10px}
  }
  .loading{display:inline-block;width:16px;height:16px;border:2px solid #ccc;border-top-color:#00a1d6;border-radius:50%;animation:spin .6s linear infinite;vertical-align:middle}
  @keyframes spin{to{transform:rotate(360deg)}}
</style>
</head>
<body>

<div class="nav">
  <h1>🎬 VideoFlow</h1>
  <button class="nav-toggle" id="navToggle" onclick="toggleNav()">☰</button>
  <div class="nav-links" id="navLinks">
    <a href="/" class="active">工作台</a>
    <a href="/raw-videos">待剪辑</a>
    <a href="/segments">待发布</a>
    <a href="/published">已发布</a>
    <a href="/download">📥 下载</a>
    <a href="/downloaded">📂 已下载</a>
    <a href="/game-types">游戏管理</a>
    <a href="/settings">设置</a>
    <a href="/side-postings">📝 投稿活动</a>
    <a href="/playback">▶️ 刷播</a>
    <a href="/import-edited">📥 导入已剪辑</a>
    <a href="/earnings">💰 收益</a>
  </div>
</div>

<div class="container" id="app"></div>

<script>
const $ = id=>document.getElementById(id);
const app = document.getElementById('app');

function render(html){app.innerHTML=html;closeNav()}

function toggleNav(){document.getElementById('navLinks').classList.toggle('open')}
function closeNav(){document.getElementById('navLinks').classList.remove('open')}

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
function fmtTs(s){if(s==null)return'-';const h=Math.floor(s/3600),m=Math.floor((s%3600)/60),sec=Math.floor(s%60);return h>0?h+':'+String(m).padStart(2,'0')+':'+String(sec).padStart(2,'0'):m+':'+String(sec).padStart(2,'0')}
function fmtDate(d){if(!d)return'-';return new Date(d).toLocaleString('zh-CN')}

// ── Router ──
async function route(){
  const path=location.pathname;
  document.querySelectorAll('.nav a').forEach(a=>a.classList.toggle('active',a.getAttribute('href')===path));
  if(path==='/')return renderDashboard();
  if(path==='/raw-videos')return renderRawVideos();
  if(path==='/segments')return renderSegments();
  if(path==='/published')return renderPublished();
  if(path==='/game-types')return renderGameTypes();
  if(path==='/settings')return renderSettings();
}

// ── Dashboard ──
async function renderDashboard(){
  const [d, pa] = await Promise.all([
    api('GET','/api/stats'),
    api('GET','/api/stats/posting-activities'),
  ]);
  render(`
    <div class="page-title">工作台</div>
    <div class="stats">
      <div class="stat-card"><div class="num">${d.raw_pending}</div><div class="label">待剪辑</div></div>
      <div class="stat-card"><div class="num">${d.raw_processing}</div><div class="label">剪辑中</div></div>
      <div class="stat-card clickable" onclick="showPendingUploadDetail()" title="点击查看按游戏统计明细"><div class="num">${d.seg_ready}</div><div class="label">待上传</div></div>
      <div class="stat-card"><div class="num">${d.seg_scheduled}</div><div class="label">定时发布</div></div>
      <div class="stat-card"><div class="num">${d.seg_uploaded}</div><div class="label">已发布</div></div>
    </div>
    <div class="stats">
      <div class="stat-card"><div class="num">${pa.pending}</div><div class="label">待参加</div></div>
      <div class="stat-card"><div class="num">${pa.posted}</div><div class="label">已投稿</div></div>
      <div class="stat-card"><div class="num">${pa.no_plan}</div><div class="label">待规划</div></div>
      <div class="stat-card"><div class="num">${pa.expired}</div><div class="label">已过期</div></div>
    </div>
    <div class="card">
      <h2>快速操作</h2>
      <div class="flex">
        <button class="btn btn-primary" onclick="scanAndRefresh()">📂 扫描待剪辑</button>
        <button class="btn btn-success" onclick="location.href='/raw-videos'">✂️ 开始剪辑</button>
        <button class="btn btn-primary" onclick="location.href='/segments'">📤 去发布</button>
        <button class="btn" style="background:#e8f4fd;color:#005c8a" onclick="location.href='/side-postings'">📝 投稿活动</button>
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
async function showPendingUploadDetail(){
  const r=await api('GET','/api/stats/pending-upload');
  const rows=(r.items||[]).map(i=>`<tr><td>${i.game}</td><td style="text-align:right;font-weight:600">${i.count}</td></tr>`).join('');
  const m=document.getElementById('gameModal');
  m.innerHTML=`
    <div class="modal" style="max-width:420px">
      <h2>📤 待上传明细</h2>
      <p class="text-muted" style="margin:0 0 10px">按游戏统计（共 ${r.total} 个未定时稿件）</p>
      <table>
        <thead><tr><th>游戏</th><th style="text-align:right">数量</th></tr></thead>
        <tbody>${rows||'<tr><td colspan="2" class="text-muted">暂无</td></tr>'}</tbody>
      </table>
      <div style="margin-top:16px;text-align:right">
        <button class="btn" style="background:#eee" onclick="closeGameModal()">关闭</button>
      </div>
    </div>
  `;
  m.classList.add('open');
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
                `<button class="btn btn-primary btn-sm" onclick="showLog('${v.id}')">📋 查看日志</button> <button class="btn btn-danger btn-sm" onclick="resetProcessingVideo('${v.id}')">🔄 重置</button>`
              :v.status==='done'?
                `<span class="text-muted">已完成</span> <button class="btn btn-sm" style="background:#eee" onclick="showLog('${v.id}')">📋 日志</button> <button class="btn btn-danger btn-sm" onclick="showReclipDialog('${v.id}')">🔄 重新剪辑</button>`
              :v.status==='failed'?
                `<span class="badge badge-failed">失败</span> <button class="btn btn-sm" style="background:#eee" onclick="showLog('${v.id}')">📋 日志</button> <button class="btn btn-danger btn-sm" onclick="resetProcessingVideo('${v.id}')">🔄 重置</button>`
              :''}
              <button class="btn btn-primary btn-sm" onclick="showBindGame('${v.id}','${(v.game_type||'').replace(/'/g,"\\'")}')">🎮 绑定游戏</button>
              <button class="btn btn-danger btn-sm" onclick="deleteRawVideo('${v.id}','${(v.file_name||'').replace(/'/g,"\\'")}')">🗑️ 删除</button>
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
let _segFilterGame='';
async function renderSegments(){
  const d=await api('GET','/api/segments');
  const games=await api('GET','/api/game-types');
  window._segData=d;
  render(`
    <div class="page-title">待发布片段</div>
    <div class="card">
      <div style="margin-bottom:12px;display:flex;align-items:center;gap:8px">
        <label style="font-size:13px;color:#666">按游戏筛选：</label>
        <select id="gf" onchange="renderSegTbl()" style="padding:4px 8px;border:1px solid #ddd;border-radius:4px;font-size:13px">
          <option value="">全部游戏</option>
          ${Object.keys(games).sort().map(g=>`<option value="${g}" ${_segFilterGame===g?'selected':''}>${g}</option>`).join('')}
        </select>
        ${_segFilterGame?`<span style="font-size:12px;color:#999">已筛选：${_segFilterGame}</span>`:''}
      </div>
      <div id="stc">${segTbl(d,_segFilterGame)}</div>
    </div>
  `);
}
function segTbl(d,g){
  if(g)d=d.filter(v=>v.game_type===g);
  d=[...d].sort((a,b)=>(b.scheduled_at||"").localeCompare(a.scheduled_at||""));
  return`<table>
    <thead><tr><th>片段</th><th>来源</th><th>时长</th><th>大小</th><th>游戏</th><th>编号</th><th>标题</th><th>全名</th><th>状态</th><th>操作</th></tr></thead>
    <tbody>
      ${d.map(v=>`<tr>
        <td style="max-width:200px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap" title="${v.file_name}"><a href="javascript:void(0)" class="video-link" data-path="${v.file_path}">${v.file_name}</a></td>
        <td style="max-width:100px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap" title="${v.raw_video_name||'-'}">${v.raw_video_name||'-'}</td>
        <td>${fmtDur(v.duration)}</td>
        <td>${fmtSize(v.file_size)}</td>
        <td>${v.game_type||'-'}</td>
        <td>${v.number||'-'}</td>
        <td style="max-width:120px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap" title="${v.title||'-'}">${v.title||'-'}</td>
        <td style="max-width:160px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap" title="${v.full_name||'-'}">${v.full_name||'-'}</td>
        <td>${badge(v.status,v.status)}${v.scheduled_at?`<br><span class="badge badge-scheduled">⏰ ${fmtDate(v.scheduled_at)}</span>`:''}</td>
        <td>
          ${v.status==='draft'||v.status==='ready'?`<button class="btn btn-primary btn-sm" onclick="editSegment('${v.id}')">✏️ 编辑</button>`:''}
          ${v.status==='ready'&&!v.scheduled_at?`<button class="btn btn-success btn-sm" onclick="showUpload('${v.id}')">📤 上传</button>`:''}
          ${v.status==='ready'&&v.scheduled_at?`<span class="text-muted">⏰ 等待定时</span>`:''}
          ${v.status==='draft'?`<button class="btn btn-success btn-sm" onclick="showUpload('${v.id}')">📤 上传</button>`:''}
          ${v.status==='uploaded'?`<span class="text-muted">已发布</span>`:''}
          ${v.status==='uploading'?'上传中…':''}
        </td>
      </tr>`).join('')}
    </tbody>
  </table>
  ${d.length===0?'<div class="text-muted" style="padding:12px 0">暂无片段，请先剪辑视频</div>':''}`;
}
function renderSegTbl(){
  const g=document.getElementById('gf').value;
  _segFilterGame=g;
  document.getElementById('stc').innerHTML=segTbl(window._segData,g);
}

// ── Published ──
async function renderPublished(){
  const d=await api('GET','/api/published');
  render(`
    <div class="page-title">已发布</div>
    <div class="card">
      <table>
        <thead><tr><th>全名</th><th>文件</th><th>游戏</th><th>编号</th><th>发布时间</th><th>BVID</th><th>操作</th></tr></thead>
        <tbody>
          ${d.map(v=>`<tr>
            <td><a href="javascript:void(0)" class="video-link" data-path="${v.file_path}">${v.full_name||v.file_name}</a></td>
            <td style="max-width:160px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap" title="${v.file_name}"><a href="javascript:void(0)" class="video-link" data-path="${v.file_path}">${v.file_name}</a></td>
            <td>${v.game_type||'-'}</td>
            <td>${v.number||'-'}</td>
            <td>${v.upload_result?fmtDate(v.upload_result.uploaded_at):'-'}</td>
            <td>${v.upload_result&&v.upload_result.bvid?`<a href="https://www.bilibili.com/video/${v.upload_result.bvid}" target="_blank">${v.upload_result.bvid}</a>`:'-'}</td>
            <td><button class="btn btn-primary btn-sm" onclick="reEditPublished('${v.id}')">🔄 重新编辑</button></td>
          </tr>`).join('')}
        </tbody>
      </table>
      ${d.length===0?'<div class="text-muted" style="padding:12px 0">暂无已发布的视频</div>':''}
    </div>
  `);
}

async function reEditPublished(id){
  if(!confirm('确认重新编辑？该视频将回到待发布状态，可以修改发布信息后重新上传。')) return;
  const r=await api('POST','/api/published/'+id+'/re-edit');
  if(r.ok){
    location.href='/segments';
  }else{
    alert('操作失败：'+r.error);
  }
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
      <div class="field"><label>起始编号</label><input id="gameNumber" type="number" value="0"></div>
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

function closeGameModal(){
  const m=document.getElementById('gameModal');
  m.querySelectorAll('video').forEach(v=>v.pause());
  m.classList.remove('open');
}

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
      <div class="field"><label>B站下载目录</label><input id="downloadDir" value="${cfg.download_dir}" placeholder="~/Downloads/Bilibili"></div>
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
      <h2>发布时间配置</h2>
      <div class="field"><label>发布时间间隔 (小时)</label><input id="scheduleIntervalHours" type="number" value="${cfg.schedule_interval_hours}" min="1" max="24"></div>
      <button class="btn btn-primary" onclick="saveSettings()">保存设置</button>
      <div id="scheduleResult" class="mt-12"></div>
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
    download_dir: document.getElementById('downloadDir').value.trim(),
    schedule_interval_hours: parseInt(document.getElementById('scheduleIntervalHours').value)||3,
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
    const cfg = await api('GET','/api/config');
    const defaultDur = cfg.trim_defaults ? cfg.trim_defaults.segment_duration : 180;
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
        <div class="field">
          <label>分段时长（秒）</label>
          <input id="bindSegDur" type="number" value="${defaultDur}">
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

  // Video has game bound — show segment duration dialog
  const cfg = await api('GET','/api/config');
  const defaultDur = cfg.trim_defaults ? cfg.trim_defaults.segment_duration : 180;
  const m=document.getElementById('gameModal');
  m.innerHTML=`
    <div class="modal">
      <h2>✂️ 剪辑分段</h2>
      <p class="text-muted" style="margin-bottom:12px">设置分段参数后开始剪辑</p>
      <div class="field">
        <label>分段时长（秒）</label>
        <input id="processSegDur" type="number" value="${defaultDur}">
      </div>
      <div class="flex" style="margin-top:16px">
        <button class="btn btn-success" onclick="doProcessWithDuration('${id}')">开始剪辑</button>
        <button class="btn" style="background:#eee" onclick="closeGameModal()">取消</button>
      </div>
    </div>
  `;
  m.classList.add('open');
}

async function doProcessWithDuration(id){
  const dur = parseFloat(document.getElementById('processSegDur').value) || 180;
  // Save segment_duration to the raw video via bind API (which supports segment_duration field)
  const r = await api('POST','/api/raw-video/'+id+'/bind',{segment_duration:dur});
  if(!r.ok){
    // If no game_type passed, bind might consider it invalid — try direct save via config
    // fallback: just continue with default
  }
  closeGameModal();
  _doProcess(id);
}

async function _doProcess(id){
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
  const segDur = parseFloat(document.getElementById('bindSegDur').value) || 180;
  if(!gameType){alert('请选择游戏类型');return}
  const r=await api('POST','/api/raw-video/'+id+'/bind',{game_type:gameType,title:title,segment_duration:segDur});
  if(!r.ok){alert('绑定失败：'+r.error);return}
  closeGameModal();
  _doProcess(id);
}

// ── Reclip Dialog ──
let _reclipId = null;

async function showReclipDialog(id){
  // Get current config for default segment duration
  const cfg = await api('GET','/api/config');
  const defaultDur = cfg.trim_defaults ? cfg.trim_defaults.segment_duration : 180;
  _reclipId = id;
  const m = document.getElementById('gameModal');
  m.innerHTML = `
    <div class="modal">
      <h2>🔄 重新剪辑</h2>
      <p class="text-muted" style="margin-bottom:12px">该操作将：</p>
      <ul class="text-muted" style="margin-bottom:16px;padding-left:20px;font-size:12px;line-height:1.8">
        <li>重置视频状态为「待剪辑」</li>
        <li>删除所有已生成的片段</li>
        <li>删除处理日志</li>
        <li>删除本地缓存</li>
      </ul>
      <div class="row">
        <div class="field">
          <label>分段时长（秒）</label>
          <input id="reclipDur" type="number" value="${defaultDur}">
        </div>
        <div class="field">
          <label>视频序号（必填）</label>
          <input id="reclipNumber" type="number" placeholder="如 1" min="1">
        </div>
      </div>
      <div class="flex" style="margin-top:16px">
        <button class="btn btn-danger" onclick="doReclip()">确认重置</button>
        <button class="btn" style="background:#eee" onclick="closeGameModal()">取消</button>
      </div>
    </div>
  `;
  m.classList.add('open');
}

async function doReclip(){
  const dur = parseFloat(document.getElementById('reclipDur').value) || 180;
  const num = parseInt(document.getElementById('reclipNumber').value);
  if(!num || num < 1){
    alert('请输入有效的视频序号（大于0）');
    return;
  }
  if(!confirm('确认重新剪辑？此操作不可撤销！')) return;
  const r = await api('POST','/api/raw-video/'+_reclipId+'/reset',{
    segment_duration: dur,
    video_number: num
  });
  if(r.ok){
    closeGameModal();
    route();
  }else{
    alert('重置失败：'+r.error);
  }
}

// ── Custom Combobox ──
let _searchTimer = null;
const _selectedTopicId = {value: 0};
let _selectedTopicName = '';
let _selectedMissionId = 0;

function toggleCombo(){
  const dd = document.getElementById('segTopicDropdown');
  if(!dd) return;
  const trigger = document.getElementById('segTopicTrigger');
  if(trigger.classList.contains('disabled')) return;
  const opening = dd.style.display === 'none';
  dd.style.display = opening ? '' : 'none';
  if(opening){
    dd.querySelector('input').focus();
    dd.querySelector('input').value = '';
    searchTopics();
  }
}

async function searchTopics(q){
  const typeId = parseInt(document.getElementById('segTypeId').value);
  const keywords = (q || '').trim();
  if(!typeId && !keywords) return;
  const list = document.getElementById('segTopicOptions');
  const select = document.getElementById('segTopic');
  // show loading
  list.innerHTML = '<div class="combo-option" style="color:#999;cursor:default">搜索中…</div>';
  let topics;
  try{
    const url = '/api/topics?keywords='+encodeURIComponent(keywords)+'&type_id='+(typeId||'');
    const r = await fetch(url); // defaults to GET
    topics = await r.json();
    if(topics.error){ throw new Error(topics.error); }
  }catch(e){
    list.innerHTML = '<div class="combo-option" style="color:#999;cursor:default">加载失败</div>';
    return;
  }
  let optsHtml = '<div class="combo-option" data-value="" data-mission="" data-label="-- 不选择话题 --" onclick="selectTopic(this)">-- 不选择话题 --</div>';
  let selHtml = '<option value="">-- 不选择话题 --</option>';
  for(const t of topics){
    const sel = t.topic_id === _selectedTopicId.value;
    optsHtml += `<div class="combo-option${sel?' selected':''}" data-value="${t.topic_id}" data-mission="${t.mission_id||0}" data-label="${t.topic_name}" onclick="selectTopic(this)">${t.topic_name}</div>`;
    selHtml += `<option value="${t.topic_id}" ${sel?'selected':''}>${t.topic_name}</option>`;
  }
  list.innerHTML = optsHtml;
  select.innerHTML = selHtml;
  select.value = _selectedTopicId.value;
}

function onSearchInput(v){
  clearTimeout(_searchTimer);
  _searchTimer = setTimeout(() => searchTopics(v), 200);
}

function selectTopic(el){
  const value = el.dataset.value;
  const label = el.dataset.label || el.textContent;
  const mission = parseInt(el.dataset.mission) || 0;
  _selectedTopicId.value = parseInt(value) || 0;
  _selectedTopicName = label;
  _selectedMissionId = mission;
  const select = document.getElementById('segTopic');
  select.value = value;
  document.getElementById('segTopicText').textContent = label;
  document.getElementById('segTopicDropdown').style.display = 'none';
  document.querySelectorAll('#segTopicOptions .combo-option').forEach(o => o.classList.remove('selected'));
  el.classList.add('selected');
}

// close combo on outside click
document.addEventListener('click', function(e){
  const wrap = document.getElementById('segTopicWrap');
  if(wrap && !wrap.contains(e.target)){
    const dd = document.getElementById('segTopicDropdown');
    if(dd) dd.style.display = 'none';
  }
});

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
  const trigger = document.getElementById('segTopicTrigger');
  const text = document.getElementById('segTopicText');
  const dd = document.getElementById('segTopicDropdown');

  if(!typeId){
    text.textContent = '-- 请先选择分区 --';
    _selectedTopicId.value = 0;
    _selectedTopicName = '';
    _selectedMissionId = 0;
    trigger.classList.add('disabled');
    if(dd) dd.style.display = 'none';
    return;
  }

  const hadTopic = _selectedTopicId.value > 0 && _selectedTopicName;
  trigger.classList.remove('disabled');
  if(dd) dd.style.display = 'none';
  if(!hadTopic){
    text.textContent = '选择活动/话题';
  }
  await searchTopics('');
}

// ── Edit Segment Modal ──
async function editSegment(id){
  const [segs, cfg]=await Promise.all([api('GET','/api/segments'), api('GET','/api/config')]);
  const seg=segs.find(s=>s.id===id);
  if(!seg)return;

  // 继承上一个片段的话题和定时时间
  const sorted=[...segs].filter(s=>s.created_at).sort((a,b)=>a.created_at.localeCompare(b.created_at));
  const idx=sorted.findIndex(s=>s.id===id);
  const prev=idx>0?sorted[idx-1]:null;
  const topicId=seg.topic_id||(prev?.topic_id||0);
  const topicName=seg.topic_name||(prev?.topic_name||'');
  const missionId=seg.mission_id||(prev?.mission_id||0);
  let scheduledAt=seg.scheduled_at||'';
  if(!scheduledAt){
    const hours=cfg.schedule_interval_hours||3;
    const pad=n=>String(n).padStart(2,'0');
    const fmt=d=>`${d.getFullYear()}-${pad(d.getMonth()+1)}-${pad(d.getDate())}T${pad(d.getHours())}:${pad(d.getMinutes())}`;
    if(prev?.scheduled_at){
      const d=new Date(prev.scheduled_at);
      d.setHours(d.getHours()+hours);
      scheduledAt=d<=new Date()?fmt(new Date(Date.now()+hours*3600000)):fmt(d);
    }else{
      scheduledAt=fmt(new Date(Date.now()+hours*3600000));
    }
  }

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
      <div class="field">
        <label>视频封面（点击截图选择）</label>
        <div class="cover-grid" id="coverGrid"></div>
        <div style="margin-top:8px"><button class="btn btn-sm" style="background:#f0f0f0" onclick="loadScreenshots(_editSegmentId,_editCoverPath,true)">🔄 重新生成候选图</button></div>
      </div>
      <div class="row">
        <div class="field"><label>序号</label><input id="segNumber" type="number" value="${seg.number||''}"></div>
        <div class="field"><label>标题</label><input id="segTitle" value="${seg.title||''}" placeholder="如 绝杀" oninput="onSegTitleChange()"></div>
      </div>
      <div class="full-name" id="fullNamePreview">${seg.full_name||''}</div>
      <div class="field">
        <label>活动/话题</label>
        <div class="combo-wrap" id="segTopicWrap">
          <div class="combo-trigger disabled" id="segTopicTrigger" onclick="toggleCombo()">
            <span id="segTopicText">-- 请先选择分区 --</span>
            <span class="combo-arrow">▾</span>
          </div>
          <div class="combo-dropdown" id="segTopicDropdown" style="display:none">
            <div class="search"><input type="text" placeholder="搜索话题..." oninput="onSearchInput(this.value)" autocomplete="off"></div>
            <div class="combo-options" id="segTopicOptions"></div>
          </div>
          <select id="segTopic" style="display:none"></select>
        </div>
      </div>
      <div class="field">
        <label>B站分区</label>
        <select id="segTypeId" onchange="onZoneChange()">${zoneOpts}</select>
      </div>
      <div class="field">
        <label>投稿时间（选填，到点自动执行上传）</label>
        <input type="datetime-local" id="segScheduledAt" value="${scheduledAt}">
      </div>
      <div class="field">
        <label>游戏类型</label>
        ${inheritedNote}
        <select id="segGameType" onchange="onGameChange()">${gameOpts}<option value="">-- 自定义 --</option></select>
      </div>
      <div class="field"><label>标签（英文逗号分隔）</label><input id="segTags" value="${(seg.tags||[]).join(',')}"></div>
      <div class="modal-actions">
        <button class="btn btn-primary" onclick="saveSegment('${id}')">保存</button>
        <button class="btn" style="background:#eee" onclick="closeGameModal()">取消</button>
      </div>
    </div>
  `;
  m.classList.add('open');
  _selectedTopicId.value = topicId;
  _selectedTopicName = topicName;
  _selectedMissionId = missionId;
  _selectedCoverIndex = -1;
  _selectedCoverPath = seg.cover_path || '';
  const topicSelect = document.getElementById('segTopic');
  topicSelect.value = topicId;
  const topicText = document.getElementById('segTopicText');
  if(topicName){
    topicText.textContent = topicName;
  }
  if(!seg.game_type&&gameNames.length) onGameChange();
  setTimeout(()=>onZoneChange(), 100);

  // Load screenshots
  _editSegmentId=id;
  _editCoverPath=seg.cover_path||'';
  loadScreenshots(id, seg.cover_path);
}

let _editSegmentId='';
let _editCoverPath='';
let _selectedCoverIndex = -1;
let _selectedCoverPath = '';

async function loadScreenshots(segmentId, currentCover, force){
  const grid=document.getElementById('coverGrid');
  grid.innerHTML='<div style="color:#999">'+(force?'正在重新生成截图...':'正在生成截图...')+'</div>';
  try{
    const url=force?'/api/segment/'+segmentId+'/screenshots?force=1':'/api/segment/'+segmentId+'/screenshots';
    const res=await api('GET',url);
    if(!res.ok||!res.screenshots||res.screenshots.length===0){
      grid.innerHTML='<div style="color:#999">无法生成截图</div>';
      return;
    }
    grid.innerHTML='';
    _selectedCoverIndex = -1;
    res.screenshots.forEach((url,i)=>{
      const div=document.createElement('div');
      div.className='cover-item';
      div.dataset.index=i;
      div.dataset.url=url;
      div.dataset.localPath=res.local_paths[i];
      const img=document.createElement('img');
      img.src=url+(force?'?t='+Date.now():'');
      img.loading='lazy';
      div.appendChild(img);
      const t=document.createElement('span');
      t.className='ts';
      t.textContent=fmtTs(res.timestamps&&res.timestamps[i]?res.timestamps[i]:0);
      div.appendChild(t);
      if(currentCover && currentCover===res.local_paths[i]){
        div.classList.add('selected');
        _selectedCoverIndex=i;
        _selectedCoverPath=res.local_paths[i];
      }
      div.onclick=function(){
        document.querySelectorAll('.cover-item').forEach(el=>el.classList.remove('selected'));
        this.classList.add('selected');
        _selectedCoverIndex=parseInt(this.dataset.index);
        _selectedCoverPath=this.dataset.localPath;
      };
      div.ondblclick=function(){
        openCoverViewer(parseInt(this.dataset.index));
      };
      grid.appendChild(div);
    });
    if(currentCover && _selectedCoverIndex===-1){
      // Current cover is a custom path, show it
      const info=document.createElement('div');
      info.className='cover-item custom';
      info.textContent='当前封面（自定义路径）';
      info.title=currentCover;
      grid.prepend(info);
    }else if(!currentCover && _selectedCoverIndex===-1){
      // No cover selected, default to the first screenshot
      const first=grid.querySelector('.cover-item');
      if(first){
        first.classList.add('selected');
        _selectedCoverIndex=parseInt(first.dataset.index);
        _selectedCoverPath=first.dataset.localPath;
      }
    }
  }catch(e){
    grid.innerHTML='<div style="color:#999">截图加载失败</div>';
  }
}

// ── Cover Viewer (lightbox) ──
let _viewerIndex = -1;
let _viewerUrls = [];
let _viewerTimes = [];

function openCoverViewer(index){
  const items = [...document.querySelectorAll('#coverGrid .cover-item:not(.custom)')];
  _viewerUrls = items.map(el => el.dataset.url);
  _viewerTimes = items.map(el => (el.querySelector('.ts') ? el.querySelector('.ts').textContent : ''));
  if(!_viewerUrls.length || index < 0) return;
  _viewerIndex = index;
  _viewerRender();
  document.body.style.overflow = 'hidden';
}

function _viewerRender(){
  const idx = _viewerIndex;
  const url = _viewerUrls[idx];
  if(!url) return;
  let lb = document.getElementById('coverLightbox');
  if(!lb){
    lb = document.createElement('div');
    lb.id = 'coverLightbox';
    lb.className = 'lightbox';
    lb.onclick = function(e){ if(e.target === lb) closeCoverViewer(); };
    document.body.appendChild(lb);
  }
  lb.innerHTML = `
    <img src="${url}" alt="封面预览">
    <button class="lb-arrow lb-prev" onclick="moveCoverViewer(-1);event.stopPropagation()">‹</button>
    <button class="lb-arrow lb-next" onclick="moveCoverViewer(1);event.stopPropagation()">›</button>
    <button class="lb-close" onclick="closeCoverViewer()">✕</button>
    <div class="lb-counter">${idx + 1} / ${_viewerUrls.length} · ${_viewerTimes[idx] || ''}</div>
  `;
  lb.style.display = 'flex';
}

function moveCoverViewer(dir){
  _viewerIndex = (_viewerIndex + dir + _viewerUrls.length) % _viewerUrls.length;
  _viewerRender();
  const items = [...document.querySelectorAll('#coverGrid .cover-item:not(.custom)')];
  items.forEach(el => el.classList.remove('selected'));
  const el = items[_viewerIndex];
  if(el){
    el.classList.add('selected');
    _selectedCoverIndex = parseInt(el.dataset.index);
    _selectedCoverPath = el.dataset.localPath;
  }
}

function closeCoverViewer(){
  const lb = document.getElementById('coverLightbox');
  if(lb) lb.style.display = 'none';
  document.body.style.overflow = '';
}

document.addEventListener('keydown', function(e){
  const lb = document.getElementById('coverLightbox');
  if(!lb || lb.style.display === 'none') return;
  if(e.key === 'ArrowLeft'){ moveCoverViewer(-1); e.preventDefault(); }
  else if(e.key === 'ArrowRight'){ moveCoverViewer(1); e.preventDefault(); }
  else if(e.key === 'Escape'){ closeCoverViewer(); }
});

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
  const topicId = _selectedTopicId.value || null;
  const topicName = topicId ? _selectedTopicName : '';
  const missionId = topicId ? (_selectedMissionId || null) : null;
  const scheduledAt = document.getElementById('segScheduledAt').value || '';
  if(!title){alert('请输入标题');return}
  // Save cover path if user selected a screenshot
  const coverPath = _selectedCoverIndex >= 0 ? _selectedCoverPath : null;
  await api('POST','/api/segment/'+id,{
    game_type:gameType,number,title,tags,type_id:typeId,
    topic_id:topicId,topic_name:topicName,mission_id:missionId,cover_path:coverPath,
    scheduled_at:scheduledAt
  });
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

// ── Download Page ──
let _parsedInfo = null;
let _selectedPages = [];
let _selectedQuality = null;
let _removeWatermark = true;
let _watermarkPosition = 'bottom-right';
let _pollTimers = {};

function updateWatermarkPositionUI(){
  const sel = document.getElementById('watermarkPositionSelector');
  if(sel) sel.style.display = _removeWatermark ? '' : 'none';
}

async function renderDownload(){
  render(`
    <div class="page-title">📥 B站视频下载</div>
    <div class="card">
      <table><tbody><tr>
        <td style="width:1%;white-space:nowrap;padding-right:8px"><strong>B站链接</strong></td>
        <td style="width:100%"><input id="urlInput" type="url" style="width:100%;padding:6px 10px;border:1px solid #d0d5dd;border-radius:4px;font-size:13px" placeholder="BV号 / b23.tv/xxx / 合集链接 / 番剧链接..." onkeydown="if(event.key==='Enter')parseUrl()"></td>
        <td style="width:1%;padding-left:8px"><button class="btn btn-primary btn-sm" id="parseBtn" onclick="parseUrl()">解析</button></td>
      </tr></tbody></table>
      <div id="parseResult" class="mt-12"></div>
    </div>
    <div id="infoSection"></div>
    <div class="card">
      <h2>下载任务</h2>
      <div id="taskList"></div>
    </div>
  `);
  refreshTasks();
}

async function parseUrl(){
  const url = document.getElementById('urlInput').value.trim();
  if(!url){alert('请输入B站链接');return}
  const btn = document.getElementById('parseBtn');
  btn.disabled = true;
  btn.innerHTML = '解析中...';
  document.getElementById('parseResult').innerHTML = '';

  const r = await api('POST','/api/download/parse',{url});
  btn.disabled = false;
  btn.textContent = '解析';

  if(r.error){
    document.getElementById('parseResult').innerHTML = '<div class="msg msg-error">'+r.error+'</div>';
    return;
  }

  _parsedInfo = r;
  _selectedPages = r.pages.map(p => p.index);
  _selectedQuality = r.available_qualities.length > 0 ? r.available_qualities[0].quality : null;
  renderInfo(r);
}

function renderInfo(info){
  const section = document.getElementById('infoSection');
  if(!section) return;

  const typeLabels = {video:'视频',bangumi:'番剧',cheese:'课程',interactive:'互动视频',series:'合集'};
  const typeLabel = typeLabels[info.type] || info.type;

  let html = '<div class="card">';
  html += '<table><tbody>';
  html += '<tr><td colspan="2" style="font-size:15px;font-weight:600;padding-bottom:8px">'+info.title+'</td></tr>';
  if(info.cover){
    html += '<tr><td colspan="2" style="padding-bottom:8px"><img src="'+info.cover+'" style="max-width:160px;max-height:90px;border-radius:4px" onerror="this.style.display=\'none\'"></td></tr>';
  }
  html += '<tr><td style="color:#666;width:80px;padding:4px 0">类型</td><td style="padding:4px 0">'+typeLabel+'</td></tr>';
  if(info.bvid) html += '<tr><td style="color:#666;padding:4px 0">BV号</td><td style="padding:4px 0">'+info.bvid+'</td></tr>';
  html += '<tr><td style="color:#666;padding:4px 0">分P数</td><td style="padding:4px 0">'+info.pages.length+'</td></tr>';
  html += '</tbody></table>';

  // Quality selection
  if(info.available_qualities.length > 0){
    html += '<div style="margin-top:8px"><table><tr><td style="color:#666;width:80px;padding:4px 0;vertical-align:top">画质</td><td style="padding:4px 0">';
    for(const q of info.available_qualities){
      const checked = q.quality === _selectedQuality ? 'checked' : '';
      html += '<label style="display:inline-flex;align-items:center;gap:3px;margin-right:12px;font-size:13px;cursor:pointer">';
      html += '<input type="radio" name="quality" value="'+q.quality+'" '+checked+' onchange="_selectedQuality='+q.quality+'"> '+q.name+'</label>';
    }
    html += '</td></tr></table></div>';
  }

  // Page selection
  if(info.pages.length > 0){
    html += '<div style="margin-top:8px">';
    html += '<table><tr><td style="color:#666;width:80px;padding:4px 0;vertical-align:top">分P</td><td style="padding:4px 0">';
    html += '<label style="font-size:12px;cursor:pointer;display:inline-flex;align-items:center;gap:4px;margin-bottom:4px"><input type="checkbox" onchange="toggleAllPages(this.checked)" checked> 全选/取消全选</label>';
    html += '<div class="dl-page-list" id="pageList">';
    for(const p of info.pages){
      var label = p.title || p.part || ('P' + (p.index+1));
      html += '<div class="dl-page-item">';
      html += '<input type="checkbox" data-index="'+p.index+'" onchange="togglePage('+p.index+')" checked>';
      html += '<span class="dl-page-num">'+(p.index+1)+'.</span>';
      html += '<span class="dl-page-label">'+label+'</span>';
      html += '</div>';
    }
    html += '</div></td></tr></table></div>';
  }

  // Watermark toggle
  html += '<div style="display:flex;align-items:center;gap:12px;margin-bottom:12px;flex-wrap:wrap">';
  html += '<div style="display:flex;align-items:center;gap:8px">';
  html += '<label class="switch" style="position:relative;display:inline-block;width:40px;height:22px">';
  html += '<input type="checkbox" onchange="_removeWatermark=this.checked;updateWatermarkPositionUI()" '+(true?'checked':'')+'>';
  html += '<span class="slider" style="position:absolute;cursor:pointer;inset:0;background:#ccc;border-radius:22px;transition:.3s"></span></label>';
  html += '<span style="font-size:13px">自动去水印</span></div>';
  html += '<div style="display:flex;align-items:center;gap:8px" id="watermarkPositionSelector">';
  html += '<label style="font-size:12px;color:#666">水印位置：</label>';
  html += '<select id="watermarkPosition" style="padding:5px 8px;border:1px solid #d0d5dd;border-radius:6px;font-size:12px" onchange="_watermarkPosition=this.value">';
  html += '<option value="bottom-right">右下角</option>';
  html += '<option value="top-right">右上角</option>';
  html += '</select></div></div>';

  // Download button
  html += '<div style="margin-top:12px"><button class="btn btn-success btn-sm" id="downloadBtn" onclick="startDownload()">开始下载 ('+_selectedPages.length+'个)</button></div>';
  html += '<div id="downloadResult" class="mt-12"></div>';
  html += '</div>';
  section.innerHTML = html;
  updateWatermarkPositionUI();
}

function togglePage(index){
  const cb = document.querySelector('.dl-page-item input[data-index="'+index+'"]');
  if(cb.checked){
    if(!_selectedPages.includes(index)) _selectedPages.push(index);
  }else{
    _selectedPages = _selectedPages.filter(i => i !== index);
  }
  _selectedPages.sort((a,b)=>a-b);
  const btn = document.getElementById('downloadBtn');
  if(btn) btn.textContent = '开始下载 ('+_selectedPages.length+'个)';
}

function toggleAllPages(checked){
  document.querySelectorAll('.dl-page-item input[type=checkbox]').forEach(cb => {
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
  if(btn) btn.textContent = '开始下载 ('+_selectedPages.length+'个)';
}

async function startDownload(){
  if(!_parsedInfo || _selectedPages.length === 0){
    alert('请先选择要下载的视频');
    return;
  }

  const btn = document.getElementById('downloadBtn');
  btn.disabled = true;
  btn.innerHTML = '<span class="loading"></span> 准备中...';

  const r = await api('POST','/api/download/start',{
    url: document.getElementById('urlInput').value.trim(),
    pages: _selectedPages,
    quality: _selectedQuality,
    remove_watermark: _removeWatermark,
    watermark_position: _watermarkPosition,
  });

  btn.disabled = false;
  btn.textContent = '⬇️ 开始下载 ('+_selectedPages.length+'个)';

  if(r.error){
    document.getElementById('downloadResult').innerHTML = '<div class="msg msg-error">'+r.error+'</div>';
    return;
  }

  document.getElementById('downloadResult').innerHTML = '<div class="msg msg-success">已添加下载任务，共 '+r.task_count+' 个文件</div>';
  refreshTasks();
}

async function refreshTasks(){
  const el = document.getElementById('taskList');
  if(!el) return;

  const r = await api('GET','/api/download/tasks');
  const tasks = r.tasks || [];

  if(tasks.length === 0){
    el.innerHTML = '<div style="text-align:center;padding:40px 20px;color:#999"><div style="font-size:48px;margin-bottom:12px">📥</div><p style="font-size:13px">暂无下载任务</p><p class="text-muted">粘贴B站链接开始下载</p></div>';
    return;
  }

  let html = '<div style="display:flex;flex-direction:column;gap:8px">';
  for(const t of tasks){
    const statusClass = t.status;
    const statusLabel = {downloading:'下载中',done:'已完成',failed:'失败',cancelled:'已取消',waiting:'等待中'}[t.status] || t.status;
    const progress = t.progress || 0;

    html += '<div class="task-item" style="background:#f8f9fa;border-radius:8px;padding:12px 16px;border:1px solid #eee" id="task-'+t.id+'">';
    html += '<div style="display:flex;justify-content:space-between;align-items:flex-start;margin-bottom:6px">';
    html += '<span style="font-size:13px;font-weight:500;flex:1;overflow:hidden;text-overflow:ellipsis;white-space:nowrap" title="'+t.title+'">'+t.title+'</span>';
    html += '<span class="task-status '+statusClass+'" style="font-size:11px;padding:2px 8px;border-radius:10px;white-space:nowrap;background:'+(statusClass==='downloading'?'#cce5ff':statusClass==='done'?'#d4edda':statusClass==='failed'?'#f8d7da':'#e2e3e5')+';color:'+(statusClass==='downloading'?'#004085':statusClass==='done'?'#155724':statusClass==='failed'?'#721c24':'#383d41')+'">'+statusLabel+'</span>';
    html += '</div>';
    if(t.status === 'downloading'){
      html += '<div class="progress-bar" style="height:4px;background:#e0e0e0;border-radius:2px;overflow:hidden;margin-bottom:4px"><div class="fill" style="height:100%;background:linear-gradient(90deg,#00a1d6,#fb7299);border-radius:2px;width:'+(progress*100)+'%;transition:width .3s"></div></div>';
      html += '<div class="progress-text" style="font-size:11px;color:#888">'+(progress*100).toFixed(1)+'%</div>';
    }
    if(t.status === 'done') html += '<div class="progress-text" style="font-size:11px;color:#888">✅ 完成于 '+fmtDate(t.completed_at)+'</div>';
    if(t.status === 'failed') html += '<div class="progress-text" style="font-size:11px;color:#888">❌ '+(t.error||'下载失败')+'</div>';
    html += '<div style="margin-top:6px;display:flex;gap:6px">';
    if(t.status === 'downloading' || t.status === 'waiting') html += '<button class="btn btn-danger btn-sm" onclick="cancelTask(\''+t.id+'\')">取消</button>';
    if(t.status === 'done' && t.file_path) html += '<button class="btn btn-sm" style="background:#eee" onclick="playVideo(\''+t.file_path+'\')">▶️ 播放</button>';
    if(t.status === 'failed') html += '<button class="btn btn-primary btn-sm" onclick="retryTask(\''+t.id+'\')">🔄 重试</button>';
    html += '</div></div>';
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
  const r = await api('GET','/api/download/task/'+taskId);
  if(r.task){
    const el = document.getElementById('task-'+taskId);
    if(el){
      const t = r.task;
      const statusClass = t.status;
      const statusLabel = {downloading:'下载中',done:'已完成',failed:'失败',cancelled:'已取消',waiting:'等待中'}[t.status] || t.status;
      const progress = t.progress || 0;

      const statusEl = el.querySelector('.task-status');
      if(statusEl){
        statusEl.textContent = statusLabel;
        statusEl.style.background = statusClass==='downloading'?'#cce5ff':statusClass==='done'?'#d4edda':statusClass==='failed'?'#f8d7da':'#e2e3e5';
        statusEl.style.color = statusClass==='downloading'?'#004085':statusClass==='done'?'#155724':statusClass==='failed'?'#721c24':'#383d41';
      }

      if(t.status === 'downloading'){
        const fill = el.querySelector('.fill');
        if(fill) fill.style.width = (progress*100)+'%';
        const pt = el.querySelector('.progress-text');
        if(pt) pt.textContent = (progress*100).toFixed(1)+'%';
      }

      if(t.status === 'done' || t.status === 'failed' || t.status === 'cancelled'){
        if(_pollTimers[taskId]){
          clearTimeout(_pollTimers[taskId]);
          delete _pollTimers[taskId];
        }
        const actions = el.querySelector('div:last-child');
        if(actions && t.status === 'done' && t.file_path){
          actions.innerHTML = '<button class="btn btn-sm" style="background:#eee" onclick="playVideo(\''+t.file_path+'\')">▶️ 播放</button>';
        }else if(actions && t.status === 'failed'){
          actions.innerHTML = '<button class="btn btn-primary btn-sm" onclick="retryTask(\''+t.id+'\')">🔄 重试</button>';
        }
        if(t.status === 'done'){
          const pt = el.querySelector('.progress-text');
          if(pt) pt.textContent = '✅ 完成于 '+fmtDate(t.completed_at);
        }else if(t.status === 'failed'){
          const pt = el.querySelector('.progress-text');
          if(pt) pt.textContent = '❌ '+(t.error||'下载失败');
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
  await api('POST','/api/download/task/'+taskId+'/cancel');
  refreshTasks();
}

async function retryTask(taskId){
  await api('POST','/api/download/task/'+taskId+'/retry');
  refreshTasks();
}

// ── Downloaded Videos Page ──
async function renderDownloaded(){
  const videos = await api('GET','/api/downloaded');
  render(`
    <div class="page-title">📂 已下载视频</div>
    <div class="card">
      <table>
        <thead><tr><th>文件名</th><th>大小</th><th>下载时间</th><th>来源</th><th>操作</th></tr></thead>
        <tbody>
          ${videos.map(v=>`<tr>
            <td style="max-width:250px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap" title="${v.file_name}"><a href="javascript:void(0)" class="video-link" data-path="${v.file_path}">${v.file_name}</a></td>
            <td>${fmtSize(v.size)}</td>
            <td>${fmtDate(v.downloaded_at)}</td>
            <td style="max-width:150px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap"><a href="${v.source_url}" target="_blank" style="color:#00a1d6;text-decoration:none">${v.source_url||'-'}</a></td>
            <td>
              <button class="btn btn-primary btn-sm" onclick="playVideo('${v.file_path}')">▶️ 播放</button>
              <button class="btn btn-warning btn-sm" onclick="showWatermarkDialog('${v.file_path}',this)">去水印</button>
              <button class="btn btn-sm" style="background:#eee" onclick="showDownloadLog()">📋 日志</button>
              <button class="btn btn-danger btn-sm" onclick="deleteDownloaded('${v.file_path}')">🗑️ 删除</button>
            </td>
          </tr>`).join('')}
        </tbody>
      </table>
      ${videos.length===0?'<div class="text-muted" style="padding:12px 0">暂无已下载的视频</div>':''}
    </div>
  `);
}

async function deleteDownloaded(filePath){
  if(!confirm('确认删除此视频记录？')) return;
  const r = await api('POST','/api/downloaded/delete',{file_path: filePath, delete_file: true});
  if(r.ok) renderDownloaded();
}

// ── Watermark Dialog (Downloaded Videos) ──
let _wmBtn = null;
let _wmPath = '';
let _wmVideoW = 0;
let _wmVideoH = 0;
let _wmSel = null;
let _logTimer = null;

function showWatermarkDialog(filePath,btn){
  _stopLogPoll();
  _wmBtn = btn;
  _wmPath = filePath;
  const overlay = document.getElementById('watermarkDlg');
  if(overlay){overlay.remove()}
  const dlg = document.createElement('div');
  dlg.id = 'watermarkDlg';
  dlg.style.cssText = 'position:fixed;inset:0;background:rgba(0,0,0,.4);display:flex;align-items:center;justify-content:center;z-index:9999';
  dlg.innerHTML = `
    <div style="background:#fff;border-radius:8px;padding:20px;min-width:500px;box-shadow:0 4px 20px rgba(0,0,0,.15)">
      <h3 style="margin:0 0 12px;font-size:15px">框选水印位置</h3>
      <div style="position:relative;display:inline-block" id="wmImgWrap">
        <div style="text-align:center;padding:40px 0;color:#999" id="wmLoading">加载截图中...</div>
        <canvas id="wmCanvas" style="max-width:720px;max-height:60vh;display:none;cursor:crosshair"></canvas>
      </div>
      <div style="margin-top:8px;font-size:12px;color:#666" id="wmInfo"></div>
      <div style="margin-top:10px;display:flex;gap:12px;align-items:center;font-size:13px;flex-wrap:wrap">
        <label>开始：<input type="number" id="wmStart" value="0" min="0" style="width:70px;text-align:center"> 秒</label>
        <label>时长：<input type="number" id="wmDuration" value="0" min="0" style="width:70px;text-align:center"> 秒</label>
        <span style="color:#999;font-size:11px">（0=处理全部）</span>
      </div>
      <div style="margin-top:12px;display:flex;gap:8px;justify-content:space-between">
        <div>
          <button class="btn btn-sm" style="background:#f0f0f0" id="wmRefreshBtn">🔄 换一张</button>
        </div>
        <div style="display:flex;gap:8px">
          <button class="btn btn-sm" style="background:#f0f0f0" onclick="this.closest('#watermarkDlg').remove()">取消</button>
          <button class="btn btn-primary btn-sm" id="wmConfirmBtn" onclick="doRemoveWatermark()" disabled>开始去水印</button>
        </div>
      </div>
    </div>`;
  document.body.appendChild(dlg);
  loadWmScreenshot();
}

async function loadWmScreenshot(){
  const loading = document.getElementById('wmLoading');
  const canvas = document.getElementById('wmCanvas');
  const info = document.getElementById('wmInfo');
  const btn = document.getElementById('wmConfirmBtn');
  btn.disabled = true;
  _wmSel = null;
  loading.style.display = '';
  canvas.style.display = 'none';
  info.textContent = '加载中...';
  const r = await fetch('/api/downloaded/screenshot?path='+encodeURIComponent(_wmPath)).then(r=>r.json());
  if(r.error){ info.textContent = '截图失败：'+r.error; loading.style.display = 'none'; return; }
  _wmVideoW = r.video_width;
  _wmVideoH = r.video_height;
  const img = new Image();
  img.onload = function(){
    loading.style.display = 'none';
    canvas.style.display = 'block';
    const maxW = 720, maxH = Math.min(window.innerHeight * 0.6, 600);
    let cw = img.naturalWidth, ch = img.naturalHeight;
    if(cw > maxW){ch = ch * maxW / cw; cw = maxW}
    if(ch > maxH){cw = cw * maxH / ch; ch = maxH}
    canvas.width = cw;
    canvas.height = ch;
    const ctx = canvas.getContext('2d');
    ctx.drawImage(img, 0, 0, cw, ch);
    info.textContent = `视频分辨率: ${_wmVideoW}×${_wmVideoH} | 在截图上拖拽框选水印区域`;
    let drawing = false, sx=0, sy=0;
    function getPos(e){ const rect = canvas.getBoundingClientRect(); return {x: e.clientX - rect.left, y: e.clientY - rect.top}; }
    function redraw(){
      ctx.clearRect(0, 0, cw, ch);
      ctx.drawImage(img, 0, 0, cw, ch);
      if(!_wmSel) return;
      ctx.strokeStyle = '#ff0'; ctx.lineWidth = 2; ctx.setLineDash([5,3]);
      ctx.strokeRect(_wmSel.x, _wmSel.y, _wmSel.w, _wmSel.h);
      ctx.setLineDash([]);
      ctx.fillStyle = 'rgba(255,255,0,0.15)';
      ctx.fillRect(_wmSel.x, _wmSel.y, _wmSel.w, _wmSel.h);
      const scaleX = _wmVideoW / cw, scaleY = _wmVideoH / ch;
      const ox = Math.round(_wmSel.x * scaleX), oy = Math.round(_wmSel.y * scaleY);
      const ow = Math.round(_wmSel.w * scaleX), oh = Math.round(_wmSel.h * scaleY);
      info.textContent = `框选: ${ow}×${oh} @ (${ox}, ${oy}) | 视频: ${_wmVideoW}×${_wmVideoH}`;
      btn.disabled = false;
    }
    canvas.onmousedown = function(e){ const p = getPos(e); drawing = true; sx = p.x; sy = p.y; _wmSel = {x: sx, y: sy, w: 0, h: 0}; };
    canvas.onmousemove = function(e){ if(!drawing) return; const p = getPos(e); _wmSel = { x: Math.min(sx, p.x), y: Math.min(sy, p.y), w: Math.abs(p.x - sx), h: Math.abs(p.y - sy) }; redraw(); };
    canvas.onmouseup = function(){ drawing = false; };
    document.getElementById('wmRefreshBtn').onclick = loadWmScreenshot;
  };
  img.src = r.image;
}

async function doRemoveWatermark(){
  if(!_wmSel){ alert('请先框选水印区域'); return; }
  const canvas = document.getElementById('wmCanvas');
  const cw = canvas.width, ch = canvas.height;
  const scaleX = _wmVideoW / cw, scaleY = _wmVideoH / ch;
  const startTime = parseInt(document.getElementById('wmStart')?.value) || 0;
  const duration = parseInt(document.getElementById('wmDuration')?.value) || 0;
  const params = {
    file_path: _wmPath,
    x: Math.round(_wmSel.x * scaleX), y: Math.round(_wmSel.y * scaleY),
    w: Math.round(_wmSel.w * scaleX), h: Math.round(_wmSel.h * scaleY),
    start_time: Math.max(0, startTime), duration: Math.max(0, duration),
  };
  const dlg = document.getElementById('watermarkDlg');
  dlg.innerHTML = `
    <div style="background:#fff;border-radius:8px;padding:20px;min-width:600px;max-width:800px;box-shadow:0 4px 20px rgba(0,0,0,.15)">
      <h3 style="margin:0 0 12px;font-size:15px">⏳ 去水印中...</h3>
      <pre id="wmLogView" style="background:#1e1e1e;color:#d4d4d4;padding:12px;border-radius:4px;font-size:12px;line-height:1.5;max-height:400px;overflow:auto;white-space:pre-wrap;word-break:break-all;margin:0"></pre>
      <div style="margin-top:12px;display:flex;gap:8px;justify-content:flex-end">
        <button class="btn btn-sm" style="background:#f0f0f0" onclick="this.closest('#watermarkDlg').remove();if(_wmBtn){_wmBtn.disabled=false;_wmBtn.textContent='去水印'}">关闭</button>
      </div>
    </div>`;
  if(_wmBtn){_wmBtn.disabled=true;_wmBtn.textContent='去水印中...'}
  _pollLog();
  const r = await api('POST','/api/downloaded/watermark',params);
  if(r.ok){
    document.querySelector('#wmLogView + div')?.remove();
    document.getElementById('wmLogView')?.insertAdjacentText('beforeend','\n✅ 去水印完成！\n');
    renderDownloaded();
  }else{
    document.getElementById('wmLogView')?.insertAdjacentText('beforeend','\n❌ 去水印失败：'+r.error+'\n');
    if(_wmBtn){_wmBtn.disabled=false;_wmBtn.textContent='去水印'}
  }
  _stopLogPoll();
}

function _pollLog(){
  _stopLogPoll();
  _logTimer = setInterval(async ()=>{
    const r = await fetch('/api/log/download').then(r=>r.json());
    const view = document.getElementById('wmLogView');
    if(view && r.lines){ view.textContent = r.lines.join(''); view.scrollTop = view.scrollHeight; }
  }, 2000);
}
function _stopLogPoll(){ if(_logTimer){clearInterval(_logTimer);_logTimer=null} }

async function showDownloadLog(){
  const r = await fetch('/api/log/download').then(r=>r.json());
  const m=document.getElementById('gameModal');
  m.innerHTML='<div class="modal" style="max-width:800px;width:90%"><h3 style="margin:0 0 12px;font-size:15px">📋 下载日志</h3><pre style="background:#1e1e1e;color:#d4d4d4;padding:12px;border-radius:4px;font-size:12px;line-height:1.5;max-height:60vh;overflow:auto;white-space:pre-wrap;word-break:break-all;margin:0">'+(r.error?'加载失败：'+r.error:(r.lines?r.lines.join(''):'(空)'))+'</pre><div style="margin-top:12px;text-align:right"><button class="btn" style="background:#eee" onclick="closeGameModal()">关闭</button></div></div>';
  m.classList.add('open');
}

// ── Reset Processing Video ──
async function resetProcessingVideo(videoId){
  if(!confirm('确认重置该任务？\n当前处理进度将丢失，可重新开始剪辑。')) return;
  const r = await api('POST','/api/raw-video/'+videoId+'/reset',{});
  if(r.ok){ renderRawVideos(); }else{ alert('重置失败：'+r.error); }
}

// ── Delete Raw Video ──
async function deleteRawVideo(videoId, fileName){
  if(!confirm(`确认删除「${fileName}」及其所有分段？\n相关文件将从盘中永久删除。`)) return;
  if(!confirm(`⚠️ 再次确认：此操作不可撤销！`)) return;
  const r = await api('POST','/api/raw-video/'+videoId+'/delete');
  if(r.ok){ renderRawVideos(); }else{ alert('删除失败：'+r.error); }
}

// ── Router ──
const _origRoute = route;
route = async function(){
  const path=location.pathname;
  document.querySelectorAll('.nav a').forEach(a=>a.classList.toggle('active',a.getAttribute('href')===path));
  if(path==='/')return renderDashboard();
  if(path==='/raw-videos')return renderRawVideos();
  if(path==='/segments')return renderSegments();
  if(path==='/published')return renderPublished();
  if(path==='/download')return renderDownload();
  if(path==='/downloaded')return renderDownloaded();
  if(path==='/game-types')return renderGameTypes();
  if(path==='/settings')return renderSettings();
  if(path==='/side-postings')return renderSidePostings();
  if(path==='/playback')return renderPlayback();
  if(path==='/import-edited')return renderImportEdited();
  if(path==='/earnings')return renderEarnings();
};

// ── Side: Postings (投稿活动) ──
let _sidePostings = [];
let _publishedVideos = [];
let _publishedStats = {};
const _STATS_CACHE_KEY = 'videoflow_published_stats';
let _publishedBvids = [];  // 话题匹配到的 bvid 列表，供同步用
function _isVideoInActivity(v, activity){
  // 检查话题是否匹配
  if(!v.topic_id) return false;
  const topicIds = new Set((activity.plan||[]).filter(t=>t.topic_id).map(t=>t.topic_id));
  if(!topicIds.has(v.topic_id)) return false;
  // 检查投稿日期是否在活动区间内（用 uploaded_at）
  const pubDate = v.upload_result?.uploaded_at ? v.upload_result.uploaded_at.slice(0,10) : '';
  if(!pubDate) return false;
  const start = activity.start_time ? activity.start_time.slice(0,10) : '';
  const end = activity.deadline || '';
  if(start && pubDate < start) return false;
  if(end && pubDate > end) return false;
  return true;
}

let _sidePostingsSort = 'deadline'; // 'value' or 'deadline'
let _sidePostingsShowAll = false;
let _sidePostingsShowExpired = false;
let _sidePostingsShowPeriodic = false;
const _todayStr = (()=>{const d=new Date();return `${d.getFullYear()}-${String(d.getMonth()+1).padStart(2,'0')}-${String(d.getDate()).padStart(2,'0')}`;})();
let _statsSyncing = false;  // 同步状态锁

async function renderSidePostings(){
  const [postings, published] = await Promise.all([
    api('GET','/api/side-postings'),
    api('GET','/api/published')
  ]);
  _sidePostings = postings.activities;
  _publishedVideos = published;

  // 自动将"待参加"状态改为"已投稿"
  for(const activity of _sidePostings){
    if(activity.status !== '待参加') continue;
    if(!activity.plan || activity.plan.length === 0) continue;
    const topicIds = new Set(activity.plan.filter(t=>t.topic_id).map(t=>t.topic_id));
    if(topicIds.size === 0) continue;
    const matched = _publishedVideos.some(v => _isVideoInActivity(v, activity));
    if(matched){
      activity.status = '已投稿';
      await api('POST','/api/side-postings/status',{id:activity.id,status:'已投稿'});
    }
  }

  // 提取所有匹配到的 bvid（去重），缓存供后续同步按钮使用
  const bvids = new Set();
  for(const activity of _sidePostings){
    if(!activity.plan || activity.plan.length === 0) continue;
    // 已过期的活动不再查询播放量（今天到期的仍更新）
    if(activity.deadline < _todayStr) continue;
    const matched = _publishedVideos.filter(v => _isVideoInActivity(v, activity));
    matched.forEach(v => {
      if(v.upload_result?.bvid) bvids.add(v.upload_result.bvid);
    });
  }
  _publishedBvids = Array.from(bvids);

  // 从 localStorage 恢复缓存
  _publishedStats = {};
  try {
    const cached = localStorage.getItem(_STATS_CACHE_KEY);
    if(cached) _publishedStats = JSON.parse(cached);
  } catch(e) {}
  _renderSidePostings();
}

async function calcRemaining(){
  const segments = await api('GET','/api/segments');
  const byDdl = {};
  for(const a of _sidePostings){
    if(a.status === '不参加' || a.status === '已完成') continue;
    if(a.deadline && a.deadline < _todayStr) continue; // 过滤已过期活动（今天到期仍计入）
    if(!a.plan || a.plan.length === 0) continue;
    const dl = a.deadline || '';
    if(!byDdl[dl]) byDdl[dl] = [];
    byDdl[dl].push(a);
  }
  const dls = Object.keys(byDdl).sort();
  let totalRemain = 0;
  let html = '';
  for(const dl of dls){
    const items = byDdl[dl];
    const _now = new Date(); _now.setHours(0,0,0,0);
    const diff = dl > _todayStr ? Math.round((new Date(dl+'T00:00:00') - _now) / 86400000) : (dl === _todayStr ? 0 : -1);
    const label = diff >= 0 ? `${dl} (${diff}天后)` : `${dl} (已过期)`;
    let groupRemain = 0;
    let rows = '';
    for(const a of items){
      // 按话题分组计算，每个话题独立结算剩余量
      const groups = new Map();
      (a.plan||[]).forEach(t => {
        if(!t.topic_id) return;
        const key = t.topic_id;
        if(!groups.has(key)) groups.set(key, {topic_id: t.topic_id, tiers: []});
        groups.get(key).tiers.push(t);
      });
      let req = 0, remain = 0, schedTotal = 0;
      for(const [,g] of groups){
        let gMax = 0;
        g.tiers.forEach(t => {
          const total = (t.type === 'daily' || t.type === 'periodic')
            ? ((t.posts||0) * ((t.period_count||t.days||0)))
            : (t.posts||0);
          if(total > gMax) gMax = total;
        });
        const gPosted = _publishedVideos.filter(v => _isInTopic(v, g.topic_id, a)).length;
        const gSched = segments.filter(s => s.status==='ready' && s.scheduled_at && s.topic_id === g.topic_id).length;
        req += gMax;
        schedTotal += gSched;
        remain += Math.max(0, gMax - gPosted - gSched);
      }
      const posted = _publishedVideos.filter(v => _isVideoInActivity(v, a)).length;
      groupRemain += remain;
      const icon = a.status === '待参加' ? '🆕' : '📹';
      const schedStr = schedTotal ? ` (+${schedTotal}定时)` : '';
      rows += `<tr><td style="padding:3px 6px;font-size:12px">${icon} ${a.name}</td>
        <td style="padding:3px 6px;font-size:12px;text-align:center">${posted}/${req}${schedStr}</td>
        <td style="padding:3px 6px;font-size:12px;text-align:center;font-weight:600;color:${remain>0?'#dc3545':'#28a745'}">${remain}</td></tr>`;
    }
    totalRemain += groupRemain;
    if(rows){
      html += `<div style="margin-bottom:12px">
        <div style="font-weight:600;font-size:13px;margin-bottom:4px;color:#333">⏰ ${label}</div>
        <table style="width:100%;border-collapse:collapse">
          <thead><tr style="background:#f8f9fa"><th style="padding:4px 6px;font-size:11px;text-align:left">活动</th>
            <th style="padding:4px 6px;font-size:11px;text-align:center">已投/需</th>
            <th style="padding:4px 6px;font-size:11px;text-align:center">还需</th></tr></thead>
          <tbody>${rows}</tbody>
        </table>
        <div style="font-size:12px;font-weight:600;color:#666;margin-top:4px;text-align:right">本组还需 ${groupRemain} 稿</div>
      </div>`;
    }
  }
  const m = document.getElementById('gameModal');
  m.innerHTML = `
    <div class="modal" style="max-width:500px">
      <h2>📊 待投稿计算</h2>
      ${html || '<div class="text-muted" style="padding:12px">暂无待投稿活动</div>'}
      <div style="margin-top:12px;padding-top:10px;border-top:2px solid #333;font-size:15px;font-weight:700;text-align:center">📊 还需投稿: ${totalRemain} 篇</div>
      <div class="flex" style="margin-top:16px">
        <button class="btn" style="background:#eee" onclick="closeGameModal()">关闭</button>
      </div>
    </div>`;
  m.classList.add('open');
}

async function syncSideData(){
  const btn = document.getElementById('syncSideDataBtn');
  if(!btn) return;
  btn.disabled = true;
  btn.innerHTML = '<span class="loading"></span> 同步中...';
  try {
    const r = await api('POST','/api/side-postings/sync');
    if(r.ok){
      let msg = '✅ 同步成功！';
      if(r.summary) msg += '\n' + r.summary;
      alert(msg);
      location.reload();
    } else {
      alert('❌ 同步失败：' + (r.error || '未知错误'));
      btn.disabled = false;
      btn.innerHTML = '🔄 同步最新活动';
    }
  } catch(e) {
    alert('❌ 请求失败：' + e.message);
    btn.disabled = false;
    btn.innerHTML = '🔄 同步最新活动';
  }
}

async function syncPublishedStats(force){
  if(_statsSyncing) return;
  let bvids;
  if(force){
    // 强制同步：收集所有活动（含已过期）匹配到的 bvid
    bvids = new Set();
    for(const activity of _sidePostings){
      if(!activity.plan || activity.plan.length === 0) continue;
      const matched = _publishedVideos.filter(v => _isVideoInActivity(v, activity));
      matched.forEach(v => {
        if(v.upload_result?.bvid) bvids.add(v.upload_result.bvid);
      });
    }
    bvids = Array.from(bvids);
  } else {
    if(_publishedBvids.length === 0) return;
    bvids = _publishedBvids;
  }
  _statsSyncing = true;
  _renderSidePostings();  // 显示同步中状态
  const params = bvids.map(b => `bvid=${b}`).join('&');
  const statsResp = await api('GET', `/api/published/stats?${params}`);
  // 合并新数据，保留已过期活动的缓存播放量
  Object.assign(_publishedStats, statsResp.stats || {});
  _statsSyncing = false;
  // 缓存到 localStorage
  try { localStorage.setItem(_STATS_CACHE_KEY, JSON.stringify(_publishedStats)); } catch(e) {}
  _renderSidePostings();
}

function _renderSidePostings(){
  const showAll = _sidePostingsShowAll;
  const showExpired = _sidePostingsShowExpired;
  const showPeriodic = _sidePostingsShowPeriodic;
  let data = [..._sidePostings];
  if(!showExpired){
    data = data.filter(a => !a.deadline || a.deadline >= _todayStr);
  }
  if(!showAll){
    data = data.filter(a => a.status !== '不参加');
  }
  if(showPeriodic){
    data = data.filter(a => (a.plan||[]).some(t => t.type === 'daily' || t.type === 'periodic'));
  }
  if(_sidePostingsSort==='value'){
    data.sort((a,b)=>b.value - a.value);
  } else {
    data.sort((a,b)=>new Date(a.deadline)-new Date(b.deadline));
  }
  const btnVal = _sidePostingsSort==='value' ? 'btn-primary' : '';
  const btnDdl = _sidePostingsSort==='deadline' ? 'btn-primary' : '';
  render(`
    <div class="page-title">📝 投稿活动</div>
    <div class="mb-12 flex">
      <button class="btn ${btnDdl}" onclick="_sidePostingsSort='deadline';_renderSidePostings()">⏰ 按到期时间</button>
      <button class="btn ${btnVal}" onclick="_sidePostingsSort='value';_renderSidePostings()">💰 按性价比</button>
      <button class="btn ${_statsSyncing?'':'btn-primary'}" onclick="syncPublishedStats()" style="margin-left:12px" ${_statsSyncing?'disabled':''}>${_statsSyncing?'🔄 同步中...':'🔄 同步播放量'}</button>
      <button class="btn" onclick="syncPublishedStats(true)" style="margin-left:6px">📊 强制同步</button>
      <button class="btn btn-primary" id="syncSideDataBtn" onclick="syncSideData()" style="margin-left:6px">🔄 同步最新活动</button>
      <button class="btn" onclick="calcRemaining()" style="margin-left:6px">📊 待投稿计算</button>
      <label style="display:flex;align-items:center;gap:4px;margin-left:12px;font-size:13px;cursor:pointer">
        <input type="checkbox" onchange="_sidePostingsShowAll=this.checked;_renderSidePostings()" ${showAll?'checked':''}> 显示全部
      </label>
      <label style="display:flex;align-items:center;gap:4px;margin-left:6px;font-size:13px;cursor:pointer">
        <input type="checkbox" onchange="_sidePostingsShowExpired=this.checked;_renderSidePostings()" ${showExpired?'checked':''}> 显示已过期
      </label>
      <label style="display:flex;align-items:center;gap:4px;margin-left:6px;font-size:13px;cursor:pointer">
        <input type="checkbox" onchange="_sidePostingsShowPeriodic=this.checked;_renderSidePostings()" ${showPeriodic?'checked':''}> 只看有周期活动
      </label>
    </div>
    <div class="card">
      <div class="table-wrap"><table>
        <thead><tr><th>活动名称</th><th>💰 性价比</th><th>⏰ 到期时间</th><th>状态</th><th>规划</th></tr></thead>
        <tbody>
          ${data.map(a=>{
            const _now = new Date(); _now.setHours(0,0,0,0);
            const diff = a.deadline > _todayStr
              ? Math.round((new Date(a.deadline+'T00:00:00') - _now) / 86400000)
              : a.deadline === _todayStr ? 0 : -1;
            let ddlStyle = '';
            if(diff >= 0 && diff < 3) ddlStyle = 'color:#dc3545;font-weight:600';
            else if(diff >= 0 && diff < 7) ddlStyle = 'color:#e67e22;font-weight:600';
            const statusOpts = ['不参加','待参加','已投稿','已完成'].map(s=>
              `<option value="${s}" ${s===a.status?'selected':''}>${s}</option>`
            ).join('');
            return `<tr>
              <td><a href="${a.url}" target="_blank" style="color:#00a1d6;text-decoration:none">${a.name}</a></td>
              <td style="font-weight:600">¥${a.value.toLocaleString()}</td>
              <td style="${ddlStyle}">${a.deadline}${diff>=0?` (${diff}天后)`:' (已过期)'}</td>
              <td><select onchange="updateSidePostingStatus('${a.id}',this.value)" style="padding:4px 8px;border-radius:4px;border:1px solid #d0d5dd;font-size:12px">${statusOpts}</select></td>
              <td>
                ${a.plan && a.plan.length>0?renderPlanBlock(a.plan, a):''}
                <button class="btn btn-primary btn-sm" onclick="showSidePostingPlan('${a.id}')" style="margin-top:${a.plan && a.plan.length>0?'4':'0'}px">📋 规划</button>
                <button class="btn btn-sm" style="background:#e8f4fd;color:#005c8a;margin-top:${a.plan && a.plan.length>0?'4':'0'}px" onclick="showPlaybackDialog('${a.id}')">▶️ 刷播</button>
              </td>
            </tr>`;
          }).join('')}
        </tbody>
      </table></div>
      ${data.length===0?'<div class="text-muted" style="padding:12px 0">暂无匹配活动，勾选「显示全部」或「显示已过期」查看</div>':''}
    </div>
  `);
}

async function updateSidePostingStatus(id, status){
  await api('POST','/api/side-postings/status',{id,status});
  const item = _sidePostings.find(a=>a.id===id);
  if(item) item.status = status;
}

function renderPlanBlock(plan, activity){
  if(!plan || plan.length===0) return '';
  // 按话题分组，每个话题显示：要求档位 + 进度 + 投稿记录
  const groups = new Map();
  plan.forEach(t => {
    const key = t.topic_id || '';
    if(!groups.has(key)) groups.set(key, {topic_id: t.topic_id, topic_name: t.topic_name || '', tiers: []});
    groups.get(key).tiers.push(t);
  });
  let html = '';
  for(const [, g] of groups){
    const topicName = g.topic_name || '未指定话题';
    const matchedVideos = g.topic_id
      ? _publishedVideos.filter(v => _isInTopic(v, g.topic_id, activity))
      : [];
    const postedCount = matchedVideos.length;
    const totalViews = matchedVideos.reduce((sum, v) => {
      const bvid = v.upload_result?.bvid;
      return sum + (_publishedStats[bvid]?.view || 0);
    }, 0);

    const lines = g.tiers.map(t => {
      const isPeriodic = t.type === 'daily' || t.type === 'periodic';
      const required = isPeriodic ? (t.posts || 0) * (t.period_count || t.days || 0) : (t.posts || 0);
      const requiredViews = t.views || 0;
      const postsMet = required <= 0 || postedCount >= required;
      const viewsMet = requiredViews <= 0 || totalViews >= requiredViews;
      const isComplete = postsMet && viewsMet;

      if(isPeriodic){
        const unit = t.period_unit || 'day';
        const unitLabels = {day:'天',week:'周',biweek:'双周',month:'月'};
        const unitLabel = unitLabels[unit] || '天';
        const count = t.period_count || t.days || 0;
        const bg = isComplete ? '#d4edda' : '#f8f9fa';
        const color = isComplete ? '#155724' : '#666';
        let desc = `${isComplete?'✅':'⬜'} ${t.name||'档位'} / ${count}${unitLabel}×${t.posts||0}稿/${unitLabel}`;
        if(required) desc += ` (共${required}稿)`;
        if(t.reward) desc += ` / ¥${(t.reward||0).toLocaleString()}`;
        if(t.remark) desc += ` <span style="color:#999;font-style:italic">(${t.remark})</span>`;
        return `<div style="padding:3px 6px;border-radius:4px;background:${bg};color:${color};margin:1px 0">${desc}</div>`;
      }
      let desc = `${isComplete?'✅':'⬜'} ${t.name||'档位'} / ${t.posts||0}稿`;
      if(t.views) desc += ` / ${t.views.toLocaleString()}播放`;
      if(t.reward) desc += ` / ¥${(t.reward||0).toLocaleString()}`;
      if(t.remark) desc += ` <span style="color:#999;font-style:italic">(${t.remark})</span>`;
      const bg = isComplete ? '#d4edda' : '#f8f9fa';
      const color = isComplete ? '#155724' : '#666';
      return `<div style="padding:3px 6px;border-radius:4px;background:${bg};color:${color};margin:1px 0">${desc}</div>`;
    }).join('');

    html += `<div style="font-size:11px;margin-bottom:8px;line-height:1.8">`;
    html += `<div style="font-size:11px;color:#005c8a;margin:4px 0 4px;font-weight:600">📌 话题: ${topicName}</div>`;
    html += lines;

    if(g.topic_id){
      let maxPosts = 0;
      let hasPeriodic = false;
      g.tiers.forEach(t => {
        const isPeriodic = t.type === 'daily' || t.type === 'periodic';
        const total = isPeriodic ? (t.posts || 0) * (t.period_count || t.days || 0) : (t.posts || 0);
        if(total > maxPosts) maxPosts = total;
        if(isPeriodic) hasPeriodic = true;
      });
      const pct = maxPosts > 0 ? Math.min(postedCount / maxPosts * 100, 100) : 0;
      const barColor = pct >= 100 ? '#28a745' : pct >= 50 ? '#e67e22' : '#dc3545';

      if(maxPosts > 0) {
        html += `<div style="display:flex;align-items:center;gap:8px;margin:6px 0">
        <span style="font-size:11px;color:#666;white-space:nowrap">📊 ${postedCount}/${maxPosts}</span>
        <div style="flex:1;height:6px;background:#eee;border-radius:3px;overflow:hidden">
          <div style="height:100%;width:${pct}%;background:${barColor};border-radius:3px;transition:width .3s"></div>
        </div>
        <span style="font-size:11px;font-weight:600;color:${barColor}">${Math.round(pct)}%</span>
      </div>`;
      }

      if(hasPeriodic && activity.start_time && activity.deadline && maxPosts > 0) {
        const s = new Date(activity.start_time.slice(0,10));
        const e = new Date(activity.deadline.slice(0,10));
        const D = 86400000;
        const unitLabels = {day:'天',week:'周',biweek:'双周',month:'月'};
        g.tiers.forEach(t => {
          if(t.type !== 'daily' && t.type !== 'periodic') return;
          const unit = t.period_unit || 'day';
          if(unit === 'day') return; // 天粒度太细，不展示逐日卡片
          const ul = unitLabels[unit] || '天';
          const cnt = t.period_count || t.days || 0;
          const ppp = t.posts || 0;
          if(cnt <= 0 || ppp <= 0) return;

          const ranges = [];
          const endRef = new Date(e.getTime() + D);

          if(unit === 'month') {
            for(let i = 0; i < cnt; i++) {
              const pE = new Date(e.getFullYear(), e.getMonth() + 1 - i, 1);
              ranges.push({pS: new Date(pE.getFullYear(), pE.getMonth() - 1, 1), pE});
            }
            ranges.reverse();
          } else {
            const stepDays = unit === 'week' ? 7 : unit === 'biweek' ? 14 : 1;
            for(let i = 0; i < cnt; i++) {
              const pE = new Date(endRef.getTime() - stepDays * D * (cnt - 1 - i));
              ranges.push({pS: new Date(pE.getTime() - stepDays * D), pE});
            }
          }

          // clamp to activity start
          ranges.forEach(r => { if(r.pS < s) r.pS = s; });

          html += `<div style="margin:6px 0 4px;font-size:11px;font-weight:600;color:#555">📌 ${t.name||'档位'} ${cnt}${ul}×${ppp}稿/${ul}</div>`;
          html += `<div style="display:flex;gap:4px;flex-wrap:wrap">`;
          ranges.forEach((r, i) => {
            const pp = matchedVideos.filter(v => {
              const pd = v.upload_result?.uploaded_at ? new Date(v.upload_result.uploaded_at.slice(0,10)) : null;
              return pd && pd >= r.pS && pd < r.pE;
            });
            const n = pp.length;
            const met = n >= ppp;
            const bg = met ? '#d4edda' : n > 0 ? '#fff3cd' : '#f8f9fa';
            const bc = met ? '#28a745' : n > 0 ? '#ffc107' : '#dee2e6';
            html += `<div style="flex:1;min-width:70px;padding:6px 4px;background:${bg};border:1px solid ${bc};border-radius:6px;text-align:center;font-size:10px">
            <div style="font-weight:600;color:#555;margin-bottom:2px">第${i+1}${ul}</div>
            <div style="font-size:13px;font-weight:700;color:${met?'#28a745':n>0?'#e67e22':'#999'}">${n}/${ppp}</div>
            <div style="font-size:9px;color:#888">${met?'✅':'⬜'}</div>
          </div>`;
          });
          html += `</div>`;
        });
      }

      if(matchedVideos.length > 0) {
        html += `<div style="margin-top:6px;max-height:80px;overflow-y:auto;font-size:11px;line-height:1.6;background:#f8f9fa;border-radius:6px;padding:4px 6px">`;
        for(const v of matchedVideos) {
          const bvid = v.upload_result?.bvid;
          const bvidLink = bvid ? `<a href="https://www.bilibili.com/video/${bvid}" target="_blank" style="color:#00a1d6">${bvid}</a>` : '-';
          const date = v.upload_result?.uploaded_at ? new Date(v.upload_result.uploaded_at).toLocaleDateString('zh-CN') : '-';
          const viewCount = bvid && _publishedStats[bvid]?.view;
          let viewText = '';
          if(viewCount != null){
            viewText = viewCount >= 1000
              ? `${(viewCount/1000).toFixed(1)}K播放`
              : `${viewCount}播放`;
            viewText = `<span style="color:#e67e22;flex-shrink:0;font-weight:500">${viewText}</span>`;
          } else if(_publishedStats[bvid] === null) {
            viewText = `<span style="color:#e74c3c;flex-shrink:0">查询失败</span>`;
          } else if(bvid && _statsSyncing) {
            viewText = `<span style="color:#999;flex-shrink:0">同步中...</span>`;
          }
          html += `<div style="display:flex;gap:6px;align-items:center;padding:2px 0">`;
          html += `<span style="flex:1;overflow:hidden;text-overflow:ellipsis;white-space:nowrap" title="${v.full_name||v.file_name}">${v.full_name||v.file_name}</span>`;
          html += `<span style="color:#999;flex-shrink:0">${date}</span>`;
          html += viewText;
          html += `<span style="flex-shrink:0">${bvidLink}</span>`;
          html += `</div>`;
        }
        html += `</div>`;
      }
    }
    html += `</div>`;
  }
  return html;
}

// 判断视频是否属于指定话题且在该活动区间内
function _isInTopic(v, topic_id, activity){
  if(!v.topic_id || !topic_id) return false;
  if(v.topic_id !== topic_id) return false;
  const pubDate = v.upload_result?.uploaded_at ? v.upload_result.uploaded_at.slice(0,10) : '';
  if(!pubDate) return false;
  const start = activity.start_time ? activity.start_time.slice(0,10) : '';
  const end = activity.deadline || '';
  if(start && pubDate < start) return false;
  if(end && pubDate > end) return false;
  return true;
}

// ── Side Postings: Planning Modal ──
let _planningActivity = null;

function showSidePostingPlan(id){
  const a = _sidePostings.find(x=>x.id===id);
  if(!a) return;
  _planningActivity = a;
  const plan = a.plan || [];
  const m = document.getElementById('gameModal');
  m.innerHTML = `
    <div class="modal" style="max-width:680px">
      <h2>📋 投稿规划</h2>
      <div class="msg msg-info" style="font-size:13px">${a.name}</div>
      <div class="msg" style="font-size:12px;margin-bottom:8px">先「添加话题」，再在每个话题下「添加档位」。一个活动可关联多个话题。</div>
      <div id="planTopicGroups">
      </div>
      <div style="margin-bottom:12px">
        <button class="btn btn-sm" style="background:#e8f4fd;color:#005c8a" onclick="addPlanTopicGroup(null)">+ 添加话题</button>
      </div>
      <div class="msg msg-info" style="font-size:13px;text-align:center" id="totalSummary">暂无档位</div>
      <div class="flex" style="margin-top:16px">
        <button class="btn btn-primary" onclick="saveSidePostingPlan()">💾 保存规划</button>
        <button class="btn" style="background:#eee" onclick="closeGameModal()">关闭</button>
      </div>
    </div>
  `;
  m.classList.add('open');
  // 按话题分组恢复已保存的规划，再展开成「话题组 + 档位」结构
  const groups = new Map();
  plan.forEach(t => {
    const key = t.topic_id || '';
    if(!groups.has(key)) groups.set(key, {topic_id: t.topic_id, topic_name: t.topic_name || '', tiers: []});
    groups.get(key).tiers.push(t);
  });
  if(groups.size === 0){
    const g = addPlanTopicGroup(null);
    addTierRowTo(g, null);
  } else {
    for(const [, grp] of groups){
      const g = addPlanTopicGroup({topic_id: grp.topic_id, topic_name: grp.topic_name});
      if(grp.tiers.length === 0) addTierRowTo(g, null);
      grp.tiers.forEach(t => addTierRowTo(g, t));
    }
  }
  updateTotalSummary();
}

function addPlanTopicGroup(data){
  const container = document.getElementById('planTopicGroups');
  const group = document.createElement('div');
  group.className = 'plan-topic-group';
  group.style.cssText = 'margin:8px 0;padding:8px;background:#f8f9fa;border-radius:6px;border:1px solid #e3e8ef';
  group.innerHTML = `
    <div style="display:flex;gap:6px;align-items:center;margin-bottom:6px;flex-wrap:wrap">
      <span style="font-size:12px;color:#666;flex-shrink:0">话题</span>
      <div class="combo-wrap plan-topic" data-id="${data&&data.topic_id?data.topic_id:''}" data-name="${data&&data.topic_name?data.topic_name:''}" style="flex:1;min-width:170px">
        <div class="combo-trigger" onclick="togglePlanTopic(this)">
          <span class="combo-topic-text">${data&&data.topic_name?data.topic_name:'-- 选择话题 --'}</span>
          <span class="combo-arrow">▾</span>
        </div>
        <div class="combo-dropdown" style="display:none">
          <div class="search"><input type="text" placeholder="搜索话题..." oninput="onPlanTopicSearch(this)" autocomplete="off"></div>
          <div class="combo-options"></div>
        </div>
      </div>
      <button class="btn btn-sm btn-danger" onclick="removePlanTopicGroup(this)" style="padding:4px 8px">✕ 移除话题</button>
    </div>
    <div class="plan-group-tiers"></div>
    <div style="margin-top:6px">
      <button class="btn btn-sm" style="background:#e8f4fd;color:#005c8a" onclick="addTierRow(this)">+ 添加档位</button>
    </div>`;
  container.appendChild(group);
  return group;
}

function removePlanTopicGroup(btn){
  const groups = document.querySelectorAll('#planTopicGroups .plan-topic-group');
  if(groups.length <= 1) return;
  btn.closest('.plan-topic-group').remove();
  updateTotalSummary();
}

function addTierRow(btn){
  const groupEl = btn.closest('.plan-topic-group');
  addTierRowTo(groupEl, null);
}

function addTierRowTo(groupEl, data){
  const container = groupEl.querySelector('.plan-group-tiers');
  const row = document.createElement('div');
  row.className = 'tier-row';
  const isPeriodic = data && (data.type === 'daily' || data.type === 'periodic');
  row.style.cssText = 'display:flex;gap:6px;align-items:center;margin-bottom:8px;padding:8px;background:#fff;border:1px solid #e3e8ef;border-radius:6px;flex-wrap:wrap';
  const unit = data && data.period_unit ? data.period_unit : 'day';
  const unitLabels = {day:'天',week:'周',biweek:'双周',month:'月'};
  const unitOpts = ['day','week','biweek','month'].map(u =>
    `<option value="${u}" ${unit===u?'selected':''}>${unitLabels[u]}</option>`
  ).join('');
  row.innerHTML = `
    <input class="tier-name" style="width:80px;padding:6px 8px;border:1px solid #d0d5dd;border-radius:4px;font-size:12px" placeholder="档位名称" value="${data&&data.name?data.name:''}">
    <select class="tier-type" onchange="onTierTypeChange(this)" style="padding:6px 8px;border:1px solid #d0d5dd;border-radius:4px;font-size:12px;background:#fff">
      <option value="normal" ${isPeriodic?'':'selected'}>📄 投稿</option>
      <option value="periodic" ${isPeriodic?'selected':''}>📅 周期投稿</option>
    </select>
    <span class="tier-fields-normal" style="display:${isPeriodic?'none':'flex'};gap:6px;align-items:center">
      <input class="tier-posts" type="number" min="0" style="width:52px;padding:6px 8px;border:1px solid #d0d5dd;border-radius:4px;font-size:12px" placeholder="稿数" oninput="updateTotalSummary()" value="${data&&!isPeriodic?data.posts||'':''}">
      <span style="font-size:11px;color:#888">稿</span>
      <input class="tier-views" type="number" min="0" style="width:60px;padding:6px 8px;border:1px solid #d0d5dd;border-radius:4px;font-size:12px" placeholder="播放" oninput="updateTotalSummary()" value="${data&&!isPeriodic?data.views||'':''}">
      <span style="font-size:11px;color:#888">播放</span>
    </span>
    <span class="tier-fields-periodic" style="display:${isPeriodic?'flex':'none'};gap:6px;align-items:center">
      <input class="tier-period-count" type="number" min="0" style="width:52px;padding:6px 8px;border:1px solid #d0d5dd;border-radius:4px;font-size:12px" placeholder="周期数" oninput="updateTotalSummary()" value="${isPeriodic?data.days||data.period_count||'':''}">
      <span style="font-size:11px;color:#888">个</span>
      <select class="tier-period-unit" onchange="updateTotalSummary()" style="padding:6px 8px;border:1px solid #d0d5dd;border-radius:4px;font-size:12px;background:#fff">${unitOpts}</select>
      <input class="tier-posts" type="number" min="0" style="width:52px;padding:6px 8px;border:1px solid #d0d5dd;border-radius:4px;font-size:12px" placeholder="稿数" oninput="updateTotalSummary()" value="${isPeriodic?data.posts||'':''}">
      <span style="font-size:11px;color:#888">稿/周期</span>
    </span>
    <input class="tier-reward" type="number" min="0" style="width:70px;padding:6px 8px;border:1px solid #d0d5dd;border-radius:4px;font-size:12px" placeholder="瓜分金额" oninput="updateTotalSummary()" value="${data&&data.reward?data.reward:''}">
    <span style="font-size:11px;color:#888">¥</span>
    <input class="tier-remark" style="width:120px;padding:6px 8px;border:1px solid #d0d5dd;border-radius:4px;font-size:12px" placeholder="备注" value="${data&&data.remark?data.remark:''}">
    <button class="btn btn-sm btn-danger" onclick="removeTierRow(this)" style="padding:4px 8px">✕</button>
  `;
  container.appendChild(row);
  updateTotalSummary();
}

function removeTierRow(btn){
  const groupEl = btn.closest('.plan-topic-group');
  if(!groupEl) return;
  const rows = groupEl.querySelectorAll('.tier-row');
  if(rows.length <= 1) return;
  btn.closest('.tier-row').remove();
  updateTotalSummary();
}

function onTierTypeChange(sel){
  const row = sel.closest('.tier-row');
  const isPeriodic = sel.value === 'periodic';
  row.querySelector('.tier-fields-normal').style.display = isPeriodic ? 'none' : 'flex';
  row.querySelector('.tier-fields-periodic').style.display = isPeriodic ? 'flex' : 'none';
  updateTotalSummary();
}

function updateTotalSummary(){
  const rows = document.querySelectorAll('.tier-row');
  let normalPosts = 0, normalViews = 0, normalReward = 0;
  let periodicCount = 0, periodicPosts = 0, periodicReward = 0;
  let periodicUnit = 'day';
  const unitLabels = {day:'天',week:'周',biweek:'双周',month:'月'};
  rows.forEach(r => {
    const type = r.querySelector('.tier-type').value;
    const reward = parseInt(r.querySelector('.tier-reward').value) || 0;
    if(type === 'periodic'){
      const count = parseInt(r.querySelector('.tier-period-count').value) || 0;
      const posts = parseInt(r.querySelector('.tier-fields-periodic .tier-posts').value) || 0;
      const unit = r.querySelector('.tier-period-unit').value;
      periodicCount = Math.max(periodicCount, count);
      periodicPosts = Math.max(periodicPosts, posts);
      periodicReward += reward;
      periodicUnit = unit;
    } else {
      const posts = parseInt(r.querySelector('.tier-fields-normal .tier-posts').value) || 0;
      const views = parseInt(r.querySelector('.tier-views').value) || 0;
      normalPosts = Math.max(normalPosts, posts);
      normalViews = Math.max(normalViews, views);
      normalReward += reward;
    }
  });
  const parts = [];
  if(normalPosts || normalViews || normalReward){
    parts.push(`📄 ${normalPosts}稿 / ${normalViews}播放 / ¥${normalReward.toLocaleString()}`);
  }
  if(periodicCount || periodicPosts || periodicReward){
    const unitLabel = unitLabels[periodicUnit] || '天';
    const total = periodicCount * periodicPosts;
    parts.push(`📅 ${periodicCount}${unitLabel}×${periodicPosts}稿/${unitLabel}${total?` (共${total}稿)`:''} / ¥${periodicReward.toLocaleString()}`);
  }
  document.getElementById('totalSummary').innerHTML = parts.join('<br>') || '暂无档位';
}

// ── Plan Topic Selector: 每个话题组一个选择器（多话题） ──

function togglePlanTopic(el){
  const wrap = el.closest('.combo-wrap');
  const dd = wrap.querySelector('.combo-dropdown');
  const opening = dd.style.display === 'none';
  const all = document.querySelectorAll('#planTopicGroups .combo-dropdown');
  all.forEach(d => { if(d !== dd) d.style.display = 'none'; });
  dd.style.display = opening ? '' : 'none';
  if(opening){
    const input = dd.querySelector('input');
    input.value = '';
    input.focus();
    searchPlanTopic(input);
  }
}

async function searchPlanTopic(input){
  const keywords = (input.value || '').trim();
  const wrap = input.closest('.combo-wrap');
  const list = wrap.querySelector('.combo-options');
  if(!keywords){
    list.innerHTML = '<div class="combo-option" style="color:#999;cursor:default">请输入关键词搜索</div>';
    return;
  }
  list.innerHTML = '<div class="combo-option" style="color:#999;cursor:default">搜索中…</div>';
  let topics;
  try{
    const url = '/api/topics?keywords='+encodeURIComponent(keywords);
    const r = await fetch(url);
    topics = await r.json();
    if(topics.error){ throw new Error(topics.error); }
  }catch(e){
    list.innerHTML = '<div class="combo-option" style="color:#999;cursor:default">加载失败</div>';
    return;
  }
  const curId = parseInt(wrap.dataset.id) || 0;
  let optsHtml = '<div class="combo-option" data-value="" data-label="" onclick="selectPlanTopic(this)">-- 不选择话题 --</div>';
  for(const t of topics){
    const sel = t.topic_id === curId;
    optsHtml += `<div class="combo-option${sel?' selected':''}" data-value="${t.topic_id}" data-label="${t.topic_name}" onclick="selectPlanTopic(this)">${t.topic_name}</div>`;
  }
  list.innerHTML = optsHtml;
}

function onPlanTopicSearch(input){
  clearTimeout(input._planTopicTimer);
  input._planTopicTimer = setTimeout(() => searchPlanTopic(input), 200);
}

function selectPlanTopic(el){
  const wrap = el.closest('.combo-wrap');
  const value = el.dataset.value || '';
  const label = el.dataset.label || '';
  wrap.dataset.id = value;
  wrap.dataset.name = label;
  wrap.querySelector('.combo-topic-text').textContent = value ? label : '-- 选择话题 --';
  wrap.querySelector('.combo-dropdown').style.display = 'none';
  wrap.querySelectorAll('.combo-option').forEach(o => o.classList.remove('selected'));
  el.classList.add('selected');
}

// close plan topic combo on outside click
document.addEventListener('click', function(e){
  document.querySelectorAll('#planTopicGroups .combo-dropdown').forEach(dd => {
    if(dd.style.display !== 'none' && !dd.closest('.combo-wrap').contains(e.target)){
      dd.style.display = 'none';
    }
  });
});

async function saveSidePostingPlan(){
  const a = _planningActivity;
  if(!a) return;
  const groups = document.querySelectorAll('#planTopicGroups .plan-topic-group');
  const tiers = [];
  groups.forEach(g => {
    const tWrap = g.querySelector('.plan-topic');
    const topic_id = tWrap ? (parseInt(tWrap.dataset.id) || null) : null;
    const topic_name = tWrap ? (tWrap.dataset.name || '') : '';
    const rows = g.querySelectorAll('.tier-row');
    rows.forEach(r => {
      const type = r.querySelector('.tier-type').value;
      const name = r.querySelector('.tier-name').value.trim();
      const remark = r.querySelector('.tier-remark').value.trim();
      const reward = parseInt(r.querySelector('.tier-reward').value) || 0;
      let days = 0, posts = 0, views = 0, period_count = 0, period_unit = 'day';
      if(type === 'periodic'){
        period_count = parseInt(r.querySelector('.tier-period-count').value) || 0;
        period_unit = r.querySelector('.tier-period-unit').value;
        posts = parseInt(r.querySelector('.tier-fields-periodic .tier-posts').value) || 0;
        days = period_count;  // keep days for backward compat
      } else {
        posts = parseInt(r.querySelector('.tier-fields-normal .tier-posts').value) || 0;
        views = parseInt(r.querySelector('.tier-views').value) || 0;
      }
      if(name || posts || views || period_count || reward){
        tiers.push({name, type, posts, views, days: period_count, period_count, period_unit, reward, remark, topic_id, topic_name});
      }
    });
  });
  if(tiers.length === 0){
    alert('请至少填写一个档位');
    return;
  }
  await api('POST','/api/side-postings/plan',{activity_id: a.id, tiers});
  // Update local data
  a.plan = tiers;
  closeGameModal();
  _renderSidePostings();
}

let _playbackActivityId = '';

async function showPlaybackDialog(activityId){
  _playbackActivityId = activityId;
  const a = _sidePostings.find(x=>x.id===activityId);
  if(!a) return;

  // 获取已发布的视频列表
  const published = await api('GET','/api/published');
  const matched = published.filter(v => _isVideoInActivity(v, a));

  // 取当前保存的刷播配置
  const pb = await api('GET','/api/side-postings/playback/'+activityId);
  const savedTasks = pb.tasks || [];

  const m = document.getElementById('gameModal');
  let html = `
    <div class="modal" style="max-width:600px">
      <h2>▶️ 刷播管理</h2>
      <div class="msg msg-info" style="font-size:13px">${a.name}</div>`;

  if(matched.length === 0){
    html += `<div class="msg msg-warning" style="background:#fff3cd;color:#856404;border:1px solid #ffc107;border-radius:6px;padding:10px 14px;font-size:13px">该活动尚未关联到已发布的视频，请先在规划中设置话题</div>`;
  } else {
    let totalView = 0, totalTarget = 0;
    html += `<table><thead><tr><th>视频</th><th>BV号</th><th>当前播放</th><th>目标次数</th></tr></thead><tbody>`;
    for(const v of matched){
      const bvid = v.upload_result?.bvid || '';
      const saved = savedTasks.find(t=>t.bv===bvid);
      const target = saved ? saved.target : 0;
      const viewCount = _publishedStats[bvid]?.view || 0;
      totalView += viewCount;
      totalTarget += target;
      html += `<tr>
        <td style="max-width:180px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap" title="${v.full_name||v.file_name}">${v.full_name||v.file_name}</td>
        <td><a href="https://www.bilibili.com/video/${bvid}" target="_blank" style="color:#00a1d6">${bvid}</a></td>
        <td>${viewCount.toLocaleString()}</td>
        <td><input class="pb-target" data-bv="${bvid}" type="number" min="0" value="${target}" style="width:70px;padding:4px 6px;border:1px solid #d0d5dd;border-radius:4px;font-size:12px"></td>
      </tr>`;
    }
    html += `</tbody>
      <tfoot><tr style="background:#f7f9fc;font-weight:700">
        <td colspan="2">📊 播放总数</td>
        <td>${totalView.toLocaleString()}</td>
        <td>${totalTarget.toLocaleString()}</td>
      </tr></tfoot></table>`;
  }

  html += `
      <div class="field" style="margin-top:12px">
        <label>设备</label>
        <input id="pbDevice" value="192.168.31.123:5555" style="width:200px;padding:6px 10px;border:1px solid #d0d5dd;border-radius:6px;font-size:13px" placeholder="设备ID 或 IP:端口">
      </div>
      <div style="margin-top:8px;display:flex;gap:12px;flex-wrap:wrap">
        <div class="field" style="flex:0 0 auto">
          <label>最小播放时间(秒)</label>
          <input id="pbPlayMin" type="number" min="1" placeholder="留空=默认15" style="width:150px;padding:6px 10px;border:1px solid #d0d5dd;border-radius:6px;font-size:13px">
        </div>
        <div class="field" style="flex:0 0 auto">
          <label>base等待时间(秒)</label>
          <input id="pbBaseRest" type="number" min="1" placeholder="留空=自动" style="width:150px;padding:6px 10px;border:1px solid #d0d5dd;border-radius:6px;font-size:13px">
        </div>
      </div>
      <div style="margin-top:8px;display:flex;gap:8px;flex-wrap:wrap">
        <button class="btn btn-primary" onclick="saveAndStartPlayback()" id="pbStartBtn">▶️ 开始刷播</button>
        <button class="btn btn-danger" onclick="stopPlayback()" id="pbStopBtn" style="display:none">⏹ 停止刷播</button>
        <button class="btn" style="background:#eee" onclick="showPlaybackLog()" id="pbLogBtn">📋 日志</button>
        <button class="btn" style="background:#eee" onclick="closeGameModal()">关闭</button>
      </div>
    </div>`;
  m.innerHTML = html;
  m.classList.add('open');

  // 检查是否正在运行
  const st = await api('GET','/api/side-postings/playback/'+activityId+'/status');
  if(st.running){
    document.getElementById('pbStartBtn').style.display = 'none';
    document.getElementById('pbStopBtn').style.display = '';
  }
}

function savePlaybackTasks(){
  const inputs = document.querySelectorAll('.pb-target');
  const tasks = [];
  inputs.forEach(inp => {
    const bv = inp.dataset.bv;
    const target = parseInt(inp.value) || 0;
    if(bv && target > 0){
      tasks.push({bv, target, completed: 0, status: 'pending'});
    }
  });
  return api('POST','/api/side-postings/playback/'+_playbackActivityId, {tasks});
}

async function saveAndStartPlayback(){
  const r = await savePlaybackTasks();
  if(!r.ok){ alert('保存失败'); return; }
  const device = document.getElementById('pbDevice').value.trim() || '192.168.31.123:5555';
  const playMin = parseInt(document.getElementById('pbPlayMin').value) || 0;
  const baseRest = parseInt(document.getElementById('pbBaseRest').value) || 0;
  const startR = await api('POST','/api/side-postings/playback/'+_playbackActivityId+'/start', {device, play_min: playMin, base_rest: baseRest});
  if(startR.ok){
    document.getElementById('pbStartBtn').style.display = 'none';
    document.getElementById('pbStopBtn').style.display = '';
  }else{
    alert('启动失败：'+startR.error);
  }
}

async function stopPlayback(){
  await api('POST','/api/side-postings/playback/'+_playbackActivityId+'/stop');
  document.getElementById('pbStartBtn').style.display = '';
  document.getElementById('pbStopBtn').style.display = 'none';
}

async function showPlaybackLog(){
  const r = await api('GET','/api/side-postings/playback/'+_playbackActivityId+'/log');
  const m = document.getElementById('gameModal');
  m.innerHTML = `
    <div class="modal" style="max-width:800px;width:90%">
      <h3 style="margin:0 0 12px;font-size:15px">📋 刷播日志</h3>
      <pre style="background:#1e1e1e;color:#d4d4d4;padding:12px;border-radius:4px;font-size:12px;line-height:1.5;max-height:60vh;overflow:auto;white-space:pre-wrap;word-break:break-all;margin:0">${(r.lines?r.lines.join(''):'(空)').replace(/</g,'&lt;')}</pre>
      <div style="margin-top:12px;display:flex;gap:8px;justify-content:flex-end">
        <button class="btn" style="background:#eee" onclick="showPlaybackLog()">🔄 刷新</button>
        <button class="btn" style="background:#eee" onclick="closeGameModal()">关闭</button>
        <button class="btn btn-primary" onclick="showPlaybackDialog('${_playbackActivityId}')">← 返回</button>
      </div>
    </div>`;
  m.classList.add('open');
}

function _stopPlaybackPoll(){
  if(_playbackPollTimer){ clearInterval(_playbackPollTimer); _playbackPollTimer = null; }
}

// ── Playback (手动刷播) ──
let _manualPlayback = {running:false, bvs:[], target:30, device:'192.168.31.123:5555', last_started:null};
let _manualPlaybackPollTimer = null;
let _manualActivities = [];   // 投稿活动列表（用于按活动填入 BV）
let _manualPublished = [];    // 已发布视频列表

async function renderPlayback(){
  const [st, postings, published] = await Promise.all([
    api('GET','/api/manual-playback/status'),
    api('GET','/api/side-postings'),
    api('GET','/api/published')
  ]);
  _manualPlayback = st;
  _manualActivities = postings.activities || [];
  _manualPublished = published;
  const bvsText = (st.bvs||[]).join('\n');
  const onlineCls = st.device_online ? 'badge-done' : 'badge-failed';
  const onlineTxt = st.device_online ? '✅ 在线' : '❌ 离线';
  const batteryTxt = st.battery_level!=null ? `${st.battery_level}%${st.battery_charging?' ⚡充电中':''}` : '—';
  render(`
    <div class="page-title">▶️ 刷播
      <button class="btn" style="background:#eee;vertical-align:middle;margin-left:12px" onclick="showManualPlaybackLog()">📋 日志</button>
    </div>
    <div class="msg msg-info" style="font-size:13px" id="mpStatus">${st.running?'⏳ 刷播运行中'+(st.is_manual===false?'（活动刷播）':'')+'（启动于 '+(st.last_started||'')+'）':'未在运行'}</div>
    <div class="card">
      <h2>🔌 设备连接</h2>
      <div class="row">
        <div class="field">
          <label>设备 IP</label>
          <input id="pbConnIp" value="${st.device?st.device.split(':')[0]:''}" placeholder="192.168.31.123" style="width:100%">
        </div>
        <div class="field">
          <label>无线调试端口（随机端口，自动转 5555）</label>
          <input id="pbConnPort" placeholder="如 37417" style="width:100%">
        </div>
        <div class="field" style="flex:0 0 auto;min-width:180px">
          <label>&nbsp;</label>
          <button class="btn btn-primary" onclick="connectPlaybackDevice()" id="pbConnBtn" style="width:100%">🔌 连接并转 5555</button>
        </div>
      </div>
      <div class="msg msg-info" style="font-size:13px;margin-bottom:8px">
        设备状态：<span class="badge ${onlineCls}">${onlineTxt}</span>
        ${st.device?` 当前设备：<code>${st.device}</code>`:''}
        <span style="margin-left:12px">电量：<b>${batteryTxt}</b></span>
      </div>
      <div id="pbConnMsg" class="msg" style="display:none"></div>
      <div class="text-muted">每 30 分钟自动检测连接，断连会自动重连并飞书提醒；每 30 分钟检测电量（<30% 未充电 / >80% 仍在充电时飞书提醒）。</div>
    </div>
    <div class="card">
      <h2>🎯 视频列表</h2>
      <div class="field">
        <label>从活动批量填入 BV（可多选，填入已发布视频的 BV）</label>
        <div id="mpActList" style="max-height:150px;overflow:auto;border:1px solid #d0d5dd;border-radius:6px;padding:6px;margin-bottom:6px">
          ${(_manualActivities||[])
            .map(a=>({a, cnt:_manualPublished.filter(v=>_isVideoInActivity(v,a) && v.upload_result?.bvid).length}))
            .filter(x=>x.cnt>0)
            .filter(x=>!x.a.deadline || x.a.deadline >= _todayStr)
            .sort((x,y)=>(x.a.deadline||'9999').localeCompare(y.a.deadline||'9999'))
            .map(({a,cnt})=>`<label style="display:flex;align-items:center;gap:6px;padding:3px 6px;font-size:12px;cursor:pointer;border-bottom:1px solid #f2f2f2">
              <input type="checkbox" class="mp-act-cb" value="${a.id}" style="width:14px;height:14px;accent-color:#00a1d6;flex-shrink:0">
              <span style="flex:1;overflow:hidden;text-overflow:ellipsis;white-space:nowrap" title="${a.name}">${a.name}</span>
              <span style="color:#999;flex-shrink:0">${a.deadline||'无期限'} · ${cnt} BV</span>
            </label>`).join('')}
        </div>
        <div class="flex" style="gap:6px">
          <button class="btn btn-sm" style="background:#e8f4fd;color:#005c8a" onclick="fillActivityBvs()">📥 填入所选活动的 BV</button>
          <button class="btn btn-sm" style="background:#eee" onclick="toggleAllActivityCb(this)">全选</button>
        </div>
      </div>
      <div class="field">
        <label>BV 码（每行一个，或逗号分隔，支持多个）</label>
        <textarea id="mpBVs" rows="6" placeholder="BV1xx411c7mD&#10;BV1yy441w7eN, BV1zz441w7eN">${bvsText}</textarea>
      </div>
      <div style="margin-top:8px;display:flex;gap:16px;flex-wrap:wrap">
        <div class="field" style="flex:0 0 auto">
          <label>每个视频刷播次数</label>
          <input id="mpTarget" type="number" min="1" value="${st.target||30}" style="width:160px">
        </div>
        <div class="field" style="flex:0 0 auto">
          <label>最小播放时间(秒)</label>
          <input id="mpPlayMin" type="number" min="1" placeholder="留空=默认15" style="width:160px">
        </div>
        <div class="field" style="flex:0 0 auto">
          <label>base等待时间(秒)</label>
          <input id="mpBaseRest" type="number" min="1" placeholder="留空=自动" style="width:160px">
        </div>
      </div>
      <div class="text-muted" style="margin-top:4px">最小播放时间默认 15s；base等待时间留空则自动计算（兜底 20s）。直接使用上方「设备连接」中保存的设备（当前：<code>${st.device||'192.168.31.123:5555'}</code>），无需再填设备。</div>
      <div style="margin-top:12px;display:flex;gap:8px">
        <button class="btn btn-primary" onclick="startManualPlayback()" id="mpStartBtn">▶️ 开始刷播</button>
        <button class="btn btn-danger" onclick="stopManualPlayback()" id="mpStopBtn" style="display:none">⏹ 停止刷播</button>
      </div>
    </div>
    <div class="card">
      <h2>📊 任务进度</h2>
      <div id="mpTaskTable"><div class="text-muted">开始刷播后显示进度</div></div>
    </div>
  `);
  if(st.running){
    document.getElementById('mpStartBtn').style.display = 'none';
    document.getElementById('mpStopBtn').style.display = '';
    // 初始化初始播放次数
    _initialViews = st.initial_views || {};
    startManualPlaybackPoll();
  }
}

function toggleAllActivityCb(btn){
  const cbs = document.querySelectorAll('.mp-act-cb');
  const allOn = Array.from(cbs).every(cb=>cb.checked);
  cbs.forEach(cb=>cb.checked=!allOn);
  btn.textContent = allOn ? '全选' : '全不选';
}

function fillActivityBvs(){
  const selIds = Array.from(document.querySelectorAll('.mp-act-cb:checked')).map(cb=>cb.value);
  if(selIds.length===0){ alert('请先勾选活动'); return; }
  const bvs = new Set();
  for(const a of _manualActivities||[]){
    if(!selIds.includes(a.id)) continue;
    _manualPublished.filter(v=>_isVideoInActivity(v,a)).forEach(v=>{
      if(v.upload_result?.bvid) bvs.add(v.upload_result.bvid);
    });
  }
  if(bvs.size===0){ alert('所选活动没有匹配到已发布视频的 BV'); return; }
  const ta = document.getElementById('mpBVs');
  const existing = ta.value.split(/[\n,，;；]+/).map(s=>s.trim()).filter(Boolean);
  const merged = Array.from(new Set([...existing, ...bvs]));
  ta.value = merged.join('\n');
}

async function connectPlaybackDevice(){
  const ip = document.getElementById('pbConnIp').value.trim();
  const port = document.getElementById('pbConnPort').value.trim();
  if(!ip){ alert('请填写设备 IP'); return; }
  if(!port){ alert('请填写无线调试端口'); return; }
  const btn = document.getElementById('pbConnBtn');
  const msg = document.getElementById('pbConnMsg');
  btn.disabled = true;
  msg.style.display = '';
  msg.className = 'msg msg-info';
  msg.textContent = '⏳ 正在连接 '+ip+':'+port+' 并转为 5555...';
  try{
    const r = await api('POST','/api/manual-playback/connect',{device: ip, wire_port: port});
    if(r.ok){
      msg.className = 'msg msg-success';
      msg.textContent = '✅ 连接成功，已保存设备：'+r.device;
      setTimeout(()=>renderPlayback(), 800);
    }else{
      msg.className = 'msg msg-error';
      msg.textContent = '❌ '+r.error;
    }
  }catch(e){
    msg.className = 'msg msg-error';
    msg.textContent = '❌ 请求失败：'+e.message;
  }finally{
    btn.disabled = false;
  }
}

async function startManualPlayback(){
  const bvsRaw = document.getElementById('mpBVs').value.trim();
  const bvs = bvsRaw.split(/[\n,，;；]+/).map(s=>s.trim()).filter(Boolean);
  if(bvs.length===0){ alert('请填写至少一个 BV 码'); return; }
  const target = parseInt(document.getElementById('mpTarget').value) || 30;
  const playMin = parseInt(document.getElementById('mpPlayMin').value) || 0;
  const baseRest = parseInt(document.getElementById('mpBaseRest').value) || 0;
  const device = _manualPlayback.device || '192.168.31.123:5555';
  const startR = await api('POST','/api/manual-playback/start',{bvs, target, device, play_min: playMin, base_rest: baseRest});
  if(!startR.ok){ alert('启动失败：'+startR.error); return; }
  document.getElementById('mpStartBtn').style.display = 'none';
  document.getElementById('mpStopBtn').style.display = '';
  document.getElementById('mpStatus').textContent = '⏳ 刷播启动中（设备连接准备：'+startR.device+'）...';
  renderManualPlaybackTasks();
  startManualPlaybackPoll();
}

async function stopManualPlayback(){
  await api('POST','/api/manual-playback/stop');
  document.getElementById('mpStartBtn').style.display = '';
  document.getElementById('mpStopBtn').style.display = 'none';
  document.getElementById('mpStatus').textContent = '⏹ 已停止';
  _stopManualPlaybackPoll();
}

function _stopManualPlaybackPoll(){
  if(_manualPlaybackPollTimer){ clearInterval(_manualPlaybackPollTimer); _manualPlaybackPollTimer = null; }
}

function startManualPlaybackPoll(){
  _stopManualPlaybackPoll();
  _manualPlaybackPollTimer = setInterval(async ()=>{
    const st = await api('GET','/api/manual-playback/status');
    if(!st.running){
      _stopManualPlaybackPoll();
      document.getElementById('mpStartBtn').style.display = '';
      document.getElementById('mpStopBtn').style.display = 'none';
      document.getElementById('mpStatus').textContent = '⏹ 刷播已结束';
      return;
    }
    document.getElementById('mpStatus').textContent = '⏳ 刷播运行中'+(st.is_manual===false?'（活动刷播）':'')+'（启动于 '+(st.last_started||'')+'）';
    if(st.tasks && st.tasks.length) renderManualPlaybackTaskTable(st.tasks, st.initial_views);
  }, 10000);  // 10秒轮询一次，减少请求频率
}

function renderManualPlaybackTasks(){
  document.getElementById('mpTaskTable').innerHTML = '<span class="loading"></span> <span class="text-muted">查询中...</span>';
}

let _initialViews = {};  // 刷播前的播放次数

function renderManualPlaybackTaskTable(tasks, initialViews){
  const el = document.getElementById('mpTaskTable');
  if(!el) return;
  if(initialViews) _initialViews = initialViews;
  const total = tasks.reduce((s,t)=>s+t.target,0);
  const done = tasks.reduce((s,t)=>s+t.completed,0);
  el.innerHTML = `
    <div class="stats" style="grid-template-columns:repeat(auto-fit,minmax(120px,1fr));margin-bottom:12px">
      <div class="stat-card"><div class="num">${tasks.length}</div><div class="label">视频数</div></div>
      <div class="stat-card"><div class="num">${total}</div><div class="label">目标次数</div></div>
      <div class="stat-card"><div class="num">${done}</div><div class="label">已完成</div></div>
      <div class="stat-card"><div class="num">${total-done}</div><div class="label">剩余</div></div>
    </div>
    <div style="margin-bottom:8px">
      <button class="btn btn-sm" style="background:#e8f4fd;color:#005c8a" onclick="refreshPlaybackViews()">🔄 刷新B站播放量</button>
      <span class="text-muted" style="font-size:12px;margin-left:8px">（手动刷新，避免频繁调用限流）</span>
    </div>
    <div class="table-wrap"><table>
      <thead><tr><th>BV号</th><th>目标</th><th>已完成</th><th>B站播放量</th><th>增量</th><th>状态</th></tr></thead>
      <tbody>${tasks.map(t=>{
        const initV = _initialViews[t.bv];
        const curV = window._currentViews && window._currentViews[t.bv];
        const delta = (initV!=null && curV!=null) ? curV - initV : '-';
        return `<tr>
          <td><a href="https://www.bilibili.com/video/${t.bv}" target="_blank" style="color:#00a1d6">${t.bv}</a></td>
          <td>${t.target}</td>
          <td>${t.completed}</td>
          <td>${initV!=null ? (curV!=null ? curV : initV+'+') : '—'}</td>
          <td>${delta}</td>
          <td>${t.status==='running'?'<span class="badge badge-processing">运行中</span>':t.status==='done'?'<span class="badge badge-done">已完成</span>':'<span class="badge badge-pending">等待中</span>'}</td>
        </tr>`;
      }).join('')}</tbody>
    </table></div>`;
}

async function refreshPlaybackViews(){
  const r = await api('GET','/api/manual-playback/views');
  if(r.views){
    window._currentViews = r.views;
    // 重新渲染表格
    const st = await api('GET','/api/manual-playback/status');
    if(st.tasks && st.tasks.length) renderManualPlaybackTaskTable(st.tasks, st.initial_views);
  }
}

async function showManualPlaybackLog(){
  const r = await api('GET','/api/manual-playback/log');
  const m = document.getElementById('gameModal');
  m.innerHTML = `
    <div class="modal" style="max-width:800px;width:90%">
      <h3 style="margin:0 0 12px;font-size:15px">📋 刷播日志</h3>
      <pre style="background:#1e1e1e;color:#d4d4d4;padding:12px;border-radius:4px;font-size:12px;line-height:1.5;max-height:60vh;overflow:auto;white-space:pre-wrap;word-break:break-all;margin:0">${(r.lines?r.lines.join(''):'(空)').replace(/</g,'&lt;')}</pre>
      <div style="margin-top:12px;display:flex;gap:8px;justify-content:flex-end">
        <button class="btn" style="background:#eee" onclick="showManualPlaybackLog()">🔄 刷新</button>
        <button class="btn" style="background:#eee" onclick="closeGameModal()">关闭</button>
        <button class="btn btn-primary" onclick="renderPlayback()">← 返回</button>
      </div>
    </div>`;
  m.classList.add('open');
}

// ── Import Edited ──
async function renderImportEdited(){
  render(`
    <div class="page-title">📥 导入已剪辑</div>
    <div class="card">
      <p class="text-muted" style="margin-bottom:12px">扫描「已剪辑」目录下手动放入的成品视频，将其导入为待发布片段。</p>
      <button class="btn btn-success" onclick="doImportEdited()" id="importBtn">🔍 扫描并导入</button>
      <div id="importResult" class="mt-12" style="display:none"></div>
    </div>
  `);
}

async function doImportEdited(){
  const btn = document.getElementById('importBtn');
  btn.disabled = true;
  btn.innerHTML = '<span class="loading"></span> 扫描中...';
  const el = document.getElementById('importResult');
  el.style.display = '';
  el.innerHTML = '';

  const r = await api('POST','/api/import-edited');
  btn.disabled = false;
  btn.textContent = '🔍 扫描并导入';

  if(r.error){
    el.innerHTML = '<div class="msg msg-error">❌ 导入失败：'+r.error+'</div>';
    return;
  }

  let html = '<div class="msg msg-success">✅ 导入完成！共发现 '+r.total_found+' 个视频，新增 '+r.total_imported+' 个片段。</div>';
  html += '<div style="margin-top:12px;margin-bottom:8px"><a href="/segments" class="btn btn-primary">📤 前往待发布页面编辑</a></div>';

  for(const group of r.groups){
    const dirName = group.directory;
    const count = group.files.length;
    const imported = group.files.filter(f=>f.imported).length;
    html += '<div class="card" style="margin-top:8px">';
    html += '<h2 style="font-size:15px;font-weight:600;margin-bottom:8px">📁 '+dirName+'（'+imported+'/'+count+' 已导入）</h2>';
    html += '<table><thead><tr><th>文件名</th><th>大小</th><th>推测游戏</th><th>状态</th></tr></thead><tbody>';
    for(const f of group.files){
      const statusBadge = f.imported ? '<span class="badge badge-done">已导入</span>' : '<span class="badge badge-pending">已存在</span>';
      html += '<tr><td style="max-width:300px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap" title="'+f.file_name+'">'+f.file_name+'</td><td>'+fmtSize(f.file_size)+'</td><td>'+f.game_type+'</td><td>'+statusBadge+'</td></tr>';
    }
    html += '</tbody></table></div>';
  }

  el.innerHTML = html;
}

// ── B站收益 ──
let _earnData = null;
let _earnSort = 'time';
let _earnFilter = '';

async function renderEarnings(){
  render(`
    <div class="page-title">💰 B站收益
      <button class="btn btn-primary" onclick="loadEarnings()" style="vertical-align:middle;margin-left:12px" id="earnRefreshBtn">🔄 加载收益</button>
    </div>
    <div class="card" id="earnSummary" style="display:none">
      <h2>汇总</h2>
      <div class="stats" id="earnSummaryInner"></div>
    </div>
    <div class="card">
      <div class="mb-12 flex" id="earnFilters" style="display:none">
        <input id="earnSearch" placeholder="搜索活动名称..." style="padding:6px 10px;border:1px solid #d0d5dd;border-radius:6px;font-size:13px;width:220px" oninput="_earnFilter=this.value;renderEarnTable()">
        <button class="btn ${_earnSort==='time'?'btn-primary':''}" onclick="_earnSort='time';renderEarnTable()">⏰ 按时间</button>
        <button class="btn ${_earnSort==='amount'?'btn-primary':''}" onclick="_earnSort='amount';renderEarnTable()">💰 按金额</button>
      </div>
      <div class="table-wrap" id="earnTable"><div class="text-muted" style="padding:12px">点击「🔄 加载收益」从 B站拉取活动收益明细</div></div>
    </div>
  `);
  if(_earnData) renderEarnUI(_earnData);
  else loadEarnings();
}

async function loadEarnings(){
  const btn = document.getElementById('earnRefreshBtn');
  if(btn) btn.disabled = true;
  const table = document.getElementById('earnTable');
  if(table) table.innerHTML = '<span class="loading"></span> <span class="text-muted">拉取中...</span>';
  try{
    const r = await api('POST','/api/earnings/shell',{limit:100});
    if(r.error){
      if(table) table.innerHTML = '<div class="msg msg-error">❌ 拉取失败：'+r.error+'</div>';
      return;
    }
    _earnData = r;
    renderEarnUI(r);
  }catch(e){
    if(table) table.innerHTML = '<div class="msg msg-error">❌ 请求失败：'+e.message+'</div>';
  }finally{
    if(btn){ btn.disabled = false; btn.textContent = '🔄 加载收益'; }
  }
}

function fmtMoney(n){ return '¥' + (Number(n)/100).toLocaleString('zh-CN'); }

function _dayStr(ts){
  const d=new Date(ts*1000);
  return d.getFullYear()+'-'+String(d.getMonth()+1).padStart(2,'0')+'-'+String(d.getDate()).padStart(2,'0');
}
function _monthStr(ts){
  const d=new Date(ts*1000);
  return d.getFullYear()+'-'+String(d.getMonth()+1).padStart(2,'0');
}

function renderEarnUI(d){
  const filters = document.getElementById('earnFilters');
  const summary = document.getElementById('earnSummary');
  if(filters) filters.style.display = '';
  if(summary) summary.style.display = '';

  // 汇总：今日 / 昨日 / 本月 / 上月 / 累计（与正常收益页一致）
  const items = d.items || [];
  const total = items.reduce((s,x)=>s+(x.amount||0),0);
  const now = new Date();
  const today = now.getFullYear()+'-'+String(now.getMonth()+1).padStart(2,'0')+'-'+String(now.getDate()).padStart(2,'0');
  const prev = new Date(now.getFullYear(), now.getMonth()-1, 1);
  const thisMonth = now.getFullYear()+'-'+String(now.getMonth()+1).padStart(2,'0');
  const lastMonth = prev.getFullYear()+'-'+String(prev.getMonth()+1).padStart(2,'0');
  const yesterday = _dayStr(Date.now()/1000 - 86400);

  let todayAmt=0, yesterdayAmt=0, thisMonthAmt=0, lastMonthAmt=0;
  for(const x of items){
    const ds=_dayStr(x.time), ms=_monthStr(x.time);
    if(ds===today) todayAmt+=x.amount;
    if(ds===yesterday) yesterdayAmt+=x.amount;
    if(ms===thisMonth) thisMonthAmt+=x.amount;
    if(ms===lastMonth) lastMonthAmt+=x.amount;
  }

  const sumEl = document.getElementById('earnSummaryInner');
  if(sumEl){
    sumEl.innerHTML = `
      <div class="stat-card"><div class="num" style="font-size:24px">${fmtMoney(total)}</div><div class="label">累计收益</div></div>
      <div class="stat-card"><div class="num">${fmtMoney(thisMonthAmt)}</div><div class="label">本月收益</div></div>
      <div class="stat-card"><div class="num">${fmtMoney(lastMonthAmt)}</div><div class="label">上月收益</div></div>
      <div class="stat-card"><div class="num">${fmtMoney(todayAmt)}</div><div class="label">今日收益</div></div>
      <div class="stat-card"><div class="num">${fmtMoney(yesterdayAmt)}</div><div class="label">昨日收益</div></div>
      <div class="stat-card"><div class="num">${items.length}</div><div class="label">收益笔数</div></div>
    `;
  }
  renderEarnTable();
}

function renderEarnTable(){
  const table = document.getElementById('earnTable');
  if(!table || !_earnData) return;
  let items = [..._earnData.items];
  const kw = (_earnFilter||'').trim().toLowerCase();
  if(kw) items = items.filter(x=>x.activity_name.toLowerCase().includes(kw));
  if(_earnSort==='amount') items.sort((a,b)=>(b.amount||0)-(a.amount||0));
  else items.sort((a,b)=>(b.time||0)-(a.time||0));
  table.innerHTML = `
    <table>
      <thead><tr><th>活动名称</th><th>收益时间</th><th>收益金额</th></tr></thead>
      <tbody>
        ${items.map(x=>`<tr>
          <td>${x.activity_name}</td>
          <td>${fmtDate(new Date(x.time*1000))}</td>
          <td style="font-weight:600;color:#28a745">${fmtMoney(x.amount)}</td>
        </tr>`).join('')}
      </tbody>
    </table>
    ${items.length===0?'<div class="text-muted" style="padding:12px 0">暂无数据</div>':''}
  `;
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
@app.route("/download")
@app.route("/downloaded")
@app.route("/game-types")
@app.route("/settings")
@app.route("/side-postings")
@app.route("/playback")
@app.route("/import-edited")
@app.route("/earnings")
def spa_fallback():
    return render_template_string(_HTML)


# ── API: Stats ──────────────────────────────────────────────────────

@app.route("/api/stats")
def api_stats():
    raws = load_raw_videos()
    segs = load_segments()
    raw_pending = sum(1 for v in raws if v["status"] == "pending")
    raw_processing = sum(1 for v in raws if v["status"] == "processing")
    seg_ready = sum(1 for s in segs if s["status"] == "ready" and not s.get("scheduled_at"))
    seg_scheduled = sum(1 for s in segs if s["status"] == "ready" and s.get("scheduled_at"))
    seg_uploaded = sum(1 for s in segs if s["status"] == "uploaded")
    raw_recent = sorted(raws, key=lambda v: v.get("discovered_at", ""), reverse=True)[:5]
    seg_recent = sorted(segs, key=lambda s: s.get("created_at", ""), reverse=True)[:5]
    return jsonify({
        "raw_pending": raw_pending,
        "raw_processing": raw_processing,
        "seg_ready": seg_ready,
        "seg_scheduled": seg_scheduled,
        "seg_uploaded": seg_uploaded,
        "raw_recent": raw_recent,
        "seg_recent": seg_recent,
    })


@app.route("/api/stats/pending-upload")
def api_stats_pending_upload():
    segs = load_segments()
    by_game = {}
    for s in segs:
        if s["status"] == "ready" and not s.get("scheduled_at"):
            g = s.get("game_type") or "未分类"
            by_game[g] = by_game.get(g, 0) + 1
    items = sorted(by_game.items(), key=lambda kv: (-kv[1], kv[0]))
    return jsonify({
        "total": sum(c for _, c in items),
        "items": [{"game": g, "count": c} for g, c in items],
    })


@app.route("/api/stats/posting-activities")
def api_stats_posting_activities():
    from .side_data import POSTINGS_DATA
    saved_status = _load_side_postings_status()
    today = datetime.now().strftime("%Y-%m-%d")

    pending = 0      # 待参加
    posted = 0       # 已投稿
    expired = 0      # 已过期
    no_plan = 0      # 待规划（待参加但无规划）

    for act in POSTINGS_DATA:
        act_id = act["id"]
        status_info = saved_status.get(act_id, {})
        if isinstance(status_info, str):
            status = status_info
            has_plan = False
        else:
            status = status_info.get("status", "待参加")
            plan = status_info.get("plan", [])
            has_plan = len(plan) > 0

        deadline = act.get("deadline", "")
        is_expired = deadline and deadline < today

        if is_expired:
            expired += 1
        elif status == "待参加":
            pending += 1
            if not has_plan:
                no_plan += 1
        elif status == "已投稿":
            posted += 1

    return jsonify({
        "pending": pending,
        "posted": posted,
        "expired": expired,
        "no_plan": no_plan,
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
    videos = load_raw_videos()
    videos.sort(key=lambda v: v.get("discovered_at", ""), reverse=True)
    return jsonify(videos)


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
    """Bind a game type to a raw video, and optionally set segment duration."""
    data = request.get_json(force=True) or {}
    game_type = data.get("game_type", "").strip()
    title = data.get("title", "").strip()
    segment_duration = data.get("segment_duration")

    # If segment_duration is provided, save it to the raw video
    if segment_duration is not None:
        raws = load_raw_videos()
        for v in raws:
            if v["id"] == video_id:
                v["segment_duration"] = int(segment_duration)
                save_raw_videos(raws)
                break

    if not game_type:
        if segment_duration is not None:
            # Only updating segment_duration, return success
            return jsonify({"ok": True, "video": {"id": video_id}})
        return jsonify({"ok": False, "error": "游戏类型不能为空"})

    updated = scanner.bind_game(video_id, game_type, title)
    if updated:
        return jsonify({"ok": True, "video": updated})
    return jsonify({"ok": False, "error": "视频不存在"}), 404


# ── API: Process ────────────────────────────────────────────────────

@app.route("/api/raw-video/<video_id>/reset", methods=["POST"])
def api_raw_video_reset(video_id):
    """Reset a video back to pending for re-clipping."""
    data = request.get_json(force=True) or {}
    segment_duration = data.get("segment_duration")
    video_number = data.get("video_number")

    # 1. Update raw_videos.json
    raws = load_raw_videos()
    raw = None
    for v in raws:
        if v["id"] == video_id:
            raw = v
            break
    if not raw:
        return jsonify({"ok": False, "error": "视频不存在"}), 404

    # Allow resetting from done, processing, or failed status
    allowed_statuses = {"done", "processing", "failed"}
    if raw["status"] not in allowed_statuses:
        return jsonify({"ok": False, "error": f"当前状态无法重置: {raw['status']}"})

    video_name = os.path.splitext(raw["file_name"])[0]
    raw_status = raw["status"]  # save original status before modifying

    # For done status (full reset), require video_number and clear game info
    if raw["status"] == "done":
        if not video_number:
            return jsonify({"ok": False, "error": "视频序号不能为空"})
        raw["game_type"] = ""
        raw["game_title"] = ""
        if segment_duration is not None:
            raw["segment_duration"] = int(segment_duration)

    raw["status"] = "pending"
    raw["processed_at"] = None
    save_raw_videos(raws)

    # 2. Remove all segments for this raw_video_id (only if was done - segments exist)
    if raw_status == "done":
        segs = load_segments()
        remaining_segs = []
        for s in segs:
            if s.get("raw_video_id") == video_id:
                file_path = s.get("file_path", "")
                if file_path and os.path.isfile(file_path):
                    try:
                        os.remove(file_path)
                        logger.info(f"删除 segment 文件: {file_path}")
                    except Exception as e:
                        logger.warning(f"删除 segment 文件失败: {file_path}: {e}")
            else:
                remaining_segs.append(s)
        save_segments(remaining_segs)

    # 3. Delete log file
    log_path = os.path.join(DATA_DIR, "logs", f"{video_id}.log")
    if os.path.isfile(log_path):
        try:
            os.remove(log_path)
            logger.info(f"删除日志文件: {log_path}")
        except Exception as e:
            logger.warning(f"删除日志文件失败: {log_path}: {e}")

    # 4. Delete local cache directory
    cfg = load_config()
    local_cache = os.path.join(cfg.local_work_dir, video_name)
    if os.path.isdir(local_cache):
        try:
            import shutil
            shutil.rmtree(local_cache)
            logger.info(f"删除本地缓存目录: {local_cache}")
        except Exception as e:
            logger.warning(f"删除本地缓存目录失败: {local_cache}: {e}")

    # 5. Update game_types.json last_number if game_type was set (only for done)
    if raw_status == "done" and raw.get("game_type"):
        game_types = load_game_types()
        gt_name = raw["game_type"]
        if gt_name in game_types:
            game_types[gt_name]["last_number"] = video_number - 1
            save_game_types(game_types)
            logger.info(f"更新游戏 [{gt_name}] last_number 为 {video_number - 1}")

    return jsonify({"ok": True})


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
    topic_name = data.get("topic_name")
    mission_id = data.get("mission_id")
    cover_path = data.get("cover_path")
    scheduled_at = data.get("scheduled_at")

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
            # Save zone/topic/cover info separately
            segs = load_segments()
            for s in segs:
                if s["id"] == segment_id:
                    if type_id is not None:
                        s["type_id"] = type_id
                    if topic_id is not None:
                        s["topic_id"] = topic_id
                    if topic_name is not None:
                        s["topic_name"] = topic_name
                    if mission_id is not None:
                        s["mission_id"] = mission_id
                    if cover_path is not None:
                        s["cover_path"] = cover_path
                    if "scheduled_at" in data:
                        s["scheduled_at"] = scheduled_at or None
                    save_segments(segs)
                    break
            return jsonify({"ok": True, "segment": seg})
        return jsonify({"ok": False, "error": "片段不存在"})
    except ValueError as e:
        return jsonify({"ok": False, "error": str(e)})


# ── API: Screenshots ────────────────────────────────────────────────

@app.route("/api/segment/<segment_id>/screenshots")
def api_segment_screenshots(segment_id):
    """Generate (if needed) and return screenshot URLs for a segment.
    Query param ?force=1 discards existing screenshots and regenerates
    with a random time offset for variety.
    """
    segs = load_segments()
    seg = next((s for s in segs if s["id"] == segment_id), None)
    if not seg:
        return jsonify({"ok": False, "error": "片段不存在"})
    video_path = seg.get("file_path", "")
    if not video_path or not os.path.isfile(video_path):
        return jsonify({"ok": False, "error": "视频文件不存在"})

    out_dir = os.path.join(_SCREENSHOTS_DIR, segment_id)
    force = request.args.get("force", "0") == "1"

    existing = sorted(
        [f for f in os.listdir(out_dir) if f.endswith(".jpg")] if os.path.isdir(out_dir) else []
    )

    if force:
        if existing:
            for f in existing:
                os.remove(os.path.join(out_dir, f))
            existing = []
        offset_ratio = random.uniform(0, 0.9)
        generate_screenshots(video_path, out_dir, offset_ratio=offset_ratio)
    elif not existing:
        generate_screenshots(video_path, out_dir)

    existing = sorted(f for f in os.listdir(out_dir) if f.endswith(".jpg"))
    urls = [f"/api/screenshots/{segment_id}/{f}" for f in existing]
    local_paths = [os.path.join(out_dir, f) for f in existing]

    # Read timestamps from sidecar file
    ts_path = os.path.join(out_dir, "timestamps.json")
    timestamps = []
    if os.path.isfile(ts_path):
        with open(ts_path) as f:
            timestamps = json.load(f)

    # Recompute for legacy screenshots (no sidecar yet)
    if not timestamps or len(timestamps) != len(existing):
        result = subprocess.run(
            ["ffprobe", "-v", "error", "-show_entries", "format=duration",
             "-of", "default=noprint_wrappers=1:nokey=1", video_path],
            capture_output=True, text=True,
        )
        duration = float(result.stdout.strip())
        count = len(existing)
        interval = duration / (count + 1)
        timestamps = [interval * (i + 1) for i in range(count)]
        with open(ts_path, "w") as f:
            json.dump(timestamps, f)

    return jsonify({"ok": True, "screenshots": urls, "local_paths": local_paths, "timestamps": timestamps})


@app.route("/api/screenshots/<segment_id>/<filename>")
def api_serve_screenshot(segment_id, filename):
    """Serve a screenshot image file."""
    from flask import send_from_directory
    out_dir = os.path.join(_SCREENSHOTS_DIR, segment_id)
    return send_from_directory(out_dir, filename)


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


# ── API: Re-edit published ────────────────────────────────────────────

@app.route("/api/published/<segment_id>/re-edit", methods=["POST"])
def api_published_re_edit(segment_id):
    """Re-edit a published video: set status back to 'ready', clear upload_result and scheduled_at."""
    segs = load_segments()
    seg = None
    for s in segs:
        if s["id"] == segment_id:
            seg = s
            break
    if not seg:
        return jsonify({"ok": False, "error": "片段不存在"}), 404
    if seg["status"] != "uploaded":
        return jsonify({"ok": False, "error": f"当前状态无法重新编辑: {seg['status']}"}), 400

    seg["status"] = "ready"
    seg["upload_result"] = None
    seg["scheduled_at"] = None
    save_segments(segs)

    _log_upload(f"[重新编辑] segment={segment_id} 已从 uploaded 改为 ready")
    return jsonify({"ok": True})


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
        _log_upload(f"[手动上传] segment={segment_id} 凭证缺失，跳过")
        return jsonify({"ok": False, "error": "SESSDATA 和 BILI_JCT 不能为空，请先通过 golive 登录 B站"})

    segs = load_segments()
    seg = None
    for s in segs:
        if s["id"] == segment_id:
            seg = s
            break
    if not seg:
        _log_upload(f"[手动上传] segment={segment_id} 片段不存在")
        return jsonify({"ok": False, "error": "片段不存在"})
    if seg["status"] not in ("ready", "draft"):
        _log_upload(f"[手动上传] segment={segment_id} 状态无法上传: {seg['status']}")
        return jsonify({"ok": False, "error": f"当前状态无法上传: {seg['status']}"})

    file_path = seg["file_path"]
    if not os.path.isfile(file_path):
        _log_upload(f"[手动上传] segment={segment_id} 视频文件不存在: {file_path}")
        return jsonify({"ok": False, "error": f"视频文件不存在: {file_path}"})

    title = seg.get("full_name") or seg.get("file_name", "untitled")
    tags = seg.get("tags", [])
    if not tags:
        _log_upload(f"[手动上传] segment={segment_id} 标签为空")
        return jsonify({"ok": False, "error": "至少需要一个标签，请先编辑"})

    type_id = seg.get("type_id", 1008)
    topic_id = seg.get("topic_id")
    mission_id = seg.get("mission_id")
    # 转换为传统 tid 供 bilibili_api 使用
    upload_tid = type2_to_tid(type_id)

    cred = LocalCredential(sessdata=sessdata, bili_jct=bili_jct, buvid3=buvid3)
    seg["status"] = "uploading"
    save_segments(segs)

    _log_upload(f"[手动上传] 开始上传 segment={segment_id} file={file_path} title={title} type_id={type_id} upload_tid={upload_tid} topic_id={topic_id} mission_id={mission_id}")
    logger.info(f"[上传] segment={segment_id} file={file_path} type_id={type_id} upload_tid={upload_tid} topic_id={topic_id} mission_id={mission_id}")

    try:
        _log_upload(f"[手动上传] segment={segment_id} 调用 B站 preupload / 分片上传 / 封面上传 / submit API")
        result = upload_video_sync(
            cred=cred,
            file_path=file_path,
            title=title,
            desc=title,
            tid=upload_tid,
            tags=tags,
            topic_id=topic_id,
            mission_id=mission_id,
            type_id=type_id,
            cover_path=seg.get("cover_path"),
            page_title=title,
        )
        seg["status"] = "uploaded"
        seg["scheduled_at"] = None
        seg["upload_result"] = {
            "bvid": result.get("bvid", ""),
            "aid": result.get("aid", ""),
            "uploaded_at": __import__("datetime").datetime.now().isoformat(),
        }
        save_segments(segs)
        bvid = seg["upload_result"]["bvid"]
        _log_upload(f"[手动上传] 成功 segment={segment_id} bvid={bvid} result={result}")
        logger.info(f"[上传] 成功 segment={segment_id} bvid={bvid}")
        return jsonify({"ok": True, "bvid": bvid, "aid": seg["upload_result"]["aid"]})
    except Exception as e:
        seg["status"] = "ready"
        seg["scheduled_at"] = None  # 清空定时，避免调度器无限重试
        save_segments(segs)
        _log_upload(f"[手动上传] 失败 segment={segment_id}: {e}", level="error")
        logger.error(f"[上传] 失败 segment={segment_id}: {e}")
        return jsonify({"ok": False, "error": str(e)})


# ── API: Import Edited ────────────────────────────────────────────

_EDITED_DIR = None


def _get_edited_dir() -> str:
    """Get the edited videos directory from config."""
    global _EDITED_DIR
    if _EDITED_DIR is None:
        cfg = load_config()
        _EDITED_DIR = cfg.output_dir
    return _EDITED_DIR


@app.route("/api/import-edited", methods=["POST"])
def api_import_edited():
    """Scan /Volumes/mycloud/已剪辑/ for manually placed video files
    and import them as segments."""
    edited_dir = _get_edited_dir()
    if not os.path.isdir(edited_dir):
        return jsonify({"ok": False, "error": f"已剪辑目录不存在: {edited_dir}"}), 400

    existing_segs = load_segments()
    existing_paths = {s["file_path"] for s in existing_segs}

    groups = []
    total_found = 0
    total_imported = 0
    counter = 0
    now_utc = datetime.utcnow().isoformat() + "+00:00"

    # Find ffprobe for optional duration extraction
    ffprobe_path = shutil.which("ffprobe")

    for entry in sorted(os.scandir(edited_dir), key=lambda e: e.name):
        if not entry.is_dir():
            continue
        dir_name = entry.name
        group_files = []

        for file_entry in sorted(os.scandir(entry.path), key=lambda e: e.name):
            if not file_entry.is_file():
                continue
            if not file_entry.name.lower().endswith(".mp4"):
                continue

            file_path = file_entry.path
            file_size = file_entry.stat().st_size
            total_found += 1

            if file_path in existing_paths:
                group_files.append({
                    "file_name": file_entry.name,
                    "file_size": file_size,
                    "game_type": dir_name,
                    "imported": False,
                })
                continue

            # Optional: extract duration via ffprobe
            duration = 0
            if ffprobe_path:
                try:
                    result = subprocess.run(
                        [ffprobe_path, "-v", "error", "-show_entries", "format=duration",
                         "-of", "default=noprint_wrappers=1:nokey=1", file_path],
                        capture_output=True, text=True, timeout=30,
                    )
                    if result.returncode == 0 and result.stdout.strip():
                        duration = float(result.stdout.strip())
                except Exception:
                    pass

            seg_id = f"seg_ed_{int(time.time())}_{counter}"
            counter += 1

            new_seg = {
                "id": seg_id,
                "raw_video_id": "",
                "raw_video_name": f"{dir_name}.mp4",
                "file_name": file_entry.name,
                "file_path": file_path,
                "duration": duration,
                "file_size": file_size,
                "game_type": dir_name,
                "number": 0,
                "title": "",
                "full_name": "",
                "tags": [],
                "status": "draft",
                "created_at": now_utc,
                "upload_result": None,
            }

            existing_segs.append(new_seg)
            existing_paths.add(file_path)
            total_imported += 1

            group_files.append({
                "file_name": file_entry.name,
                "file_size": file_size,
                "game_type": dir_name,
                "imported": True,
            })

        if group_files:
            groups.append({
                "directory": dir_name,
                "files": group_files,
            })

    if counter > 0:
        save_segments(existing_segs)

    return jsonify({
        "ok": True,
        "total_found": total_found,
        "total_imported": total_imported,
        "groups": groups,
    })


# ── API: Zone / Topic ──────────────────────────────────────────────

@app.route("/api/zones")
def api_zones():
    """Return the Bilibili zone/tid tree."""
    return jsonify(get_zone_tree())


@app.route("/api/topics")
def api_topics():
    """Get B站 topics.  ?type_id=xxx (list all) or ?keywords=xxx&type_id=xxx (search)
    Uses golive saved cookies automatically.
    """
    keywords = request.args.get("keywords", "").strip()
    type_id = request.args.get("type_id", type=int)

    if not type_id and not keywords:
        return jsonify([])

    # Auto-load credentials from golive cookies.json
    golive_cookies = _load_golive_cookies()
    sessdata = golive_cookies.get("SESSDATA", "")
    bili_jct = golive_cookies.get("bili_jct", "")
    if not sessdata or not bili_jct:
        return jsonify({"ok": False, "error": "请先通过 golive 登录 B站"})

    try:
        cred = LocalCredential(sessdata=sessdata, bili_jct=bili_jct)
        if keywords:
            topics = search_topics_sync(keywords=keywords, credential=cred)
        else:
            # no keywords: use v2 list API to get ALL activities
            type_pid = type_id
            tid = type2_to_tid(type_id)
            topics = get_available_topics_v2_sync(type_id=tid, type_pid=type_pid, credential=cred)
        # 只保留官方活动
        topics = [t for t in topics if t.get("show_activity_icon")]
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
            "download_dir": cfg.download_dir,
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
    cfg.download_dir = data.get("download_dir", cfg.download_dir)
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

    # Security: only serve files under the configured watch/output directories
    cfg = load_config()
    allowed_prefixes = [os.path.dirname(cfg.watch_dir), os.path.dirname(cfg.output_dir)]
    if not any(video_path.startswith(p) for p in allowed_prefixes):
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


# ── API: Download ────────────────────────────────────────────────────


@app.route("/api/download/parse", methods=["POST"])
def api_download_parse():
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
            cfg = load_config()
            info["download_dir"] = cfg.download_dir
            return jsonify(info)
        finally:
            loop.close()
    except DownloadError as e:
        return jsonify({"error": str(e)})
    except Exception as e:
        logger.error(f"解析失败: {e}")
        return jsonify({"error": f"解析失败: {str(e)}"})


@app.route("/api/download/start", methods=["POST"])
def api_download_start():
    """Start a download task."""
    data = request.get_json(force=True) or {}
    url = data.get("url", "").strip()
    pages = data.get("pages", None)
    quality = data.get("quality", None)
    remove_watermark = data.get("remove_watermark", True)
    watermark_position = data.get("watermark_position", "bottom-right")
    download_dir = data.get("download_dir", "").strip()

    if not url:
        return jsonify({"error": "链接不能为空"})

    cfg = load_config()
    output_dir = download_dir or cfg.download_dir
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
        import uuid
        task_group_id = str(uuid.uuid4())
        task_count = len(pages)

        _download_tasks[task_group_id] = {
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
            "watermark_position": watermark_position,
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
            target=_run_download_task,
            args=(task_group_id, url, cred, output_dir, pages, quality, remove_watermark, watermark_position),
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


@app.route("/api/download/tasks")
def api_download_tasks():
    """Return all download tasks."""
    tasks_list = []
    for t in _download_tasks.values():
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
    tasks_list.sort(key=lambda t: t.get("created_at", ""), reverse=True)
    return jsonify({"tasks": tasks_list})


@app.route("/api/download/task/<task_id>")
def api_download_task(task_id):
    """Return a single download task status."""
    t = _download_tasks.get(task_id)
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


@app.route("/api/download/task/<task_id>/cancel", methods=["POST"])
def api_download_cancel(task_id):
    """Cancel a download task."""
    t = _download_tasks.get(task_id)
    if not t:
        return jsonify({"error": "任务不存在"}), 404
    t["status"] = "cancelled"
    t["completed_at"] = datetime.now().isoformat()
    return jsonify({"ok": True})


@app.route("/api/download/task/<task_id>/retry", methods=["POST"])
def api_download_retry(task_id):
    """Retry a failed download task."""
    t = _download_tasks.get(task_id)
    if not t:
        return jsonify({"error": "任务不存在"}), 404
    if t["status"] != "failed":
        return jsonify({"error": "只能重试失败的任务"})

    t["status"] = "waiting"
    t["progress"] = 0
    t["speed"] = 0
    t["eta"] = 0
    t["error"] = None
    t["completed_at"] = None

    cred = _make_credential()
    thread = threading.Thread(
        target=_run_download_task,
        args=(
            task_id, t["url"], cred, t["download_dir"],
            t["pages"], t["quality"], t["remove_watermark"],
            t.get("watermark_position", "bottom-right"),
        ),
        daemon=True,
    )
    thread.start()

    return jsonify({"ok": True})


# ── API: Downloaded Videos ──────────────────────────────────────────


@app.route("/api/downloaded")
def api_downloaded():
    """Return list of downloaded videos."""
    videos = _load_downloaded_videos()
    videos.sort(key=lambda v: v.get("downloaded_at", ""), reverse=True)
    return jsonify(videos)


@app.route("/api/downloaded/delete", methods=["POST"])
def api_downloaded_delete():
    """Delete a downloaded video (remove metadata and optionally file)."""
    data = request.get_json(force=True) or {}
    file_path = data.get("file_path", "")
    delete_file = data.get("delete_file", False)

    if not file_path:
        return jsonify({"ok": False, "error": "file_path required"})

    videos = _load_downloaded_videos()
    videos = [v for v in videos if v["file_path"] != file_path]
    _save_downloaded_videos(videos)

    if delete_file and os.path.isfile(file_path):
        try:
            os.remove(file_path)
        except Exception as e:
            logger.error(f"删除文件失败: {e}")

    return jsonify({"ok": True})


@app.route("/api/downloaded/screenshot", methods=["GET"])
def api_downloaded_screenshot():
    file_path = request.args.get("path", "")
    if not file_path or not os.path.isfile(file_path):
        return jsonify({"error": "文件不存在"}), 404
    ffmpeg_path = find_ffmpeg()
    if not ffmpeg_path:
        return jsonify({"error": "未找到 ffmpeg"}), 500
    ffprobe_path = shutil.which("ffprobe") or ffmpeg_path
    try:
        probe = subprocess.run(
            [ffprobe_path, "-v", "quiet", "-print_format", "json", "-show_streams", file_path],
            capture_output=True, text=True, timeout=30,
        )
        info = json.loads(probe.stdout)
        width = height = 0
        for s in info.get("streams", []):
            if s.get("codec_type") == "video":
                width = s.get("width", 0)
                height = s.get("height", 0)
        dur_info = json.loads(subprocess.run(
            [ffprobe_path, "-v", "quiet", "-print_format", "json", "-show_format", file_path],
            capture_output=True, text=True, timeout=30,
        ).stdout)
        duration = float(dur_info.get("format", {}).get("duration", 0))
        ts = random.uniform(duration * 0.05, duration * 0.95) if duration > 0 else 5
        fd, shot_path = tempfile.mkstemp(suffix=".jpg")
        os.close(fd)
        subprocess.run(
            [ffmpeg_path, "-ss", str(ts), "-i", file_path, "-vframes", "1", "-q:v", "2", "-y", shot_path],
            check=True, capture_output=True, timeout=60,
        )
        with open(shot_path, "rb") as f:
            img_data = f.read()
        os.remove(shot_path)
        import base64
        b64 = base64.b64encode(img_data).decode()
        return jsonify({"ok": True, "image": f"data:image/jpeg;base64,{b64}", "video_width": width, "video_height": height})
    except Exception as e:
        logger.error(f"截图失败: {e}")
        return jsonify({"error": str(e)}), 500


@app.route("/api/downloaded/watermark", methods=["POST"])
def api_downloaded_watermark():
    """Remove watermark from an already-downloaded video.
    If start_time+duration are set, produces a trimmed clip added to watch_dir.
    """
    data = request.get_json(force=True) or {}
    file_path = data.get("file_path", "")
    watermark_position = data.get("watermark_position", "bottom-right")
    custom_x = data.get("x")
    custom_y = data.get("y")
    custom_w = data.get("w")
    custom_h = data.get("h")
    start_time = float(data.get("start_time", 0))
    duration = float(data.get("duration", 0))

    if not file_path or not os.path.isfile(file_path):
        return jsonify({"ok": False, "error": "文件不存在"})
    ffmpeg_path = find_ffmpeg()
    if not ffmpeg_path:
        return jsonify({"ok": False, "error": "未找到 ffmpeg"})

    is_trim = start_time > 0 or duration > 0
    fd, clean_file = tempfile.mkstemp(suffix=".mp4")
    os.close(fd)

    try:
        success = _remove_bilibili_watermark(
            file_path, clean_file, ffmpeg_path,
            watermark_position=watermark_position,
            delogo_x=custom_x, delogo_y=custom_y,
            delogo_w=custom_w, delogo_h=custom_h,
            start_time=start_time, duration=duration,
        )
        if success:
            if is_trim:
                watch_dir = load_config().watch_dir
                os.makedirs(watch_dir, exist_ok=True)
                out_name = f"{Path(file_path).stem}_clip_{int(start_time)}_{int(start_time + duration)}{Path(file_path).suffix}"
                out_path = str(Path(watch_dir) / out_name)
                shutil.move(clean_file, out_path)
                raws = load_raw_videos()
                st = os.stat(out_path)
                raws.append({
                    "id": f"rv_{int(time.time())}_{len(raws)}",
                    "file_name": Path(out_path).name,
                    "file_path": out_path,
                    "file_size": st.st_size,
                    "status": "pending",
                    "discovered_at": datetime.now().isoformat(),
                    "processed_at": None,
                    "game_type": "",
                    "game_number": 0,
                    "game_title": "",
                })
                save_raw_videos(raws)
                logger.info(f"去水印+截取完成，已添加到待剪辑: {out_path}")
            else:
                os.remove(file_path)
                shutil.move(clean_file, file_path)
                logger.info(f"去水印完成（原地替换）: {file_path}")
            return jsonify({"ok": True})
        else:
            if os.path.isfile(clean_file):
                os.remove(clean_file)
            return jsonify({"ok": False, "error": "去水印失败，请查看服务端日志"})
    except Exception as e:
        if os.path.isfile(clean_file):
            os.remove(clean_file)
        logger.error(f"去水印接口异常: {e}")
        return jsonify({"ok": False, "error": str(e)})


@app.route("/api/log/download")
def api_log_download():
    """Return recent download log content."""
    if not os.path.isfile(_DOWNLOAD_LOG_PATH):
        return jsonify({"lines": []})
    try:
        with open(_DOWNLOAD_LOG_PATH, encoding="utf-8") as f:
            all_lines = f.readlines()
        return jsonify({"lines": all_lines[-200:], "total": len(all_lines)})
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.route("/api/raw-video/<video_id>/delete", methods=["POST"])
def api_raw_video_delete(video_id):
    """Delete a raw video and all its related segments from disk and metadata."""
    raws = load_raw_videos()
    raw = None
    for v in raws:
        if v["id"] == video_id:
            raw = v
            break
    if not raw:
        return jsonify({"ok": False, "error": "视频不存在"}), 404
    raw_path = raw.get("file_path", "")
    if raw_path and os.path.isfile(raw_path):
        try:
            os.remove(raw_path)
        except Exception as e:
            logger.warning(f"删除原视频文件失败: {e}")
    segs = load_segments()
    remaining_segs = []
    deleted_count = 0
    for s in segs:
        if s.get("raw_video_id") == video_id:
            seg_path = s.get("file_path", "")
            if seg_path and os.path.isfile(seg_path):
                try:
                    os.remove(seg_path)
                    deleted_count += 1
                except Exception as e:
                    logger.warning(f"删除分段文件失败: {e}")
        else:
            remaining_segs.append(s)
    save_segments(remaining_segs)
    raw_name = os.path.splitext(raw.get("file_name", ""))[0]
    if raw_name:
        output_dir = load_config().output_dir
        seg_dir = os.path.join(output_dir, raw_name, "segments")
        if os.path.isdir(seg_dir):
            try:
                if not os.listdir(seg_dir):
                    os.rmdir(seg_dir)
                    parent_dir = os.path.dirname(seg_dir)
                    if os.path.isdir(parent_dir) and not os.listdir(parent_dir):
                        os.rmdir(parent_dir)
            except Exception as e:
                logger.warning(f"清理空目录失败: {e}")
    raws = [v for v in raws if v["id"] != video_id]
    save_raw_videos(raws)
    logger.info(f"已删除待剪辑视频 {raw.get('file_name', video_id)} 及 {deleted_count} 个分段")
    return jsonify({"ok": True, "deleted_segments": deleted_count})


# ── API: Side Postings (投稿活动) ────────────────────────────────────

_SIDE_POSTINGS_STATUS_PATH = os.path.join(DATA_DIR, "side_postings_status.json")


def _load_side_postings_status() -> dict:
    if not os.path.isfile(_SIDE_POSTINGS_STATUS_PATH):
        return {}
    try:
        with open(_SIDE_POSTINGS_STATUS_PATH, encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {}


def _save_side_postings_status(status: dict):
    os.makedirs(os.path.dirname(_SIDE_POSTINGS_STATUS_PATH), exist_ok=True)
    with open(_SIDE_POSTINGS_STATUS_PATH, "w", encoding="utf-8") as f:
        json.dump(status, f, indent=2, ensure_ascii=False)


@app.route("/api/side-postings")
def api_side_postings():
    saved_status = _load_side_postings_status()
    activities = []
    for a in POSTINGS_DATA:
        act = dict(a)
        saved = saved_status.get(act["id"], {})
        if isinstance(saved, str):
            act["status"] = saved
        else:
            act["status"] = saved.get("status", act.get("status", "待参加"))
            act["plan"] = saved.get("plan", [])
        activities.append(act)
    return jsonify({"activities": activities})


@app.route("/api/side-postings/status", methods=["POST"])
def api_side_postings_status():
    data = request.get_json(force=True) or {}
    activity_id = data.get("id", "")
    status = data.get("status", "待参加")
    saved = _load_side_postings_status()
    if isinstance(saved.get(activity_id), dict):
        saved[activity_id]["status"] = status
    else:
        saved[activity_id] = status
    _save_side_postings_status(saved)
    return jsonify({"ok": True})


@app.route("/api/side-postings/plan", methods=["POST"])
def api_side_postings_plan():
    data = request.get_json(force=True) or {}
    activity_id = data.get("activity_id", "")
    tiers = data.get("tiers", [])
    saved = _load_side_postings_status()
    if activity_id not in saved:
        saved[activity_id] = {}
    if isinstance(saved[activity_id], str):
        saved[activity_id] = {"status": saved[activity_id]}
    saved[activity_id]["plan"] = tiers
    _save_side_postings_status(saved)
    return jsonify({"ok": True})


# ── API: Sync side data from knowledge base ──────────────────────────


@app.route("/api/side-postings/sync", methods=["POST"])
def api_side_postings_sync():
    """
    Execute scripts/sync_live_data.py --source json to sync activity data from
    bilibili_activity_agent's side_data_sync.json.
    Returns summary of changes.
    """
    script_path = "/Users/springmac/code/videoflow/scripts/sync_live_data.py"
    python_path = "/Users/springmac/code/videoflow/.venv/bin/python3"

    if not os.path.isfile(script_path):
        return jsonify({"ok": False, "error": f"同步脚本不存在: {script_path}"}), 500
    if not os.path.isfile(python_path):
        return jsonify({"ok": False, "error": f"Python 解释器不存在: {python_path}"}), 500

    try:
        result = subprocess.run(
            [python_path, script_path, "--source", "json"],
            capture_output=True,
            text=True,
            timeout=120,
            cwd=os.path.dirname(script_path),
        )
        if result.returncode != 0:
            error_msg = result.stderr.strip() or result.stdout.strip() or f"脚本退出码: {result.returncode}"
            return jsonify({"ok": False, "error": error_msg}), 500

        # Extract summary from stdout
        output = result.stdout.strip()
        # 找到变更摘要部分
        summary_lines = []
        capture = False
        for line in output.split("\n"):
            stripped = line.strip()
            if stripped == "变更摘要":
                capture = True
                continue
            if capture and stripped.startswith("="):
                continue
            if capture and stripped:
                summary_lines.append(line)

        summary = "\n".join(summary_lines) if summary_lines else output

        return jsonify({"ok": True, "summary": summary, "output": output})

    except subprocess.TimeoutExpired:
        return jsonify({"ok": False, "error": "脚本执行超时（120秒）"}), 500
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)}), 500


# ── API: Published Stats (播放量实时查询) ─────────────────────────────


@app.route("/api/published/stats")
def api_published_stats():
    """
    批量查询已发布视频的实时播放量。
    GET /api/published/stats?bvid=BV1xxx&bvid=BV2xxx&bvid=BV3xxx
    返回：{ "stats": { "BV1xxx": {"view": 1234, "danmaku": 56, "like": 78}, ... } }
    使用 B 站公开 API：https://api.bilibili.com/x/web-interface/view?bvid=...
    """
    import requests
    bvids = request.args.getlist("bvid")
    if not bvids:
        return jsonify({"stats": {}})

    stats = {}
    for bvid in bvids:
        try:
            resp = requests.get(
                f"https://api.bilibili.com/x/web-interface/view?bvid={bvid}",
                headers={"User-Agent": "Mozilla/5.0"},
                timeout=5
            )
            data = resp.json()
            if data.get("code") == 0 and data.get("data"):
                vdata = data["data"].get("stat", {})
                stats[bvid] = {
                    "view": vdata.get("view", 0),
                    "danmaku": vdata.get("danmaku", 0),
                    "like": vdata.get("like", 0),
                }
            else:
                stats[bvid] = None
        except Exception:
            stats[bvid] = None

    return jsonify({"stats": stats})


_view_count_logger = logging.getLogger("videoflow.view-count")
_view_count_logger.setLevel(logging.DEBUG)
if not _view_count_logger.handlers:
    _view_count_handler = logging.handlers.RotatingFileHandler(
        os.path.join(DATA_DIR, "logs", "view_count.log"),
        maxBytes=10 * 1024 * 1024,  # 10 MB
        backupCount=5,
        encoding="utf-8",
    )
    _view_count_handler.setFormatter(
        logging.Formatter("[%(asctime)s] %(levelname)s  %(message)s", datefmt="%Y-%m-%d %H:%M:%S")
    )
    _view_count_logger.addHandler(_view_count_handler)
    _view_count_logger.propagate = False


def _log_view_count(level: str, msg: str):
    getattr(_view_count_logger, level, _view_count_logger.info)(msg)


def _truncate_text(text: str, limit: int = 500) -> str:
    """截断文本到 limit 字符，超长时标注已截断，避免日志被超长响应撑爆。"""
    text = str(text or "").strip()
    if len(text) <= limit:
        return text
    return f"{text[:limit]}...(已截断, 原文{len(text)}字符)"


def _get_bilibili_view_counts(bvids: list[str]) -> dict[str, int]:
    """查询B站视频播放次数，返回 {bvid: view_count}。失败返回空dict。

    三类日志：
      - 网络异常 (level=error)  : bvid + 异常类型/信息
      - 业务错误 (level=warning): bvid + 返回 code/message
      - 成功     (level=debug)  : bvid + view 值
    """
    import requests
    result = {}
    ok = 0
    fail = 0
    for bvid in bvids:
        try:
            resp = requests.get(
                f"https://api.bilibili.com/x/web-interface/view?bvid={bvid}",
                headers={"User-Agent": "Mozilla/5.0"},
                timeout=5
            )
            data = resp.json()
            if data.get("code") == 0 and data.get("data"):
                view = data["data"].get("stat", {}).get("view", 0)
                result[bvid] = view
                ok += 1
                _log_view_count("debug", f"[B站播放量] 成功 bvid={bvid} view={view}")
            else:
                code = data.get("code")
                message = data.get("message") or data.get("msg") or ""
                fail += 1
                _log_view_count(
                    "warning",
                    f"[B站播放量] 业务错误 bvid={bvid} code={code} message={message} "
                    f"resp={_truncate_text(resp.text)}",
                )
        except Exception as e:
            fail += 1
            # 网络异常最常见为 resp.json() 解析失败（非 JSON 响应），此时 resp 可能已定义。
            # 安全获取 resp 的状态码与原始文本，防止 resp 未定义引发二次异常。
            resp_status = resp_info = ""
            try:
                resp_status = f"status={resp.status_code}"
                resp_info = f"resp={_truncate_text(resp.text)}"
            except Exception:
                resp_status = resp_info = ""
            _log_view_count(
                "error",
                f"[B站播放量] 网络异常 bvid={bvid} type={type(e).__name__} error={e} "
                f"{resp_status} {resp_info}".rstrip(),
            )
    _log_view_count("info", f"[B站播放量] 查询完成 共{len(bvids)}条 成功{ok}条 失败{fail}条")
    return result


# ── Playback tasks ──────────────────────────────────────────────────

_PLAYBACK_TASKS_PATH = os.path.join(DATA_DIR, "playback_tasks.json")
_playback_processes: dict[str, subprocess.Popen] = {}


def _pid_alive(pid) -> bool:
    """检查 PID 对应的进程是否存活（服务重启后用来感知仍在运行的刷播）。"""
    if not pid:
        return False
    try:
        r = subprocess.run(["ps", "-p", str(pid), "-o", "comm="], capture_output=True, text=True, timeout=5)
        return bool(r.stdout.strip())
    except Exception:
        return False


def _find_orphan_playback_pid() -> int | None:
    """扫描孤儿刷播进程（bilibili_play_v6），返回 PID 或 None。"""
    try:
        r = subprocess.run(
            ["pgrep", "-f", "bilibili_play_v6"],
            capture_output=True, text=True, timeout=5
        )
        for line in r.stdout.strip().splitlines():
            pid = int(line.strip())
            if _pid_alive(pid):
                return pid
    except Exception:
        pass
    return None


def _any_running_playback() -> tuple[str, dict] | None:
    """返回当前正在运行的刷播任务 (key, tasks)，手动或活动刷播都算。

    优先看内存中的进程对象；服务重启后内存丢失，则回退到持久化的 pid 判断；
    若持久化 pid 也丢失，则扫描孤儿 bilibili_play_v6 进程来感知。
    """
    # 1) 内存中正在运行的进程
    for key, proc in list(_playback_processes.items()):
        if proc is not None and proc.poll() is None:
            if key == _MANUAL_PLAYBACK_ID:
                state = _load_manual_playback()
                return key, state.get("tasks", [])
            tasks = _load_playback_tasks()
            entry = tasks.get(key, {})
            return key, entry.get("tasks", [])

    # 2) 服务重启后回退：检查持久化的 pid
    state = _load_manual_playback()
    if state.get("running") and _pid_alive(state.get("pid")):
        return _MANUAL_PLAYBACK_ID, state.get("tasks", [])
    saved_tasks = _load_playback_tasks()
    for key, entry in saved_tasks.items():
        if entry.get("running") and _pid_alive(entry.get("pid")):
            return key, entry.get("tasks", [])

    # 3) 最终回退：pid 也丢了（状态文件被覆盖），扫描孤儿进程
    orphan_pid = _find_orphan_playback_pid()
    if orphan_pid:
        # 修复状态：把 pid 写回去，避免下次再走这条路径
        if state.get("bvs"):
            state["running"] = True
            state["pid"] = orphan_pid
            _save_manual_playback(state)
            return _MANUAL_PLAYBACK_ID, state.get("tasks", [])

    return None


def _playback_log_path(key: str) -> str:
    if key == _MANUAL_PLAYBACK_ID:
        return os.path.join(DATA_DIR, "logs", "playback_manual.log")
    return os.path.join(DATA_DIR, "logs", f"playback_{key}.log")


def _update_progress_from_log(tasks: list[dict], key: str) -> list[dict]:
    """从刷播日志解析每个 BV 的已完成次数，更新 tasks 的 completed。只解析最近一次启动之后的日志。"""
    log_path = _playback_log_path(key)
    if not os.path.isfile(log_path) or not tasks:
        return tasks
    try:
        progress = {}
        with open(log_path, encoding="utf-8", errors="ignore") as f:
            content = f.read()
        # 只保留最近一次 "=== 启动" 之后的日志，避免把上次刷播的进度算进来
        marker = "=== 启动 "
        idx = content.rfind(marker)
        if idx != -1:
            content = content[idx:]
        for line in content.splitlines():
            m = re.search(r"视频:\s*(BV\w+)\s+\((\d+)/(\d+)\)", line)
            if m:
                bv = m.group(1)
                done = int(m.group(2))
                if done > progress.get(bv, 0):
                    progress[bv] = done
        for t in tasks:
            bv = t.get("bv", "")
            if bv in progress:
                t["completed"] = progress[bv]
                if t["completed"] >= t.get("target", 0):
                    t["status"] = "done"
                elif t.get("status") != "done":
                    t["status"] = "running"
    except Exception:
        pass
    return tasks


def _load_playback_tasks() -> dict:
    if not os.path.isfile(_PLAYBACK_TASKS_PATH):
        return {}
    try:
        with open(_PLAYBACK_TASKS_PATH, encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {}


def _save_playback_tasks(tasks: dict):
    os.makedirs(os.path.dirname(_PLAYBACK_TASKS_PATH), exist_ok=True)
    with open(_PLAYBACK_TASKS_PATH, "w", encoding="utf-8") as f:
        json.dump(tasks, f, indent=2, ensure_ascii=False)


@app.route("/api/side-postings/playback/<activity_id>", methods=["GET", "POST"])
def api_playback_tasks(activity_id):
    tasks = _load_playback_tasks()
    if request.method == "GET":
        return jsonify(tasks.get(activity_id, {"tasks": [], "running": False, "last_started": None}))
    data = request.get_json(force=True) or {}
    entry = tasks.setdefault(activity_id, {"tasks": [], "running": False, "last_started": None})
    if "tasks" in data:
        entry["tasks"] = data["tasks"]
    if "running" in data:
        entry["running"] = data["running"]
    _save_playback_tasks(tasks)
    return jsonify({"ok": True})


@app.route("/api/side-postings/playback/<activity_id>/start", methods=["POST"])
def api_playback_start(activity_id):
    tasks = _load_playback_tasks()
    entry = tasks.get(activity_id)
    if not entry or not entry.get("tasks"):
        return jsonify({"ok": False, "error": "请先配置刷播任务"}), 400
    if entry.get("running"):
        return jsonify({"ok": False, "error": "刷播任务已在运行"}), 400

    data = request.get_json(force=True) or {}
    device = data.get("device", "192.168.31.123:5555")

    pending = [t for t in entry["tasks"] if t.get("status") != "done" or (t.get("completed", 0) < t.get("target", 0))]
    if not pending:
        return jsonify({"ok": False, "error": "没有待刷播的视频"}), 400

    urls_parts = []
    for t in pending:
        remaining = t.get("target", 0) - t.get("completed", 0)
        if remaining > 0:
            urls_parts.append(f"{t['bv']}:{remaining}")

    urls_str = ",".join(urls_parts)
    v6_path = "/Users/springmac/code/runoobThings/adb/scripts/bilibili_play_v6"
    if not os.path.isfile(v6_path):
        return jsonify({"ok": False, "error": f"刷播程序不存在: {v6_path}"}), 500

    cmd = [
        v6_path,
        "--urls", urls_str,
        "--mode", "round-robin",
        "--no-switch",
        "--device", device,
    ]

    play_min = data.get("play_min") or 0
    base_rest = data.get("base_rest") or 0
    try:
        play_min = int(play_min)
    except (TypeError, ValueError):
        play_min = 0
    try:
        base_rest = int(base_rest)
    except (TypeError, ValueError):
        base_rest = 0
    if play_min > 0:
        cmd += ["--play-min", str(play_min)]
    if base_rest > 0:
        cmd += ["--base-rest", str(base_rest)]

    for t in entry["tasks"]:
        if t["bv"] in [p["bv"] for p in pending]:
            t["status"] = "running"

    entry["running"] = True
    entry["last_started"] = datetime.now().isoformat()
    _save_playback_tasks(tasks)

    log_dir = os.path.join(DATA_DIR, "logs")
    os.makedirs(log_dir, exist_ok=True)
    log_file = open(os.path.join(log_dir, f"playback_{activity_id}.log"), "a", encoding="utf-8")
    log_file.write(f"\n=== 启动 {datetime.now().isoformat()} ===\n")

    try:
        proc = subprocess.Popen(cmd, stdout=log_file, stderr=subprocess.STDOUT, text=True)
        _playback_processes[activity_id] = proc
        entry["pid"] = proc.pid
        _save_playback_tasks(tasks)
        logger.info(f"刷播启动 activity={activity_id} pid={proc.pid} cmd={' '.join(cmd)}")
    except Exception as e:
        log_file.close()
        entry["running"] = False
        for t in entry["tasks"]:
            if t.get("status") == "running":
                t["status"] = "pending"
        _save_playback_tasks(tasks)
        return jsonify({"ok": False, "error": f"启动失败: {e}"}), 500

    return jsonify({"ok": True, "bv_count": len(pending), "urls": urls_str})


@app.route("/api/side-postings/playback/<activity_id>/stop", methods=["POST"])
def api_playback_stop(activity_id):
    proc = _playback_processes.pop(activity_id, None)
    if proc and proc.poll() is None:
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except Exception:
            proc.kill()
    # 如果内存中没找到进程，尝试杀孤儿进程
    if not proc or proc.poll() is not None:
        orphan_pid = _find_orphan_playback_pid()
        if orphan_pid:
            try:
                os.kill(orphan_pid, 15)
            except ProcessLookupError:
                pass
    tasks = _load_playback_tasks()
    entry = tasks.get(activity_id)
    if entry:
        entry["running"] = False
        entry["pid"] = None
        for t in entry.get("tasks", []):
            if t.get("status") == "running":
                t["status"] = "stopped"
        _save_playback_tasks(tasks)
    return jsonify({"ok": True})


@app.route("/api/side-postings/playback/<activity_id>/status")
def api_playback_status(activity_id):
    proc = _playback_processes.get(activity_id)
    running = proc is not None and proc.poll() is None
    if not running:
        saved = _load_playback_tasks()
        entry = saved.get(activity_id, {})
        running = entry.get("running") and _pid_alive(entry.get("pid"))
    tasks = _load_playback_tasks()
    entry = tasks.get(activity_id, {"tasks": []})
    if entry.get("running") != running:
        entry["running"] = running
        if not running:
            entry["pid"] = None
        _save_playback_tasks(tasks)
    task_list = []
    for t in entry.get("tasks", []):
        bv = t.get("bv", "")
        target = t.get("target", 0)
        completed = t.get("completed", 0)
        status = t.get("status", "pending")
        task_list.append({"bv": bv, "target": target, "completed": completed, "status": status})
    task_list = _update_progress_from_log(task_list, activity_id)
    return jsonify({"running": running, "tasks": task_list, "last_started": entry.get("last_started")})


@app.route("/api/side-postings/playback/<activity_id>/log")
def api_playback_log(activity_id):
    log_path = os.path.join(DATA_DIR, "logs", f"playback_{activity_id}.log")
    if not os.path.isfile(log_path):
        return jsonify({"lines": []})
    try:
        with open(log_path, encoding="utf-8") as f:
            all_lines = f.readlines()
        return jsonify({"lines": all_lines[-100:]})
    except Exception as e:
        return jsonify({"error": str(e)}), 500


# ── API: Manual Playback (手动刷播) ─────────────────────────────────

_MANUAL_PLAYBACK_ID = "__manual__"
_MANUAL_PLAYBACK_PATH = os.path.join(DATA_DIR, "manual_playback.json")
_manual_playback_state: dict = {"running": False, "bvs": [], "target": 30, "device": "", "tasks": [], "last_started": None}


def _adb_exec(args: list[str]) -> str:
    """执行 adb 命令，返回合并输出。"""
    try:
        r = subprocess.run(["adb"] + args, capture_output=True, text=True, timeout=30)
        return (r.stdout or "") + (r.stderr or "")
    except FileNotFoundError:
        return "未找到 adb 命令"
    except Exception as e:
        return str(e)


def _convert_wire_port_to_5555(device: str, wire_port: str) -> tuple[str, str]:
    """将无线调试随机端口转换为固定 5555 端口。

    流程：adb connect IP:port → adb -s IP:port tcpip 5555 → adb connect IP:5555
    返回 (目标设备, 错误信息)
    """
    ip = device.split(":")[0].strip()
    if not ip:
        return "", "设备 IP 无效"
    if not wire_port or not wire_port.isdigit():
        return "", "无线调试端口无效"

    random_addr = f"{ip}:{wire_port}"
    fixed_addr = f"{ip}:5555"

    out = _adb_exec(["connect", random_addr])
    logger.info(f"adb connect {random_addr}: {out.strip()}")
    if "connected" not in out.lower() and "failed" in out.lower():
        return "", f"连接 {random_addr} 失败: {out.strip()}"

    out = _adb_exec(["-s", random_addr, "tcpip", "5555"])
    logger.info(f"adb -s {random_addr} tcpip 5555: {out.strip()}")
    time.sleep(3)

    out = _adb_exec(["connect", fixed_addr])
    logger.info(f"adb connect {fixed_addr}: {out.strip()}")
    return fixed_addr, ""


def _load_manual_playback() -> dict:
    if os.path.isfile(_MANUAL_PLAYBACK_PATH):
        try:
            with open(_MANUAL_PLAYBACK_PATH, encoding="utf-8") as f:
                return json.load(f)
        except Exception:
            pass
    return _manual_playback_state


def _save_manual_playback(state: dict):
    os.makedirs(os.path.dirname(_MANUAL_PLAYBACK_PATH), exist_ok=True)
    with open(_MANUAL_PLAYBACK_PATH, "w", encoding="utf-8") as f:
        json.dump(state, f, indent=2, ensure_ascii=False)


@app.route("/api/manual-playback/status")
def api_manual_playback_status():
    running_info = _any_running_playback()
    running = running_info is not None
    state = _load_manual_playback()
    device = state.get("device", "")
    online = False
    level = None
    charging = False
    if device:
        online = _adb_device_online(device)
        level = _pb_device_status.get("level")
        charging = _pb_device_status.get("charging", False)

    if running_info:
        key, tasks = running_info
        tasks = _update_progress_from_log(list(tasks), key)
        last_started = state.get("last_started")
        if key != _MANUAL_PLAYBACK_ID:
            saved = _load_playback_tasks()
            entry = saved.get(key, {})
            last_started = entry.get("last_started")
        return jsonify({
            "running": True,
            "source_key": key,
            "is_manual": key == _MANUAL_PLAYBACK_ID,
            "bvs": state.get("bvs", []),
            "target": state.get("target", 30),
            "device": device,
            "device_online": online,
            "battery_level": level,
            "battery_charging": charging,
            "tasks": tasks,
            "last_started": last_started,
            "initial_views": state.get("initial_views", {}),
        })

    return jsonify({
        "running": False,
        "source_key": None,
        "is_manual": True,
        "bvs": state.get("bvs", []),
        "target": state.get("target", 30),
        "device": device,
        "device_online": online,
        "battery_level": level,
        "battery_charging": charging,
        "tasks": state.get("tasks", []),
        "last_started": state.get("last_started"),
        "initial_views": state.get("initial_views", {}),
    })


@app.route("/api/manual-playback/views")
def api_manual_playback_views():
    """查询当前播放次数（手动触发，避免频繁调用限流）"""
    state = _load_manual_playback()
    bvs = state.get("bvs", [])
    if not bvs:
        return jsonify({"views": {}})
    views = _get_bilibili_view_counts(bvs)
    _log_view_count("info", f"[B站播放量] api_manual_playback_views 请求 {len(bvs)} 条 成功 {len(views)} 条 失败 {len(bvs) - len(views)} 条")
    return jsonify({"views": views})


@app.route("/api/manual-playback/start", methods=["POST"])
def api_manual_playback_start():
    if _any_running_playback():
        return jsonify({"ok": False, "error": "已有刷播任务在运行，请先停止"}), 400

    data = request.get_json(force=True) or {}
    bvs = data.get("bvs", [])
    target = int(data.get("target") or 30)
    device = (data.get("device") or "").strip()
    wire_port = (data.get("wire_port") or "").strip()

    bvs = [b.strip() for b in bvs if b.strip()]
    if not bvs:
        return jsonify({"ok": False, "error": "请填写至少一个 BV 码"}), 400

    if not device:
        device = "192.168.31.123:5555"

    # 解析最终设备地址
    final_device = device
    if wire_port:
        # 显式填写了无线调试端口，优先使用：连接随机端口 → tcpip 5555
        final_device, err = _convert_wire_port_to_5555(device, wire_port)
        if err:
            return jsonify({"ok": False, "error": err}), 400
    elif ":" in device:
        ip, port = device.rsplit(":", 1)
        if port == "5555":
            # 已是固定端口，直接尝试连接
            out = _adb_exec(["connect", device])
            logger.info(f"adb connect {device}: {out.strip()}")
        else:
            # IP:随机端口，自动转为 5555
            final_device, err = _convert_wire_port_to_5555(device, str(port))
            if err:
                return jsonify({"ok": False, "error": err}), 400
    else:
        # 无冒号：纯 IP 或串号。纯 IP 视为固定端口，串号直接使用
        if device.replace(".", "").isdigit():
            final_device = f"{device}:5555"
            out = _adb_exec(["connect", final_device])
            logger.info(f"adb connect {final_device}: {out.strip()}")

    urls_parts = [f"{bv}:{target}" for bv in bvs]
    urls_str = ",".join(urls_parts)

    v6_path = "/Users/springmac/code/runoobThings/adb/scripts/bilibili_play_v6"
    if not os.path.isfile(v6_path):
        return jsonify({"ok": False, "error": f"刷播程序不存在: {v6_path}"}), 500

    cmd = [
        v6_path,
        "--urls", urls_str,
        "--mode", "round-robin",
        "--no-switch",
        "--device", final_device,
    ]

    play_min = data.get("play_min") or 0
    base_rest = data.get("base_rest") or 0
    try:
        play_min = int(play_min)
    except (TypeError, ValueError):
        play_min = 0
    try:
        base_rest = int(base_rest)
    except (TypeError, ValueError):
        base_rest = 0
    if play_min > 0:
        cmd += ["--play-min", str(play_min)]
    if base_rest > 0:
        cmd += ["--base-rest", str(base_rest)]

    state = _load_manual_playback()
    state["bvs"] = bvs
    state["target"] = target
    state["device"] = final_device
    state["tasks"] = [{"bv": bv, "target": target, "completed": 0, "status": "pending"} for bv in bvs]
    state["running"] = True
    state["last_started"] = datetime.now().isoformat()
    # 记录刷播前的播放次数
    try:
        state["initial_views"] = _get_bilibili_view_counts(bvs)
        _log_view_count("info", f"[B站播放量] api_manual_playback_start 记录 initial_views 请求 {len(bvs)} 条 成功 {len(state['initial_views'])} 条 失败 {len(bvs) - len(state['initial_views'])} 条")
    except Exception as e:
        state["initial_views"] = {}
        _log_view_count("error", f"[B站播放量] api_manual_playback_start 记录 initial_views 异常 type={type(e).__name__} error={e}")
    _save_manual_playback(state)

    log_dir = os.path.join(DATA_DIR, "logs")
    os.makedirs(log_dir, exist_ok=True)
    log_file = open(os.path.join(log_dir, "playback_manual.log"), "a", encoding="utf-8")
    log_file.write(f"\n=== 启动 {datetime.now().isoformat()} ===\n")

    try:
        proc = subprocess.Popen(cmd, stdout=log_file, stderr=subprocess.STDOUT, text=True)
        _playback_processes[_MANUAL_PLAYBACK_ID] = proc
        state["pid"] = proc.pid
        _save_manual_playback(state)
        logger.info(f"手动刷播启动 device={final_device} pid={proc.pid} cmd={' '.join(cmd)}")
    except Exception as e:
        log_file.close()
        state["running"] = False
        _save_manual_playback(state)
        return jsonify({"ok": False, "error": f"启动失败: {e}"}), 500

    return jsonify({"ok": True, "device": final_device, "bv_count": len(bvs), "urls": urls_str})


@app.route("/api/manual-playback/stop", methods=["POST"])
def api_manual_playback_stop():
    stopped = []
    for key, proc in list(_playback_processes.items()):
        if proc and proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=5)
            except Exception:
                proc.kill()
            stopped.append(key)

    # 如果内存中没找到进程，尝试杀孤儿进程
    if not stopped:
        orphan_pid = _find_orphan_playback_pid()
        if orphan_pid:
            try:
                os.kill(orphan_pid, 15)  # SIGTERM
                stopped.append(_MANUAL_PLAYBACK_ID)
            except ProcessLookupError:
                pass

    state = _load_manual_playback()
    state["running"] = False
    state["pid"] = None
    for t in state.get("tasks", []):
        if t.get("status") == "running":
            t["status"] = "stopped"
    _save_manual_playback(state)
    return jsonify({"ok": True, "stopped": stopped})


@app.route("/api/manual-playback/log")
def api_manual_playback_log():
    log_path = os.path.join(DATA_DIR, "logs", "playback_manual.log")
    if not os.path.isfile(log_path):
        return jsonify({"lines": []})
    try:
        with open(log_path, encoding="utf-8") as f:
            all_lines = f.readlines()
        return jsonify({"lines": all_lines[-100:]})
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.route("/api/manual-playback/connect", methods=["POST"])
def api_manual_playback_connect():
    """独立设备连接：填写无线调试随机端口，自动转为固定 5555 并建立 adb 连接。

    流程：adb connect IP:随机端口 → adb tcpip 5555 → adb connect IP:5555
    """
    data = request.get_json(force=True) or {}
    device = (data.get("device") or "").strip()
    wire_port = (data.get("wire_port") or "").strip()
    if not device:
        return jsonify({"ok": False, "error": "请填写设备地址"}), 400
    if not wire_port:
        return jsonify({"ok": False, "error": "请填写无线调试端口"}), 400

    final_device, err = _convert_wire_port_to_5555(device, wire_port)
    if err:
        return jsonify({"ok": False, "error": err}), 400

    # 保存设备，供断连监控与电量检测使用
    state = _load_manual_playback()
    state["device"] = final_device
    _save_manual_playback(state)
    logger.info(f"[刷播监控] 设备连接成功并保存: {final_device}")
    return jsonify({"ok": True, "device": final_device})


@app.route("/api/manual-playback/device-status")
def api_manual_playback_device_status():
    """返回当前刷播设备的连接与电量状态（由后台监控线程缓存）。"""
    return jsonify(dict(_pb_device_status))


# ── 刷播设备监控：断连检测 + 电量检测 + 飞书提醒 ─────────────────────

_GOLIVE_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", "..", "..", "golive"))

_pb_device_status: dict = {"online": False, "level": None, "charging": False, "last_check": None}
_pb_monitor_state: dict = {"offline_notified": False}
_pb_battery_state: dict = {"low_notified": False, "high_notified": False}
_pb_monitor_started = False

_PLAYBACK_MONITOR_INTERVAL = 1800   # 连接检查间隔（秒，30 分钟一次）
_PLAYBACK_BATTERY_INTERVAL = 1800   # 电量检测间隔（30 分钟）


def _send_feishu(content: str) -> bool:
    """复用 golive 的 feishu_utils 发送飞书通知。失败仅记录日志，不抛异常。"""
    try:
        sys.path.insert(0, _GOLIVE_DIR)
        from feishu_utils import send_feishu_notification as _send
        return _send(content)
    except Exception as e:
        logger.warning(f"[刷播监控] 飞书通知发送失败: {e}")
        return False


def _get_playback_device() -> str:
    """返回当前保存的刷播设备地址（IP:端口）。"""
    try:
        state = _load_manual_playback()
        return (state.get("device") or "").strip()
    except Exception:
        return ""


def _adb_device_online(device: str) -> bool:
    """检查设备是否处于 adb device 状态。"""
    try:
        r = subprocess.run(["adb", "devices"], capture_output=True, text=True, timeout=15)
        for line in (r.stdout or "").splitlines():
            parts = line.split()
            if len(parts) >= 2 and parts[0] == device and parts[1] == "device":
                return True
    except Exception:
        pass
    return False


def _get_battery_info(device: str):
    """读取设备电量。返回 (level, charging)。失败返回 (None, False)。"""
    try:
        r = subprocess.run(
            ["adb", "-s", device, "shell", "dumpsys", "battery"],
            capture_output=True, text=True, timeout=15,
        )
        out = r.stdout or ""
        level = None
        status = None
        for line in out.splitlines():
            line = line.strip()
            if line.startswith("level:"):
                level = int(line.split(":")[1].strip())
            elif line.startswith("status:"):
                status = int(line.split(":")[1].strip())
        # status: 1=unknown, 2=charging, 3=discharging, 4=not charging, 5=full
        charging = status in (2, 5)
        return level, charging
    except Exception:
        return None, False


def _playback_device_monitor_loop():
    """后台线程：每 30 秒检查刷播设备连接。断连时自动重连并飞书提醒。"""
    logger.info("[刷播监控] 设备连接监控线程已启动（每 30 分钟检查）")
    while True:
        try:
            device = _get_playback_device()
            if device:
                online = _adb_device_online(device)
                if online:
                    # 恢复连接，重置提醒状态
                    if _pb_monitor_state.get("offline_notified"):
                        logger.info(f"[刷播监控] 设备 {device} 已恢复连接")
                    _pb_monitor_state["offline_notified"] = False
                    _pb_device_status.update({"online": True, "last_check": datetime.now().isoformat()})
                else:
                    # 尝试自动重连（仅对 IP:端口 设备）
                    if ":" in device:
                        _adb_exec(["connect", device])
                        time.sleep(3)
                        online = _adb_device_online(device)
                    _pb_device_status.update({"online": online, "last_check": datetime.now().isoformat()})
                    if not online and not _pb_monitor_state.get("offline_notified"):
                        _send_feishu(f"【刷播监控】设备 {device} 连接断开且重连失败！请检查手机网络/无线调试设置。")
                        logger.warning(f"[刷播监控] 设备 {device} 断连，已发送飞书提醒")
                        _pb_monitor_state["offline_notified"] = True
        except Exception as e:
            logger.warning(f"[刷播监控] 连接检查异常（已捕获）: {e}")
        time.sleep(_PLAYBACK_MONITOR_INTERVAL)


def _playback_battery_loop():
    """后台线程：每 30 分钟检测刷播设备电量，按阈值飞书提醒。"""
    logger.info("[刷播监控] 电量检测线程已启动（每 30 分钟）")
    time.sleep(60)  # 首次延迟，避开服务启动
    while True:
        try:
            device = _get_playback_device()
            if device and _adb_device_online(device):
                level, charging = _get_battery_info(device)
                _pb_device_status.update({"level": level, "charging": charging, "last_check": datetime.now().isoformat()})
                if level is None:
                    continue
                if level < 30 and not charging and not _pb_battery_state.get("low_notified"):
                    _send_feishu(f"【刷播监控】设备 {device} 电量过低：{level}%，当前未充电！请尽快充电。")
                    logger.info(f"[刷播监控] 电量过低提醒: {level}%")
                    _pb_battery_state["low_notified"] = True
                elif level >= 30 or charging:
                    _pb_battery_state["low_notified"] = False
                if level > 80 and charging and not _pb_battery_state.get("high_notified"):
                    _send_feishu(f"【刷播监控】设备 {device} 电量已达 {level}%，仍处于充电状态，可拔掉充电器。")
                    logger.info(f"[刷播监控] 电量充足提醒: {level}%")
                    _pb_battery_state["high_notified"] = True
                elif level <= 80 or not charging:
                    _pb_battery_state["high_notified"] = False
        except Exception as e:
            logger.warning(f"[刷播监控] 电量检查异常（已捕获）: {e}")
        time.sleep(_PLAYBACK_BATTERY_INTERVAL)


def _start_playback_monitor_thread():
    """启动刷播设备监控后台线程（幂等，只启动一次）。"""
    global _pb_monitor_started
    if _pb_monitor_started:
        return
    _pb_monitor_started = True
    threading.Thread(target=_playback_device_monitor_loop, daemon=True).start()
    threading.Thread(target=_playback_battery_loop, daemon=True).start()


# ── API: B站活动收益 ──────────────────────────────────────────────


def _earnings_session():
    import requests as _rq

    cookies = _load_golive_cookies()
    if not cookies.get("SESSDATA"):
        return None
    sess = _rq.Session()
    for k, v in cookies.items():
        sess.cookies.set(k, v)
    sess.headers.update({
        "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36",
        "Referer": "https://pay.bilibili.com/",
        "Origin": "https://pay.bilibili.com",
    })
    return sess


def _fetch_earnings_records(sess, limit):
    """从「贝壳交易记录-转入」接口分页拉取收益记录。
    返回 (items, total)，items 为列表[{activity_name, amount, time}]。
    """
    import requests as _rq
    import datetime as _dt

    page_size = 20
    current_page = 1
    total_count = None
    items = []

    now = _dt.datetime.now()
    begin_time = "2020-01-01 00:00:00"
    end_time = now.strftime("%Y-%m-%d %H:%M:%S")

    while True:
        ts_ms = int(_dt.datetime.now().timestamp() * 1000)
        payload = {
            "currentPage": current_page,
            "pageSize": page_size,
            "traceId": ts_ms,
            "timestamp": ts_ms,
            "sdkVersion": "1.0.0",
            "beginTime": begin_time,
            "endTime": end_time,
        }
        resp = sess.post(
            "https://pay.bilibili.com/bk/brokerage/v2/listForRechargeRecord",
            json=payload,
            timeout=15,
        )
        body = resp.json()
        if body.get("code") != 0:
            raise RuntimeError(body.get("message", "B站接口返回错误"))
        data = body.get("data") or {}
        page = data.get("page") or {}
        total_count = page.get("totalCount", total_count)
        result = data.get("result") or []
        for r in result:
            try:
                brokerage = float(r.get("brokerage") or 0)
                create_time = int(r.get("createTime") or 0)
            except (TypeError, ValueError):
                continue
            items.append({
                "activity_name": r.get("productName", ""),
                "amount": int(round(brokerage * 100)),
                "time": int(create_time // 1000),
            })
        total_page = page.get("totalPage") or 1
        # 达到目标条数或没有更多数据则停止翻页
        if len(items) >= limit:
            break
        if not result or current_page >= total_page:
            break
        current_page += 1

    return items, total_count


# ── 收益缓存：首次全量 + 后续增量同步 ─────────────────────────────


_EARNINGS_CACHE_PATH = os.path.join(DATA_DIR, "earnings_cache.json")
_EARNINGS_INCREMENTAL_MAX_PAGES = 200   # 单次增量最多翻 200 页（4000 条），防止异常死循环


def _earnings_cache_load():
    """读取收益缓存文件；不存在或解析失败返回空列表。"""
    try:
        with open(_EARNINGS_CACHE_PATH, "r", encoding="utf-8") as f:
            data = json.load(f)
        if isinstance(data, list):
            return data
    except (OSError, ValueError):
        pass
    return []


def _earnings_cache_save(records):
    """原子写回缓存文件：先写临时文件再 os.replace，避免写坏。"""
    os.makedirs(os.path.dirname(_EARNINGS_CACHE_PATH), exist_ok=True)
    tmp_path = _EARNINGS_CACHE_PATH + ".tmp"
    with open(tmp_path, "w", encoding="utf-8") as f:
        json.dump(records, f, ensure_ascii=False)
    os.replace(tmp_path, _EARNINGS_CACHE_PATH)


def _record_to_cache_entry(r):
    """把接口 result 单条记录转为缓存条目结构。"""
    brokerage = float(r.get("brokerage") or 0)
    create_time = int(r.get("createTime") or 0)
    return {
        "orderNo": r.get("orderNo", ""),
        "activity_name": r.get("productName", ""),
        "amount": int(round(brokerage * 100)),
        "time": int(create_time // 1000),
        "brokerage": brokerage,
        "createTime": create_time,
        "ctime": r.get("ctime", ""),
        "customerName": r.get("customerName", ""),
    }


def _entry_is_empty(entry):
    """判断是否为完全为空的脏条目（接口末尾可能返回占位记录）。"""
    return (
        not entry.get("orderNo")
        and not entry.get("activity_name")
        and not entry.get("amount")
        and not entry.get("time")
    )


def _earnings_merge(cache, new_records):
    """把新记录按 orderNo 去重合并进缓存，保持按 time 降序。
    已有 orderNo 的条目以新数据覆盖（字段更新）。返回合并后的新列表。
    """
    by_no = {}
    for rec in cache:
        no = rec.get("orderNo") or ""
        if no:
            by_no[no] = rec
    # 无 orderNo 的已存在记录
    no_no_records = [rec for rec in cache if not (rec.get("orderNo") or "")]

    for rec in new_records:
        no = rec.get("orderNo") or ""
        if no:
            by_no[no] = rec
        else:
            # 无 orderNo：按 (time, amount, activity_name) 判重，避免与已有无 orderNo 记录重复
            key = (rec.get("time"), rec.get("amount"), rec.get("activity_name"))
            if not any(
                (x.get("time"), x.get("amount"), x.get("activity_name")) == key
                for x in no_no_records
            ):
                no_no_records.append(rec)

    merged = list(by_no.values()) + no_no_records
    merged.sort(key=lambda x: (x.get("time") or 0), reverse=True)
    return merged


def _earnings_full_sync(sess):
    """首次全量同步：翻页拉取全部原始记录，写入缓存。返回 (merged_cache, total_count)。"""
    import datetime as _dt

    page_size = 20
    current_page = 1
    total_count = None
    raw_records = []

    now = _dt.datetime.now()
    begin_time = "2020-01-01 00:00:00"
    end_time = now.strftime("%Y-%m-%d %H:%M:%S")

    while True:
        ts_ms = int(_dt.datetime.now().timestamp() * 1000)
        payload = {
            "currentPage": current_page,
            "pageSize": page_size,
            "traceId": ts_ms,
            "timestamp": ts_ms,
            "sdkVersion": "1.0.0",
            "beginTime": begin_time,
            "endTime": end_time,
        }
        resp = sess.post(
            "https://pay.bilibili.com/bk/brokerage/v2/listForRechargeRecord",
            json=payload,
            timeout=15,
        )
        body = resp.json()
        if body.get("code") != 0:
            raise RuntimeError(body.get("message", "B站接口返回错误"))
        data = body.get("data") or {}
        page = data.get("page") or {}
        total_count = page.get("totalCount", total_count)
        result = data.get("result") or []
        raw_records.extend(result)
        total_page = page.get("totalPage") or 1
        if not result or current_page >= total_page or len(raw_records) >= (total_count or 0):
            break
        current_page += 1

    cache = []
    for r in raw_records:
        entry = _record_to_cache_entry(r)
        # 跳过完全为空的脏记录（如接口末尾的占位条目）
        if _entry_is_empty(entry):
            continue
        cache.append(entry)
    cache = _earnings_merge([], cache)
    _earnings_cache_save(cache)
    return cache, total_count


def _earnings_incremental_sync(sess, cache):
    """后续增量同步：翻页直到出现与缓存重复的记录，合并新记录。
    返回 (merged_cache, total_count)。
    """
    import datetime as _dt

    cache_by_no = {rec.get("orderNo"): rec for rec in cache if rec.get("orderNo")}
    merged = list(cache)
    page_size = 20
    current_page = 1
    total_count = None

    now = _dt.datetime.now()
    begin_time = "2020-01-01 00:00:00"
    end_time = now.strftime("%Y-%m-%d %H:%M:%S")

    while current_page <= _EARNINGS_INCREMENTAL_MAX_PAGES:
        ts_ms = int(_dt.datetime.now().timestamp() * 1000)
        payload = {
            "currentPage": current_page,
            "pageSize": page_size,
            "traceId": ts_ms,
            "timestamp": ts_ms,
            "sdkVersion": "1.0.0",
            "beginTime": begin_time,
            "endTime": end_time,
        }
        resp = sess.post(
            "https://pay.bilibili.com/bk/brokerage/v2/listForRechargeRecord",
            json=payload,
            timeout=15,
        )
        body = resp.json()
        if body.get("code") != 0:
            raise RuntimeError(body.get("message", "B站接口返回错误"))
        data = body.get("data") or {}
        page = data.get("page") or {}
        total_count = page.get("totalCount", total_count)
        result = data.get("result") or []

        # 本页所有条目（含重复，用于合并时字段覆盖）
        page_entries = []
        has_duplicate = False
        for r in result:
            entry = _record_to_cache_entry(r)
            if _entry_is_empty(entry):
                continue
            no = entry.get("orderNo") or ""
            if no and no in cache_by_no:
                has_duplicate = True
            if not no:
                # 无 orderNo：按 (time, amount, activity_name) 判重，避免重复插入
                key = (entry.get("time"), entry.get("amount"), entry.get("activity_name"))
                if any(
                    (x.get("time"), x.get("amount"), x.get("activity_name")) == key
                    for x in merged
                ):
                    continue
            page_entries.append(entry)

        # 合并本页条目（_earnings_merge 会按 orderNo 去重并以新数据覆盖）
        if page_entries:
            merged = _earnings_merge(merged, page_entries)

        # 出现重复 → 停止
        if has_duplicate:
            break
        # 本页为空或已是最后一页 → 停止
        total_page = page.get("totalPage") or 1
        if not result or current_page >= total_page:
            break
        current_page += 1

    _earnings_cache_save(merged)
    return merged, total_count


@app.route("/api/earnings/shell", methods=["POST"])
def api_earnings_shell():
    """
    拉取 B站活动收益明细（首次全量 + 后续增量同步）。
    请求体可选：{ "limit": 100, "full": true }
      - full=true 强制执行全量同步（重建缓存）
    返回：{ "ok": true, "total": 92, "items": [ {activity_name, amount, time}, ... ] }
    """
    import requests as _rq

    sess = _earnings_session()
    if sess is None:
        return jsonify({"ok": False, "error": "未找到本地 B站登录凭证（golive/cookies.json）"}), 400

    data = request.get_json(force=True) or {}
    full = bool(data.get("full", False))
    try:
        cache = _earnings_cache_load()
        if full or not cache:
            items, total = _earnings_full_sync(sess)
        else:
            items, total = _earnings_incremental_sync(sess, cache)
    except _rq.RequestException as e:
        return jsonify({"ok": False, "error": f"网络请求失败: {e}"}), 500
    except Exception as e:
        return jsonify({"ok": False, "error": f"解析失败: {e}"}), 500

    # 返回结构不变：items=完整缓存列表，total=len(items)
    return jsonify({"ok": True, "total": len(items), "items": items, "fetched_at": int(time.time())})



# ── Download Background Runner ──────────────────────────────────────


def _run_download_task(
    task_id: str,
    url: str,
    cred: Credential,
    output_dir: str,
    pages: list[int],
    quality: int | None,
    remove_watermark: bool,
    watermark_position: str = "bottom-right",
):
    """Run download in a background thread."""
    task = _download_tasks.get(task_id)
    if not task:
        return

    ffmpeg_path = find_ffmpeg()
    downloader = BiliDownloader(
        output_dir=output_dir,
        credential=cred,
        ffmpeg_path=ffmpeg_path,
        remove_watermark=remove_watermark,
        watermark_position=watermark_position,
    )

    task["status"] = "downloading"
    start_time = time.time()
    last_progress = 0
    last_time = start_time
    page_count = len(pages)
    page_index = [0]  # mutable counter for current page

    def on_progress(status):
        nonlocal last_progress, last_time
        if task_id not in _download_tasks:
            downloader.cancel()
            return

        t = _download_tasks[task_id]
        if status["type"] == "progress":
            now = time.time()
            # Overall progress = (completed pages + current page progress) / total pages
            p = (page_index[0] + status["value"]) / page_count if page_count > 0 else status["value"]
            t["progress"] = p
            dt = now - last_time
            if dt > 0.5:
                dp = p - last_progress
                if dp > 0:
                    t["speed"] = int(dp * 1024 * 1024 / dt)
                if t.get("speed", 0) > 0:
                    remaining = (1 - p)
                    t["eta"] = int(remaining * (dt / dp)) if dp > 0 else 0
                last_progress = p
                last_time = now
        elif status["type"] == "status":
            t["message"] = status["message"]
        elif status["type"] == "page_complete":
            page_index[0] += 1
            t["completed_count"] = page_index[0]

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

        # Record to downloaded metadata
        for r in results:
            _add_downloaded_video(r["file"], r["title"], url, str(quality or ""))

    except DownloadError as e:
        task["status"] = "failed"
        task["error"] = str(e)
        task["completed_at"] = datetime.now().isoformat()
    except Exception as e:
        task["status"] = "failed"
        task["error"] = str(e)
        task["completed_at"] = datetime.now().isoformat()
        logger.error(f"下载任务 {task_id} 失败: {e}")


# ── Scheduler: 定时上传 ─────────────────────────────────────────────

_scheduler_started = False
_shell_income_started = False


_SHELL_INCOME_INTERVAL = 1800        # 每 30 分钟检查一次贝壳收益到账
_SHELL_INCOME_FIRST_DELAY = 10       # 服务启动后延迟 10s 再跑第一次，避免启动瞬间抢资源


def _shell_income_check_once():
    """执行一次贝壳收益到账检查（复用 scripts/check_shell_income.py 的 run_check）。
    任何异常仅打印日志，不抛出，不影响主服务。返回新增条数（无新增为 0）。
    """
    try:
        script_dir = os.path.join(os.path.dirname(__file__), "..", "..", "..", "scripts")
        sys.path.insert(0, os.path.abspath(script_dir))
        import check_shell_income as _m
        has_new, count, _reason = _m.run_check()
        return count if has_new else 0
    except Exception as e:
        logger.warning(f"[贝壳收益] 检查异常: {e}")
        return 0


def _shell_income_loop():
    """后台线程：每 30 分钟调用一次贝壳收益到账检查。
    线程内捕获所有异常，保证不会导致主服务崩溃。
    """
    global _shell_income_started
    logger.info("[贝壳收益] 定时检查线程已启动（每 30 分钟）")
    # 首次延迟，避开服务启动瞬间的资源竞争
    time.sleep(_SHELL_INCOME_FIRST_DELAY)
    while True:
        try:
            n = _shell_income_check_once()
            if n:
                logger.info(f"[贝壳收益] 新增 {n} 条到账，已发送飞书通知")
        except Exception as e:
            logger.warning(f"[贝壳收益] 定时检查异常（已捕获，不影响主服务）: {e}")
        time.sleep(_SHELL_INCOME_INTERVAL)


def _start_shell_income_thread():
    """启动贝壳收益定时检查后台线程（幂等，只启动一次）。"""
    global _shell_income_started
    if _shell_income_started:
        return
    _shell_income_started = True
    t = threading.Thread(target=_shell_income_loop, daemon=True)
    t.start()

# 截图清理计数器：每次循环加 1，满 120 次（约 1 小时，循环间隔 30 秒）执行一次清理
_scheduler_cleanup_counter = 0


def _cleanup_old_screenshots():
    """删除已上传超过 5 天的视频的截图缓存。"""
    try:
        segs = load_segments()
        now = datetime.now()
        cutoff = now - timedelta(days=5)
        cleaned_count = 0

        for s in segs:
            # 只处理已上传的 segment
            upload_result = s.get("upload_result")
            if not upload_result:
                continue
            uploaded_at_str = upload_result.get("uploaded_at")
            if not uploaded_at_str:
                continue

            try:
                uploaded_at = datetime.fromisoformat(uploaded_at_str)
            except (ValueError, TypeError):
                continue

            if uploaded_at >= cutoff:
                continue  # 未超过 5 天

            segment_id = s.get("id")
            if not segment_id:
                continue

            screenshot_dir = os.path.join(_SCREENSHOTS_DIR, segment_id)
            if not os.path.isdir(screenshot_dir):
                continue

            try:
                shutil.rmtree(screenshot_dir)
                _log_upload(f"[截图清理] 已删除 segment={segment_id} 的截图目录: {screenshot_dir}")
                logger.info(f"[截图清理] 已删除 segment={segment_id} 的截图目录: {screenshot_dir}")

                # 清理后更新 cover_path 为空
                if s.get("cover_path") and s["cover_path"].startswith(screenshot_dir):
                    s["cover_path"] = ""

                cleaned_count += 1
            except Exception as e:
                _log_upload(f"[截图清理] 删除异常 segment={segment_id}: {e}", level="error")
                logger.error(f"[截图清理] 删除异常 segment={segment_id}: {e}")

        if cleaned_count > 0:
            save_segments(segs)
            _log_upload(f"[截图清理] 本次清理了 {cleaned_count} 个视频的截图缓存")
            logger.info(f"[截图清理] 本次清理了 {cleaned_count} 个视频的截图缓存")
        else:
            logger.debug("[截图清理] 本次无需清理")

    except Exception as e:
        _log_upload(f"[截图清理] 清理过程异常: {e}", level="error")
        logger.error(f"[截图清理] 清理过程异常: {e}")


def _scheduler_loop():
    """Background thread: every 30s, check for segments with scheduled_at ≤ now and auto-upload.
    Also runs screenshot cleanup every ~120 iterations (≈1 hour).
    """
    global _scheduler_cleanup_counter
    _log_upload("[定时调度] 调度器已启动")
    logger.info("[定时] 调度器已启动")
    while True:
        try:
            segs = load_segments()
            now = datetime.now().isoformat(timespec="seconds")
            for s in segs:
                scheduled = s.get("scheduled_at")
                if s["status"] == "ready" and scheduled and scheduled <= now:
                    _log_upload(f"[定时调度] 触发上传 segment={s['id']} scheduled={scheduled}")
                    logger.info(f"[定时] 触发上传 segment={s['id']} scheduled={scheduled}")
                    _trigger_scheduled_upload(s["id"])

            # 截图清理：每循环 120 次（约 1 小时）执行一次
            _scheduler_cleanup_counter += 1
            if _scheduler_cleanup_counter >= 120:
                _scheduler_cleanup_counter = 0
                _cleanup_old_screenshots()

        except Exception as e:
            _log_upload(f"[定时调度] 调度器异常: {e}", level="error")
            logger.error(f"[定时] 调度器异常: {e}")
        time.sleep(30)


def _trigger_scheduled_upload(segment_id: str):
    """Call api_upload logic for a scheduled segment (skip credential lookup, use golive cookies)."""
    golive_cookies = _load_golive_cookies()
    sessdata = golive_cookies.get("SESSDATA", "")
    bili_jct = golive_cookies.get("bili_jct", "")
    buvid3 = golive_cookies.get("buvid3", "")
    if not sessdata or not bili_jct:
        _log_upload(f"[定时调度] segment={segment_id} golive Cookie 缺失")
        logger.error(f"[定时] 无法上传 {segment_id}：golive Cookie 缺失")
        return

    segs = load_segments()
    seg = next((s for s in segs if s["id"] == segment_id), None)
    if not seg or seg["status"] != "ready":
        return

    file_path = seg["file_path"]
    if not os.path.isfile(file_path):
        seg["status"] = "ready"
        save_segments(segs)
        _log_upload(f"[定时调度] segment={segment_id} 文件不存在: {file_path}")
        logger.error(f"[定时] 文件不存在: {file_path}")
        return

    title = seg.get("full_name") or seg.get("file_name", "untitled")
    tags = seg.get("tags", [])
    if not tags:
        _log_upload(f"[定时调度] segment={segment_id} 标签为空")
        logger.error(f"[定时] 标签为空 segment={segment_id}")
        return

    type_id = seg.get("type_id", 1008)
    topic_id = seg.get("topic_id")
    mission_id = seg.get("mission_id")
    upload_tid = type2_to_tid(type_id)

    cred = LocalCredential(sessdata=sessdata, bili_jct=bili_jct, buvid3=buvid3)
    seg["status"] = "uploading"
    save_segments(segs)

    _log_upload(f"[定时调度] 开始上传 segment={segment_id} file={file_path} title={title} type_id={type_id} upload_tid={upload_tid} topic_id={topic_id} mission_id={mission_id}")

    try:
        _log_upload(f"[定时调度] segment={segment_id} 调用 B站 preupload / 分片上传 / 封面上传 / submit API")
        result = upload_video_sync(
            cred=cred,
            file_path=file_path,
            title=title,
            desc=title,
            tid=upload_tid,
            tags=tags,
            topic_id=topic_id,
            mission_id=mission_id,
            type_id=type_id,
            cover_path=seg.get("cover_path"),
            page_title=title,
        )
        seg["status"] = "uploaded"
        seg["scheduled_at"] = None
        seg["upload_result"] = {
            "bvid": result.get("bvid", ""),
            "aid": result.get("aid", ""),
            "uploaded_at": datetime.now().isoformat(),
        }
        save_segments(segs)
        bvid = seg["upload_result"]["bvid"]
        _log_upload(f"[定时调度] 成功 segment={segment_id} bvid={bvid} result={result}")
        logger.info(f"[定时] 上传成功 segment={segment_id} bvid={bvid}")
    except Exception as e:
        seg["status"] = "ready"
        seg["scheduled_at"] = None  # 清空定时，避免调度器无限重试
        save_segments(segs)
        _log_upload(f"[定时调度] 失败 segment={segment_id}: {e}", level="error")
        logger.error(f"[定时] 上传失败 segment={segment_id}: {e}")


# ── Entry point ─────────────────────────────────────────────────────

def run(host: str = "127.0.0.1", port: int = 5001, debug: bool = True):
    global _scheduler_started
    if not _scheduler_started:
        # 非 debug 模式或不使用 reloader 时直接启动调度器
        if not debug or os.environ.get("WERKZEUG_RUN_MAIN") == "true":
            _scheduler_started = True
            t = threading.Thread(target=_scheduler_loop, daemon=True)
            t.start()
    # 贝壳收益到账定时检查：每 30 分钟一次（daemon 后台线程）
    _start_shell_income_thread()
    # 刷播设备监控：断连检测 + 电量检测 + 飞书提醒（daemon 后台线程）
    _start_playback_monitor_thread()
    print(f"VideoFlow 管理系统: http://{host}:{port}")
    app.run(host=host, port=port, debug=debug)
