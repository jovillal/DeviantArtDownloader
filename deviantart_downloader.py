#!/usr/bin/env python3

"""Download DeviantArt gallery or favourite images through the official API.

Run ``python deviantart_downloader.py --help`` for configuration details.
Credentials are read from DEVIANTART_CLIENT_ID and DEVIANTART_CLIENT_SECRET.
"""

import argparse
import json
import os
import re
import shutil
import subprocess
import tempfile
import time
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

import requests

try:
    from PIL import Image, ImageDraw, ImageEnhance, ImageOps
except ImportError:
    Image = None
    ImageDraw = None
    ImageEnhance = None
    ImageOps = None


AUTH_BASE = "https://www.deviantart.com/oauth2"
API_BASE = "https://www.deviantart.com/api/v1/oauth2"

# "gallery" or "favourites"
MODE = "favourites"

# None means fetch everything
LIMIT_TOTAL = None

OUTPUT_DIR = "deviantart_downloads"
STATE_DIR = "deviantart_state"

SLEEP_SECONDS = 1.5
RETRIES = 3
RETRY_WAIT = 5.0
PAGE_SIZE = 24
RATE_LIMIT_SLEEP = 600      # 10 minutes
MAX_RATE_LIMIT_RETRIES = 6  # about 1 hour total if repeated

# True = metadata only
# False = download files too
DRY_RUN = False

# If True, download only originals from the official download endpoint
# If False, allow non-blurred content fallbacks
ONLY_ORIGINALS = False

# Include mature content if accessible
MATURE_CONTENT = True

# Deletes definite matches and moves suspect matches out of the normal folder.
FILTER_WATERMARKS = True
WATERMARK_ACTION = "quarantine"  # "quarantine" or "delete"
WATERMARK_QUARANTINE_DIR = "_watermarked"
WATERMARK_SUSPECT_ACTION = "quarantine"  # "quarantine" or "keep"
WATERMARK_SUSPECT_DIR = "_watermark_suspect"
WATERMARK_OCR_TIMEOUT_SECONDS = 5
WATERMARK_CENTER_LOGO_THRESHOLD = 0.30
WATERMARK_CENTER_LOGO_SUSPECT_THRESHOLD = 0.05
WATERMARK_CORNER_LOGO_SUSPECT_THRESHOLD = 0.05


class DeviantArtClient:
    def __init__(self):
        self.client_id = os.environ.get("DEVIANTART_CLIENT_ID")
        self.client_secret = os.environ.get("DEVIANTART_CLIENT_SECRET")
        if not self.client_id or not self.client_secret:
            raise RuntimeError(
                "Missing credentials. Set DEVIANTART_CLIENT_ID and "
                "DEVIANTART_CLIENT_SECRET in your environment."
            )
        self.session = requests.Session()
        self.access_token = self._get_access_token()

    def _headers(self) -> dict[str, str]:
        return {
            "Authorization": f"Bearer {self.access_token}",
            "Accept": "application/json",
        }

    def _get_access_token(self) -> str:
        response = self.session.post(
            f"{AUTH_BASE}/token",
            data={
                "grant_type": "client_credentials",
                "client_id": self.client_id,
                "client_secret": self.client_secret,
            },
            headers={
                "Accept": "application/json",
                "User-Agent": "python-requests deviantart downloader",
            },
            timeout=30,
            allow_redirects=False,
        )

        print("FINAL TOKEN URL:", response.url)
        print("TOKEN CONTENT-TYPE:", response.headers.get("Content-Type"))
        print("TOKEN STATUS:", response.status_code)
        print("TOKEN HEADERS LOCATION:", response.headers.get("Location"))
        if response.status_code in (301, 302, 303, 307, 308):
            raise RuntimeError(
                f"Token request redirected to {response.headers.get('Location')}"
            )

        response.raise_for_status()

        if "application/json" not in (response.headers.get("Content-Type") or ""):
            raise RuntimeError(
                f"Expected JSON token response, got {response.headers.get('Content-Type')}"
            )

        data = response.json()
        token = data.get("access_token")
        if not token:
            raise RuntimeError(f"Token response missing access_token: {data}")

        return token

    def refresh_access_token(self) -> None:
        print("[Auth] Refreshing expired access token...")
        self.access_token = self._get_access_token()

    def _api_get(
        self,
        path: str,
        *,
        params: dict[str, Any] | None = None,
        status_label: str | None = None,
    ) -> requests.Response:
        url = f"{API_BASE}/{path.lstrip('/')}"

        for attempt in range(2):
            response = self.session.get(
                url,
                headers=self._headers(),
                params=params,
                timeout=30,
            )

            if status_label:
                print(f"{status_label} STATUS:", response.status_code)

            if response.status_code == 401 and attempt == 0:
                print("[Auth] API request returned 401; refreshing token and retrying once...")
                self.refresh_access_token()
                continue

            return response

        return response

    def placebo(self) -> dict[str, Any]:
        response = self._api_get("placebo", status_label="PLACEBO")

        response.raise_for_status()
        return response.json()

    def get_gallery_page(self, username: str, offset: int = 0) -> dict[str, Any]:
        response = self._api_get(
            "gallery/all",
            params={
                "username": username,
                "offset": offset,
                "limit": PAGE_SIZE,
                "mature_content": str(MATURE_CONTENT).lower(),
            },
            status_label="GALLERY",
        )

        response.raise_for_status()
        return response.json()

    def get_favourites_page(self, username: str, offset: int = 0) -> dict[str, Any]:
        response = self._api_get(
            "collections/all",
            params={
                "username": username,
                "offset": offset,
                "limit": PAGE_SIZE,
                "mature_content": str(MATURE_CONTENT).lower(),
            },
            status_label="FAVOURITES",
        )

        response.raise_for_status()
        return response.json()

    def get_deviation_download_info(self, deviation_id: str) -> dict[str, Any]:
        response = self._api_get(
            f"deviation/download/{deviation_id}",
            params={
                "mature_content": str(MATURE_CONTENT).lower(),
            },
        )

        if response.status_code == 404:
            raise RuntimeError(f"Download info not found for {deviation_id}")

        response.raise_for_status()
        return response.json()

