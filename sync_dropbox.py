#!/usr/bin/env python3
"""Safely sync WebP derivatives from a Dropbox App Folder into the portfolio repo.

For an app configured with App Folder access, Dropbox API path "" is the
root of that app folder (MyPortfolioSync2026). Originals are read-only.
No files are deleted. images.json is replaced only after all files succeed.
"""
from __future__ import annotations

import hashlib
import io
import json
import os
import sys
import tempfile
import urllib.parse
from pathlib import Path, PurePosixPath

import dropbox
from dropbox.files import FileMetadata, FolderMetadata
from PIL import Image, ImageOps
import imagehash

APP_KEY = os.environ["DROPBOX_APP_KEY"]
APP_SECRET = os.environ["DROPBOX_APP_SECRET"]
REFRESH_TOKEN = os.environ["DROPBOX_REFRESH_TOKEN"]
# App Folder access: empty string means the app folder root.
DROPBOX_PORTFOLIO_PATH = os.environ.get("DROPBOX_PORTFOLIO_PATH", "").strip().rstrip("/")
IMAGES_DIR = Path("images")
JSON_PATH = Path("images.json")
VISUAL_REPORT_PATH = Path("visual_duplicate_candidates.json")
VALID_EXTENSIONS = {".jpg", ".jpeg", ".png", ".webp"}
MAX_SIZE = int(os.environ.get("MAX_IMAGE_SIDE", "1920"))
WEBP_QUALITY = int(os.environ.get("WEBP_QUALITY", "85"))
# Perceptual duplicate threshold: low values are deliberately conservative.
PHASH_MAX_DISTANCE = int(os.environ.get("PHASH_MAX_DISTANCE", "4"))
MIN_EXPECTED_IMAGES = int(os.environ.get("MIN_EXPECTED_IMAGES", "600"))


def fail(message: str) -> None:
    raise RuntimeError(message)


def list_all_entries(dbx, root: str):
    result = dbx.files_list_folder(root, recursive=True, include_deleted=False)
    entries = list(result.entries)
    while result.has_more:
        result = dbx.files_list_folder_continue(result.cursor)
        entries.extend(result.entries)
    return entries


def scan_categories(entries, root: str):
    root_norm = ("/" + root.strip("/")) if root.strip("/") else ""
    root_lower = root_norm.lower()
    image_entries = []
    ignored_non_images = 0

    for entry in entries:
        path_display = getattr(entry, "path_display", None)
        if not path_display:
            fail(f"Dropbox entry has no path_display: {getattr(entry, 'name', '?')}")
        path = PurePosixPath(path_display)
        if root_norm:
            if not path_display.lower().startswith(root_lower + "/"):
                fail(f"Dropbox returned item outside configured root: {path_display}")
            relative = path_display[len(root_norm):].lstrip("/")
        else:
            # Dropbox App Folder scope: paths are relative to the app folder.
            relative = path_display.lstrip("/")

        parts = PurePosixPath(relative).parts
        if not parts:
            continue
        # Intake folders are private staging areas, never portfolio categories.
        # Keep them out of images.json and out of published image derivatives.
        if parts[0] in {"Входящие_новые_фото", "Входящие_новые_фото_сравнение"}:
            continue
        if isinstance(entry, FolderMetadata):
            continue
        if not isinstance(entry, FileMetadata):
            continue
        if path.suffix.lower() not in VALID_EXTENSIONS:
            ignored_non_images += 1
            continue
        if len(parts) < 2:
            fail(f"Image must be inside a category folder, not at App Folder root: {path_display}")
        category = parts[0].strip()
        if not category or category in {".", ".."} or "/" in category or "\\" in category:
            fail(f"Invalid category folder name: {category!r}")
        image_entries.append((entry, category))

    if not image_entries:
        fail("No supported images found in the Dropbox App Folder.")
    if len(image_entries) < MIN_EXPECTED_IMAGES:
        fail(
            f"Safety stop: found only {len(image_entries)} images; minimum expected is "
            f"{MIN_EXPECTED_IMAGES}. Check that the App Folder contains the complete portfolio."
        )
    return image_entries, ignored_non_images


def output_path(category: str, digest: str) -> Path:
    # Keep physical filenames ASCII-only and flat. Category labels remain in
    # images.json; this avoids URL-encoding mismatches on GitHub Pages.
    return IMAGES_DIR / f"{digest}.webp"


def convert_image(data: bytes) -> bytes:
    with Image.open(io.BytesIO(data)) as source:
        image = ImageOps.exif_transpose(source)
        image.thumbnail((MAX_SIZE, MAX_SIZE), Image.Resampling.LANCZOS)
        has_alpha = image.mode in ("RGBA", "LA") or (
            image.mode == "P" and "transparency" in image.info
        )
        image = image.convert("RGBA" if has_alpha else "RGB")
        output = io.BytesIO()
        image.save(output, "WEBP", quality=WEBP_QUALITY, method=6)
        return output.getvalue()


def perceptual_hash(data: bytes) -> str:
    """Return a 64-bit pHash, stable across common JPG/PNG/WebP re-encodings."""
    with Image.open(io.BytesIO(data)) as source:
        image = ImageOps.exif_transpose(source).convert("RGB")
        image.thumbnail((512, 512), Image.Resampling.LANCZOS)
        return str(imagehash.phash(image, hash_size=8))


