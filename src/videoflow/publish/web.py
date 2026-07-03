"""Flask web UI for Bilibili video upload.

Usage:
  videoflow publish web
"""

import json
import os
import threading
from pathlib import Path

from flask import Flask, jsonify, render_template_string, request

from .bilibili import Credential, upload_video_sync, get_zone_list, type2_to_tid

app = Flask(__name__)

_HTML_TEMPLATE = r"""
<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>B站视频上传 - VideoFlow</title>
<style>
  * { box-sizing: border-box; margin: 0; padding: 0; }
  body {
    font-family: -apple-system, "Segoe UI", system-ui, sans-serif;
    background: #f5f6f8; color: #222; padding: 32px 16px;
    display: flex; justify-content: center;
  }
  .container { max-width: 640px; width: 100%; }
  h1 { font-size: 22px; font-weight: 600; margin-bottom: 24px; }
  .card {
    background: #fff; border-radius: 8px; padding: 24px;
    box-shadow: 0 1px 4px rgba(0,0,0,.08); margin-bottom: 16px;
  }
  .card h2 { font-size: 15px; font-weight: 600; margin-bottom: 16px; color: #555; }
  .field { margin-bottom: 14px; }
  .field:last-child { margin-bottom: 0; }
  label { display: block; font-size: 13px; font-weight: 500; margin-bottom: 4px; color: #444; }
  input, textarea, select {
    width: 100%; padding: 8px 10px; font-size: 14px;
    border: 1px solid #d0d5dd; border-radius: 6px;
    outline: none; transition: border-color .15s; font-family: inherit;
  }
  input:focus, textarea:focus, select:focus { border-color: #00a1d6; box-shadow: 0 0 0 2px rgba(0,161,214,.15); }
  textarea { resize: vertical; min-height: 60px; }
  .hint { font-size: 12px; color: #888; margin-top: 2px; }
  .row { display: flex; gap: 12px; }
  .row .field { flex: 1; }
  .btn {
    display: inline-flex; align-items: center; gap: 6px;
    padding: 10px 24px; font-size: 15px; font-weight: 500;
    border: none; border-radius: 6px; cursor: pointer;
    background: #00a1d6; color: #fff; transition: background .15s;
  }
  .btn:hover { background: #0088b3; }
  .btn:disabled { opacity: .5; cursor: not-allowed; }
  .btn-group { display: flex; gap: 8px; margin-top: 16px; flex-wrap: wrap; }
  #result { margin-top: 16px; }
  .msg {
    padding: 12px 16px; border-radius: 6px; font-size: 14px;
    white-space: pre-wrap; word-break: break-all;
  }
  .msg.success { background: #e6f7ee; color: #1a7d3a; border: 1px solid #b7ebc8; }
  .msg.error   { background: #fef0ef; color: #c41e1e; border: 1px solid #fccdcc; }
  .msg.info    { background: #e6f4ff; color: #0050b3; border: 1px solid #b7e3fa; }
  .log-box {
    background: #1e1e1e; color: #d4d4d4; font-family: "Cascadia Code", "Fira Code", monospace;
    font-size: 12px; padding: 12px; border-radius: 6px; max-height: 300px; overflow-y: auto;
    white-space: pre-wrap; word-break: break-all; margin-top: 8px;
  }
</style>
</head>
<body>
<div class="container">
  <h1>B站视频上传</h1>

  <div class="card">
    <h2>账号凭证</h2>
    <div class="field">
      <label for="sessdata">SESSDATA</label>
      <input id="sessdata" placeholder="从浏览器 Cookie 中获取">
    </div>
    <div class="row">
      <div class="field">
        <label for="bili_jct">BILI_JCT</label>
        <input id="bili_jct" placeholder="csrf token">
      </div>
      <div class="field">
        <label for="buvid3">BUVID3</label>
        <input id="buvid3" placeholder="选填">
      </div>
    </div>
  </div>

  <div class="card">
    <h2>视频信息</h2>
    <div class="field">
      <label for="path">视频文件路径</label>
      <input id="path" placeholder="D:\videos\my_video.mp4">
    </div>
    <div class="field">
      <label for="title">标题</label>
      <input id="title" placeholder="最多 80 字">
    </div>
    <div class="field">
      <label for="desc">简介</label>
      <textarea id="desc" placeholder="选填，最多 2000 字"></textarea>
    </div>
    <div class="row">
      <div class="field">
        <label for="type_id">分区</label>
        <select id="type_id">{{ zone_options }}</select>
      </div>
      <div class="field">
        <label for="tags">标签</label>
        <input id="tags" placeholder="用英文逗号分隔">
      </div>
    </div>
    <div class="field">
      <label for="cover">封面图片路径（选填）</label>
      <input id="cover" placeholder="留空则不上传封面">
    </div>
    <div class="field">
      <label for="page_title">分 P 标题（选填）</label>
      <input id="page_title" placeholder="默认为视频文件名">
    </div>

    <div class="btn-group">
      <button class="btn" id="submitBtn" onclick="doUpload()">开始上传</button>
    </div>
  </div>

  <div id="result"></div>
  <div id="log" class="log-box" style="display:none"></div>
</div>

<script>
const $ = id => document.getElementById(id);
const log = document.getElementById('log');

function appendLog(msg) {
  log.style.display = 'block';
  const t = new Date().toLocaleTimeString();
  log.textContent += `[${t}] ${msg}\n`;
  log.scrollTop = log.scrollHeight;
}

async function doUpload() {
  const btn = $('submitBtn');
  btn.disabled = true;
  $('result').innerHTML = '<div class="msg info">上传进行中，大文件可能需要几分钟…</div>';
  log.textContent = '';
  log.style.display = 'none';

  const body = {
    sessdata: $('sessdata').value.trim(),
    bili_jct: $('bili_jct').value.trim(),
    buvid3: $('buvid3').value.trim(),
    path: $('path').value.trim(),
    title: $('title').value.trim(),
    desc: $('desc').value.trim(),
    type_id: parseInt($('type_id').value) || 1008,
    topic_id: 0,
    mission_id: 0,
    tags: $('tags').value.trim(),
    cover: $('cover').value.trim(),
    page_title: $('page_title').value.trim(),
  };

  if (!body.sessdata || !body.bili_jct) {
    $('result').innerHTML = '<div class="msg error">请填写 SESSDATA 和 BILI_JCT</div>';
    btn.disabled = false; return;
  }
  if (!body.path || !body.title || !body.tags) {
    $('result').innerHTML = '<div class="msg error">请填写视频路径、标题和标签</div>';
    btn.disabled = false; return;
  }

  try {
    const resp = await fetch('/upload', {
      method: 'POST',
      headers: {'Content-Type': 'application/json'},
      body: JSON.stringify(body),
    });
    const data = await resp.json();
    if (data.ok) {
      $('result').innerHTML = `<div class="msg success">上传成功！\nBVID: ${data.bvid}\nAID: ${data.aid}</div>`;
    } else {
      $('result').innerHTML = `<div class="msg error">上传失败\n${data.error}</div>`;
    }
  } catch (e) {
    $('result').innerHTML = `<div class="msg error">请求异常\n${e.message}</div>`;
  } finally {
    btn.disabled = false;
  }
}
</script>
</body>
</html>
"""


