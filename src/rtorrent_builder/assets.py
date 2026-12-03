"""Content-addressed source archives under assets/."""

from __future__ import annotations

from collections.abc import Iterable
from pathlib import Path

from .download import archive_ext
from .manifest import ChecksumSource, GitSource, ResolvedPackage, _lockfile_adapter


def _is_archive(name: str) -> bool:
    suffixes = Path(name).suffixes
    return name.endswith((".zip", ".tgz")) or (len(suffixes) >= 2 and suffixes[-2] == ".tar")


def git_archive_name(name: str, sha: str) -> str:
    return f"{name}-{sha}.tar.gz"


def url_archive_name(name: str, version: str, url: str) -> str:
    return f"{name}-{version}{archive_ext(url)}"


def asset_filename(name: str, pkg: ResolvedPackage) -> str:
    src = pkg.src
    if isinstance(src, GitSource):
        return git_archive_name(name, src.sha)
    if isinstance(src, ChecksumSource):
        return url_archive_name(name, pkg.version, src.url)
    raise TypeError(f"Package {name!r} has no resolved source")


def referenced_assets(lock_paths: Iterable[Path]) -> set[str]:
    names: set[str] = set()
    for path in lock_paths:
        lock = _lockfile_adapter.validate_json(path.read_text())
        for name, pkg in lock.packages.items():
            names.add(asset_filename(name, pkg))
    return names


def gc_assets(assets_dir: Path, keep: set[str]) -> int:
    removed = 0
    for path in sorted(assets_dir.iterdir()):
        if not path.is_file() or path.name in keep:
            continue
        if path.suffix != ".part" and not _is_archive(path.name):
            continue
        print(f"Assets GC: removing stale {path.name}")
        path.unlink()
        removed += 1
    return removed
