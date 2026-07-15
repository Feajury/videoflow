# 通用记忆

## 项目管理
- 修改 manage/web.py 或 downloader.py 等服务器代码后，必须自动重启

## 服务启动
- 管理后台: `videoflow manage web`（默认 127.0.0.1:5001）
- 发布后台: `videoflow publish web`（默认 127.0.0.1:5000）
- 重启方式:
  1. `lsof -ti :5001 | xargs kill -9 2>/dev/null` （杀旧进程）
  2. `.venv/bin/python3 -c "import sys; sys.path.insert(0,'src'); from videoflow.manage.web import run; run(host='0.0.0.0', port=5001, debug=False)" `（nohup 后台启动）
- 路径: 项目根目录 /Users/springmac/code/videoflow
