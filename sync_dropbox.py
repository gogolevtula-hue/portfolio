#!/usr/bin/env python3
"""Safely build the portfolio's WebP derivatives and images.json from one Dropbox folder.

Dropbox originals are read-only. This script never deletes Dropbox files or local
images. It publishes images.json only after every discovered image was downloaded
and converted successfully.
"""
from __future__ import annotations

import hashlib
import io
import json
import os
import re
import sys
import tempfile
import urllib.parse
from pathlib import Path, PurePosixPath

import dropbox
from dropbox.files import FileMetadata, FolderMetadata
from PIL import Image, ImageOps

DROPBOX_APP_KEY = os.environ["DROPBOX_APP_KEY"]
DROPBOX_APP_SECRET = os.environ["DROPBOX_APP_SECRET"]
DROPBOX_REFRESH_TOKEN = os.environ["DROPBOX_REFRESH_TOKEN"]
DROPBOX_PORTFOLIO_PATH = (os.environ.get("DROPBOX_PORTFOLIO_PATH") or "/Приложения/MyPortfolioSync2026").rstrip("/")

IMAGES_DIR = Path(os.environ.get("IMAGES_DIR", "images"))
JSON_PATH = Path(os.environ.get("JSON_PATH", "images.json"))
VALID_EXTENSIONS = {".jpg", ".jpeg", ".png", ".webp"}
MAX_SIZE = int(os.environ.get("MAX_IMAGE_SIDE", "1920"))
WEBP_QUALITY = int(os.environ.get("WEBP_QUALITY", "85"))
MIN_EXPECTED_IMAGES = int(os.environ.get("MIN_EXPECTED_IMAGES", "681"))


def fail(message: str) -> None:
    raise RuntimeError(message)


def clean_category(category: str) -> str:
    """Reject unsafe folder names; retain the actual Russian display name."""
    category = category.strip()
    if not category or category in {".", ".."}:
        fail(f"Invalid empty/dot category folder: {category!r}")
    if "/" in category or "\\" in category or "\x00" in category:
        fail(f"Invalid category folder name: {category!r}")
    return category


def list_all_entries(dbx, root: str):
    result = dbx.files_list_folder(root, recursive=True, include_deleted=False)
    entries = list(result.entries)
    while result.has_more:
        result = dbx.files_list_folder_continue(result.cursor)
        entries.extend(result.entries)
    return entries


def scan_categories(entries, root: str):
    root_norm = "/" + root.strip("/")
    root_lower = root_norm.lower()
    categories = {}
    image_entries = []
    ignored_non_images = 0

    for entry in entries:
        path_display = getattr(entry, "path_display", None)
        if not path_display:
            fail(f"Dropbox entry has no path_display: {getattr(entry, 'name', '?')}")
        path = PurePosixPath(path_display)
        parent = str(path.parent)
        if not (path_display.lower().startswith(root_lower + "/")):
            fail(f"Dropbox returned an item outside configured root: {path_display}")

        relative = path_display[len(root_norm):].lstrip("/")
        parts = PurePosixPath(relative).parts
        if not parts:
            continue

        if isinstance(entry, FolderMetadata):
            if len(parts) == 1:
                categories[parts[0]] = parts[0]
            continue

        if not isinstance(entry, FileMetadata):
            continue

        if path.suffix.lower() not in VALID_EXTENSIONS:
            ignored_non_images += 1
            continue

        if len(parts) < 2:
            fail(f"Image must be inside a category folder, not the portfolio root: {path_display}")

        category = clean_category(parts[0])
        if category not in categories:
            # Dropbox recursive listing normally includes folders, but derive the
            # first-level folder from the path if the API omits folder metadata.
            categories[category] = category

        image_entries.append((entry, category))

    if not image_entries:
        fail(f"No supported images found under Dropbox folder {root_norm}")
    if len(image_entries) < MIN_EXPECTED_IMAGES:
        fail(
            f"Safety stop: found only {len(image_entries)} images; "
            f"minimum expected is {MIN_EXPECTED_IMAGES}. "
            "Check Dropbox path/permissions before publishing."
        )
    return image_entries, ignored_non_images