def get_state_paths(username: str, mode: str) -> tuple[Path, Path]:
    state_dir = Path(STATE_DIR)
    state_dir.mkdir(exist_ok=True)
    state_file = state_dir / f"{username}_{mode}_state.json"
    done_file = state_dir / f"{username}_{mode}_done.json"
    return state_file, done_file


def save_state(
    state_file: Path,
    username: str,
    mode: str,
    offset: int,
    collected: list[dict[str, Any]],
    skipped: list[dict[str, Any]],
    watermarked: list[dict[str, Any]],
    watermark_suspects: list[dict[str, Any]],
) -> None:
    payload = {
        "username": username,
        "mode": mode,
        "offset": offset,
        "collected": collected,
        "skipped": skipped,
        "watermarked": watermarked,
        "watermark_suspects": watermark_suspects,
        "saved_at": time.time(),
    }
    state_file.write_text(
        json.dumps(payload, indent=2, ensure_ascii=False),
        encoding="utf-8",
    )


def load_state(state_file: Path) -> dict[str, Any] | None:
    if not state_file.exists():
        return None

    return json.loads(state_file.read_text(encoding="utf-8"))

def classify_as_image(deviation: dict[str, Any]) -> bool:
    content = deviation.get("content")
    preview = deviation.get("preview")
    media = deviation.get("media")

    if isinstance(content, dict) and content.get("src"):
        return True

    if isinstance(preview, dict) and preview.get("src"):
        return True

    if isinstance(media, dict) and (media.get("baseUri") or media.get("base_uri")):
        return True

    return False


def is_blurred_url(url: str | None) -> bool:
    if not url:
        return True
    lowered = url.lower()
    return "blur_" in lowered or "/blur/" in lowered


def is_preview_url(url: str | None) -> bool:
    if not url:
        return False
    lowered = url.lower()
    return "-pre." in lowered or "/pre/" in lowered


def should_accept_fallback(url: str | None, source_type: str) -> bool:
    if not url:
        return False

    if is_blurred_url(url):
        return False

    if source_type == "preview" or is_preview_url(url):
        return False

    return True


def simplify_deviation(deviation: dict[str, Any]) -> dict[str, Any]:
    author = deviation.get("author") or {}
    content = deviation.get("content") if isinstance(deviation.get("content"), dict) else {}
    preview = deviation.get("preview") if isinstance(deviation.get("preview"), dict) else {}
    media = deviation.get("media") if isinstance(deviation.get("media"), dict) else {}

    return {
        "id": deviation.get("deviationid") or deviation.get("deviation_id") or deviation.get("id"),
        "title": deviation.get("title"),
        "url": deviation.get("url"),
        "published_time": deviation.get("published_time"),
        "is_image": classify_as_image(deviation),
        "author": author.get("username"),
        "content_src": content.get("src"),
        "preview_src": preview.get("src"),
        "media_base_uri": media.get("baseUri") or media.get("base_uri"),
        "content_blurred": is_blurred_url(content.get("src")),
        "preview_blurred": is_blurred_url(preview.get("src")),
    }


def safe_filename(name: str, max_len: int = 120) -> str:
    name = re.sub(r'[\\/*?:"<>|]', "_", name)
    name = re.sub(r"\s+", " ", name).strip()
    return name[:max_len] or "untitled"


def guess_extension_from_url(url: str) -> str:
    path = urlparse(url).path.lower()
    _, ext = os.path.splitext(path)
    if ext in {".jpg", ".jpeg", ".png", ".gif", ".webp", ".bmp", ".tif", ".tiff"}:
        return ext
    return ".jpg"


