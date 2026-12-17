"""qbittorrent-nox builder (CMake, headless)."""

from __future__ import annotations

from typing import ClassVar

from ..utils import replace_in_file
from ..version_range import matches
from ._cmake import CMakeBuilder


class QbittorrentBuilder(CMakeBuilder):
    no_lto = True
    uses_host_tools: ClassVar[bool] = True

    default_deps: ClassVar[list[str]] = [
        "zlib",
        "openssl",
        "boost",
        "libtorrent-rasterbar",
        "qtbase",
        "qttools",
    ]

    def cmake_args(self) -> list[str]:
        args = [
            "-DCMAKE_CXX_STANDARD=20",
            "-DGUI=OFF",
            "-DWEBUI=ON",
        ]
        if self.lib.is_sha or matches(self.version, ">=5.3"):
            args.append("-DPLUGINS=ON")
        return args

    def generate(self) -> None:
        replace_in_file(
            self.src_dir / "src/base/http/requestparser.cpp",
            "    const QByteArray EOH = CRLF.repeated(2);\n",
            '    const QByteArray EOH = QByteArrayLiteral("\\x0D\\x0A").repeated(2);\n',
        )
        super().generate()
