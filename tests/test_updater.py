import hashlib
import io
import zipfile
from pathlib import Path

import httpx
import pytest

from auctiongoblin.updater import (
    Asset,
    UpdateError,
    cleanup_old,
    download,
    fetch_latest,
    install_addon,
    install_binary,
    is_newer,
    old_path,
    parse_release,
    parse_version,
    plan_update,
)


def release_json(tag: str = "v0.4.0", body: bytes = b"new exe") -> dict[str, object]:
    return {
        "tag_name": tag,
        "html_url": f"https://github.com/o/r/releases/tag/{tag}",
        "assets": [
            {
                "name": "auctiongoblin-windows-x64.exe",
                "url": "https://api.github.com/repos/o/r/releases/assets/1",
                "size": len(body),
                "digest": "sha256:" + hashlib.sha256(body).hexdigest(),
            },
            {
                "name": "AuctionGoblin-addon.zip",
                "url": "https://api.github.com/repos/o/r/releases/assets/2",
                "size": 3,
            },
            {"name": "broken"},
        ],
    }


def test_versions_compare_numerically_and_never_downgrade():
    assert parse_version("v0.10.0") == (0, 10, 0)
    assert parse_version("1.2.3-rc1") is None
    newer = parse_release(release_json("v0.10.0"))
    assert is_newer(newer, "0.9.9")
    assert not is_newer(newer, "0.10.0")
    assert not is_newer(parse_release(release_json("v0.2.0")), "0.3.0")


def test_release_parsing_keeps_valid_assets_and_their_checksums():
    release = parse_release(release_json())
    assert [a.name for a in release.assets] == ["auctiongoblin-windows-x64.exe", "AuctionGoblin-addon.zip"]
    assert release.assets[0].sha256 == hashlib.sha256(b"new exe").hexdigest()
    assert release.assets[1].sha256 is None
    plan = plan_update(release, "auctiongoblin-windows-x64.exe")
    assert plan.binary == release.assets[0]
    assert plan.addon == release.assets[1]
    assert plan_update(release, "auctiongoblin-linux").binary is None


def test_fetch_latest_sends_token_and_explains_404_for_private_fork():
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        if "Authorization" in request.headers:
            return httpx.Response(200, json=release_json())
        return httpx.Response(404, json={"message": "Not Found"})

    client = httpx.Client(transport=httpx.MockTransport(handler))
    assert fetch_latest("o/r", "tok", client).tag == "v0.4.0"
    assert seen[0].url.path == "/repos/o/r/releases/latest"
    assert seen[0].headers["Authorization"] == "Bearer tok"
    with pytest.raises(UpdateError, match="github_token"):
        fetch_latest("o/r", "", client)


def test_download_rejects_a_corrupted_asset():
    good = Asset("a", "https://api.github.com/a", 3, hashlib.sha256(b"abc").hexdigest())

    def serve(payload: bytes) -> httpx.Client:
        return httpx.Client(transport=httpx.MockTransport(lambda r: httpx.Response(200, content=payload)))

    assert download(good, "", serve(b"abc")) == b"abc"
    with pytest.raises(UpdateError, match="checksum"):
        download(good, "", serve(b"abd"))
    with pytest.raises(UpdateError, match="bytes"):
        download(good, "", serve(b"abcd"))


def test_install_binary_keeps_the_old_copy_until_cleanup(tmp_path: Path):
    exe = tmp_path / "auctiongoblin.exe"
    exe.write_bytes(b"old")
    old_path(exe).write_bytes(b"older leftover")

    install_binary(exe, b"new")

    assert exe.read_bytes() == b"new"
    assert old_path(exe).read_bytes() == b"old"
    assert not exe.with_name("auctiongoblin.exe.new").exists()
    cleanup_old(exe)
    assert not old_path(exe).exists()


def make_zip(entries: dict[str, bytes]) -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as zf:
        for name, data in entries.items():
            zf.writestr(name, data)
    return buffer.getvalue()


def test_addon_update_replaces_code_but_keeps_collected_data(tmp_path: Path):
    addon = tmp_path / "AuctionGoblin"
    addon.mkdir()
    (addon / "Data.lua").write_text("real prices")
    (addon / "Core.lua").write_text("old code")
    archive = make_zip(
        {
            "AuctionGoblin/Core.lua": b"new code",
            "AuctionGoblin/Data.lua": b"placeholder",
            "AuctionGoblin/sub/Extra.lua": b"extra",
            "README.md": b"not part of the addon",
        }
    )

    assert install_addon(archive, addon) == 2

    assert (addon / "Core.lua").read_text() == "new code"
    assert (addon / "Data.lua").read_text() == "real prices"
    assert (addon / "sub" / "Extra.lua").read_text() == "extra"
    assert not (addon / "README.md").exists()


def test_addon_update_writes_placeholder_data_on_fresh_install(tmp_path: Path):
    addon = tmp_path / "AuctionGoblin"
    install_addon(make_zip({"AuctionGoblin/Data.lua": b"placeholder"}), addon)
    assert (addon / "Data.lua").read_text() == "placeholder"


def test_addon_update_refuses_paths_outside_the_addon(tmp_path: Path):
    addon = tmp_path / "AuctionGoblin"
    addon.mkdir()
    with pytest.raises(UpdateError, match="escapes"):
        install_addon(make_zip({"AuctionGoblin/../../evil.lua": b"x"}), addon)
    assert not (tmp_path.parent / "evil.lua").exists()
