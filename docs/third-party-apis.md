# VideoFlow Third-Party API Integration Guide

This document describes how VideoFlow interacts with external platform APIs and how endpoint configuration is structured.

## Configuration-Driven Endpoints

All concrete API URLs, request headers (`Origin`, `Referer`), static default parameters, and upload host fallback mappings are stored outside version control in `config/bilibili_endpoints.json` (see `config/bilibili_endpoints.example.json` for the schema).

Lookup order (implemented in `src/videoflow/publish/endpoints.py`):
1. `VIDEOFLOW_BILIBILI_ENDPOINTS_PATH` environment variable
2. `~/.videoflow/bilibili_endpoints.json`
3. `<repo_root>/config/bilibili_endpoints.json`

## Configured Endpoint Keys

| Feature | Config Key | Method | Implementation | Signed (WBI) |
| :--- | :--- | :---: | :--- | :---: |
| User / WBI key lookup | `nav` | GET | `publish/bilibili.py` (`requests.Session`) | No (key source) |
| Submission list | `arc_search` | GET | `publish/bilibili.py` (`requests.Session`) | Yes |
| Collections / series list | `seasons_series_list` | GET | `publish/bilibili.py` (`requests.Session`) | Yes |
| Topic list (v2) | `topic_v2` | GET | `publish/bilibili.py` (`httpx`) | No |
| Topic search | `topic_search` | GET | `publish/bilibili.py` (`httpx`) | No |
| Creative seasons list | `creative_seasons` | GET | `publish/bilibili.py` (`requests.Session`) | No |
| Season section episodes | `creative_season_section` | GET | `publish/bilibili.py` (`requests.Session`) | No |
| Video page list (CID lookup) | `player_pagelist` | GET | `manage/web.py` (`requests.Session`) | No |
| Cover image upload | `cover_upload` | POST | `manage/web.py` (`requests.Session`) | No |
| Create season | `season_add` | POST | `manage/web.py` (`requests.Session`) | No |
| Add episodes to season | `season_episodes_add` | POST | `manage/web.py` (`requests.Session`) | No |
| Video stats | `video_view` | GET | `manage/web.py` (`requests`) | No |
| Earnings / recharge records | `pay_recharge_record` | POST | `manage/web.py` & `scripts/check_shell_income.py` | No |

## Reliability & Retry Notes

- **WBI refresh**: Read-only scan endpoints throttle between pages and refresh the WBI key on HTTP 403/412 or business code `-403`.
- **Upload empty-response recovery**: Pre-submission empty JSON responses rebuild the uploader session once; post-submission failures are never auto-replayed to avoid duplicate uploads.
- **Upload endpoint failover**: Optional broken-host rewrites can be configured via `upos_endpoint_fallbacks` in `config/bilibili_endpoints.json`.