def _normalize_ocr_text(text: str) -> str:
    return re.sub(r"[^a-z0-9.]+", "", text.lower())


def _ocr_watermark_text(image_path: Path) -> tuple[bool, str]:
    if Image is None or ImageOps is None or ImageEnhance is None:
        return False, "Pillow not installed"

    tesseract_path = shutil.which("tesseract")
    if not tesseract_path:
        return False, "tesseract not installed"

    try:
        image = Image.open(image_path).convert("L")
    except Exception as exc:
        return False, f"could not open image for OCR: {exc}"

    width, height = image.size
    crop_boxes = [
        (0.02, 0.45, 0.98, 0.90),
        (0.02, 0.55, 0.98, 0.85),
        (0.15, 0.48, 0.85, 0.78),
    ]
    keyword_fragments = (
        "deviantart",
        "deviant",
        "deviantar",
        "deviantartcom",
        "ntart.com",
        "art.com",
        "bntart",
        "beviantart",
        "dlviak",
        "deviak",
    )

    for index, crop_box in enumerate(crop_boxes, start=1):
        left, top, right, bottom = crop_box
        crop = image.crop(
            (
                int(width * left),
                int(height * top),
                int(width * right),
                int(height * bottom),
            )
        )

        variants = [crop]
        contrast = ImageOps.autocontrast(crop)
        contrast = ImageEnhance.Contrast(contrast).enhance(3)
        variants.append(contrast)

        for variant_index, variant in enumerate(variants, start=1):
            if variant.width < 1800:
                variant = variant.resize((variant.width * 2, variant.height * 2))

            with tempfile.NamedTemporaryFile(suffix=".png") as temp_file:
                variant.save(temp_file.name)
                try:
                    result = subprocess.run(
                        [tesseract_path, temp_file.name, "stdout", "--psm", "6"],
                        capture_output=True,
                        text=True,
                        timeout=WATERMARK_OCR_TIMEOUT_SECONDS,
                        check=False,
                    )
                except subprocess.TimeoutExpired:
                    continue

            raw_text = result.stdout.strip()
            normalized = _normalize_ocr_text(raw_text)
            if any(fragment in normalized for fragment in keyword_fragments):
                return True, (
                    f"OCR matched DeviantArt-like text "
                    f"(crop={index}, variant={variant_index}): {raw_text[:120]}"
                )

    return False, "OCR found no DeviantArt-like text"


def _make_deviantart_logo_mask(size: tuple[int, int]):
    if Image is None or ImageDraw is None:
        return None

    width, height = size
    points = [
        (0.20, 0.22),
        (0.52, 0.22),
        (0.52, 0.38),
        (0.74, 0.38),
        (0.54, 0.58),
        (0.74, 0.58),
        (0.74, 0.76),
        (0.43, 0.76),
        (0.43, 0.62),
        (0.20, 0.62),
    ]
    mask = Image.new("1", size, 0)
    draw = ImageDraw.Draw(mask)
    draw.polygon([(int(x * width), int(y * height)) for x, y in points], fill=1)
    return mask


def _average_saturation(image, mask) -> float:
    pixels = image.convert("RGB").load()
    mask_pixels = mask.load()
    width, height = image.size
    total = 0.0
    count = 0

    for y in range(height):
        for x in range(width):
            if not mask_pixels[x, y]:
                continue

            red, green, blue = pixels[x, y]
            high = max(red, green, blue)
            low = min(red, green, blue)
            saturation = 0.0 if high == 0 else (high - low) / high
            total += saturation
            count += 1

    return total / count if count else 0.0


def _average_luminance(image, mask) -> float:
    pixels = image.convert("L").load()
    mask_pixels = mask.load()
    width, height = image.size
    total = 0.0
    count = 0

    for y in range(height):
        for x in range(width):
            if not mask_pixels[x, y]:
                continue

            total += pixels[x, y]
            count += 1

    return total / count if count else 0.0


def _logo_watermark_score(image_path: Path) -> tuple[float, str]:
    if Image is None or ImageDraw is None:
        return 0.0, "Pillow not installed"

    try:
        image = Image.open(image_path).convert("RGB")
    except Exception as exc:
        return 0.0, f"could not open image for logo scan: {exc}"

    width, height = image.size
    best_score = 0.0
    best_details = "no logo-like saturation pattern"

    for center_y in (0.48, 0.52, 0.56, 0.60, 0.64):
        for scale in (0.23, 0.28, 0.33, 0.38):
            box_width = int(width * scale)
            box_height = int(box_width * 1.05)
            center_x = width // 2
            top = int(height * center_y) - box_height // 2
            bottom = top + box_height
            if top < 0 or bottom > height:
                continue

            box = (
                center_x - box_width // 2,
                top,
                center_x + box_width // 2,
                bottom,
            )
            crop = image.crop(box).resize((80, 84))
            mask = _make_deviantart_logo_mask(crop.size)
            if mask is None:
                continue

            inverse_mask = Image.new("1", crop.size, 1)
            inverse_mask.paste(0, mask=mask)

            logo_saturation = _average_saturation(crop, mask)
            surrounding_saturation = _average_saturation(crop, inverse_mask)
            score = surrounding_saturation - logo_saturation

            if score > best_score:
                best_score = score
                best_details = (
                    f"logo saturation score={score:.3f} "
                    f"center_y={center_y:.2f} scale={scale:.2f}"
                )

    return best_score, best_details


