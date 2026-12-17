"""Build orchestrator for rtorrent-static."""

import concurrent.futures
import os
import shutil
import subprocess
import sys
import threading
import time
from dataclasses import dataclass
from enum import IntEnum
from graphlib import TopologicalSorter
from pathlib import Path

from . import PROJECT_ROOT
from ._types import Arch, Libc
from .assets import asset_filename, gc_assets, referenced_assets
from .cache import CacheStore, compute_merkle_hash
from .deps.boost import BoostBuilder
from .deps.brotli import BrotliBuilder
from .deps.cares import CaresBuilder
from .deps.curl import CurlBuilder
from .deps.libdeflate import LibdeflateBuilder
from .deps.libidn2 import Libidn2Builder
from .deps.libtorrent import LibtorrentBuilder
from .deps.libtorrent_rasterbar import LibtorrentRasterbarBuilder
from .deps.libunistring import LibunistringBuilder
from .deps.lua import LuaBuilder
from .deps.luajit import LuaJITBuilder
from .deps.ncurses import NcursesBuilder
from .deps.nghttp2 import Nghttp2Builder
from .deps.openssl import OpensslBuilder
from .deps.qbittorrent import QbittorrentBuilder
from .deps.qtbase import QtBaseBuilder
from .deps.qttools import QtToolsBuilder
from .deps.rtorrent import RtorrentBuilder
from .deps.rtorrent_meson import RtorrentMesonBuilder
from .deps.transmission import TransmissionBuilder
from .deps.zlib import ZlibBuilder
from .deps.zstd import ZstdBuilder
from .manifest import GitSource, ResolvedManifest, deps_for, reachable_packages
from .toolchain import Builder, ResolvedSource, Toolchain

_BUILDER_MAP: dict[str, type[Builder]] = {
    "zlib": ZlibBuilder,
    "openssl": OpensslBuilder,
    "brotli": BrotliBuilder,
    "cares": CaresBuilder,
    "ncurses": NcursesBuilder,
    "curl": CurlBuilder,
    "lua": LuaBuilder,
    "luajit": LuaJITBuilder,
    "nghttp2": Nghttp2Builder,
    "libunistring": LibunistringBuilder,
    "libdeflate": LibdeflateBuilder,
    "libidn2": Libidn2Builder,
    "rtorrent-libtorrent": LibtorrentBuilder,
    "boost": BoostBuilder,
    "libtorrent-rasterbar": LibtorrentRasterbarBuilder,
    "zstd": ZstdBuilder,
    "qtbase": QtBaseBuilder,
    "qttools": QtToolsBuilder,
    "qbittorrent": QbittorrentBuilder,
    "rtorrent": RtorrentBuilder,
    "rtorrent-meson": RtorrentMesonBuilder,
    "transmission": TransmissionBuilder,
}


def compute_deps() -> tuple[dict[str, dict[str, list[str]]], dict[str, list[str]]]:
    """Return (all_features, default_deps) extracted from builder classes."""
    all_features: dict[str, dict[str, list[str]]] = {}
    default_deps: dict[str, list[str]] = {}
    for name, builder_cls in _BUILDER_MAP.items():
        features = getattr(builder_cls, "features", None)
        if features:
            all_features[name] = features
        default_deps[name] = getattr(builder_cls, "default_deps", [])
    return all_features, default_deps


_ALLOWED_SOS = frozenset({
    "ld-linux-x86-64.so.2",
    "libc.so.6",
    "libm.so.6",
    "libdl.so.2",
    "libpthread.so.0",
    "librt.so.1",
    "libresolv.so.2",
    "libnsl.so.1",
    "libutil.so.1",
})


def _verify_linkage(binary: Path, *, patchelf_bin: str) -> None:
    result = subprocess.run(
        [patchelf_bin, "--print-needed", str(binary)],
        capture_output=True,
        text=True,
    )

    if result.returncode != 0:
        # patchelf fails when there is no .dynamic section at all (fully static binary).
        if (
            "cannot find section '.dynamic'. The input file is most likely statically linked"
            in result.stderr
        ):
            print("Linkage check: binary is fully static (no dynamic section)")
            return
        print(f"Linkage check failed: {result.stderr.strip()}")
        raise SystemExit(1)

    linked = [line for line in result.stdout.splitlines() if line]

    if not linked:
        print("Linkage check: binary is fully static (no NEEDED entries)")
        return

    unexpected = set(linked) - _ALLOWED_SOS
    if unexpected:
        print(f"ERROR: binary links to unexpected shared libraries: {sorted(unexpected)}")
        print("patchelf --print-needed entries:\n" + "\n".join(f"  {s}" for s in sorted(linked)))
        raise SystemExit(1)

    print(f"Linkage check passed: {sorted(linked)}")


