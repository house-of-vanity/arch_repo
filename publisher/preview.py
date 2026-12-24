"""Offline release fixtures for the actual Windows indexing/signing preview."""
from pathlib import Path
import shutil
import sys
import subprocess
import tempfile
from unittest.mock import patch

import publish


def preview(work):
    projects, templates = publish.registry()
    with tempfile.TemporaryDirectory() as directory:
        fixtures = Path(directory)
        releases = {}
        # Build/verify both a current WinGet-only release and a legacy
        # combined producer using actual Windows EXE and Zstandard fixtures.
        for repository, tag, release_id in (("house-of-vanity/dk2b", "v0.1.1-rc3", 1),
                                             ("house-of-vanity/tsunagi", "v1.0.3", 2)):
            config = projects[repository]
            needed = publish.requirements(repository, tag, config, templates[repository])
            release = {"id": release_id, "tag_name": tag, "draft": False,
                       "published_at": f"2026-01-0{release_id}T00:00:00Z", "assets": []}
            for name, spec in needed.items():
                destination = fixtures / name
                if spec["format"] == "winget":
                    shutil.copyfile(sys.executable, destination)
                else:
                    metadata = fixtures / ".PKGINFO"
                    version = spec.get("package_version", "{arch_version}-1").format(**publish.variables(tag, config))
                    metadata.write_text(f'pkgname = {spec["package"]}\npkgver = {version}\narch = {spec["architecture"]}\n', encoding="utf-8")
                    subprocess.run(["tar", "--zstd", "-cf", str(destination), "-C", str(fixtures), ".PKGINFO"], check=True)
                    if destination.read_bytes()[:4] != b"\x28\xb5\x2f\xfd":
                        raise ValueError("Preview must exercise actual Zstandard package decompression")
                release["assets"].append({"name": name, "state": "uploaded", "size": destination.stat().st_size,
                                          "digest": "sha256:" + publish.catalog.digest(destination),
                                          "browser_download_url": f"https://github.com/{repository}/releases/download/{tag}/{name}"})
            releases[repository] = [release]
        def copy(url, path):
            path.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(fixtures / url.rsplit("/", 1)[-1], path)
        with patch.object(publish, "releases", side_effect=lambda repository, tag=None: releases[repository]), \
             patch.object(publish.catalog, "inventory", return_value={}), \
             patch.object(publish.catalog, "download", side_effect=copy):
            publish.prepare(work)


if __name__ == "__main__":
    preview(Path(sys.argv[1]))
