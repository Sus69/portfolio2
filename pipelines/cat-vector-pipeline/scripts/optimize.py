"""Stage 5: SVG optimisation using SVGO while preserving geometry, fills, and viewBox."""

from __future__ import annotations

import argparse
import logging
import shutil
import tempfile
from pathlib import Path
from typing import Any

from lxml import etree

from .common import PROJECT_ROOT, find_svgo, run_subprocess, save_json, sorted_frame_files

logger = logging.getLogger("cat_pipeline.optimize")


def _validate_svg_xml(svg_path: Path) -> bool:
    """Verify an SVG file parses as valid XML and retains an <svg> root with <path> elements."""
    try:
        tree = etree.parse(str(svg_path))
        root = tree.getroot()
        if not root.tag.endswith("svg"):
            return False
        paths = root.findall(".//{*}path")
        return len(paths) > 0
    except Exception:
        return False


def optimize_svgs(
    output_dir: Path,
    config_path: Path | None = None,
) -> dict[str, Any]:
    """Optimise all SVGs in output_dir/svg using SVGO in batch folder mode."""
    svg_dir = output_dir / "svg"
    svg_files = sorted_frame_files(svg_dir, ".svg")
    if not svg_files:
        raise FileNotFoundError(f"No SVG files found in {svg_dir}")

    svgo_cmd = find_svgo()
    if svgo_cmd is None:
        raise FileNotFoundError(
            "SVGO CLI not found. Install locally with `npm install` in cat-vector-pipeline."
        )

    cfg = config_path or (PROJECT_ROOT / "svgo.config.mjs")
    before_sizes = {p.name: p.stat().st_size for p in svg_files}

    # Optimize into a staging folder first so failed outputs never corrupt originals.
    with tempfile.TemporaryDirectory(prefix="svgo_stage_") as tmp_dir:
        tmp_path = Path(tmp_dir)
        cmd = [*svgo_cmd, "-f", str(svg_dir), "-o", str(tmp_path), "--multipass"]
        if cfg.exists():
            cmd.extend(["--config", str(cfg)])

        logger.info("Optimising %d SVGs with SVGO...", len(svg_files))
        proc = run_subprocess(cmd, cwd=PROJECT_ROOT)
        if proc.returncode != 0:
            raise RuntimeError(f"SVGO failed (exit {proc.returncode}):\n{proc.stderr}\n{proc.stdout}")

        frame_reports: list[dict[str, Any]] = []
        failed_frames: list[str] = []
        total_before = 0
        total_after = 0

        for idx, orig_path in enumerate(svg_files, start=1):
            b_size = before_sizes[orig_path.name]
            opt_candidate = tmp_path / orig_path.name
            if opt_candidate.exists() and _validate_svg_xml(opt_candidate):
                shutil.copy2(opt_candidate, orig_path)
                a_size = orig_path.stat().st_size
                ok = True
            else:
                a_size = b_size
                ok = False
                failed_frames.append(orig_path.name)
                logger.warning("SVGO output invalid or missing for %s; kept pre-SVGO file", orig_path.name)

            total_before += b_size
            total_after += a_size
            reduction = round((1.0 - (a_size / b_size)) * 100.0, 2) if b_size > 0 else 0.0
            frame_reports.append(
                {
                    "frame_number": idx,
                    "filename": orig_path.name,
                    "optimized": ok,
                    "bytes_before": b_size,
                    "bytes_after": a_size,
                    "reduction_pct": reduction,
                }
            )

    overall_reduction = round((1.0 - (total_after / total_before)) * 100.0, 2) if total_before > 0 else 0.0
    summary = {
        "total_frames": len(svg_files),
        "optimized_frames": len(svg_files) - len(failed_frames),
        "failed_frames": failed_frames,
        "total_bytes_before": total_before,
        "total_bytes_after": total_after,
        "overall_reduction_pct": overall_reduction,
        "frames": frame_reports,
    }
    save_json(output_dir / "optimization_report.json", summary)
    logger.info(
        "SVGO complete: %.1f KB -> %.1f KB (%.1f%% reduction)",
        total_before / 1024.0,
        total_after / 1024.0,
        overall_reduction,
    )
    return summary


def main() -> None:
    parser = argparse.ArgumentParser(description="Optimise SVG frames with SVGO.")
    parser.add_argument("output_dir", type=Path, help="Output directory containing svg/ frames")
    parser.add_argument("--config", type=Path, default=None, help="Optional svgo config file")
    args = parser.parse_args()
    optimize_svgs(args.output_dir, config_path=args.config)


if __name__ == "__main__":
    main()
