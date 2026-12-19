from __future__ import annotations

import asyncio
import io
import stat
import zipfile
from pathlib import Path

from dnoscanner.contracts.source import SourceArchive


class LocalDirectorySourceProvider:
    def __init__(self, *, max_files: int = 1000, max_total_bytes: int = 20_000_000) -> None:
        if max_files < 1 or max_total_bytes < 1:
            raise ValueError("Source limits must be positive")
        self._max_files = max_files
        self._max_total_bytes = max_total_bytes

    async def snapshot(self, root: Path) -> SourceArchive:
        return await asyncio.to_thread(self._snapshot, root)

    def _snapshot(self, root: Path) -> SourceArchive:
        root = root.resolve()
        if not root.is_dir():
            raise ValueError("Source root must be a directory")
        paths = sorted(root.rglob("*"))
        files = []
        total = 0
        for path in paths:
            metadata = path.lstat()
            if stat.S_ISLNK(metadata.st_mode):
                raise ValueError("Source snapshot must not contain symlinks")
            if not path.is_file():
                continue
            size = metadata.st_size
            total += size
            if total > self._max_total_bytes:
                raise ValueError("Source snapshot exceeds total size limit")
            files.append((path.relative_to(root).as_posix(), path))
        if not files or len(files) > self._max_files:
            raise ValueError("Source snapshot is empty or contains too many files")
        buffer = io.BytesIO()
        with zipfile.ZipFile(buffer, "w", compression=zipfile.ZIP_DEFLATED) as archive:
            for name, path in files:
                info = zipfile.ZipInfo(name, date_time=(1980, 1, 1, 0, 0, 0))
                info.external_attr = 0o600 << 16
                archive.writestr(info, path.read_bytes())
        return SourceArchive(payload=buffer.getvalue(), file_count=len(files))
