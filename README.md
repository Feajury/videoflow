# VideoFlow

Video auto editing and publishing system (B/S architecture).

## Modules

- **`trim`** — Detect and remove frozen frames, black/white screens, low-motion content, then split into segments

## Install

```bash
pip install -r requirements.txt
pip install -e .
```

Requires **Python ≥ 3.10** and **ffmpeg** (with ffprobe) on your PATH.

## Usage

```bash
videoflow trim input.mp4 --output-dir ./output
```

### Trim Options

| Argument | Default | Description |
|----------|---------|-------------|
| `video_path` | (required) | Path to input video |
| `--segment-duration` | 180 | Duration of each output segment (seconds) |
| `--freeze-duration` | 5 | Max allowed frozen frame duration before cutting |
| `--black-duration` | 3 | Max allowed black screen duration |
| `--white-duration` | 3 | Max allowed white screen duration |
| `--low-motion-duration` | 5 | Min duration for low-motion content to be cut |
| `--low-motion-noise` | 0.01 | Noise tolerance (higher = more sensitive to low motion) |
| `--output-dir` | ./output | Output directory |
| `--ffmpeg-path` | ffmpeg | Path to ffmpeg executable |
| `--no-clean` | false | Skip detection, only split by duration |

### Example

```bash
videoflow trim D:\recordings\gameplay.mp4 \
  --freeze-duration 3 \
  --black-duration 2 \
  --low-motion-duration 4 \
  --low-motion-noise 0.02 \
  --output-dir D:\trimmed
```

## Output

```
output/
├── segments/
│   ├── gameplay_segment_001.mp4
│   ├── gameplay_segment_002.mp4
│   └── ...
├── report.json     # Full processing report
└── timeline.txt    # Human-readable timeline
```

## Detection methods

- **Frozen frames** — `freezedetect` filter (identical pixels)
- **Black screens** — `blackdetect` filter
- **White screens** — `negate` + `blackdetect` (invert then detect black)
- **Low-motion** — `freezedetect` with elevated noise threshold (near-identical frames)