def make_output_path(category: str, digest: str) -> Path:
    slug = urllib.parse.quote(category.lower(), safe="")
    return IMAGES_DIR / slug / f"{digest}.webp"


def convert_image(original_bytes: bytes) -> bytes:
    with Image.open(io.BytesIO(original_bytes)) as source:
        image = ImageOps.exif_transpose(source)
        image.thumbnail((MAX_SIZE, MAX_SIZE), Image.Resampling.LANCZOS)
        has_alpha = image.mode in ("RGBA", "LA") or (
            image.mode == "P" and "transparency" in image.info
        )
        if has_alpha:
            image = image.convert("RGBA")
        else:
            image = image.convert("RGB")
        out = io.BytesIO()
        image.save(out, format="WEBP", quality=WEBP_QUALITY, method=6)
        return out.getvalue()


def atomic_write_json(path: Path, payload) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temp_name = tempfile.mkstemp(prefix=path.name + ".", suffix=".tmp", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(payload, handle, ensure_ascii=False, indent=2)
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


def sync(dbx=None) -> list[dict]:
    if dbx is None:
        dbx = dropbox.Dropbox(
            oauth2_refresh_token=DROPBOX_REFRESH_TOKEN,
            app_key=DROPBOX_APP_KEY,
            app_secret=DROPBOX_APP_SECRET,
        )

    print(f"Scanning only: {DROPBOX_PORTFOLIO_PATH}")
    entries = list_all_entries(dbx, DROPBOX_PORTFOLIO_PATH)
    image_entries, ignored = scan_categories(entries, DROPBOX_PORTFOLIO_PATH)
    print(f"Found {len(image_entries)} image entries; ignored {ignored} non-image files.")

    records = []
    seen_category_hashes = set()
    conversion_cache = {}

    # Do not touch images.json until every image has been downloaded and converted.
    for index, (entry, category) in enumerate(image_entries, start=1):
        try:
            _, response = dbx.files_download(entry.path_lower)
            original = response.content
            digest = hashlib.sha256(original).hexdigest()
            key = (category, digest)
            if key in seen_category_hashes:
                print(f"[{index}/{len(image_entries)}] Duplicate in category skipped: {entry.path_display}")
                continue
            seen_category_hashes.add(key)

            target = make_output_path(category, digest)
            target.parent.mkdir(parents=True, exist_ok=True)

            if not target.exists():
                converted = conversion_cache.get(digest)
                if converted is None:
                    converted = convert_image(original)
                    conversion_cache[digest] = converted
                fd, temp_name = tempfile.mkstemp(prefix=digest + ".", suffix=".tmp", dir=str(target.parent))
                try:
                    with os.fdopen(fd, "wb") as handle:
                        handle.write(converted)
                        handle.flush()
                        os.fsync(handle.fileno())
                    os.replace(temp_name, target)
                except Exception:
                    try:
                        os.unlink(temp_name)
                    except OSError:
                        pass
                    raise

            stem = Path(entry.name).stem
            folder_slug = urllib.parse.quote(category.lower(), safe="")
            records.append({
                "src": target.as_posix(),
                "title": stem.replace("_", " ").replace("-", " "),
                "category": category,
                "folder": folder_slug,
                "folderName": category,
                "sha256": digest,
                "originalName": entry.name,
            })
            if index % 25 == 0 or index == len(image_entries):
                print(f"Processed {index}/{len(image_entries)}")
        except Exception as exc:
            fail(f"Failed processing {entry.path_display}: {exc}")

    if not records:
        fail("No portfolio records were produced; images.json was not changed.")

    records.sort(key=lambda item: (item["folderName"].casefold(), item["title"].casefold(), item["sha256"]))
    atomic_write_json(JSON_PATH, records)
    print(f"Published {len(records)} records to {JSON_PATH}. No files were deleted.")
    return records


if __name__ == "__main__":
    try:
        sync()
    except Exception as error:
        print(f"SYNC FAILED: {error}", file=sys.stderr)
        sys.exit(1)
