"""Port catalog ingestion (Producdevity/MiyooMini-Ports ports.json) with offline cache."""
from __future__ import annotations

import json
import re
from pathlib import Path

import httpx
from pydantic import BaseModel, Field

from .adapters import OSMode

# The repo's default branch is `master`; `main` is kept as a fallback in case it is renamed.
CATALOG_URLS = (
    "https://raw.githubusercontent.com/Producdevity/MiyooMini-Ports/master/ports.json",
    "https://raw.githubusercontent.com/Producdevity/MiyooMini-Ports/main/ports.json",
)
DEFAULT_CACHE = Path.home() / ".miyoo-provisioner" / "cache"


class CatalogError(Exception):
    pass


class Port(BaseModel):
    name: str
    categories: list[str] = Field(default_factory=list)
    status: str = "playable"
    assets: str = "free"  # free | owned
    porter: list[str] = Field(default_factory=list)
    upstream: str
    image: str = ""
    notes: str = ""

    @property
    def slug(self) -> str:
        return re.sub(r"[^A-Za-z0-9._-]+", "_", self.name).strip("_")

    @property
    def requires_game_data(self) -> bool:
        return self.assets == "owned"

    @property
    def repo(self) -> tuple[str, str]:
        m = re.match(r"https?://github\.com/([^/]+)/([^/#?]+)", self.upstream)
        if not m:
            raise CatalogError(f"{self.name}: upstream is not a GitHub URL: {self.upstream}")
        return m.group(1), m.group(2).removesuffix(".git")

    @property
    def install_hint(self) -> str:
        return "Manual install only (source only, no binary release)" if self.status == "source-only" else ""

    def os_note(self, mode: OSMode) -> str:
        """Heuristic compatibility note derived from the catalog notes."""
        n = self.notes.lower()
        onionish = "onion" in n
        if mode is OSMode.stock:
            if onionish:
                return "Packaged for OnionOS; stock needs a manual launcher."
            return "Catalog targets OnionOS-style launch; verify launch on stock."
        return "Onion-ready" if onionish else "OnionOS-compatible (per catalog)"


def _cache_file(cache_dir: Path) -> Path:
    return Path(cache_dir) / "ports.json"


def parse_catalog(data: dict) -> list[Port]:
    return [Port.model_validate(p) for p in data.get("ports", [])]


def fetch_catalog(cache_dir: Path = DEFAULT_CACHE, client: httpx.Client | None = None, offline: bool = False) -> tuple[list[Port], str]:
    """Return (ports, source) where source is 'network' or 'cache'."""
    cache = _cache_file(cache_dir)
    if not offline:
        own = client is None
        client = client or httpx.Client(timeout=15, follow_redirects=True)
        try:
            for url in CATALOG_URLS:
                try:
                    r = client.get(url)
                    if r.status_code == 200:
                        data = r.json()
                        ports = parse_catalog(data)
                        cache.parent.mkdir(parents=True, exist_ok=True)
                        cache.write_text(json.dumps(data), encoding="utf-8")
                        return ports, "network"
                except (httpx.HTTPError, ValueError):
                    continue
        finally:
            if own:
                client.close()
    if cache.exists():
        return parse_catalog(json.loads(cache.read_text(encoding="utf-8"))), "cache"
    raise CatalogError("Could not fetch the port catalog and no offline cache exists yet.")


def search(
    ports: list[Port],
    query: str = "",
    category: str | None = None,
    assets: str | None = None,
    status: str | None = None,
) -> list[Port]:
    q = query.lower().strip()
    out = []
    for p in ports:
        if q and q not in p.name.lower() and q not in p.notes.lower() and not any(q in c for c in p.categories):
            continue
        if category and category.lower() not in p.categories:
            continue
        if assets and p.assets != assets:
            continue
        if status and p.status != status:
            continue
        out.append(p)
    return out


def find_by_names(ports: list[Port], names: list[str]) -> tuple[list[Port], list[str]]:
    """Case-insensitive exact (then unique-substring) match. Returns (found, missing)."""
    found, missing = [], []
    for n in names:
        low = n.lower()
        exact = [p for p in ports if p.name.lower() == low]
        hits = exact or [p for p in ports if low in p.name.lower()]
        if len(hits) == 1:
            found.append(hits[0])
        else:
            missing.append(n if not hits else f"{n} (ambiguous: {', '.join(p.name for p in hits[:4])})")
    return found, missing
