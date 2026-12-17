"""Qt 6 (qtbase) builder for headless/static builds."""

from __future__ import annotations

from typing import ClassVar

from ..version_range import matches
from ._cmake import CMakeBuilder


class QtBaseBuilder(CMakeBuilder):
    default_deps: ClassVar[list[str]] = ["zlib", "openssl", "zstd", "brotli"]
    builds_host_tools: ClassVar[bool] = True
    uses_host_tools: ClassVar[bool] = True

    def cmake_args(self) -> list[str]:
        # Release keeps the shipped binary lean; debug builds keep the generic
        # Debug build type so Qt is compiled with -g -O0.
        args = [] if self.tc.debug else ["-DCMAKE_BUILD_TYPE=Release"]
        args += [
            "-DFEATURE_shared=OFF",
            "-DFEATURE_gui=OFF",
            "-DFEATURE_widgets=OFF",
            "-DFEATURE_printsupport=OFF",
            "-DFEATURE_testlib=OFF",
            "-DFEATURE_sql=ON",
            "-DFEATURE_dbus=OFF",
            "-DFEATURE_icu=OFF",
            "-DFEATURE_glib=OFF",
            "-DFEATURE_system_openjpeg=OFF",
            "-DFEATURE_system_jpeg=OFF",
            "-DFEATURE_system_png=OFF",
            "-DFEATURE_system_harfbuzz=OFF",
            "-DFEATURE_system_pcre2=OFF",
            "-DFEATURE_system_doubleconversion=OFF",
            "-DFEATURE_system_textmarkdown=OFF",
        ]
        if self.tc.host_tools:
            # Host tools only have to run on the build machine, so keep them free of
            # external dependencies: those would be target-arch archives that the
            # v4-built tools would then execute on a possibly older CPU.
            args += [
                "-DFEATURE_system_zlib=OFF",
                "-DFEATURE_openssl=OFF",
                "-DFEATURE_brotli=OFF",
                "-DFEATURE_zstd=OFF",
            ]
        else:
            args += [
                "-DFEATURE_system_zlib=ON",
                f"-DZLIB_ROOT={self.tc.dep_prefix('zlib')}",
                "-DFEATURE_openssl=ON",
                "-DFEATURE_openssl_linked=ON",
                "-DINPUT_openssl=linked",
                f"-DOPENSSL_ROOT_DIR={self.tc.dep_prefix('openssl')}",
                "-DFEATURE_brotli=ON",
            ]
        if not matches(self.lib.version, ">=6.10"):
            args.append("-DFEATURE_reduce_relocations=ON")
        return args