def _corner_logo_watermark_score(image_path: Path) -> tuple[float, str]:
    if Image is None or ImageDraw is None:
        return 0.0, "Pillow not installed"

    try:
        image = Image.open(image_path).convert("RGB")
    except Exception as exc:
        return 0.0, f"could not open image for corner logo scan: {exc}"

    width, height = image.size
    best_score = 0.0
    best_details = "no corner logo-like luminance pattern"
    candidates = (
        (0.045, 0.02, 0.02),
        (0.055, 0.02, 0.02),
        (0.065, 0.02, 0.02),
        (0.080, 0.02, 0.02),
        (0.100, 0.02, 0.02),
        (0.045, 0.035, 0.02),
        (0.055, 0.035, 0.02),
        (0.065, 0.035, 0.02),
        (0.080, 0.035, 0.02),
        (0.100, 0.035, 0.02),
        (0.045, 0.02, 0.035),
        (0.055, 0.02, 0.035),
        (0.065, 0.02, 0.035),
        (0.080, 0.02, 0.035),
        (0.100, 0.02, 0.035),
        (0.045, 0.035, 0.035),
        (0.055, 0.035, 0.035),
        (0.065, 0.035, 0.035),
        (0.080, 0.035, 0.035),
        (0.100, 0.035, 0.035),
        (0.045, 0.05, 0.05),
        (0.055, 0.05, 0.05),
        (0.065, 0.05, 0.05),
        (0.080, 0.05, 0.05),
        (0.100, 0.05, 0.05),
    )

    for scale, margin_x, margin_y in candidates:
        box_width = max(24, int(width * scale))
        box_height = int(box_width * 1.05)
        left = width - int(width * margin_x) - box_width
        top = height - int(height * margin_y) - box_height
        if left < 0 or top < 0:
            continue

        crop = image.crop((left, top, left + box_width, top + box_height)).resize((80, 84))
        mask = _make_deviantart_logo_mask(crop.size)
        if mask is None:
            continue

        inverse_mask = Image.new("1", crop.size, 1)
        inverse_mask.paste(0, mask=mask)

        logo_luminance = _average_luminance(crop, mask)
        surrounding_luminance = _average_luminance(crop, inverse_mask)
        score = abs(surrounding_luminance - logo_luminance) / 255

        if score > best_score:
            best_score = score
            best_details = (
                f"corner logo luminance score={score:.3f} "
                f"scale={scale:.3f} margin_x={margin_x:.3f} margin_y={margin_y:.3f}"
            )

    return best_score, best_details


def detect_watermark(image_path: Path, *, use_ocr: bool = True) -> dict[str, Any]:
    logo_score, logo_reason = _logo_watermark_score(image_path)
    corner_logo_score, corner_logo_reason = _corner_logo_watermark_score(image_path)
    ocr_matched = False
    ocr_reason = "OCR skipped"

    if use_ocr:
        ocr_matched, ocr_reason = _ocr_watermark_text(image_path)

    if ocr_matched:
        return {
            "watermarked": True,
            "confidence": "high",
            "reason": ocr_reason,
            "logo_score": round(logo_score, 3),
            "corner_logo_score": round(corner_logo_score, 3),
        }

    if logo_score >= WATERMARK_CENTER_LOGO_THRESHOLD:
        return {
            "watermarked": True,
            "confidence": "medium",
            "reason": logo_reason,
            "logo_score": round(logo_score, 3),
            "corner_logo_score": round(corner_logo_score, 3),
        }

    if (
        logo_score >= WATERMARK_CENTER_LOGO_SUSPECT_THRESHOLD
        or corner_logo_score >= WATERMARK_CORNER_LOGO_SUSPECT_THRESHOLD
    ):
        return {
            "watermarked": False,
            "confidence": "suspect",
            "reason": f"{ocr_reason}; {logo_reason}; {corner_logo_reason}",
            "logo_score": round(logo_score, 3),
            "corner_logo_score": round(corner_logo_score, 3),
        }

    return {
        "watermarked": False,
        "confidence": "low",
        "reason": f"{ocr_reason}; {logo_reason}; {corner_logo_reason}",
        "logo_score": round(logo_score, 3),
        "corner_logo_score": round(corner_logo_score, 3),
    }


