from __future__ import annotations

import asyncio
import hashlib
import os
import shutil
import tarfile
from dataclasses import dataclass
from pathlib import Path
from uuid import uuid4

from dnoscanner.infrastructure.sandbox.errors import SandboxError


@dataclass(frozen=True)
class FirecrackerImage:
    rootfs: Path
    rootfs_sha256: str
    image_digest: str


class FirecrackerImageBuilder:
    def __init__(self, work_root: Path, *, executable: str = "docker", go: str = "go") -> None:
        self._work_root = work_root.resolve()
        self._executable = executable
        self._go = go

    async def build(self, image_digest: str, destination: Path, *, size_mb: int = 2048) -> FirecrackerImage:
        if size_mb < 512:
            raise ValueError("Firecracker rootfs needs at least 512 MB")
        directory = self._work_root / f"build-{uuid4().hex}"
        root = directory / "root"
        root.mkdir(mode=0o700, parents=True)
        container = f"dnoscanner-rootfs-{uuid4().hex}"
        try:
            await self._command(self._executable, "create", "--name", container, image_digest)
            archive = directory / "rootfs.tar"
            await self._command(self._executable, "export", "--output", str(archive), container)
            with tarfile.open(archive) as stream:
                stream.extractall(root, filter=lambda member, path: self._member(member, root))  # noqa: S202
            agent = directory / "dnoscanner-agent"
            environment = dict(os.environ, CGO_ENABLED="0")
            await self._command(
                self._go,
                "build",
                "-trimpath",
                "-ldflags",
                "-s -w",
                "-o",
                str(agent),
                ".",
                cwd=Path(__file__).with_name("guest"),
                environment=environment,
            )
            target = root / "usr/local/bin/dnoscanner-agent"
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(agent, target)
            target.chmod(0o755)
            destination.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            await self._command("truncate", "-s", f"{size_mb}M", str(destination))
            await self._command("mkfs.ext4", "-q", "-F", "-d", str(root), str(destination))
            await self._command("e2fsck", "-fn", str(destination))
            return FirecrackerImage(destination, self._hash(destination), image_digest)
        finally:
            await self._command(self._executable, "rm", "-f", container, check=False)
            shutil.rmtree(directory, ignore_errors=True)

    @staticmethod
    def _member(member: tarfile.TarInfo, root: Path) -> tarfile.TarInfo | None:
        if member.issym() and member.linkname.startswith("/"):
            member.linkname = os.path.relpath(member.linkname, start="/" + str(Path(member.name).parent))
        elif member.islnk():
            member.linkname = member.linkname.lstrip("/")
        return tarfile.data_filter(member, str(root))

    @staticmethod
    async def _command(
        *command: str,
        cwd: Path | None = None,
        environment: dict[str, str] | None = None,
        check: bool = True,
    ) -> None:
        process = await asyncio.create_subprocess_exec(
            *command,
            cwd=cwd,
            env=environment,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        _stdout, stderr = await process.communicate()
        if check and process.returncode != 0:
            detail = stderr.decode("utf-8", errors="replace")[-1000:]
            raise SandboxError(f"Image build command {command[0]} failed: {detail}")

    @staticmethod
    def _hash(path: Path) -> str:
        digest = hashlib.sha256()
        with path.open("rb") as stream:
            while chunk := stream.read(1024 * 1024):
                digest.update(chunk)
        return digest.hexdigest()
