"""Read-only completion check usable by any registered release producer."""
import argparse
import json
from pathlib import Path
import os
import time
from urllib.error import HTTPError, URLError
from urllib.request import urlopen

from publish import receipt_path, receipt_valid


def wait(repository, tag, server="https://repo.hexor.cy", timeout=1800, interval=30,
         fetch=None, clock=time.monotonic, sleep=time.sleep, release_id=None, required_formats=("pacman", "winget")):
    if not server.startswith("https://") or timeout <= 0 or interval <= 0:
        raise ValueError("HTTPS server and positive timeout/interval are required")
    if tuple(required_formats) not in (("pacman", "winget"), ("winget",)):
        raise ValueError("Expected combined or WinGet-only publication")
    label = "WinGet" if tuple(required_formats) == ("winget",) else "Arch and WinGet"
    url = server.rstrip("/") + "/repos/raw/hexor-winget/" + receipt_path(repository, tag)
    if fetch is None:
        def fetch(url):
            with urlopen(url, timeout=min(30, timeout)) as response:
                return json.load(response)
    deadline = clock() + timeout
    while True:
        try:
            receipt = fetch(url)
            if receipt_valid(receipt, repository, tag, required_formats=required_formats) and (release_id is None or receipt.get("release_id") == release_id):
                print(f"Verified {label} publication: {repository} {tag}", flush=True)
                if os.environ.get("GITHUB_STEP_SUMMARY"):
                    with open(os.environ["GITHUB_STEP_SUMMARY"], "a", encoding="utf-8") as summary:
                        summary.write(f"{label} publication confirmed: [{repository} {tag}]({url}).\n")
                return receipt
            print("Waiting: completion receipt is absent or invalid", flush=True)
        except HTTPError as error:
            if error.code not in (404, 429, 500, 502, 503, 504):
                raise
        except (URLError, TimeoutError, json.JSONDecodeError):
            pass
        remaining = deadline - clock()
        if remaining <= 0:
            raise TimeoutError(f"{label} publication was not confirmed within {timeout}s: {url}")
        sleep(min(interval, remaining))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(__doc__)
    parser.add_argument("--repository", required=True)
    parser.add_argument("--tag", required=True)
    parser.add_argument("--server", default="https://repo.hexor.cy")
    parser.add_argument("--timeout", type=int, default=1800)
    parser.add_argument("--interval", type=int, default=30)
    parser.add_argument("--release-id", type=int)
    parser.add_argument("--format", choices=("both", "winget"), default="both")
    args = parser.parse_args()
    wait(args.repository, args.tag, args.server, args.timeout, args.interval, release_id=args.release_id,
         required_formats=("winget",) if args.format == "winget" else ("pacman", "winget"))
