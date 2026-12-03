import json

import httpx
import pytest
from conftest import make_zip

from miyoo_provisioner import catalog, github, ports
from miyoo_provisioner.adapters import ONIONOS, STOCK, OSMode

CATALOG = {"ports": [
    {"name": "Quake II", "categories": ["fps"], "status": "playable", "assets": "owned",
     "upstream": "https://github.com/Apaczer/quake2-miyoo/releases", "image": "", "notes": "Add pak0.pak. Onion-ready.", "porter": ["x"]},
    {"name": "Free Game", "categories": ["puzzle"], "status": "playable", "assets": "free",
     "upstream": "https://github.com/a/b", "image": "", "notes": "", "porter": ["y"]},
]}


def test_catalog_fetch_cache_and_offline(tmp_path):
    calls = []

    def handler(req: httpx.Request):
        calls.append(str(req.url))
        return httpx.Response(200, json=CATALOG) if "master" in str(req.url) else httpx.Response(404)

    c = httpx.Client(transport=httpx.MockTransport(handler))
    plist, src = catalog.fetch_catalog(tmp_path, c)
    assert src == "network" and len(plist) == 2
    # network failure -> offline cache
    bad = httpx.Client(transport=httpx.MockTransport(lambda r: httpx.Response(500)))
    plist, src = catalog.fetch_catalog(tmp_path, bad)
    assert src == "cache" and plist[0].name == "Quake II"
    with pytest.raises(catalog.CatalogError):
        catalog.fetch_catalog(tmp_path / "empty", bad)


def test_search_and_lookup():
    plist = catalog.parse_catalog(CATALOG)
    assert [p.name for p in catalog.search(plist, assets="owned")] == ["Quake II"]
    assert [p.name for p in catalog.search(plist, category="puzzle")] == ["Free Game"]
    found, missing = catalog.find_by_names(plist, ["quake", "nope"])
    assert found[0].name == "Quake II" and missing == ["nope"]
    assert plist[0].repo == ("Apaczer", "quake2-miyoo")
    assert plist[0].requires_game_data and not plist[1].requires_game_data


def A(name):
    return github.ReleaseAsset("o", "r", "v1", name, "http://x/" + name, 10)


def test_pick_asset_by_os():
    assets = [A("game-source.zip"), A("game-stock.zip"), A("game-onion.zip"), A("game-linux-x86.tar.gz"), A("notes.txt")]
    assert github.pick_asset(assets, OSMode.onionos).name == "game-onion.zip"
    assert github.pick_asset(assets, OSMode.stock).name == "game-stock.zip"
    assert github.pick_asset([A("x.txt")], OSMode.onionos) is None


def test_resolve_and_download_verifies(tmp_path):
    import hashlib
    body = b"zipdata"
    rel = [{"draft": False, "tag_name": "v1", "assets": [
        {"name": "p-onion.zip", "browser_download_url": "http://dl/p.zip", "size": len(body), "digest": "sha256:" + hashlib.sha256(body).hexdigest()}]}]

    def handler(req):
        if "api.github.com" in str(req.url):
            return httpx.Response(200, json=rel)
        return httpx.Response(200, content=body, headers={"content-length": str(len(body))})

    c = httpx.Client(transport=httpx.MockTransport(handler))
    port = catalog.parse_catalog(CATALOG)[0]
    asset = github.resolve_asset(port, OSMode.onionos, c)
    path = github.download(asset, tmp_path, c)
    assert path.read_bytes() == body
    asset.digest = "sha256:" + "0" * 64
    path.unlink()
    with pytest.raises(github.ReleaseError, match="sha256"):
        github.download(asset, tmp_path, c)


def test_map_members_rooted_and_wrapped():
    m, ign = ports.map_members(["roms/PORTS/Q2/run.sh", "Q2/Roms/PORTS/Q2/data.bin", "README.md"], ONIONOS, "Q2")
    assert m["roms/PORTS/Q2/run.sh"] == "Roms/PORTS/Q2/run.sh"
    assert m["Q2/Roms/PORTS/Q2/data.bin"] == "Roms/PORTS/Q2/data.bin"
    assert ign == ["README.md"]


def test_map_members_flat_and_unsafe():
    m, ign = ports.map_members(["a.sh", "lib/b.so", "../evil", "/abs"], ONIONOS, "Game")
    assert m == {"a.sh": "Roms/PORTS/Game/a.sh", "lib/b.so": "Roms/PORTS/Game/lib/b.so"}
    assert set(ign) == {"../evil", "/abs"}
    m, _ = ports.map_members(["a.sh"], STOCK, "Game")
    assert m["a.sh"] == "App/Game/a.sh"


def test_install_onion_blocks_protected_and_fixes_lf(onion_sd, make_ex, tmp_path):
    z = make_zip(tmp_path / "q.zip", {
        "Roms/PORTS/Q2/Quake II.sh": b"#!/bin/sh\r\necho\r\n",
        "Roms/PORTS/Q2/q2.bin": b"bin",
        ".tmp_update/runtime.sh": b"evil",
        "Thumbs.db": b"junk",
    })
    port = catalog.parse_catalog(CATALOG)[0]
    res = ports.install_archive(z, port, make_ex(onion_sd, ONIONOS))
    assert res.install_dirs == ["Roms/PORTS/Q2"]
    assert (onion_sd / "Roms/PORTS/Q2/Quake II.sh").read_bytes() == b"#!/bin/sh\necho\n"
    assert (onion_sd / ".tmp_update/onion.sh").read_bytes() == b"boot\n"
    assert not (onion_sd / ".tmp_update/runtime.sh").exists()
    assert res.skipped == [".tmp_update/runtime.sh"]


def test_install_stock_notes_launch_assumption(stock_sd, make_ex, tmp_path):
    z = make_zip(tmp_path / "q.zip", {"Roms/PORTS/Q2/run.sh": b"x"})
    res = ports.install_archive(z, catalog.parse_catalog(CATALOG)[0], make_ex(stock_sd, STOCK))
    assert any("no PORTS launcher" in n for n in res.notes)


def test_byod_copy_and_checklist(onion_sd, make_ex, tmp_path):
    src = tmp_path / "gamedata"
    (src / "id1").mkdir(parents=True)
    (src / "id1" / "pak0.pak").write_bytes(b"pak")
    ex = make_ex(onion_sd, ONIONOS)
    assert ports.copy_game_data(src, "Roms/PORTS/Q2", ex) == 1
    assert (onion_sd / "Roms/PORTS/Q2/id1/pak0.pak").read_bytes() == b"pak"
    plist = catalog.parse_catalog(CATALOG)
    res = {"Quake II": ports.InstallResult("Quake II", install_dirs=["Roms/PORTS/Q2"])}
    assert "Roms/PORTS/Q2" in ports.checklist(plist, res, set())[0]
    assert ports.checklist(plist, res, {"Quake II"}) == []


def test_install_dirs_for_onion_games_layout():
    d = ports._install_dirs(["Roms/PORTS/Games/Undertale/butterscotch", "Roms/PORTS/Imgs/Undertale.png", "Roms/PORTS/Manuals/x.pdf"], ONIONOS, "Undertale")
    assert d == ["Roms/PORTS/Games/Undertale"]
    assert ports._install_dirs(["App/Tool/a.sh"], ONIONOS, "Tool") == ["App/Tool"]