def move_unique(image_path: Path, target_dir: Path) -> Path:
    target_dir.mkdir(exist_ok=True)
    target_path = target_dir / image_path.name
    if target_path.exists():
        target_path = target_dir / f"{image_path.stem}_{int(time.time())}{image_path.suffix}"

    shutil.move(str(image_path), str(target_path))
    return target_path


def handle_watermarked_image(image_path: Path, images_dir: Path) -> Path | None:
    quarantine_dir = images_dir.parent / WATERMARK_QUARANTINE_DIR

    if WATERMARK_ACTION == "delete":
        image_path.unlink()
        return None

    return move_unique(image_path, quarantine_dir)


def handle_suspect_image(image_path: Path, images_dir: Path) -> Path:
    if WATERMARK_SUSPECT_ACTION == "keep":
        return image_path

    suspect_dir = images_dir.parent / WATERMARK_SUSPECT_DIR
    return move_unique(image_path, suspect_dir)


def download_and_filter_image(
    session: requests.Session,
    image_url: str,
    image_path: Path,
    images_dir: Path,
    watermarked: list[dict[str, Any]],
    watermark_suspects: list[dict[str, Any]],
    item: dict[str, Any],
) -> Path | None:
    download_file(session, image_url, image_path)

    if not FILTER_WATERMARKS:
        return image_path

    watermark_result = detect_watermark(image_path)
    if not watermark_result["watermarked"]:
        if watermark_result["confidence"] == "suspect":
            suspect_path = handle_suspect_image(image_path, images_dir)
            watermark_suspects.append(
                {
                    "id": item["id"],
                    "title": item["title"],
                    "original_path": str(image_path),
                    "filtered_path": str(suspect_path),
                    "action": WATERMARK_SUSPECT_ACTION,
                    "confidence": watermark_result["confidence"],
                    "reason": watermark_result["reason"],
                    "logo_score": watermark_result["logo_score"],
                    "corner_logo_score": watermark_result["corner_logo_score"],
                    "mode": MODE,
                }
            )
            if suspect_path == image_path:
                print(f"    watermark suspect -> kept {image_path}")
            else:
                print(f"    watermark suspect -> moved to {suspect_path}")
            return suspect_path
        return image_path

    filtered_path = handle_watermarked_image(image_path, images_dir)
    watermarked.append(
        {
            "id": item["id"],
            "title": item["title"],
            "original_path": str(image_path),
            "filtered_path": str(filtered_path) if filtered_path else None,
            "action": WATERMARK_ACTION,
            "confidence": watermark_result["confidence"],
            "reason": watermark_result["reason"],
            "logo_score": watermark_result["logo_score"],
            "corner_logo_score": watermark_result["corner_logo_score"],
            "mode": MODE,
        }
    )

    if filtered_path:
        print(f"    watermarked -> moved to {filtered_path}")
    else:
        print("    watermarked -> deleted")

    return filtered_path


def get_best_image_info(
    client: DeviantArtClient,
    deviation: dict[str, Any],
) -> tuple[str | None, int | None, int | None, str]:
    deviation_id = deviation.get("deviationid") or deviation.get("deviation_id") or deviation.get("id")

    if deviation_id:
        try:
            info = client.get_deviation_download_info(deviation_id)
            src = info.get("src")
            width = info.get("width")
            height = info.get("height")
            if src:
                return src, width, height, "original"
        except requests.HTTPError as exc:
            if exc.response is not None and exc.response.status_code == 429:
                print(f"    original lookup rate-limited for {deviation_id}")
            pass
        except Exception as exc:
            print(f"    original lookup failed for {deviation_id}: {exc}")

    content = deviation.get("content")
    if isinstance(content, dict) and content.get("src"):
        return content["src"], content.get("width"), content.get("height"), "content"

    preview = deviation.get("preview")
    if isinstance(preview, dict) and preview.get("src"):
        return preview["src"], preview.get("width"), preview.get("height"), "preview"

    media = deviation.get("media")
    if isinstance(media, dict):
        base_uri = media.get("baseUri") or media.get("base_uri")
        token = media.get("token")
        if base_uri:
            if isinstance(token, list) and token:
                return f"{base_uri}?token={token[0]}", None, None, "media"
            if isinstance(token, str) and token:
                return f"{base_uri}?token={token}", None, None, "media"
            return base_uri, None, None, "media"

    return None, None, None, "none"


def download_file(session: requests.Session, url: str, output_path: Path) -> None:
    response = session.get(url, stream=True, timeout=60)
    response.raise_for_status()

    content_type = response.headers.get("Content-Type", "")
    if not content_type.startswith("image/"):
        raise RuntimeError(f"URL did not return an image. Content-Type={content_type}")

    with output_path.open("wb") as file_handle:
        for chunk in response.iter_content(chunk_size=8192):
            if chunk:
                file_handle.write(chunk)


