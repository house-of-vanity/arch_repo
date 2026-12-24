"""Serialized, registry-driven GitHub Release -> OpenArtifact publisher.

prepare is read-only. finish is called only after signed WinGet publication and
native client verification; its last operation is the durable completion receipt.
"""
import argparse
from datetime import datetime, timezone
import hashlib
from io import BytesIO
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tarfile
import threading
import time
from urllib.error import HTTPError
from urllib.parse import quote
from urllib.request import Request, urlopen

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "winget"))
import catalog

REGISTRY = ROOT / "publisher/projects.json"
REPOSITORY = re.compile(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+")
TAG = re.compile(r"v(0|[1-9]\d*)\.(0|[1-9]\d*)\.(0|[1-9]\d*)(?:-[A-Za-z][0-9A-Za-z]*(?:\.[0-9A-Za-z]+)*)?")
MAX_ASSET = 1024 * 1024 * 1024


def variables(tag, config=None):
    if not TAG.fullmatch(tag):
        raise ValueError(f"Unsupported release tag: {tag!r}")
    arch_version = (config or {}).get("arch_version_overrides", {}).get(tag, tag[1:].replace("-", ""))
    if not re.fullmatch(r"[0-9][0-9A-Za-z._]*", arch_version):
        raise ValueError("Invalid registered Arch version")
    return {"tag": tag, "version": tag[1:], "arch_version": arch_version}


def receipt_path(repository, tag):
    if not REPOSITORY.fullmatch(repository):
        raise ValueError("Invalid producer repository")
    variables(tag)
    return f"release-receipts/{repository}/{tag}.json"


def read_json(url, github=False):
    headers = {"Accept": "application/vnd.github+json"} if github else {}
    if github and os.environ.get("GH_TOKEN"):
        headers["Authorization"] = "Bearer " + os.environ["GH_TOKEN"]
    with urlopen(Request(url, headers=headers), timeout=60) as response:
        return json.load(response)


def releases(repository, tag=None):
    if not REPOSITORY.fullmatch(repository):
        raise ValueError("Invalid repository")
    base = f"https://api.github.com/repos/{repository}/releases"
    if tag:
        variables(tag)
        return [read_json(base + "/tags/" + quote(tag, safe=""), github=True)]
    result = []
    for page in range(1, 101):
        items = read_json(f"{base}?per_page=100&page={page}", github=True)
        result.extend(items)
        if len(items) < 100:
            return result
    raise ValueError("Release pagination exceeded 100 pages; refusing a partial scan")


def publication_formats(config):
    """WinGet-only producers publish their other package formats themselves."""
    return ("winget",) if config.get("winget_only", False) else ("pacman", "winget")


def registry():
    projects = json.loads(REGISTRY.read_text(encoding="utf-8"))
    templates = json.loads(catalog.PACKAGES.read_text(encoding="utf-8"))
    for repository, config in projects.items():
        if not REPOSITORY.fullmatch(repository) or repository not in templates:
            raise ValueError(f"Producer must be registered in both registries: {repository}")
        if type(config.get("winget_only", False)) is not bool:
            raise ValueError("winget_only must be a boolean")
        if not templates[repository]["Installers"]:
            raise ValueError("WinGet assets are required")
        if config.get("winget_only"):
            if config.get("pacman") or config.get("pacman_repository") or config.get("pacman_testing_repository"):
                raise ValueError("WinGet-only producers must not declare central pacman uploads")
        else:
            if not re.fullmatch(r"[A-Za-z0-9_.-]+", config.get("pacman_repository", "")):
                raise ValueError("Invalid pacman repository")
            if config.get("pacman_testing_repository") and not re.fullmatch(r"[A-Za-z0-9_.-]+", config["pacman_testing_repository"]):
                raise ValueError("Invalid testing pacman repository")
            if not config.get("pacman"):
                raise ValueError("Combined producers require pacman assets")
    return projects, templates


def requirements(repository, tag, config, template):
    values = variables(tag, config)
    template = catalog.version_template(template, tag)
    result = {}
    for item in config.get("pacman", []):
        name = item["asset"].format(**values)
        result[name] = {"format": "pacman", **item}
    for installer in template["Installers"]:
        url = installer["InstallerUrl"].format(**values)
        prefix = f"https://github.com/{repository}/releases/download/{tag}/"
        if not url.startswith(prefix):
            raise ValueError("Installer template must refer to its registered GitHub Release")
        name = url[len(prefix):]
        if name in result:
            raise ValueError("Duplicate asset registration")
        result[name] = {"format": "winget", "url": url}
    for name in result:
        if not re.fullmatch(r"[A-Za-z0-9._+-]+", name) or name in (".", ".."):
            raise ValueError("Unsafe asset name")
    return result


def release_assets(repository, release, needed):
    tag = release["tag_name"]
    if release.get("draft"):
        return None
    assets = {}
    for item in release["assets"]:
        if item["name"] in assets:
            raise ValueError("Duplicate GitHub release asset")
        assets[item["name"]] = item
    if not needed.keys() <= assets.keys():
        print(f"Pending {repository} {tag}: missing {sorted(needed.keys() - assets.keys())}", flush=True)
        return None
    for name in needed:
        asset = assets[name]
        expected = f"https://github.com/{repository}/releases/download/{tag}/{name}"
        if asset["browser_download_url"] != expected or asset.get("state") != "uploaded":
            raise ValueError("Unexpected GitHub asset URL or upload state")
        if not isinstance(asset.get("size"), int) or not 0 < asset["size"] <= MAX_ASSET:
            raise ValueError("Invalid GitHub asset size")
        if asset.get("digest") and not re.fullmatch(r"sha256:[0-9a-fA-F]{64}", asset["digest"]):
            raise ValueError("Unsupported GitHub asset digest")
    return {name: assets[name] for name in needed}


def receipt_valid(receipt, repository, tag, expected=None, required_formats=("pacman", "winget")):
    if not isinstance(receipt, dict) or receipt.get("schema") != 1:
        return False
    if receipt.get("repository") != repository or receipt.get("tag") != tag:
        return False
    formats = receipt.get("formats", {})
    if not isinstance(formats, dict) or not isinstance(receipt.get("assets"), dict):
        return False
    if not isinstance(receipt.get("release_id"), int) or receipt["release_id"] <= 0:
        return False
    # A transitioned producer may have immutable combined receipts for its
    # historical releases. Accept those, but never invent pacman verification
    # on a new WinGet-only receipt (or let it satisfy a legacy combined wait).
    if "winget" not in required_formats or not set(required_formats) <= {"winget", "pacman"}:
        return False
    if not set(required_formats) <= formats.keys() or not formats.keys() <= {"winget", "pacman"}:
        return False
    if any(not isinstance(value, dict) or value.get("status") != "verified" for value in formats.values()):
        return False
    if "pacman" in formats and (not isinstance(formats["pacman"].get("files"), list) or not formats["pacman"]["files"]):
        return False
    if not formats["winget"].get("package") or formats["winget"].get("version") != tag[1:]:
        return False
    if not receipt.get("assets") or not all(
        isinstance(asset, dict) and re.fullmatch(r"[0-9a-f]{64}", str(asset.get("sha256", "")))
        and isinstance(asset.get("size"), int) and asset["size"] > 0
        for asset in receipt["assets"].values()
    ):
        return False
    if expected is not None:
        if receipt.get("release_id") != expected["id"]:
            raise ValueError("Published GitHub release was replaced")
        if expected.get("package") and formats["winget"]["package"] != expected["package"]:
            raise ValueError("Receipt WinGet package identity changed")
        for name, asset in expected["assets"].items():
            recorded = receipt["assets"].get(name, {})
            if recorded.get("size") != asset["size"] or (
                    asset.get("digest") and "sha256:" + recorded.get("sha256", "") != asset["digest"].lower()):
                raise ValueError(f"Published release asset changed: {name}")
    return True


def read_pkginfo(path):
    # Read exactly the metadata member to stdout; never extract arbitrary paths.
    process = subprocess.Popen(["tar", "-xOf", str(path), ".PKGINFO"], stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
    result = []
    reader = threading.Thread(target=lambda: result.append(process.stdout.read(1024 * 1024 + 1)), daemon=True)
    reader.start()
    try:
        reader.join(timeout=30)
        if reader.is_alive():
            raise ValueError("Timed out reading .PKGINFO")
        data = result[0]
        if len(data) > 1024 * 1024:
            raise ValueError("Oversized .PKGINFO")
        if process.wait(timeout=30):
            raise ValueError("Cannot read package .PKGINFO")
    finally:
        if process.poll() is None:
            process.kill()
            process.wait()
        reader.join(timeout=5)
        process.stdout.close()
    fields = {}
    for line in data.decode("utf-8").splitlines():
        if " = " not in line:
            continue
        key, value = line.split(" = ", 1)
        if key in ("pkgname", "pkgver", "arch"):
            if key in fields:
                raise ValueError("Duplicate package identity field")
            fields[key] = value
    return fields


def validate_pkginfo(fields, spec, config, tag):
    full_version = fields.get("pkgver", "")
    epoch, version = (full_version.split(":", 1) if ":" in full_version else ("0", full_version))
    if not epoch.isdigit() or int(epoch) not in config.get("allowed_epochs", [0]):
        raise ValueError("Unregistered package epoch")
    expected = spec.get("package_version", "{arch_version}-1").format(**variables(tag, config))
    if fields.get("pkgname") != spec["package"] or fields.get("arch") != spec["architecture"] or version != expected:
        raise ValueError("Package .PKGINFO does not match the registered asset identity")
    return f'{fields["pkgname"]}-{full_version}-{fields["arch"]}.pkg.tar.zst'


def discover(repository=None, tag=None, batch=5):
    projects, templates = registry()
    if bool(repository) != bool(tag):
        raise ValueError("Specify both repository and tag, or neither to poll")
    if repository and repository not in projects:
        raise ValueError("Unknown producer; register it before dispatching")
    if not 1 <= batch <= 20:
        raise ValueError("Batch must be between 1 and 20")
    existing = catalog.inventory()
    pending = []
    for producer, config in projects.items():
        if repository and producer != repository:
            continue
        for release in releases(producer, tag):
            release_tag = release["tag_name"]
            if not TAG.fullmatch(release_tag) or release.get("draft"):
                continue
            if release_tag in config.get("excluded_releases", {}):
                if tag:
                    print(f"Skipped {producer} {release_tag}: {config['excluded_releases'][release_tag]}", flush=True)
                continue
            needed = requirements(producer, release_tag, config, templates[producer])
            assets = release_assets(producer, release, needed)
            if assets is None:
                continue
            path = receipt_path(producer, release_tag)
            if path in existing:
                receipt = read_json(catalog.BASE + quote(path))
                if hashlib.sha256((json.dumps(receipt, sort_keys=True) + "\n").encode()).hexdigest() != existing[path]:
                    raise ValueError("Receipt inventory checksum mismatch")
                if not receipt_valid(receipt, producer, release_tag,
                                     {"id": release["id"], "assets": assets,
                                      "package": templates[producer]["PackageIdentifier"]},
                                     publication_formats(config)):
                    raise ValueError("Invalid completion receipt")
                continue
            pending.append((release.get("published_at") or "", producer, release_tag, release, needed, assets))
    pending.sort(key=lambda item: item[:3])
    return pending[:batch]


def output_pending(count):
    if os.environ.get("GITHUB_OUTPUT"):
        with open(os.environ["GITHUB_OUTPUT"], "a", encoding="utf-8") as output:
            print(f"pending={str(bool(count)).lower()}\ncount={count}", file=output)


def prepare(work, repository=None, tag=None, batch=5):
    pending = discover(repository, tag, batch)
    projects, templates = registry()
    selected = []
    work.mkdir(parents=True, exist_ok=True)
    for _, producer, release_tag, release, needed, assets in pending:
        config = projects[producer]
        local = {}
        records = {}
        pacman = []
        for name, asset in assets.items():
            target = work / "assets" / producer / release_tag / name
            catalog.download(asset["browser_download_url"], target)
            checksum = catalog.digest(target)
            if target.stat().st_size != asset["size"] or (asset.get("digest") and asset["digest"].lower() != "sha256:" + checksum):
                raise ValueError(f"GitHub asset size/SHA-256 mismatch: {name}")
            if not asset.get("digest"):
                print(f"::warning::GitHub provides no digest for historical asset {producer} {release_tag} {name}; recorded downloaded SHA-256", flush=True)
            records[name] = {"sha256": checksum, "size": asset["size"], "github_digest": asset.get("digest")}
            if needed[name]["format"] == "winget":
                local[needed[name]["url"]] = target
            else:
                upload_name = validate_pkginfo(read_pkginfo(target), needed[name], config, release_tag)
                pacman.append({"file": str(target.resolve()), "name": upload_name, "architecture": needed[name]["architecture"], "sha256": checksum})
        catalog.prepare(work, producer, release_tag, verified_installers=local, restore=not selected)
        selected.append({"repository": producer, "tag": release_tag, "release_id": release["id"],
                         "assets": records, "pacman_repository": (
                             config.get("pacman_testing_repository", config["pacman_repository"])
                             if "-" in release_tag else config["pacman_repository"]
                         ) if pacman else None, "pacman": pacman,
                         "package": templates[producer]["PackageIdentifier"], "version": release_tag[1:]})
    (work / "plan.json").write_text(json.dumps(selected, indent=2) + "\n", encoding="utf-8")
    output_pending(len(selected))
    return selected


def authorized_request(url, token, data=None):
    return Request(url, data=data, headers={"Authorization": "Bearer " + token,
                                         "Content-Type": "application/octet-stream"}, method="PUT" if data is not None else "GET")


def verify_remote(url, checksum, token):
    with urlopen(authorized_request(url, token), timeout=180) as response:
        digest = hashlib.file_digest(response, "sha256").hexdigest()
    if digest != checksum:
        raise ValueError(f"Published artifact checksum mismatch: {url}")


def upload_pacman(file, url, token, checksum):
    try:
        with file.open("rb") as stream:
            request = authorized_request(url, token, stream)
            request.add_header("Content-Length", str(file.stat().st_size))
            with urlopen(request, timeout=180):
                pass
    except HTTPError as error:
        if error.code != 409:
            raise
    verify_remote(url, checksum, token)


def version_key(value):
    # Registry-produced packages use SemVer numeric triples, optional prerelease,
    # integer epoch and pkgrel. Refuse unfamiliar formats instead of guessing.
    match = re.fullmatch(r"(?:(\d+):)?(\d+)\.(\d+)\.(\d+)(?:_?([A-Za-z][A-Za-z0-9.]*))?-(\d+)", value)
    if not match:
        raise ValueError(f"Unsupported database version for registered package: {value}")
    epoch, major, minor, patch, pre, pkgrel = match.groups()
    parts = tuple((0, int(p)) if p.isdigit() else (1, p) for p in re.findall(r"\d+|[A-Za-z]+", pre or ""))
    return (int(epoch or 0), int(major), int(minor), int(patch), pre is None, parts, int(pkgrel))


def database_entries(data):
    entries = []
    with tarfile.open(fileobj=BytesIO(data), mode="r:gz") as archive:
        for member in archive:
            if not member.name.endswith("/desc") or not member.isfile():
                continue
            if member.size > 1024 * 1024:
                raise ValueError("Oversized pacman database entry")
            fields = {}
            lines = archive.extractfile(member).read().decode("utf-8").splitlines()
            for index, line in enumerate(lines[:-1]):
                if line.startswith("%") and line.endswith("%"):
                    fields[line.strip("%")] = lines[index + 1]
            entries.append(fields)
    return entries


def verify_database(item, token, timeout=120, interval=5, clock=time.monotonic, sleep=time.sleep):
    repository = item["pacman_repository"]
    deadline = clock() + timeout
    pending = list(item["pacman"])
    while pending:
        remaining = []
        databases = {}
        for package in pending:
            arch = package["architecture"]
            prefix = f"{catalog.SERVER}/repos/{repository}/os/{arch}/"
            if arch not in databases:
                try:
                    with urlopen(authorized_request(prefix + repository + ".db", token), timeout=30) as response:
                        data = response.read(64 * 1024 * 1024 + 1)
                    if len(data) > 64 * 1024 * 1024:
                        raise ValueError("Oversized pacman database")
                    databases[arch] = database_entries(data)
                except HTTPError as error:
                    if error.code != 404:
                        raise
                    databases[arch] = []
            requested = read_pkginfo(Path(package["file"]))
            matches = [entry for entry in databases[arch] if entry.get("NAME") == requested["pkgname"]]
            if not matches or version_key(matches[0].get("VERSION", "")) < version_key(requested["pkgver"]):
                remaining.append(package)
                continue
            entry = matches[0]
            filename, checksum = entry.get("FILENAME", ""), entry.get("SHA256SUM", "")
            if entry.get("ARCH") != arch or not re.fullmatch(r"[A-Za-z0-9._+:-]+\.pkg\.tar\.zst", filename) or not re.fullmatch(r"[0-9a-f]{64}", checksum):
                raise ValueError("Invalid pacman database identity/checksum")
            # A newer release may already be listed. Older release files must
            # remain directly downloadable; the DB must expose a version >= it.
            verify_remote(prefix + quote(filename, safe=""), checksum, token)
        pending = remaining
        if pending:
            remaining_time = deadline - clock()
            if remaining_time <= 0:
                raise TimeoutError("Pacman database did not expose the uploaded packages")
            sleep(min(interval, remaining_time))


def finish(work):
    plan = json.loads((work / "plan.json").read_text(encoding="utf-8"))
    if not plan:
        return
    # Called after the actual Windows client has verified every selected package.
    token = catalog.write_token()
    inventory = catalog.inventory()
    for index in catalog.INDEXES:
        checksum = catalog.digest(work / "cache" / index)
        if inventory.get(index) != checksum:
            raise ValueError("Signed WinGet index was not published")
        verify_remote(catalog.BASE + index, checksum, token)
    for item in plan:
        for name, record in item["assets"].items():
            file = work / "assets" / item["repository"] / item["tag"] / name
            if file.stat().st_size != record["size"] or catalog.digest(file) != record["sha256"]:
                raise ValueError("Local asset changed after validation")
        # Confirm the immutable manifest and all mirrored installers independently.
        manifest_name = f'{item["package"]}_{item["version"]}.yaml'
        manifest = work / "manifests" / manifest_name
        verify_remote(catalog.BASE + quote(manifest_name), catalog.digest(manifest), token)
        for installer in json.loads(manifest.read_bytes())["Installers"]:
            if not installer["InstallerUrl"].startswith(catalog.BASE + "installers/"):
                raise ValueError("Installer not mirrored in the central repository")
            verify_remote(installer["InstallerUrl"], installer["InstallerSha256"].lower(), token)
        formats = {"winget": {"status": "verified", "package": item["package"], "version": item["version"]}}
        if item["pacman"]:
            for package in item["pacman"]:
                url = f'{catalog.SERVER}/repos/{item["pacman_repository"]}/os/{package["architecture"]}/{quote(package["name"], safe="")}'
                upload_pacman(Path(package["file"]), url, token, package["sha256"])
            verify_database(item, token)
            formats["pacman"] = {"status": "verified", "repository": item["pacman_repository"],
                                 "files": [p["name"] for p in item["pacman"]]}
        receipt = {"schema": 1, "repository": item["repository"], "tag": item["tag"], "release_id": item["release_id"],
                   "completed_at": datetime.now(timezone.utc).isoformat(), "assets": item["assets"],
                   "formats": formats}
        name = receipt_path(item["repository"], item["tag"])
        # Existing receipts are immutable. Never replace a previous completion.
        if name in inventory:
            existing = read_json(catalog.BASE + quote(name))
            expected = {"id": item["release_id"], "package": item["package"],
                        "assets": {asset: {"size": record["size"], "digest": "sha256:" + record["sha256"]}
                                   for asset, record in item["assets"].items()}}
            if (hashlib.sha256((json.dumps(existing, sort_keys=True) + "\n").encode()).hexdigest() != inventory[name]
                    or not receipt_valid(existing, item["repository"], item["tag"], expected, tuple(formats))):
                raise ValueError("Conflicting existing receipt")
            continue
        data = (json.dumps(receipt, sort_keys=True) + "\n").encode()
        with urlopen(authorized_request(catalog.BASE + quote(name), token, data), timeout=60):
            pass
        verify_remote(catalog.BASE + quote(name), hashlib.sha256(data).hexdigest(), token)
        print(f'Completed {item["repository"]} {item["tag"]}', flush=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(__doc__)
    parser.add_argument("command", choices=["discover", "prepare", "finish"])
    parser.add_argument("work", type=Path, nargs="?", default=Path("."))
    parser.add_argument("--repository", default="")
    parser.add_argument("--tag", default="")
    parser.add_argument("--batch", type=int, default=5)
    args = parser.parse_args()
    if args.command == "discover":
        output_pending(len(discover(args.repository, args.tag, args.batch)))
    elif args.command == "prepare":
        prepare(args.work, args.repository, args.tag, args.batch)
    else:
        finish(args.work)