@app.route("/")
def index():
    zone_options = "".join(
        f'<option value="{z["type_id"]}">{z["name"]}</option>'
        for z in get_zone_list()
    )
    return render_template_string(_HTML_TEMPLATE, zone_options=zone_options)


@app.route("/upload", methods=["POST"])
def upload():
    data = request.get_json(force=True)
    if not data:
        return jsonify({"ok": False, "error": "无效的请求数据"})

    sessdata = (data.get("sessdata") or "").strip()
    bili_jct = (data.get("bili_jct") or "").strip()
    buvid3 = (data.get("buvid3") or "").strip()
    if not sessdata or not bili_jct:
        return jsonify({"ok": False, "error": "SESSDATA 和 BILI_JCT 不能为空"})

    cred = Credential(sessdata=sessdata, bili_jct=bili_jct, buvid3=buvid3 or "")

    path = (data.get("path") or "").strip()
    title = (data.get("title") or "").strip()
    desc = (data.get("desc") or "").strip()
    type_id = int(data.get("type_id") or 1008)
    upload_tid = type2_to_tid(type_id)
    tags_raw = (data.get("tags") or "").strip()
    cover_path = (data.get("cover") or "").strip()
    page_title = (data.get("page_title") or "").strip()
    topic_id = int(data.get("topic_id") or 0)
    mission_id = int(data.get("mission_id") or 0)

    if not path or not title or not tags_raw:
        return jsonify({"ok": False, "error": "视频路径、标题、标签为必填项"})
    if not os.path.isfile(path):
        return jsonify({"ok": False, "error": f"视频文件不存在: {path}"})

    tags = [t.strip() for t in tags_raw.split(",") if t.strip()]
    if not tags:
        return jsonify({"ok": False, "error": "至少需要一个标签"})

    try:
        result = upload_video_sync(
            cred=cred,
            file_path=path,
            title=title,
            desc=desc or title,
            tid=upload_tid,
            type_id=type_id,
            tags=tags,
            cover_path=cover_path or None,
            page_title=page_title or None,
            topic_id=topic_id if topic_id else None,
            mission_id=mission_id if mission_id else None,
        )
        bvid = result.get("bvid", "")
        aid = result.get("aid", "")
        return jsonify({"ok": True, "bvid": bvid, "aid": aid})
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)})


def run(host: str = "127.0.0.1", port: int = 5000, debug: bool = True):
    print(f"VideoFlow B站上传服务: http://{host}:{port}")
    app.run(host=host, port=port, debug=debug)