def request_page_with_retry(
    client: DeviantArtClient,
    username: str,
    offset: int,
    mode: str,
) -> dict[str, Any]:
    last_exc = None
    rate_limit_hits = 0

    while True:
        try:
            if mode == "gallery":
                return client.get_gallery_page(username, offset)
            if mode == "favourites":
                return client.get_favourites_page(username, offset)
            raise ValueError(f"Unknown mode: {mode}")

        except requests.HTTPError as exc:
            last_exc = exc
            response = exc.response

            if response is not None and response.status_code == 429:
                print(
                    f"[Rate limit] hit #{rate_limit_hits}/{MAX_RATE_LIMIT_RETRIES} "
                    f"at offset={offset}. Sleeping {RATE_LIMIT_SLEEP}s..."
                )
                rate_limit_hits += 1
                print(
                    f"[Rate limit] hit #{rate_limit_hits} at offset={offset}. "
                    f"Sleeping for {RATE_LIMIT_SLEEP} seconds..."
                )

                if rate_limit_hits >= MAX_RATE_LIMIT_RETRIES:
                    raise RuntimeError(
                        f"Rate limit persisted after {MAX_RATE_LIMIT_RETRIES} waits."
                    ) from exc

                time.sleep(RATE_LIMIT_SLEEP)
                continue

            raise

        except requests.RequestException as exc:
            last_exc = exc
            for attempt in range(RETRIES - 1):
                print(f"[Retry {attempt + 1}] error: {exc}")
                time.sleep(RETRY_WAIT)
                try:
                    if mode == "gallery":
                        return client.get_gallery_page(username, offset)
                    if mode == "favourites":
                        return client.get_favourites_page(username, offset)
                except requests.RequestException as retry_exc:
                    last_exc = retry_exc
                    exc = retry_exc
                    continue
            raise last_exc


def get_image_paths(folder_path: Path) -> list[Path]:
    if not folder_path.exists():
        raise RuntimeError(f"Folder does not exist: {folder_path}")

    image_extensions = {".jpg", ".jpeg", ".png", ".gif", ".webp", ".bmp", ".tif", ".tiff"}
    return [
        path for path in sorted(folder_path.iterdir())
        if path.is_file() and path.suffix.lower() in image_extensions
    ]


def scan_watermark_folder(folder_path: Path) -> None:
    image_paths = get_image_paths(folder_path)

    if not image_paths:
        print(f"No image files found in: {folder_path}")
        return

    print(f"Scanning {len(image_paths)} image(s) in: {folder_path}", flush=True)
    detected = 0

    for image_path in image_paths:
        result = detect_watermark(image_path)
        status = "WATERMARK" if result["watermarked"] else result["confidence"].upper()
        if result["watermarked"]:
            detected += 1
        print(
            f"{status:10} {image_path.name} | "
            f"logo_score={result['logo_score']} | "
            f"corner_logo_score={result['corner_logo_score']} | {result['reason']}",
            flush=True,
        )

    print(f"\nDetected {detected}/{len(image_paths)} as watermarked.", flush=True)


def benchmark_watermark_detector(watermark_folder: Path, clean_folder: Path) -> None:
    watermark_paths = get_image_paths(watermark_folder)
    clean_paths = get_image_paths(clean_folder)

    groups = [
        ("watermarked examples", watermark_paths),
        ("clean examples", clean_paths),
    ]

    for label, image_paths in groups:
        counts = {"watermarked": 0, "suspect": 0, "low": 0}
        print(f"\nScanning {label}: {len(image_paths)} image(s)", flush=True)

        for image_path in image_paths:
            if label == "clean examples":
                result = detect_watermark(image_path, use_ocr=False)
                if result["watermarked"] or result["confidence"] == "suspect":
                    result = detect_watermark(image_path)
            else:
                result = detect_watermark(image_path)
            if result["watermarked"]:
                counts["watermarked"] += 1
                status = "WATERMARK"
            elif result["confidence"] == "suspect":
                counts["suspect"] += 1
                status = "SUSPECT"
            else:
                counts["low"] += 1
                status = "LOW"

            if result["watermarked"] or result["confidence"] == "suspect":
                print(
                    f"{status:10} {image_path.name} | "
                    f"logo_score={result['logo_score']} | "
                    f"corner_logo_score={result['corner_logo_score']} | {result['reason']}",
                    flush=True,
                )

        print(
            f"Summary: watermarked={counts['watermarked']}, "
            f"suspect={counts['suspect']}, low={counts['low']}",
            flush=True,
        )


