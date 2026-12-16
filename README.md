# VideoFlow

Automated video trimming, workflow management, and publishing system built with Python (CLI + B/S web workbench).

## Overview

VideoFlow automates the end-to-end pipeline from raw video recordings to segmented clips, scheduled publishing, and post-publish tracking:

- **Deterministic Media Trimming (`videoflow.trimmer`)**: Uses `ffmpeg`/`ffprobe` filters (`freezedetect`, `blackdetect`, inverted `negate + blackdetect`, and low-motion thresholds) to detect and cut dead footage, split videos into target durations, and emit structured JSON reports and human-readable timelines.
- **Management Workbench (`videoflow.manage`)**: Local/LAN web dashboard (default port `5001`) for watching raw footage directories, managing segments, configuring per-category tags/metadata, planning scheduled uploads, and tracking activity progress.
- **Publishing & Download Modules (`videoflow.publish`, `videoflow.downloader`)**: Upload recovery with UPOS endpoint failover, collection/topic management, screenshot generation, and standalone download/publish web utilities.

## Architecture

```text
src/videoflow/
├── cli.py                # Unified CLI entrypoint (`trim`, `manage`, `publish`, `download`)
├── trimmer.py            # FFmpeg-based detection & segmentation pipeline
├── downloader.py         # Video download & watermark utilities
├── manage/
│   ├── config.py         # Platform-aware config & ~/.videoflow persistence
│   ├── scanner.py        # Watch directory scanning & raw video discovery
│   ├── processor.py      # Background trimming & segment processing
│   ├── posting_agent.py  # Rule-based & LLM-assisted upload scheduling
│   ├── side_data.py      # Runtime activity data loader (loads external gitignored data)
│   └── web.py            # Flask management workbench UI & REST API
└── publish/
    ├── bilibili.py       # Uploader with preflight checks, retry & endpoint failover
    └── web.py            # Standalone publish web UI
```

## Requirements

- **Python ≥ 3.10**
- **FFmpeg** (`ffmpeg` and `ffprobe` available on `PATH`)

## Installation

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
pip install -e .
```

## Quick Start

### 1. CLI Video Trimming

```bash
videoflow trim input.mp4 --output-dir ./output
```

Example with custom thresholds:

```bash
videoflow trim ./recordings/gameplay.mp4 \
  --segment-duration 180 \
  --freeze-duration 3 \
  --black-duration 2 \
  --white-duration 3 \
  --low-motion-duration 4 \
  --low-motion-noise 0.02 \
  --output-dir ./trimmed
```

#### Trim Options

| Argument | Default | Description |
| :--- | :--- | :--- |
| `video_path` | *(required)* | Path to input video |
| `--segment-duration` | `180` | Target duration of each output segment (seconds) |
| `--freeze-duration` | `5` | Max allowed frozen-frame duration before cutting |
| `--black-duration` | `3` | Max allowed black-screen duration |
| `--white-duration` | `3` | Max allowed white-screen duration |
| `--low-motion-duration` | `5` | Min duration for low-motion content to be cut |
| `--low-motion-noise` | `0.01` | Noise tolerance (higher = more sensitive to low motion) |
| `--output-dir` | `./output` | Output directory |
| `--ffmpeg-path` | `ffmpeg` | Path to `ffmpeg` executable |
| `--no-clean` | `false` | Skip detection and split by duration only |

#### Output Layout

```text
output/
├── segments/
│   ├── gameplay_segment_001.mp4
│   ├── gameplay_segment_002.mp4
│   └── ...
├── report.json       # Structured processing report
└── timeline.txt      # Human-readable cut timeline
```

#### Detection Methods

- **Frozen frames** — `freezedetect` filter (near-identical consecutive frames)
- **Black screens** — `blackdetect` filter
- **White screens** — `negate` + `blackdetect` (invert then detect black)
- **Low-motion segments** — `freezedetect` with an elevated noise threshold

### 2. Web Services

Both web services bind to `127.0.0.1` by default. Pass `--host 0.0.0.0` to expose them on your local network.

```bash
# Management workbench (default port 5001)
videoflow manage web
videoflow manage web --host 0.0.0.0 --port 5001

# Standalone publish UI (default port 5000)
videoflow publish web
videoflow publish web --host 0.0.0.0 --port 5000
```

On macOS, `scripts/service.sh start|stop|restart|status` manages the background LaunchAgent (`com.videoflow.manage`).

## Configuration & Runtime Data

User configuration and runtime state are stored outside version control under `~/.videoflow/` (see `config.example.json` for schema reference).

Optional environment variables:

| Variable | Description |
| :--- | :--- |
| `VIDEOFLOW_DATA_ROOT` | Override default media watch/output root directory |
| `VIDEOFLOW_LOCAL_WORK_DIR` | Override temporary local processing directory |
| `VIDEOFLOW_ARCHIVE_DIR` | Override published-video archive directory |
| `VIDEOFLOW_SIDE_DATA_PATH` | Path to external runtime `side_data.py` (otherwise checks `~/.videoflow/side_data.py` and gitignored `data/side_data.py`) |
| `VIDEOFLOW_BILIBILI_ENDPOINTS_PATH` | Path to external API endpoint config JSON (copy `config/bilibili_endpoints.example.json` to `config/bilibili_endpoints.json`) |
| `VIDEOFLOW_ADB_DEVICE` | Default ADB device address (`host:port`) for playback automation |

## Testing

```bash
python -m unittest discover -s tests -p "test_*.py"
```
