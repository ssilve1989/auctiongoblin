"""Self-update from the latest GitHub release: the collector executable and the addon.

The swap works on a running executable everywhere: Windows refuses to overwrite a
running .exe but allows renaming it, so the current file moves aside to `<name>.old`,
the new one takes its name, and the old copy is deleted on the next start.
"""

from __future__ import annotations

import hashlib
import io
import os
import platform
import re
import shutil
import subprocess
import sys
import zipfile
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

import httpx

from . import __version__

API = "https://api.github.com"
ADDON_ASSET = "AuctionGoblin-addon.zip"
ADDON_FOLDER = "AuctionGoblin"
KEEP_IN_ADDON = frozenset({"Data.lua"})  # written by the collector, never shipped

Log = Callable[[str], None]


class UpdateError(Exception):
    pass


@dataclass(frozen=True)
class Asset:
    name: str
    api_url: str  # downloads with `Accept: application/octet-stream`, works for private repos
    size: int
    sha256: str | None


@dataclass(frozen=True)
class Release:
    tag: str
    version: tuple[int, ...]
    url: str
    assets: tuple[Asset, ...]

    def asset(self, name: str) -> Asset | None:
        return next((a for a in self.assets if a.name == name), None)


def parse_version(text: str) -> tuple[int, ...] | None:
    """`v1.2.3` or `1.2.3` -> (1, 2, 3). Pre-releases and anything odd -> None."""
    match = re.fullmatch(r"v?(\d+)\.(\d+)\.(\d+)", text.strip())
    return tuple(int(part) for part in match.groups()) if match else None


def is_newer(release: Release, current: str = __version__) -> bool:
    mine = parse_version(current)
    return mine is not None and release.version > mine


def binary_asset_name(system: str | None = None, machine: str | None = None) -> str | None:
    """The release asset built for this OS, matching .github/workflows/release.yml."""
    system = system or platform.system()
    machine = (machine or platform.machine()).lower()
    if system == "Windows" and machine in ("amd64", "x86_64"):
        return "auctiongoblin-windows-x64.exe"
    if system == "Darwin" and machine == "arm64":
        return "auctiongoblin-macos-arm64"
    return None


def parse_release(data: object) -> Release:
    if not isinstance(data, dict):
        raise UpdateError("unexpected release response")
    tag = data.get("tag_name")
    if not isinstance(tag, str):
        raise UpdateError("release has no tag")
    version = parse_version(tag)
    if version is None:
        raise UpdateError(f"release tag {tag!r} is not a version")
    assets: list[Asset] = []
    raw_assets = data.get("assets")
    for raw in raw_assets if isinstance(raw_assets, list) else []:
        if not isinstance(raw, dict):
            continue
        name, url, size, digest = raw.get("name"), raw.get("url"), raw.get("size"), raw.get("digest")
        if not isinstance(name, str) or not isinstance(url, str) or not isinstance(size, int):
            continue
        sha256 = (
            digest.removeprefix("sha256:")
            if isinstance(digest, str) and digest.startswith("sha256:")
            else None
        )
        assets.append(Asset(name=name, api_url=url, size=size, sha256=sha256))
    html_url = data.get("html_url")
    return Release(
        tag=tag, version=version, url=html_url if isinstance(html_url, str) else "", assets=tuple(assets)
    )