def _binary_path(tc: Toolchain, name: str) -> Path:
    if name == "rtorrent":
        return tc.install_prefix / "bin" / "rtorrent"
    if name == "rtorrent-meson":
        return tc.install_prefix / "bin" / "rtorrent"
    if name == "qbittorrent":
        return tc.install_prefix / "bin" / "qbittorrent-nox"
    if name == "transmission":
        return tc.install_prefix / "bin" / "transmission-daemon"
    raise KeyError(f"No binary path known for top-level package: {name}")


class _BuildSource(IntEnum):
    built = 0
    cached = 1


@dataclass
class _Timing:
    name: str
    start: float
    gen_end: float = 0.0
    end: float = 0.0
    source: _BuildSource = _BuildSource.built


def _fmt_ts(sec: float) -> str:
    if sec < 60:
        return f"{sec:.1f}s"
    return f"{int(sec // 60)}m{sec % 60:.0f}s"


def _render_timeline_table(timings: list[_Timing], total_elapsed: float) -> None:
    if not timings:
        return
    wall = _fmt_ts(total_elapsed)

    names = [t.name for t in timings]
    name_w = max(max(len(n) for n in names), 8)

    gens: list[str] = []
    builds: list[str] = []
    totals: list[str] = []
    statuses: list[str] = []
    for t in timings:
        if t.source == _BuildSource.cached:
            gens.append("-")
            builds.append("-")
            totals.append("-")
            statuses.append("cached")
        else:
            gens.append(_fmt_ts(t.gen_end - t.start))
            builds.append(_fmt_ts(t.end - t.gen_end))
            totals.append(_fmt_ts(t.end - t.start))
            statuses.append("built")

    header = f"| {'':<{name_w}} | " + " | ".join(f"{n:^{name_w}}" for n in names) + " |"
    sep = "|-" + "-" * name_w + "-|" + "|".join("-" * (name_w + 2) for _ in names) + "|"
    gen_row = f"| {'Generate':<{name_w}} | " + " | ".join(f"{g:>{name_w}}" for g in gens) + " |"
    build_row = f"| {'Build':<{name_w}} | " + " | ".join(f"{b:>{name_w}}" for b in builds) + " |"
    total_row = f"| {'Total':<{name_w}} | " + " | ".join(f"{t:>{name_w}}" for t in totals) + " |"
    status_row = (
        f"| {'Status':<{name_w}} | " + " | ".join(f"{s:^{name_w}}" for s in statuses) + " |"
    )

    lines = [
        f"Build Timeline ({wall} wall)",
        header,
        sep,
        gen_row,
        build_row,
        total_row,
        status_row,
        "",
    ]
    out = "\n".join(lines)

    sys.stderr.write(out)

    summary_path = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary_path:
        with open(summary_path, "a") as f:
            f.write(out)


_FileState = tuple[int, int, int, int, int, str | None]


def _snapshot_prefix(prefix: Path) -> dict[Path, _FileState]:
    if not prefix.exists():
        return {}
    result: dict[Path, _FileState] = {}
    for path in prefix.rglob("*"):
        if not path.is_file() and not path.is_symlink():
            continue
        stat = path.stat(follow_symlinks=False)
        link_target = os.readlink(path) if path.is_symlink() else None
        result[path.relative_to(prefix)] = (
            stat.st_mode,
            stat.st_size,
            stat.st_mtime_ns,
            stat.st_ctime_ns,
            stat.st_ino,
            link_target,
        )
    return result


def _classify_prefix_changes(
    before: dict[Path, _FileState], after: dict[Path, _FileState]
) -> tuple[set[Path], set[Path]]:
    """Return (new_files, modified_files) relative to the prefix root."""
    new_files: set[Path] = set()
    modified_files: set[Path] = set()
    for path, state in after.items():
        prev = before.get(path)
        if prev is None:
            new_files.add(path)
        elif prev != state:
            modified_files.add(path)
    return new_files, modified_files


def _claim_files(owners: dict[str, str], pkg_name: str, files: set[str]) -> None:
    """Record *files* as installed by *pkg_name*, raising on cross-package conflict."""
    for rel in files:
        owner = owners.get(rel)
        if owner is not None and owner != pkg_name:
            raise RuntimeError(
                f"Package {pkg_name!r} overwrites {rel} previously installed by {owner!r}"
            )
        owners[rel] = pkg_name


