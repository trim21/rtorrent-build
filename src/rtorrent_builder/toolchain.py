"""Toolchain setup: zig compiler + cmake from PyPI, targeting old glibc or musl."""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import tarfile
import zipfile
from abc import ABC, abstractmethod
from dataclasses import dataclass
from functools import cached_property
from pathlib import Path
from typing import ClassVar

from . import PROJECT_ROOT as _PROJECT_ROOT
from ._types import Arch, Libc
from .assets import git_archive_name, url_archive_name
from .download import download_file
from .manifest import (
    ChecksumSource,
    GenericRefSource,
    GitHubReleaseSource,
    GitHubTagSource,
    GitSource,
    LibInfo,
    URLSource,
)
from .run import Commander


def _git_repo_name(url: str) -> str:
    clean = re.sub(r"^(?:[^@]+@[^:]+:|(?:ssh|https?|file)://[^/]+/)", "", url)
    clean = clean.removesuffix(".git").strip("/")
    parts = clean.split("/")
    return "-".join(parts[-2:])


@dataclass(frozen=True, kw_only=True)
class ResolvedSource:
    name: str
    version: str
    src_dir: Path


class Builder(ABC):
    commander: Commander
    src_dir: Path

    # Builders whose package provides binaries that run during the build (e.g. Qt's
    # moc/rcc/uic).  Those get an extra portable-arch build when the target arch may
    # be newer than the build machine.
    builds_host_tools: ClassVar[bool] = False

    @abstractmethod
    def __init__(
        self, toolchain: Toolchain, lib: LibInfo, source: ResolvedSource, commander: Commander
    ) -> None: ...

    @abstractmethod
    def generate(self) -> None: ...

    @abstractmethod
    def build(self) -> None: ...

    @abstractmethod
    def install(self) -> None: ...

    @property
    def patches_dir(self) -> Path | None:
        return None

    def cache_key_extra(self) -> list[str]:
        extra: list[str] = []
        pd = self.patches_dir
        if pd is not None and pd.is_dir():
            for patch in sorted(pd.glob("*.patch")):
                extra.append(patch.read_text())
        return extra

    def _apply_patches(self) -> None:
        pd = self.patches_dir
        if pd is None or not pd.is_dir():
            return
        for patch in sorted(pd.glob("*.patch")):
            print(f"Applying patch: {patch.name}")
            self.commander.run(
                ["git", "apply", "-p1", str(patch)],
                cwd=str(self.src_dir),
            )