def run(username: str):
    out_dir = Path(OUTPUT_DIR)
    out_dir.mkdir(exist_ok=True)

    state_file, done_file = get_state_paths(username, MODE)

    offset = 0
    collected: list[dict[str, Any]] = []
    skipped: list[dict[str, Any]] = []
    watermarked: list[dict[str, Any]] = []
    watermark_suspects: list[dict[str, Any]] = []

    previous_state = load_state(state_file)
    if previous_state:
        print(f"Resuming from saved state: {state_file}")
        offset = previous_state.get("offset", 0)
        collected = previous_state.get("collected", [])
        skipped = previous_state.get("skipped", [])
        watermarked = previous_state.get("watermarked", [])
        watermark_suspects = previous_state.get("watermark_suspects", [])

    base_name = f"{username}_{MODE}"
    output_file = out_dir / f"{base_name}.json"
    skipped_file = out_dir / f"{base_name}_skipped.json"
    watermarked_file = out_dir / f"{base_name}_watermarked.json"
    watermark_suspects_file = out_dir / f"{base_name}_watermark_suspects.json"
    images_dir = out_dir / base_name
    images_dir.mkdir(exist_ok=True)

    client = DeviantArtClient()
    client.placebo()

    while LIMIT_TOTAL is None or len(collected) < LIMIT_TOTAL:
        try:
            data = request_page_with_retry(client, username, offset, MODE)
        except Exception as exc:
            print(f"[STOPPING] Saving state before exit: {exc}")
            save_state(
                state_file,
                username,
                MODE,
                offset,
                collected,
                skipped,
                watermarked,
                watermark_suspects,
            )
            print(f"State saved to: {state_file}")
            return

        results = data.get("results", [])
        if not results:
            break

        for dev in results:
            item = simplify_deviation(dev)
            collected.append(item)

            print(f"[{len(collected)}] {item['title']} | image={item['is_image']}")

            if not DRY_RUN and item["is_image"]:
                image_url, width, height, source_type = get_best_image_info(client, dev)

                if not image_url:
                    skipped.append({
                        "id": item["id"],
                        "title": item["title"],
                        "reason": "no usable image URL",
                        "mode": MODE,
                    })
                    print("    skipped -> no usable image URL found")

                elif source_type == "original":
                    filename_base = safe_filename(
                        item["title"] or f"image_{len(collected)}"
                    )
                    ext = guess_extension_from_url(image_url)
                    image_path = images_dir / f"{filename_base}{ext}"

                    if image_path.exists():
                        image_path = images_dir / f"{filename_base}_{item['id']}{ext}"

                    try:
                        final_path = download_and_filter_image(
                            client.session,
                            image_url,
                            image_path,
                            images_dir,
                            watermarked,
                            watermark_suspects,
                            item,
                        )
                        if final_path:
                            print(
                                f"    downloaded original -> {final_path} "
                                f"width={width} height={height}"
                            )
                        else:
                            print("    filtered original -> deleted watermarked image")
                    except Exception as exc:
                        skipped.append({
                            "id": item["id"],
                            "title": item["title"],
                            "reason": str(exc),
                            "mode": MODE,
                        })
                        print(f"    failed download -> {exc}")

                elif ONLY_ORIGINALS:
                    skipped.append({
                        "id": item["id"],
                        "title": item["title"],
                        "reason": f"not original ({source_type})",
                        "mode": MODE,
                    })
                    print(f"    skipped -> not original ({source_type})")

                elif not should_accept_fallback(image_url, source_type):
                    skipped.append({
                        "id": item["id"],
                        "title": item["title"],
                        "reason": f"blurred or low-quality fallback ({source_type})",
                        "mode": MODE,
                    })
                    print(f"    skipped -> blurred or low-quality fallback ({source_type})")

                else:
                    filename_base = safe_filename(
                        item["title"] or f"image_{len(collected)}"
                    )
                    ext = guess_extension_from_url(image_url)
                    image_path = images_dir / f"{filename_base}{ext}"

                    if image_path.exists():
                        image_path = images_dir / f"{filename_base}_{item['id']}{ext}"

                    try:
                        final_path = download_and_filter_image(
                            client.session,
                            image_url,
                            image_path,
                            images_dir,
                            watermarked,
                            watermark_suspects,
                            item,
                        )
                        if final_path:
                            print(
                                f"    downloaded fallback -> {final_path} "
                                f"source={source_type} width={width} height={height}"
                            )
                        else:
                            print("    filtered fallback -> deleted watermarked image")
                    except Exception as exc:
                        skipped.append({
                            "id": item["id"],
                            "title": item["title"],
                            "reason": str(exc),
                            "mode": MODE,
                        })
                        print(f"    failed download -> {exc}")

                time.sleep(SLEEP_SECONDS)

            if LIMIT_TOTAL is not None and len(collected) >= LIMIT_TOTAL:
                break

        if not data.get("has_more"):
            break

        offset = data.get("next_offset")
        if offset is None:
            break

        save_state(
            state_file,
            username,
            MODE,
            offset,
            collected,
            skipped,
            watermarked,
            watermark_suspects,
        )

        time.sleep(SLEEP_SECONDS)

    output = {
        "username": username,
        "mode": MODE,
        "total": len(collected),
        "dry_run": DRY_RUN,
        "only_originals": ONLY_ORIGINALS,
        "items": collected,
    }

    output_file.write_text(
        json.dumps(output, indent=2, ensure_ascii=False),
        encoding="utf-8",
    )
    skipped_file.write_text(
        json.dumps(skipped, indent=2, ensure_ascii=False),
        encoding="utf-8",
    )
    watermarked_file.write_text(
        json.dumps(watermarked, indent=2, ensure_ascii=False),
        encoding="utf-8",
    )
    watermark_suspects_file.write_text(
        json.dumps(watermark_suspects, indent=2, ensure_ascii=False),
        encoding="utf-8",
    )

    if state_file.exists():
        state_file.unlink()

    done_file.write_text(
        json.dumps(
            {
                "username": username,
                "mode": MODE,
                "completed": True,
                "total": len(collected),
                "saved_at": time.time(),
            },
            indent=2,
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )

    print("\nDone.")
    print(f"Saved metadata to: {output_file}")
    print(f"Saved skipped report to: {skipped_file}")
    print(f"Saved watermarked report to: {watermarked_file}")
    print(f"Saved watermark suspects report to: {watermark_suspects_file}")
    if not DRY_RUN:
        print(f"Saved images to: {images_dir}")


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Download DeviantArt gallery or favourite images and metadata."
    )
    parser.add_argument("username", nargs="?", help="DeviantArt username to download")
    parser.add_argument("--mode", choices=("gallery", "favourites"), default=MODE)
    parser.add_argument("--limit", type=int, default=LIMIT_TOTAL, help="Maximum items; omit for all")
    parser.add_argument("--output-dir", default=OUTPUT_DIR)
    parser.add_argument("--state-dir", default=STATE_DIR)
    parser.add_argument("--dry-run", action="store_true", help="Fetch metadata without images")
    parser.add_argument("--only-originals", action="store_true")
    parser.add_argument("--exclude-mature", action="store_true")
    parser.add_argument("--no-watermark-filter", action="store_true")
    parser.add_argument(
        "--watermark-action", choices=("quarantine", "delete"), default=WATERMARK_ACTION
    )
    parser.add_argument(
        "--suspect-action", choices=("quarantine", "keep"), default=WATERMARK_SUSPECT_ACTION
    )
    parser.add_argument("--sleep", type=float, default=SLEEP_SECONDS, help="Seconds between pages")
    parser.add_argument("--retries", type=int, default=RETRIES)
    parser.add_argument("--retry-wait", type=float, default=RETRY_WAIT)
    parser.add_argument("--rate-limit-sleep", type=float, default=RATE_LIMIT_SLEEP)
    parser.add_argument("--max-rate-limit-retries", type=int, default=MAX_RATE_LIMIT_RETRIES)
    parser.add_argument("--scan-watermark-folder", type=Path, metavar="DIR")
    parser.add_argument(
        "--benchmark-watermark-detector", nargs=2, type=Path, metavar=("WATERMARKED", "CLEAN")
    )
    args = parser.parse_args()
    if args.limit is not None and args.limit < 1:
        parser.error("--limit must be at least 1")
    if not args.username and not args.scan_watermark_folder and not args.benchmark_watermark_detector:
        parser.error("username is required unless a watermark utility is selected")
    return args


