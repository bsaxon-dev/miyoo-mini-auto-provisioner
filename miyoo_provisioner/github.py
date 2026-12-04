"""GitHub Releases resolver and cached, verified downloader."""
from __future__ import annotations

import hashlib
import os
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

import httpx

from .adapters import OSMode
from .catalog import Port

API = "https://api.github.com"
ARCHIVE_EXTS = (".zip", ".tar.gz", ".tgz")


class ReleaseError(Exception):
    pass


class NoArchiveError(ReleaseError):
    """The repo has no .zip/.tar.gz release asset (e.g. .ipk-only, .7z-only or source-only)."""


@dataclass
class ReleaseAsset:
    owner: str
    repo: str
    tag: str
    name: str
    url: str
    size: int
    digest: str | None = None  # e.g. "sha256:abcd..." when GitHub provides it


def _headers() -> dict[str, str]:
    h = {"Accept": "application/vnd.github+json", "X-GitHub-Api-Version": "2022-11-28"}
    tok = os.environ.get("GITHUB_TOKEN")
    if tok:
        h["Authorization"] = f"Bearer {tok}"
    return h


def score_asset(name: str, mode: OSMode) -> int | None:
    """Higher is better; None = not an installable archive."""
    low = name.lower()
    if not low.endswith(ARCHIVE_EXTS):
        return None
    s = 0
    if low.endswith(".zip"):
        s += 5
    if mode is OSMode.onionos:
        s += 50 if "onion" in low else 0
    else:
        s += 50 if "stock" in low else 0
        s -= 30 if "onion" in low else 0
    if re.search(r"miyoo|mini", low):
        s += 10
    if re.search(r"src|source|debug|symbols", low):
        s -= 60
    if re.search(r"win(dows)?|linux|macos|osx|x86|amd64", low):
        s -= 100
    return s


def pick_asset(assets: list[ReleaseAsset], mode: OSMode) -> ReleaseAsset | None:
    scored = [(score_asset(a.name, mode), i, a) for i, a in enumerate(assets)]
    scored = [t for t in scored if t[0] is not None]
    if not scored:
        return None
    scored.sort(key=lambda t: (-t[0], t[1]))
    return scored[0][2]


def resolve_asset(port: Port, mode: OSMode, client: httpx.Client) -> ReleaseAsset:
    owner, repo = port.repo
    r = client.get(f"{API}/repos/{owner}/{repo}/releases", params={"per_page": 15}, headers=_headers())
    if r.status_code == 403 and "rate limit" in r.text.lower():
        raise ReleaseError("GitHub API rate limit hit; set GITHUB_TOKEN to raise the limit")
    if r.status_code != 200:
        raise ReleaseError(f"{owner}/{repo}: releases API returned HTTP {r.status_code}")
    for rel in r.json():
        if rel.get("draft"):
            continue
        assets = [
            ReleaseAsset(owner, repo, rel.get("tag_name", ""), a["name"], a["browser_download_url"], a.get("size", 0), a.get("digest"))
            for a in rel.get("assets", [])
        ]
        best = pick_asset(assets, mode)
        if best:
            return best
    raise NoArchiveError(f"{owner}/{repo}: no .zip/.tar.gz release asset found (status: {port.status})")


class TextProgress:
    """Plain-text download progress for consoles that are not terminals (e.g. the GUI log).

    Prints a line each time another 10% (or, when the size is unknown, another 1 MB) has arrived.
    """

    def __init__(self, console, name: str) -> None:
        self.console, self.name, self._last = console, name, -1

    def __call__(self, done: int, total: int) -> None:
        mb = 1024 * 1024
        if total:
            step = done * 10 // total
            if step <= self._last:
                return
            self._last = step
            line = f"  downloading {self.name}: {done * 100 // total}% ({done / mb:.1f} / {total / mb:.1f} MB)"
        else:
            step = done // mb
            if step <= max(self._last, 0):
                return
            self._last = step
            line = f"  downloading {self.name}: {done / mb:.1f} MB"
        self.console.print(line, markup=False, highlight=False)


def download(
    asset: ReleaseAsset,
    cache_dir: Path,
    client: httpx.Client,
    on_progress: Callable[[int, int], None] | None = None,
) -> Path:
    """Download into the staging cache and verify size / sha256 (when published)."""
    dest = Path(cache_dir) / "downloads" / asset.owner / asset.repo / asset.tag / asset.name
    if dest.exists() and _verify(dest, asset):
        return dest
    dest.parent.mkdir(parents=True, exist_ok=True)
    part = dest.with_suffix(dest.suffix + ".part")
    h = hashlib.sha256()
    done = 0
    with client.stream("GET", asset.url, headers={"Accept": "application/octet-stream"}, follow_redirects=True) as r:
        if r.status_code != 200:
            raise ReleaseError(f"Download of {asset.name} failed: HTTP {r.status_code}")
        total = int(r.headers.get("content-length") or asset.size or 0)
        with open(part, "wb") as f:
            for chunk in r.iter_bytes(1 << 16):
                f.write(chunk)
                h.update(chunk)
                done += len(chunk)
                if on_progress:
                    on_progress(done, total)
    if asset.size and done != asset.size:
        part.unlink(missing_ok=True)
        raise ReleaseError(f"{asset.name}: size mismatch (got {done}, expected {asset.size})")
    if asset.digest and asset.digest.startswith("sha256:") and h.hexdigest() != asset.digest[7:]:
        part.unlink(missing_ok=True)
        raise ReleaseError(f"{asset.name}: sha256 mismatch")
    part.replace(dest)
    return dest


def _verify(path: Path, asset: ReleaseAsset) -> bool:
    if asset.size and path.stat().st_size != asset.size:
        return False
    if asset.digest and asset.digest.startswith("sha256:"):
        h = hashlib.sha256()
        with open(path, "rb") as f:
            for c in iter(lambda: f.read(1 << 20), b""):
                h.update(c)
        return h.hexdigest() == asset.digest[7:]
    return True