def build_rtorrent(
    *,
    variant: str,
    manifest: ResolvedManifest,
    work_dir: Path,
    output_dir: Path,
    clean: bool = True,
    no_cache: bool = False,
    cache_gc: bool = False,
    options: dict[str, str] | None = None,
    libc: Libc = Libc.glibc,
    arch: Arch = Arch.v1,
    docker_target_glibc: str | None = None,
    debug: bool = False,
    cache_dir: Path | None = None,
    jobs: int = 1,
    nproc: int | None = None,
) -> Path:
    work_dir = work_dir.resolve()
    output_dir = output_dir.resolve()

    if work_dir.exists():
        print(f"Cleaning work directory: {work_dir}")
        shutil.rmtree(work_dir)

    work_dir.mkdir(parents=True, exist_ok=True)
    output_dir.mkdir(parents=True, exist_ok=True)

    glibc_target = docker_target_glibc or manifest.target_glibc
    tc = Toolchain(
        variant=variant,
        toolchain=manifest.toolchain,
        work_dir=work_dir,
        project_root=PROJECT_ROOT,
        glibc_target=glibc_target,
        options=options,
        libc=libc,
        arch=arch,
        debug=debug,
        nproc=nproc,
    )
    tc.setup()

    pkgs = manifest.packages
    all_features, default_deps = compute_deps()
    needed = reachable_packages(
        pkgs,
        manifest.executable_package,
        all_features=all_features,
        default_deps=default_deps,
    )
    missing = {n for n in needed if n in _BUILDER_MAP and n not in pkgs}
    if missing:
        msg = "WARNING: packages referenced as deps but not defined in manifest"
        print(f"{msg}: {missing}")
    names = [n for n in _BUILDER_MAP if n in needed and n in pkgs]

    # Qt tools (moc/rcc/uic/syncqt, lrelease) are compiled with the target arch but
    # executed during the build.  When the target arch can be newer than the build
    # machine (x86_64-v4 needs AVX-512), build them separately with a portable arch.
    host_pkgs = [n for n in names if _BUILDER_MAP[n].builds_host_tools]
    host_tc: Toolchain | None = None
    if arch is Arch.v4 and host_pkgs:
        host_tc = Toolchain(
            variant=variant,
            toolchain=manifest.toolchain,
            work_dir=work_dir,
            project_root=PROJECT_ROOT,
            glibc_target=glibc_target,
            options=options,
            libc=libc,
            arch=Arch.v1,
            debug=debug,
            nproc=nproc,
            host_tools=True,
        )
        host_tc.setup()
        tc.host_tools_prefix = host_tc.install_prefix

    ts = TopologicalSorter({
        name: [
            d
            for d in deps_for(name, pkgs, all_features=all_features, default_deps=default_deps)
            if d in pkgs
        ]
        for name in names
    })
    ts.prepare()

    resolved: dict[str, ResolvedSource] = {}
    timings: list[_Timing] = []
    build_origin = time.monotonic()
    _pkg_hashes: dict[str, str] = {}
    _host_pkg_hashes: dict[str, str] = {}
    _file_owners: dict[str, str] = {}
    _host_file_owners: dict[str, str] = {}
    _cache_store = CacheStore(cache_dir) if cache_dir else None
    _install_lock = threading.Lock()
    _prefix_snapshots: dict[Path, dict[Path, _FileState]] = {}

    def _build_pkg(
        name: str,
        tcx: Toolchain,
        hashes: dict[str, str],
        owners: dict[str, str],
    ) -> str:
        label = f"{name} (host)" if tcx.host_tools else name
        t = _Timing(name=label, start=time.monotonic() - build_origin)
        timings.append(t)

        pkg = pkgs[name]
        lib = pkg.to_libinfo()
        builder_cls = _BUILDER_MAP[name]
        source_id = pkg.src.sha if isinstance(pkg.src, GitSource) else None

        # Compute cache key WITHOUT downloading source.
        # cache_key_extra() does not need a real source directory.
        key_source = ResolvedSource(name=name, version=pkg.version, src_dir=Path())
        key_builder = builder_cls(tcx, lib, key_source, tcx.make_commander(name))
        cache_key = key_builder.cache_key_extra()

        deps = deps_for(name, pkgs, all_features=all_features, default_deps=default_deps)
        dep_hashes = {d: hashes[d] for d in deps if d in hashes}
        if not tcx.host_tools and getattr(builder_cls, "uses_host_tools", False):
            # The Qt host tools are build inputs of these packages.
            dep_hashes |= {f"{n}-host": h for n, h in _host_pkg_hashes.items()}
        merkle_hash, merkle_payload = compute_merkle_hash(
            name=name,
            version=pkg.version,
            options=cache_key,
            toolchain_name=tcx._toolchain_name,
            zig_version=tcx.zig_version,
            libc=tcx.libc.value,
            arch=tcx.arch.safe,
            glibc_target=tcx._glibc_target,
            debug=tcx.debug,
            install_prefix=str(tcx.install_prefix.resolve()),
            dep_hashes=dep_hashes,
            source_id=source_id,
        )
        hashes[name] = merkle_hash

        if not no_cache and _cache_store and _cache_store.has(name, merkle_hash):
            with _install_lock:
                restored_files = _cache_store.restore(name, merkle_hash, tcx.install_prefix)
                if restored_files is not None:
                    _prefix_snapshots.pop(tcx.install_prefix, None)
                    _claim_files(owners, name, restored_files)
            if restored_files is not None:
                resolved[name] = ResolvedSource(name=name, version=pkg.version, src_dir=Path())
                t.gen_end = time.monotonic() - build_origin
                t.end = time.monotonic() - build_origin
                t.source = _BuildSource.cached
                return name

        if _cache_store and not no_cache:
            _cache_store.diagnose_miss(name, merkle_payload)

        source = tcx.prepare_source(name, lib)
        resolved[name] = source
        commander = tcx.make_commander(name)
        builder = builder_cls(tcx, lib, source, commander)
        builder.generate()
        t.gen_end = time.monotonic() - build_origin
        builder.build()

        # Keep attribution in the same critical section as installation.
        with _install_lock:
            before = _prefix_snapshots.get(tcx.install_prefix)
            if before is None:
                before = _snapshot_prefix(tcx.install_prefix)
            builder.install()
            after = _snapshot_prefix(tcx.install_prefix)
            _prefix_snapshots[tcx.install_prefix] = after
            new_files, modified_files = _classify_prefix_changes(before, after)
            installed_files = new_files | modified_files
            if not installed_files:
                raise RuntimeError(f"Package {name!r} did not install or update any files")
            _claim_files(owners, name, {str(f) for f in installed_files})

        if _cache_store and not no_cache:
            _cache_store.store_files(
                name, merkle_hash, merkle_payload, tcx.install_prefix, installed_files
            )
        t.end = time.monotonic() - build_origin

        return name

    if host_tc is not None:
        print(f"Building host tools (arch {host_tc.arch.safe}): {', '.join(host_pkgs)}")
        host_ts = TopologicalSorter({
            name: [
                d
                for d in deps_for(name, pkgs, all_features=all_features, default_deps=default_deps)
                if d in host_pkgs
            ]
            for name in host_pkgs
        })
        host_ts.prepare()
        while host_ts.is_active():
            for name in host_ts.get_ready():
                _build_pkg(name, tcx=host_tc, hashes=_host_pkg_hashes, owners=_host_file_owners)
                host_ts.done(name)

    with concurrent.futures.ThreadPoolExecutor(max_workers=jobs) as pool:
        futures: dict[concurrent.futures.Future[str], str] = {}

        while ts.is_active() or futures:
            ready_names = ts.get_ready()
            for n in ready_names:
                futures[pool.submit(_build_pkg, n, tc, _pkg_hashes, _file_owners)] = n

            if not futures:
                break

            done_set, _ = concurrent.futures.wait(
                futures, return_when=concurrent.futures.FIRST_COMPLETED
            )
            for future in done_set:
                name = futures.pop(future)
                try:
                    future.result()
                except Exception:
                    # Cancel all remaining futures so that no further
                    # packages are built after a failure.
                    for f in futures:
                        f.cancel()
                    raise
                ts.done(name)

    total_elapsed = time.monotonic() - build_origin
    if cache_gc:
        asset_keep = referenced_assets(sorted((PROJECT_ROOT / "manifests").glob("*.lock")))
        asset_keep |= {asset_filename(name, pkg) for name, pkg in pkgs.items()}
        gc_assets(tc.package_dir, asset_keep)

        if _cache_store:
            keep: dict[str, set[str]] = {n: {h} for n, h in _pkg_hashes.items()}
            for n, h in _host_pkg_hashes.items():
                keep.setdefault(n, set()).add(h)
            _cache_store.gc(keep)
    _render_timeline_table(timings, total_elapsed)

    app_name = manifest.executable_package
    top_source = resolved[app_name]
    binary = _binary_path(tc, app_name)

    if app_name == "qbittorrent" and "libtorrent-rasterbar" in resolved:
        lt_version = resolved["libtorrent-rasterbar"].version
        short_name = "qb"
        version_tag = f"{top_source.version}-lt-{lt_version}"
    else:
        short_name = app_name
        version_tag = top_source.version

    if libc == Libc.musl:
        output_name = f"{short_name}-{version_tag}.{arch.safe}-musl"
    else:
        output_name = f"{short_name}-{version_tag}.{arch.safe}.glibc.{glibc_target}"
    output_bin = output_dir / output_name
    if not binary.exists():
        raise FileNotFoundError(f"Binary not found: {binary}")
    _verify_linkage(binary, patchelf_bin=tc.patchelf_bin)
    shutil.copy2(str(binary), str(output_bin))
    output_bin.chmod(0o755)
    print(f"Copied {binary} -> {output_bin}")

    print(f"Build complete for {variant}")
    return output_bin
