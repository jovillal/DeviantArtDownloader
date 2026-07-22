#!/usr/bin/env python3

"""
Classify existing images with the DeviantArt watermark detector.

Safe images are left in place. Definite watermarks and suspect images are
moved into separate directories for manual review.

Usage:
    python classify_watermark_suspects.py path/to/images
    python classify_watermark_suspects.py path/to/images --suspect-dir _watermark_suspect
"""

import argparse
import json
import time
from pathlib import Path

from deviantart_downloader import detect_watermark, move_unique


IMAGE_EXTENSIONS = {
    ".jpg",
    ".jpeg",
    ".png",
    ".gif",
    ".webp",
    ".bmp",
    ".tif",
    ".tiff",
}


def get_image_paths(folder_path: Path) -> list[Path]:
    return [
        path
        for path in sorted(folder_path.iterdir())
        if path.is_file() and path.suffix.lower() in IMAGE_EXTENSIONS
    ]


def classify_folder(
    folder_path: Path,
    watermarked_dir_name: str,
    suspect_dir_name: str,
) -> None:
    if not folder_path.exists():
        raise RuntimeError(f"Folder does not exist: {folder_path}")

    if not folder_path.is_dir():
        raise RuntimeError(f"Path is not a folder: {folder_path}")

    watermarked_dir = folder_path / watermarked_dir_name
    suspect_dir = folder_path / suspect_dir_name
    image_paths = get_image_paths(folder_path)
    report: list[dict[str, object]] = []
    safe_count = 0
    watermarked_count = 0
    suspect_count = 0

    print(f"Scanning {len(image_paths)} image(s) in: {folder_path}", flush=True)

    for image_path in image_paths:
        result = detect_watermark(image_path)

        if result["watermarked"]:
            moved_path = move_unique(image_path, watermarked_dir)
            watermarked_count += 1
            print(f"WATERMARK  -> {moved_path.name}", flush=True)
            report.append(
                {
                    "status": "watermarked",
                    "original_path": str(image_path),
                    "moved_path": str(moved_path),
                    "confidence": result["confidence"],
                    "reason": result["reason"],
                    "logo_score": result["logo_score"],
                    "corner_logo_score": result["corner_logo_score"],
                }
            )
        elif result["confidence"] == "suspect":
            moved_path = move_unique(image_path, suspect_dir)
            suspect_count += 1
            print(f"SUSPECT    -> {moved_path.name}", flush=True)
            report.append(
                {
                    "status": "suspect",
                    "original_path": str(image_path),
                    "moved_path": str(moved_path),
                    "confidence": result["confidence"],
                    "reason": result["reason"],
                    "logo_score": result["logo_score"],
                    "corner_logo_score": result["corner_logo_score"],
                }
            )
        else:
            safe_count += 1
            print(f"SAFE       {image_path.name}", flush=True)
            report.append(
                {
                    "status": "safe",
                    "path": str(image_path),
                    "confidence": result["confidence"],
                    "reason": result["reason"],
                    "logo_score": result["logo_score"],
                    "corner_logo_score": result["corner_logo_score"],
                }
            )

    report_path = folder_path / f"watermark_classification_{int(time.time())}.json"
    report_path.write_text(
        json.dumps(report, indent=2, ensure_ascii=False),
        encoding="utf-8",
    )

    print("\nDone.")
    print(f"Safe: {safe_count}")
    print(f"Watermarked: {watermarked_count}")
    print(f"Suspect: {suspect_count}")
    print(f"Watermarked folder: {watermarked_dir}")
    print(f"Suspect folder: {suspect_dir}")
    print(f"Report: {report_path}")


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Move suspected watermarked images out of an existing folder."
    )
    parser.add_argument("folder", type=Path, help="Folder containing images to classify")
    parser.add_argument(
        "--watermarked-dir",
        default="_watermarked",
        help="Subfolder where definite watermarked images are moved",
    )
    parser.add_argument(
        "--suspect-dir",
        default="_watermark_suspect",
        help="Subfolder where suspect images are moved",
    )
    args = parser.parse_args()

    classify_folder(args.folder, args.watermarked_dir, args.suspect_dir)


if __name__ == "__main__":
    main()
