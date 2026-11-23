# 通用记忆

## 项目管理
- 修改 manage/web.py 或 downloader.py 等服务器代码后，必须自动重启

## 服务启动
- 管理后台: `videoflow manage web`（默认 127.0.0.1:5001）
- 发布后台: `videoflow publish web`（默认 127.0.0.1:5000）
- 管理后台由 LaunchAgent `com.videoflow.manage` 托管，重启方式:
  `launchctl kickstart -k gui/$(id -u)/com.videoflow.manage`
- 不要直接 kill 5001 Web 子进程或再手动 `nohup` 启动，否则会与 LaunchAgent 抢端口并产生重复启动。
- 路径: 项目根目录 /Users/springmac/code/videoflow
