# Cat Vector Animation Pipeline

Automated raster-to-vector pipeline that converts black-cat white-outline animation MP4 clips into clean, optimised, temporally validated SVG frame sequences with transparent backgrounds.

## Project Structure

```text
cat-vector-pipeline/
├── input/
│   └── standing-to-sitting.mp4
├── output/
│   └── standing-to-sitting/
│       ├── png/
│       ├── masks/
│       ├── transparent/
│       ├── svg/
│       ├── preview.gif
│       ├── contact_sheet_original.png
│       ├── contact_sheet_segmented.png
│       ├── contact_sheet_svg.png
│       ├── manifest.json
│       ├── segmentation_report.json
│       ├── vectorization_report.json
│       ├── optimization_report.json
│       └── validation_report.json
├── scripts/
│   ├── __init__.py
│   ├── common.py
│   ├── extract.py
│   ├── segment.py
│   ├── vectorize.py
│   ├── optimize.py
│   ├── validate.py
│   └── preview.py
├── pipeline.py
├── svgo.config.mjs
├── package.json
├── requirements.txt
└── README.md
```

## Setup

### Prerequisites

- Python 3.11+
- Node.js / npm (for SVGO)
- FFmpeg (automatically provided via `imageio-ffmpeg`, or system `ffmpeg` on `PATH`)

### Installation

```bash
pip install -r requirements.txt
npm install
```

## Usage

Run the full end-to-end pipeline while preserving original video timing and resolution:

```bash
python pipeline.py input/standing-to-sitting.mp4
```

Specify a custom output directory:

```bash
python pipeline.py input/standing-to-sitting.mp4 --output output/standing-to-sitting
```

Override output frame rate (default preserves original timestamps via FFmpeg passthrough):

```bash
python pipeline.py input/standing-to-sitting.mp4 --fps 30
```

Skip SVGO optimisation or enable verbose logging:

```bash
python pipeline.py input/standing-to-sitting.mp4 --skip-optimize --verbose
```

Individual stages can also be executed standalone via `python -m scripts.<stage>`:

```bash
python -m scripts.extract input/standing-to-sitting.mp4 --output output/standing-to-sitting
python -m scripts.segment output/standing-to-sitting
python -m scripts.vectorize output/standing-to-sitting
python -m scripts.optimize output/standing-to-sitting
python -m scripts.validate output/standing-to-sitting
python -m scripts.preview output/standing-to-sitting
```

## Pipeline Stages

1. **Video Extraction (`scripts/extract.py`)**: Extracts sequential PNGs (`frame_0001.png`, ...) with FFmpeg `-fps_mode passthrough` and `showinfo` metadata so VFR/CFR timestamps, resolution, and frame ordering are preserved in `manifest.json`.
2. **Cat Segmentation (`scripts/segment.py`)**: Uses two-threshold hysteresis outline detection (`strong_thr=95`, `weak_thr=24`) to reject low-intensity corner watermarks and floor reflections while recovering faint outline strokes. Repairs broken contours and border-clipped limbs, flood-fills exterior background, removes enclosed background air pockets (such as tail/leg loops) via bidirectional temporal continuity, and outputs ternary masks plus anti-aliased RGBA PNGs.
3. **Vectorisation (`scripts/vectorize.py`)**: Builds an internal-slit-free black silhouette mask (`#000000`) nested cleanly beneath the white outline layer (`#FFFFFF`), suppresses transient single-frame specks, and traces 2x-supersampled masks with Potrace (`potracer`) + OpenCV into smooth cubic-Bezier SVG `<path>` elements with consistent `viewBox` dimensions.
4. **SVG Optimisation (`scripts/optimize.py`)**: Runs SVGO (`svgo.config.mjs`, `--multipass`) in batch mode, keeping explicit fills, `viewBox`, path IDs, and 2-decimal precision so visual geometry is preserved without over-simplification.
5. **Temporal & Structural Validation (`scripts/validate.py`)**: Rasterises every final SVG back to RGBA to verify transparent corners/background, `#000000` silhouette and `#FFFFFF` outline coverage, IoU against segmented frames, and frame-to-frame temporal metrics (bounding box, centroid, silhouette area, stroke thickness, SVG command complexity, displacement) in `validation_report.json`.
6. **Previews (`scripts/preview.py`)**: Encodes `preview.gif` directly from the final SVG frames via FFmpeg `palettegen`/`paletteuse` and builds labeled inspection contact sheets for original, segmented, and SVG frames.
