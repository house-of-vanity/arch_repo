"""Offline release fixtures for the actual Windows indexing/signing preview."""
from io import BytesIO
import hashlib
import json
from pathlib import Path
import shutil
import sys
import subprocess
import tarfile
import tempfile
from unittest.mock import patch

import publish


def preview(work):
    repository = "house-of-vanity/dk2b"
    tag = "v0.1.0-rc1"
    projects, templates = publish.registry()
    needed = publish.requirements(repository, tag, projects[repository], templates[repository])
    with tempfile.TemporaryDirectory() as directory:
        fixtures = Path(directory)
        release = {"id": 1, "tag_name": tag, "draft": False, "published_at": "2026-01-01T00:00:00Z", "assets": []}
        for name, spec in needed.items():
            destination = fixtures / name
            if spec["format"] == "winget":
                shutil.copyfile(sys.executable, destination)
            else:
                metadata = fixtures / ".PKGINFO"
                metadata.write_bytes(b"pkgname = dk2b\npkgver = 0.1.0rc1-1\narch = x86_64\n")
                subprocess.run(["tar", "--zstd", "-cf", str(destination), "-C", str(fixtures), ".PKGINFO"], check=True)
                if destination.read_bytes()[:4] != b"\x28\xb5\x2f\xfd":
                    raise ValueError("Preview must exercise actual Zstandard package decompression")
            release["assets"].append({"name": name, "state": "uploaded", "size": destination.stat().st_size,
                                      "digest": "sha256:" + publish.catalog.digest(destination),
                                      "browser_download_url": f"https://github.com/{repository}/releases/download/{tag}/{name}"})
        def copy(url, path):
            path.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(fixtures / url.rsplit("/", 1)[-1], path)
        with patch.object(publish, "releases", return_value=[release]), \
             patch.object(publish.catalog, "inventory", return_value={}), \
             patch.object(publish.catalog, "download", side_effect=copy):
            publish.prepare(work, repository, tag)


if __name__ == "__main__":
    preview(Path(sys.argv[1]))