class Toolchain:
    _toolchain_file: Path
    _meson_native_file: Path

    def __init__(
        self,
        variant: str,
        toolchain: str,
        work_dir: Path,
        project_root: Path | None = None,
        glibc_target: str = "2.17",
        options: dict[str, str] | None = None,
        libc: Libc = Libc.glibc,
        arch: Arch = Arch.v1,
        debug: bool = False,
        nproc: int | None = None,
        host_tools: bool = False,
    ) -> None:
        self.variant = variant
        self._toolchain_name = toolchain
        self.work_dir = work_dir
        self._project_root = project_root or _PROJECT_ROOT
        self._glibc_target = glibc_target
        self.options: dict[str, str] = options or {}
        self.libc = libc
        self.arch = arch
        self.debug = debug
        self.nproc = nproc
        # A host-tools toolchain builds the target arch's build-time-only binaries
        # (Qt's moc/rcc/uic...) with a portable arch, into its own prefix.
        self.host_tools = host_tools
        self.host_tools_prefix: Path | None = None
        self._suffix = "-host" if host_tools else ""

        self.install_prefix = work_dir / f"install{self._suffix}"
        # Sources are shared between the target and host-tools builds; only the
        # CMake build directories differ.
        self.build_dir = work_dir / "build"
        self.cmake_build_dirname = f"build{self._suffix}"
        self.package_dir = self._project_root / "assets"
        self.venv_dir = self._project_root / "toolchains" / toolchain / ".venv"
        for d in [
            self.install_prefix,
            self.build_dir,
            self.package_dir,
            self.install_prefix / "bin",
            self.install_prefix / "lib",
            self.install_prefix / "lib64",
        ]:
            d.mkdir(parents=True, exist_ok=True)

        self._log_dir = work_dir / f"logs{self._suffix}"
        self._commander = Commander(work_dir / f"prepare{self._suffix}.log", self.nproc)

    def make_commander(self, name: str) -> Commander:
        self._log_dir.mkdir(parents=True, exist_ok=True)
        return Commander(self._log_dir / f"{name}.log", self.nproc)

    def dep_prefix(self, dep_name: str) -> Path:
        return self.install_prefix

    def prepare_source(self, name: str, lib: LibInfo) -> ResolvedSource:
        if isinstance(lib.source, GitSource):
            return self._prepare_git_source(name, lib.source, lib.version)
        if isinstance(lib.source, (GenericRefSource, GitHubTagSource, GitHubReleaseSource)):
            msg = f"{type(lib.source).__name__} should be resolved to URLSource via lockfile first"
            raise TypeError(msg)
        if isinstance(lib.source, URLSource):
            return self._prepare_url_source(name, lib.source.url, lib.version)
        if isinstance(lib.source, ChecksumSource):
            return self._prepare_url_source(name, lib.source.url, lib.version, lib.source.integrity)
        raise TypeError(f"Unsupported source type: {type(lib.source)}")

    @staticmethod
    def _archive_prefix(archive: Path) -> str:
        if archive.suffix == ".zip":
            with zipfile.ZipFile(archive) as zf:
                return os.path.commonpath(zf.namelist())
        with tarfile.open(archive) as tf:
            return os.path.commonpath(tf.getnames())

    def _prepare_url_source(
        self, name: str, url: str, version: str, integrity: str = ""
    ) -> ResolvedSource:
        archive = self.package_dir / url_archive_name(name, version, url)

        download_file(url, archive, desc=f"{name}-{version}", integrity=integrity)

        prefix = self._archive_prefix(archive)
        src_dir = self.build_dir / prefix

        if src_dir.exists():
            print(f"Source already extracted: {src_dir}")
            return ResolvedSource(name=name, version=version, src_dir=src_dir)

        print(f"Extracting {archive}")
        if archive.suffix == ".zip":
            with zipfile.ZipFile(archive) as zf:
                zf.extractall(path=self.build_dir)
        else:
            with tarfile.open(archive) as tf:
                tf.extractall(path=self.build_dir, filter="data")

        return ResolvedSource(name=name, version=version, src_dir=src_dir)

    def _prepare_git_source(self, name: str, source: GitSource, version: str) -> ResolvedSource:
        git_url = source.url
        sha = source.sha
        repo_name = _git_repo_name(git_url)

        src_dir = self.build_dir / f"{name}-{version}"
        if src_dir.exists():
            return ResolvedSource(name=name, version=version, src_dir=src_dir)

        tarball = self.package_dir / git_archive_name(name, sha)
        if tarball.exists():
            print(f"Extracting cached archive {tarball}")
            if self._extract_git_archive(tarball, name, version, repo_name):
                return ResolvedSource(name=name, version=version, src_dir=src_dir)
            print(f"Discarding unusable archive {tarball}")
            tarball.unlink()

        clone_dir = self._project_root / "sources" / repo_name

        if not (clone_dir / ".git").exists():
            clone_dir.parent.mkdir(parents=True, exist_ok=True)
            print(f"Cloning {git_url}...")
            self._commander.run(["git", "clone", "--filter=blob:none", git_url, str(clone_dir)])

        print(f"Fetching {sha[:12]}...")
        self._commander.run(["git", "-C", str(clone_dir), "fetch", "--prune", "origin", sha])

        print(f"Checking out {sha[:12]}...")
        self._commander.run(["git", "-C", str(clone_dir), "clean", "-ffdx"])
        self._commander.run(["git", "-C", str(clone_dir), "checkout", "-f", sha])

        if (clone_dir / ".gitmodules").exists():
            print("Updating submodules...")
            self._commander.run([
                "git",
                "-C",
                str(clone_dir),
                "submodule",
                "update",
                "--init",
                "--recursive",
            ])
            self._commander.run([
                "git",
                "-C",
                str(clone_dir),
                "submodule",
                "foreach",
                "--recursive",
                "git clean -ffdx",
            ])

        part = Path(f"{tarball}.part")
        print(f"Creating archive {tarball}")
        self._commander.run([
            "tar",
            "-czf",
            str(part),
            "--exclude=.git",
            "-C",
            str(clone_dir.parent),
            clone_dir.name,
        ])
        part.rename(tarball)

        if not self._extract_git_archive(tarball, name, version, repo_name):
            raise RuntimeError(f"Failed to extract newly created archive {tarball}")

        return ResolvedSource(name=name, version=version, src_dir=src_dir)

    def _extract_git_archive(self, tarball: Path, name: str, version: str, repo_name: str) -> bool:
        src_dir = self.build_dir / f"{name}-{version}"
        try:
            with tarfile.open(tarball) as tf:
                tf.extractall(
                    path=self.build_dir,
                    filter="data",
                    members=self._tarball_rename_prefix(tf, repo_name, f"{name}-{version}"),
                )
        except (tarfile.TarError, OSError) as e:
            print(f"Failed to extract {tarball}: {e}")
            shutil.rmtree(src_dir, ignore_errors=True)
            return False
        if not src_dir.exists():
            print(f"Archive {tarball} does not contain {src_dir.name}")
            return False
        return True

    @staticmethod
    def _tarball_rename_prefix(
        tf: tarfile.TarFile, old_prefix: str, new_prefix: str
    ) -> list[tarfile.TarInfo]:
        members: list[tarfile.TarInfo] = []
        for member in tf.getmembers():
            if member.name.startswith(old_prefix + "/"):
                member.name = member.name.replace(old_prefix, new_prefix, 1)
                members.append(member)
        return members

    @property
    def _target_triple(self) -> str:
        if self.libc == Libc.musl:
            return "x86_64-linux-musl"
        base = "x86_64-linux-gnu"
        if self._glibc_target:
            return f"{base}.{self._glibc_target}"
        return base

    def _write_wrappers(self) -> None:
        wd = self.work_dir / "wrappers"
        wd.mkdir(parents=True, exist_ok=True)

        for name, args in [
            ("zig-cc", f"cc -target {self._target_triple}"),
            ("zig-c++", f"c++ -target {self._target_triple}"),
            ("zig-ar", "ar"),
            ("zig-ranlib", "ranlib"),
        ]:
            wrapper = wd / name
            wrapper.write_text(f'#!/bin/sh\nexec "{self.zig_bin}" {args} "$@"\n')
            wrapper.chmod(0o755)

    def setup(self) -> None:
        toolchain_dir = self._project_root / "toolchains" / self._toolchain_name
        toolchain_pyproject = toolchain_dir / "pyproject.toml"
        if not toolchain_pyproject.exists():
            print(f"ERROR: toolchain pyproject not found: {toolchain_pyproject}")
            raise FileNotFoundError(f"Missing {toolchain_pyproject}")

        print(f"Syncing toolchain for {self.variant} at {toolchain_dir}")
        sync_env = os.environ | {"VIRTUAL_ENV": str(self.venv_dir)}
        self._commander.run(
            ["uv", "sync", "--frozen", "--no-install-project"],
            cwd=str(toolchain_dir),
            env=sync_env,
        )
        print(f"Toolchain synced at {self.venv_dir}")
        self._write_wrappers()
        # Written once here: packages generate concurrently, and re-writing
        # these files while another package's configure reads them races.
        self._toolchain_file = self._write_toolchain_file()
        self._meson_native_file = self._write_meson_native_file()

    @cached_property
    def zig_bin(self) -> str:
        for lib_dir in (self.venv_dir / "lib", self.venv_dir / "lib64"):
            if not lib_dir.exists():
                continue
            for d in sorted(lib_dir.iterdir()):
                if d.name.startswith("python3"):
                    zig = d / "site-packages" / "ziglang" / "zig"
                    if zig.exists():
                        return str(zig)
        raise FileNotFoundError(f"zig binary not found under {self.venv_dir}")

    @cached_property
    def zig_version(self) -> str:
        result = subprocess.run(
            [self.zig_bin, "version"],
            capture_output=True,
            text=True,
            check=True,
        )
        return result.stdout.strip()

    @property
    def cmake_bin(self) -> str:
        return str(self.venv_dir / "bin" / "cmake")

    @property
    def meson_bin(self) -> str:
        return str(self.venv_dir / "bin" / "meson")

    @property
    def patchelf_bin(self) -> str:
        return str(self.venv_dir / "bin" / "patchelf")

    @cached_property
    def pkgconf_bin(self) -> str:
        import subprocess

        result = subprocess.run(
            [
                str(self.venv_dir / "bin" / "python"),
                "-c",
                "import pkgconf; print(pkgconf.get_executable())",
            ],
            capture_output=True,
            text=True,
            check=True,
        )
        return result.stdout.strip()

    @property
    def zig_cc(self) -> list[str]:
        return [self.zig_bin, "cc", "-target", self._target_triple]

    @property
    def zig_cxx(self) -> list[str]:
        return [self.zig_bin, "c++", "-target", self._target_triple]

    @property
    def zig_ar(self) -> list[str]:
        return [self.zig_bin, "ar"]

    @property
    def zig_ranlib(self) -> list[str]:
        return [self.zig_bin, "ranlib"]

    @cached_property
    def _zig_lib_dir(self) -> Path:
        lib = Path(self.zig_bin).parent / "lib"
        if lib.exists():
            return lib
        raise FileNotFoundError(f"ziglang lib not found at {lib}")

    def _zig_include_dirs(self, lang: str) -> str:
        lib = self._zig_lib_dir
        target = self._target_triple
        arch = target.split("-")[0]
        libc_variant = "musl" if "musl" in target else "glibc"
        libc_arch = target.split("-linux-")[1].split(".")[0]

        dirs = [
            str(lib / "libcxx" / "include"),
            str(lib / "libcxxabi" / "include"),
            str(lib / "include"),
            str(lib / "libc" / "include" / f"{arch}-linux-{libc_arch}"),
            str(lib / "libc" / "include" / f"generic-{libc_variant}"),
            str(lib / "libc" / "include" / f"{arch}-linux-any"),
            str(lib / "libc" / "include" / "any-linux-any"),
        ]
        if lang == "c++":
            dirs.append(str(lib / "libunwind" / "include"))
        return ";".join(dirs)

    @property
    def cmake_cflags_init(self) -> str:
        return self._cmake_cflags(lto=True)

    @property
    def cmake_cflags_no_lto(self) -> str:
        return self._cmake_cflags(lto=False)

    def _cmake_cflags(self, lto: bool) -> str:
        march = f"-march={self.arch.march}"
        if self.debug:
            return f"-fPIC -g -O0 -w -fno-semantic-interposition {march}"
        lto_flag = "-flto " if lto else ""
        return f"-fPIC {lto_flag}-w -fno-semantic-interposition {march}"

    def _write_toolchain_file(self) -> Path:
        path = self.work_dir / f"zig-toolchain{self._suffix}.cmake"
        install_lib = str(self.install_prefix / "lib")
        install_lib64 = str(self.install_prefix / "lib64")
        wd = str(self.work_dir / "wrappers")
        cmake_cflags = self.cmake_cflags_init
        if self.debug:
            cmake_ldflags = f"-L{install_lib} -L{install_lib64}"
        else:
            cmake_ldflags = f"-flto -L{install_lib} -L{install_lib64}"

        content = "\n".join([
            "cmake_policy(SET CMP0167 NEW)",
            "",
            f'set(CMAKE_C_COMPILER "{wd}/zig-cc")',
            f'set(CMAKE_CXX_COMPILER "{wd}/zig-c++")',
            f'set(CMAKE_ASM_COMPILER "{wd}/zig-cc")',
            f'set(CMAKE_AR "{wd}/zig-ar")',
            f'set(CMAKE_RANLIB "{wd}/zig-ranlib")',
            "",
            f'set(CMAKE_C_FLAGS_INIT "{cmake_cflags}")',
            f'set(CMAKE_CXX_FLAGS_INIT "{cmake_cflags}")',
            f'set(CMAKE_EXE_LINKER_FLAGS_INIT "{cmake_ldflags}")',
            "",
            'set(HAVE_FILE_OFFSET_BITS 0 CACHE INTERNAL "")',
            "",
            f'set(CMAKE_C_IMPLICIT_INCLUDE_DIRECTORIES "{self._zig_include_dirs("cc")}")',
            f'set(CMAKE_CXX_IMPLICIT_INCLUDE_DIRECTORIES "{self._zig_include_dirs("c++")}")',
            'set(CMAKE_SYSTEM_IGNORE_PATH "/usr/include")',
            "",
        ])
        path.write_text(content)
        return path

    @property
    def cmake_common_args(self) -> list[str]:
        return [
            "-G",
            "Ninja",
            "-DCMAKE_TOOLCHAIN_FILE=" + str(self._toolchain_file),
            "-DCMAKE_DEBUG_POSTFIX=",
        ]

    @property
    def env(self) -> dict[str, str]:
        zig_cc_str = " ".join(self.zig_cc)
        zig_cxx_str = " ".join(self.zig_cxx)
        install_lib = str(self.install_prefix / "lib")
        install_include = str(self.install_prefix / "include")

        if self.debug:
            ldflags = f"-L{install_lib} -L{install_lib}64"
            cflags = f"-fPIC -g -O0 -w -fno-semantic-interposition -march={self.arch.march}"
            cppflags = f"-I{install_include}"
        else:
            ldflags = f"-flto -L{install_lib} -L{install_lib}64"
            cflags = f"-fPIC -O2 -g -flto -w -fno-semantic-interposition -march={self.arch.march}"
            cppflags = f"-I{install_include} -DNDEBUG"
        if self.libc == Libc.musl:
            ldflags += " -static"
            cflags += " -static"

        pkg_path = f"{install_lib}/pkgconfig:{install_lib}64/pkgconfig"
        return os.environ | {
            "CC": zig_cc_str,
            "CXX": zig_cxx_str,
            "AR": " ".join(self.zig_ar),
            "RANLIB": " ".join(self.zig_ranlib),
            "STRIP": f"{self.zig_bin} strip",
            "CPPFLAGS": cppflags,
            "CFLAGS": cflags,
            "CXXFLAGS": cflags,
            "LDFLAGS": ldflags,
            "PKG_CONFIG": f"{self.pkgconf_bin} --static",
            "PKG_CONFIG_PATH": pkg_path,
            "PKG_CONFIG_LIBDIR": pkg_path,
            "PATH": f"{self.venv_dir}/bin:{os.environ.get('PATH', '')}",
        }

    @property
    def cmake_env(self) -> dict[str, str]:
        return self.env | {
            "CMAKE_PREFIX_PATH": str(self.install_prefix),
        }

    def _write_meson_native_file(self) -> Path:
        path = self.work_dir / f"zig-meson-native{self._suffix}.ini"
        wd = str(self.work_dir / "wrappers")
        install_lib = str(self.install_prefix / "lib")
        install_lib64 = str(self.install_prefix / "lib64")
        pkg_path = f"{install_lib}/pkgconfig:{install_lib64}/pkgconfig"

        if self.debug:
            cflags = f"-fPIC -g -O0 -w -fno-semantic-interposition -march={self.arch.march}"
            ldflags = f"-L{install_lib} -L{install_lib64}"
        else:
            cflags = f"-fPIC -O2 -g -flto -w -fno-semantic-interposition -march={self.arch.march}"
            ldflags = f"-flto -L{install_lib} -L{install_lib64}"

        if self.libc == Libc.musl:
            ldflags += " -static"
            cflags += " -static"

        content = "\n".join([
            "[binaries]",
            f"c = '{wd}/zig-cc'",
            f"cpp = '{wd}/zig-c++'",
            f"ar = '{wd}/zig-ar'",
            f"ranlib = '{wd}/zig-ranlib'",
            "",
            "[built-in options]",
            f"c_args = [{', '.join(repr(f) for f in cflags.split())}]",
            f"cpp_args = [{', '.join(repr(f) for f in cflags.split())}]",
            f"c_link_args = [{', '.join(repr(f) for f in ldflags.split())}]",
            f"cpp_link_args = [{', '.join(repr(f) for f in ldflags.split())}]",
            "default_library = 'static'",
            "buildtype = 'plain'",
            "",
            "[properties]",
            f"pkg_config_path = '{pkg_path}'",
            "",
        ])
        path.write_text(content)
        return path

    @property
    def meson_native_file_args(self) -> list[str]:
        return ["--native-file", str(self._meson_native_file)]

    @property
    def meson_env(self) -> dict[str, str]:
        pfx = str(self.install_prefix)
        pkg_path = f"{pfx}/lib/pkgconfig:{pfx}/lib64/pkgconfig"
        return os.environ | {
            "PKG_CONFIG_PATH": pkg_path,
            "PKG_CONFIG_LIBDIR": pkg_path,
            "PKG_CONFIG": f"{self.pkgconf_bin} --static",
            "PATH": f"{self.venv_dir}/bin:{os.environ.get('PATH', '')}",
        }
