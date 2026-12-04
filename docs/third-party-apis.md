# VideoFlow 第三方接口调用说明

本文记录项目中与 B 站及其他第三方服务的调用方式，便于后续排查接口变更、鉴权和风控问题。

## 依赖与调用方式

### `bilibili-api-python`

依赖声明位于 `pyproject.toml` 和 `requirements.txt`，当前项目环境安装版本为 `17.4.2`。

继续使用该库的功能：

- 视频上传：预处理、封面上传、UPOS 分片上传、投稿提交。
- 视频下载：普通视频、番剧、课程、互动视频、合集下载的对象解析和下载流程。
- 投稿话题 v1、投稿任务查询。

注意：普通视频播放地址使用 `/x/player/wbi/playurl`，库内部对该接口启用了 WBI。

### 项目原生 HTTP

收益和播放量接口使用 `requests`；话题 v2、话题搜索使用 `httpx`。

投稿列表和合集列表已改为项目自己的 `requests.Session`，不再依赖库的用户投稿高层方法：

- `/x/web-interface/nav`：获取当前 WBI 图片地址和用户信息。
- `/x/space/wbi/arc/search`：查询投稿列表。
- `/x/polymer/web-space/seasons_series_list`：查询合集/系列列表。

原生查询客户端负责：Cookie、请求头、WBI image key、`w_rid`、`wts`、DM 参数、分页、限流等待和 403/412 后刷新 WBI key。

## B 站接口清单

| 功能 | URL | 方法 | 实现 | WBI |
|---|---|---:|---|---|
| WBI key / 当前用户信息 | `https://api.bilibili.com/x/web-interface/nav` | GET | `publish/bilibili.py` 原生 `requests.Session` | 否，作为 WBI key 来源 |
| 投稿列表 | `https://api.bilibili.com/x/space/wbi/arc/search` | GET | `publish/bilibili.py` 原生 `requests.Session` | 是 |
| 合集/系列列表 | `https://api.bilibili.com/x/polymer/web-space/seasons_series_list` | GET | `publish/bilibili.py` 原生 `requests.Session` | 是 |
| 投稿话题 v1 | `https://api.bilibili.com/x/vupre/web/topic/type` | GET | `bilibili-api-python.video_uploader` | 否 |
| 投稿话题 v2 | `https://member.bilibili.com/x/vupre/web/topic/type/v2` | GET | `publish/bilibili.py` + `httpx` | 否 |
| 话题搜索 | `https://member.bilibili.com/x/vupre/web/topic/search` | GET | `publish/bilibili.py` + `httpx` | 否 |
| 投稿任务 | `https://member.bilibili.com/x/vupre/app/h5/mission/type/all` | GET | `bilibili-api-python.video_uploader` | 否 |
| 视频播放地址 | `https://api.bilibili.com/x/player/wbi/playurl` | GET | `bilibili-api-python.video.Video` | 是 |
| 视频播放量/弹幕/点赞 | `https://api.bilibili.com/x/web-interface/view` | GET | `manage/web.py` + `requests` | 否 |
| 贝壳/活动收益 | `https://pay.bilibili.com/bk/brokerage/v2/listForRechargeRecord` | POST | `manage/web.py` + `requests.Session` | 否 |
| 独立收益检查 | 同上 | POST | `scripts/check_shell_income.py` + `requests.Session` | 否 |

## 认证和风控

- Cookie 来源：`golive/cookies.json`。
- WBI 不是登录态。Cookie 代表会话身份，WBI 用于网页接口请求签名。
- 收益接口使用普通 Cookie 会话和 JSON POST 业务参数，不使用 WBI。
- 投稿列表接口在缺少有效 `w_rid/wts` 时会返回 HTTP 200 但业务码 `-403`，通常表现为“访问权限不足”。
- 投稿/合集扫描会在请求之间等待，并在 HTTP 403/412 或业务 `-403` 时重新获取 WBI key 后重试。

### 视频上传空响应

`bilibili-api-python` 在少数情况下会把 B 站返回的空 JSON 当作 `None`，随后继续读取
`["OK"]`、`["upload_id"]` 等字段，表现为
`'NoneType' object is not subscriptable`。

项目的上传封装现在会：

- 记录失败发生在预上传、分片合并、封面还是投稿提交阶段。
- 在进入投稿提交前遇到空响应时，丢弃本次上传会话并自动重建一次上传器。
- 已进入投稿提交后不自动重放，避免服务端实际已收到请求时产生重复稿件。
- 将阶段、事件、分片计数和完整 traceback 写入管理日志与 `~/.videoflow/logs/upload.log`。

## 代码入口

- `src/videoflow/publish/bilibili.py`：上传、话题、投稿/合集查询和合集建议。
- `src/videoflow/downloader.py`：B 站视频及相关资源下载。
- `src/videoflow/manage/web.py`：管理后台、播放量和收益同步。
- `scripts/check_shell_income.py`：独立收益检查任务。

本说明只记录实际会发起第三方网络请求的接口；页面展示中的 B 站链接和静态活动 URL 不视为项目 API 调用。