def _headers(token: str) -> dict[str, str]:
    headers = {"X-GitHub-Api-Version": "2022-11-28", "User-Agent": f"auctiongoblin/{__version__}"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    return headers


def fetch_latest(repo: str, token: str, client: httpx.Client | None = None) -> Release:
    own = client is None
    client = client or httpx.Client(timeout=20)
    try:
        response = client.get(
            f"{API}/repos/{repo}/releases/latest",
            headers={**_headers(token), "Accept": "application/vnd.github+json"},
        )
    except httpx.HTTPError as exc:
        raise UpdateError(f"could not reach GitHub: {exc}") from exc
    finally:
        if own:
            client.close()
    if response.status_code == 404:
        hint = "" if token else " If you update from a private fork, set github_token in Settings."
        raise UpdateError(f"no release found for {repo} (HTTP 404).{hint}")
    if response.status_code in (401, 403):
        hint = (
            "check github_token."
            if token
            else "GitHub may be rate-limiting anonymous requests; try later or set github_token."
        )
        raise UpdateError(f"GitHub refused the request (HTTP {response.status_code}); {hint}")
    if response.status_code != 200:
        raise UpdateError(f"GitHub returned HTTP {response.status_code}")
    try:
        return parse_release(response.json())
    except ValueError as exc:
        raise UpdateError("GitHub sent a response that is not JSON") from exc


def download(asset: Asset, token: str, client: httpx.Client | None = None) -> bytes:
    """Fetch an asset and check it against the size and SHA-256 GitHub reports.

    httpx drops the Authorization header when GitHub redirects to its storage host.
    """
    own = client is None
    client = client or httpx.Client(timeout=120, follow_redirects=True)
    try:
        response = client.get(
            asset.api_url, headers={**_headers(token), "Accept": "application/octet-stream"}
        )
    except httpx.HTTPError as exc:
        raise UpdateError(f"download of {asset.name} failed: {exc}") from exc
    finally:
        if own:
            client.close()
    if response.status_code != 200:
        raise UpdateError(f"download of {asset.name} failed: HTTP {response.status_code}")
    body = response.content
    if len(body) != asset.size:
        raise UpdateError(f"{asset.name}: got {len(body)} bytes, expected {asset.size}")
    if asset.sha256 and hashlib.sha256(body).hexdigest() != asset.sha256:
        raise UpdateError(f"{asset.name}: checksum mismatch")
    return body


def old_path(exe: Path) -> Path:
    return exe.with_name(exe.name + ".old")


def install_binary(exe: Path, payload: bytes) -> None:
    """Put `payload` at `exe`, keeping the running file as `<exe>.old` until next start."""
    new = exe.with_name(exe.name + ".new")
    new.write_bytes(payload)
    new.chmod(0o755)
    backup = old_path(exe)
    if backup.exists():
        backup.unlink()
    os.replace(exe, backup)
    try:
        os.replace(new, exe)
    except OSError:
        os.replace(backup, exe)  # put the working copy back
        raise


def cleanup_old(exe: Path) -> None:
    """Delete the previous version left by an update, once the new one has started."""
    backup = old_path(exe)
    try:
        if backup.exists():
            backup.unlink()
    except OSError:
        pass  # still locked by the exiting process; next start will retry


def install_addon(zip_bytes: bytes, addon_dir: Path) -> int:
    """Replace the addon's files from the release zip, keeping Data.lua. Returns files written."""
    try:
        archive = zipfile.ZipFile(io.BytesIO(zip_bytes))
    except zipfile.BadZipFile as exc:
        raise UpdateError("addon zip is corrupt") from exc
    root = addon_dir.resolve()
    written = 0
    with archive:
        for info in archive.infolist():
            if info.is_dir():
                continue
            parts = Path(info.filename).parts
            if len(parts) < 2 or parts[0] != ADDON_FOLDER:
                continue
            relative = Path(*parts[1:])
            if relative.as_posix() in KEEP_IN_ADDON and (addon_dir / relative).exists():
                continue
            target = (addon_dir / relative).resolve()
            if not target.is_relative_to(root):
                raise UpdateError(f"addon zip entry escapes the addon folder: {info.filename}")
            target.parent.mkdir(parents=True, exist_ok=True)
            with archive.open(info) as source, open(target, "wb") as dest:
                shutil.copyfileobj(source, dest)
            written += 1
    return written


def running_executable() -> Path | None:
    """The one-file executable being run, or None when running from source."""
    if getattr(sys, "frozen", False):
        return Path(sys.executable).resolve()
    return None


JUST_INSTALLED_ENV = "AUCTIONGOBLIN_INSTALLED_TAG"


def just_installed_tag() -> str | None:
    """The release tag the previous process installed before launching this one."""
    return os.environ.get(JUST_INSTALLED_ENV) or None


def relaunch(
    exe: Path, args: list[str], installed_tag: str | None = None, detach: bool = True
) -> subprocess.Popen[bytes]:
    """Start `exe` again. Detached, it is independent and the caller exits promptly;
    otherwise it shares the caller's console and the caller should wait for it."""
    env = dict(os.environ)
    if installed_tag:
        env[JUST_INSTALLED_ENV] = installed_tag
    # Tell the PyInstaller bootloader the child is a new top-level instance, not a
    # re-exec of this one, so it unpacks its own files instead of reusing ours.
    env["PYINSTALLER_RESET_ENVIRONMENT"] = "1"
    command = [str(exe), *args]
    if not detach:
        return subprocess.Popen(command, env=env)
    if sys.platform == "win32":
        flags = subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP
        return subprocess.Popen(command, env=env, creationflags=flags, close_fds=True)
    return subprocess.Popen(command, env=env, start_new_session=True, close_fds=True)


@dataclass(frozen=True)
class UpdatePlan:
    release: Release
    binary: Asset | None
    addon: Asset | None


def plan_update(release: Release, asset_name: str | None = None) -> UpdatePlan:
    name = asset_name if asset_name is not None else binary_asset_name()
    return UpdatePlan(
        release=release,
        binary=release.asset(name) if name else None,
        addon=release.asset(ADDON_ASSET),
    )


def apply_update(plan: UpdatePlan, exe: Path, addon_dir: Path | None, token: str, log: Log) -> None:
    """Download everything first, then swap: a failed download changes nothing."""
    if plan.binary is None:
        raise UpdateError(f"release {plan.release.tag} has no build for this system")
    binary = download(plan.binary, token)
    # Only touch an AddOns folder that exists: a wrong addon_dir must not grow a fake tree.
    if addon_dir is not None and not addon_dir.parent.is_dir():
        log(f"addon not updated: {addon_dir.parent} does not exist")
        addon_dir = None
    addon = download(plan.addon, token) if plan.addon and addon_dir else None
    install_binary(exe, binary)
    log(f"installed {plan.release.tag} to {exe}")
    if addon is not None and addon_dir is not None:
        try:
            count = install_addon(addon, addon_dir)
            log(f"updated the addon in {addon_dir} ({count} files). /reload in game.")
        except (OSError, UpdateError) as exc:
            log(f"addon not updated: {exc}")
