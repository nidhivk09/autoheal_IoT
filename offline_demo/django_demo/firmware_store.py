"""
Offline replacement for controller/firmware_store.py (Azure Blob Storage):
the same functions, serving the images in offline_demo/firmware_bin/
(listed in releases.json) from the hub's plain-HTTP port. The URL carries a
__HUB_HOST__ placeholder that the hub fills in with the address the target
device reaches the laptop on.
"""
from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import datetime, timezone

import demo_common


@dataclass
class FirmwareRelease:
    blob_name: str
    version: str
    variant: str  # "good" | "bad"
    size: int
    uploaded_at: datetime | None


def list_releases() -> list[FirmwareRelease]:
    manifest = demo_common.FIRMWARE_DIR / "releases.json"
    if not manifest.exists():
        return []
    releases = []
    for r in json.loads(manifest.read_text()):
        path = demo_common.FIRMWARE_DIR / r["blob_name"]
        if not path.exists():
            continue
        releases.append(FirmwareRelease(
            blob_name=r["blob_name"], version=r["version"], variant=r["variant"], size=path.stat().st_size,
            uploaded_at=datetime.fromtimestamp(path.stat().st_mtime, tz=timezone.utc),
        ))
    releases.sort(key=lambda r: r.uploaded_at or datetime.min.replace(tzinfo=timezone.utc), reverse=True)
    return releases


def latest_release(variant: str) -> FirmwareRelease | None:
    return next((r for r in list_releases() if r.variant == variant), None)


def find_release(blob_name: str) -> FirmwareRelease | None:
    return next((r for r in list_releases() if r.blob_name == blob_name), None)


def sas_url(blob_name: str) -> str:
    return f"http://__HUB_HOST__:8080/firmware/{blob_name}"