def main() -> None:
    global MODE, LIMIT_TOTAL, OUTPUT_DIR, STATE_DIR, SLEEP_SECONDS, RETRIES
    global RETRY_WAIT, RATE_LIMIT_SLEEP, MAX_RATE_LIMIT_RETRIES, DRY_RUN
    global ONLY_ORIGINALS, MATURE_CONTENT, FILTER_WATERMARKS, WATERMARK_ACTION
    global WATERMARK_SUSPECT_ACTION

    args = parse_args()
    if args.benchmark_watermark_detector:
        benchmark_watermark_detector(*args.benchmark_watermark_detector)
        return
    if args.scan_watermark_folder:
        scan_watermark_folder(args.scan_watermark_folder)
        return

    MODE = args.mode
    LIMIT_TOTAL = args.limit
    OUTPUT_DIR = args.output_dir
    STATE_DIR = args.state_dir
    SLEEP_SECONDS = args.sleep
    RETRIES = args.retries
    RETRY_WAIT = args.retry_wait
    RATE_LIMIT_SLEEP = args.rate_limit_sleep
    MAX_RATE_LIMIT_RETRIES = args.max_rate_limit_retries
    DRY_RUN = args.dry_run
    ONLY_ORIGINALS = args.only_originals
    MATURE_CONTENT = not args.exclude_mature
    FILTER_WATERMARKS = not args.no_watermark_filter
    WATERMARK_ACTION = args.watermark_action
    WATERMARK_SUSPECT_ACTION = args.suspect_action

    print(
        f"Starting download: user={args.username}, mode={MODE}, "
        f"limit={LIMIT_TOTAL}, dry_run={DRY_RUN}, originals_only={ONLY_ORIGINALS}"
    )
    run(args.username)


if __name__ == "__main__":
    main()