def find_visual_candidates(candidate_hash, prior_hashes):
    """Return possible visual matches for review; never decides deletion."""
    candidate = imagehash.hex_to_hash(candidate_hash)
    matches = []
    for prior_hash, prior_record in prior_hashes:
        distance = candidate - imagehash.hex_to_hash(prior_hash)
        if distance <= PHASH_MAX_DISTANCE:
            matches.append((prior_record, distance))
    return matches


def atomic_write_json(path: Path, data) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temp_name = tempfile.mkstemp(prefix=path.name + ".", suffix=".tmp", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(data, handle, ensure_ascii=False, indent=2)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temp_name, path)
    except Exception:
        try:
            os.unlink(temp_name)
        except OSError:
            pass
        raise


def sync(dbx=None):
    if dbx is None:
        dbx = dropbox.Dropbox(
            oauth2_refresh_token=REFRESH_TOKEN,
            app_key=APP_KEY,
            app_secret=APP_SECRET,
        )
    print("Scanning Dropbox App Folder root (MyPortfolioSync2026)." if not DROPBOX_PORTFOLIO_PATH
          else f"Scanning only: {DROPBOX_PORTFOLIO_PATH}")
    entries = list_all_entries(dbx, DROPBOX_PORTFOLIO_PATH)
    images, ignored = scan_categories(entries, DROPBOX_PORTFOLIO_PATH)
    print(f"Found {len(images)} image entries; ignored {ignored} non-image files.")

    records = []
    # Global content deduplication: the same original must appear only once,
    # even if it is accidentally stored in more than one Dropbox category.
    seen = set()
    perceptual_seen = []
    visual_candidates = []
    converted_cache = {}
    for number, (entry, category) in enumerate(images, 1):
        try:
            _, response = dbx.files_download(entry.path_lower)
            original = response.content
            digest = hashlib.sha256(original).hexdigest()
            duplicate_key = digest
            if duplicate_key in seen:
                print(f"Exact duplicate skipped (SHA-256): {entry.name}")
                continue

            visual_hash = perceptual_hash(original)
            # Similarity is only a review signal. Different photos from one
            # shoot can have close pHashes, so never drop them automatically.
            matches = find_visual_candidates(visual_hash, perceptual_seen)
            for match, distance in matches:
                visual_candidates.append({
                    "distance": int(distance),
                    "candidate_original": entry.name,
                    "candidate_category": category,
                    "candidate_sha256": digest,
                    "candidate_src": f"images/{digest}.webp",
                    "matched_original": match.get("originalName", match.get("title", "")),
                    "matched_category": match.get("folderName", ""),
                    "matched_sha256": match.get("sha256", ""),
                    "matched_src": match.get("src", ""),
                })
                print(
                    f"Visual review candidate (pHash distance {distance}): {entry.name} "
                    f"vs {match.get('originalName', match.get('title', 'previous image'))}; keeping both"
                )

            seen.add(duplicate_key)
            destination = output_path(category, digest)
            destination.parent.mkdir(parents=True, exist_ok=True)
            if not destination.exists():
                webp = converted_cache.get(digest)
                if webp is None:
                    webp = convert_image(original)
                    converted_cache[digest] = webp
                fd, temp_name = tempfile.mkstemp(prefix=digest + ".", suffix=".tmp", dir=str(destination.parent))
                try:
                    with os.fdopen(fd, "wb") as handle:
                        handle.write(webp)
                        handle.flush()
                        os.fsync(handle.fileno())
                    os.replace(temp_name, destination)
                except Exception:
                    try:
                        os.unlink(temp_name)
                    except OSError:
                        pass
                    raise

            name = Path(entry.name).stem
            records.append({
                "src": destination.as_posix(),
                "title": name.replace("_", " ").replace("-", " "),
                "category": category,
                "folder": urllib.parse.quote(category.lower(), safe=""),
                "folderName": category,
                "sha256": digest,
                "phash": visual_hash,
                "originalName": entry.name,
            })
            perceptual_seen.append((visual_hash, records[-1]))
            if number % 25 == 0 or number == len(images):
                print(f"Processed {number}/{len(images)}")
        except Exception as exc:
            fail(f"Failed processing {entry.path_display}: {exc}")

    if not records:
        fail("No records produced; images.json was not changed.")
    records.sort(key=lambda item: (item["folderName"].casefold(), item["title"].casefold(), item["sha256"]))
    atomic_write_json(JSON_PATH, records)
    visual_candidates.sort(key=lambda item: (item["distance"], item["candidate_original"].casefold()))
    atomic_write_json(VISUAL_REPORT_PATH, {
        "policy": "pHash is review-only; no image is removed based on visual similarity.",
        "threshold": PHASH_MAX_DISTANCE,
        "candidate_pair_count": len(visual_candidates),
        "pairs": visual_candidates,
    })
    print(
        f"Published {len(records)} records; skipped only exact SHA-256 duplicates. "
        f"Found {len(visual_candidates)} visual review candidate pairs. No files were deleted."
    )
    return records


if __name__ == "__main__":
    try:
        sync()
    except Exception as exc:
        print(f"SYNC FAILED: {exc}", file=sys.stderr)
        sys.exit(1)
