# DeviantArt Downloader

A command-line tool that downloads image metadata and the best available image files from a DeviantArt user's gallery or favourites. It resumes interrupted downloads, rejects blurred previews, can prefer originals, and detects or quarantines likely DeviantArt watermarks.

Only download work you have permission to save. Follow DeviantArt's terms and the artist's rights. Mature content is requested by default when the API account can access it; use `--exclude-mature` to disable it.

## Setup

Python 3.10 or newer is recommended.

```bash
python -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
```

Create a DeviantArt application, then provide its OAuth client credentials as environment variables. Never commit real values; `.env.example` is only a template.

```bash
export DEVIANTART_CLIENT_ID="your_client_id"
export DEVIANTART_CLIENT_SECRET="your_client_secret"
```

Optional: install the `tesseract` executable for OCR-based watermark detection. Pillow-based logo detection works without it.

## Usage

Download all gallery images:

```bash
python deviantart_downloader.py some_artist --mode gallery
```

Inspect the first 20 favourites without downloading images:

```bash
python deviantart_downloader.py some_artist --mode favourites --limit 20 --dry-run
```

Outputs go under `deviantart_downloads/`; resumable progress goes under `deviantart_state/`. Both are excluded from Git because their metadata can identify users and contain temporary signed URLs.

## Options

| Option | Default | Meaning |
| --- | --- | --- |
| `username` | required | DeviantArt account whose content is fetched. |
| `--mode {gallery,favourites}` | `favourites` | Source collection. |
| `--limit N` | all | Stop after collecting N items. |
| `--output-dir DIR` | `deviantart_downloads` | Metadata and image destination. |
| `--state-dir DIR` | `deviantart_state` | Resume-state destination. |
| `--dry-run` | off | Save metadata without downloading images. |
| `--only-originals` | off | Skip items when the official original is unavailable. |
| `--exclude-mature` | off | Do not request mature content. |
| `--no-watermark-filter` | off | Disable watermark inspection. |
| `--watermark-action {quarantine,delete}` | `quarantine` | Handle definite matches. Deletion is irreversible. |
| `--suspect-action {quarantine,keep}` | `quarantine` | Handle uncertain matches. |
| `--sleep SECONDS` | `1.5` | Delay between API pages. |
| `--retries N` | `3` | Attempts for ordinary request failures. |
| `--retry-wait SECONDS` | `5` | Delay between ordinary retries. |
| `--rate-limit-sleep SECONDS` | `600` | Delay after an API rate limit. |
| `--max-rate-limit-retries N` | `6` | Maximum rate-limit waits. |
| `--scan-watermark-folder DIR` | — | Classify a folder; no API credentials needed. |
| `--benchmark-watermark-detector WATERMARKED CLEAN` | — | Compare results on two labelled folders. |
| `-h`, `--help` | — | Show authoritative CLI help. |

The standalone classifier moves definite and suspect matches into separate subdirectories and writes a JSON report:

```bash
python classify_watermark_suspects.py path/to/images
python classify_watermark_suspects.py path/to/images \
  --watermarked-dir _watermarked --suspect-dir _watermark_suspect
```

## Behavior and caveats

For each item, the tool requests the official original first. If originals-only mode is disabled, it may use a non-blurred content URL; preview and explicitly blurred URLs are rejected.

Watermark detection combines optional Tesseract OCR with logo-pattern heuristics. Heuristics can produce false positives, so review quarantine folders and prefer `--watermark-action quarantine` when preserving files matters.

After interruption, rerun the same username and mode to resume. Successful completion writes a done-state report and removes in-progress state.

## Tests

```bash
python -m unittest -v
```

Tests cover the Pillow-based watermark detector and make no network requests.
