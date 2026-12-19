from __future__ import annotations

import asyncio
import base64
import hashlib
import http.client
import json
import os
import shutil
import socket
import time
from dataclasses import dataclass
from pathlib import Path

from dnoscanner.contracts.sandbox import (
    SandboxBackend,
    SandboxCapabilities,
    SandboxOutput,
    SandboxResult,
    SandboxStatus,
    TaskSpec,
)
from dnoscanner.infrastructure.sandbox.errors import SandboxError
from dnoscanner.ports.artifacts import ArtifactStore
from dnoscanner.ports.execution import ExecutionContext
from dnoscanner.ports.sandbox import SandboxHealth
from dnoscanner.ports.secrets import SecretVault


@dataclass(frozen=True)
class FirecrackerConfig:
    executable: Path
    executable_sha256: str
    kernel: Path
    kernel_sha256: str
    rootfs: Path
    rootfs_sha256: str
    image_digest: str


class UnixHTTPConnection(http.client.HTTPConnection):
    def __init__(self, socket_path: Path) -> None:
        super().__init__("localhost")
        self._socket_path = socket_path

    def connect(self) -> None:
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.sock.connect(str(self._socket_path))


class FirecrackerSandboxProvider:
    def __init__(
        self,
        root: Path,
        config: FirecrackerConfig,
        artifacts: ArtifactStore,
        vault: SecretVault,
    ) -> None:
        self._root = root.resolve()
        self._config = config
        self._artifacts = artifacts
        self._vault = vault

    def capabilities(self) -> SandboxCapabilities:
        return SandboxCapabilities(backend=SandboxBackend.FIRECRACKER, hardened=True, network=False)

    async def health(self) -> SandboxHealth:
        config = self._config
        if not config.executable.is_file() or not config.kernel.is_file() or not config.rootfs.is_file():
            return SandboxHealth(available=False, detail="Firecracker executable, kernel, or rootfs is missing")
        if not os.access("/dev/kvm", os.R_OK | os.W_OK):
            return SandboxHealth(available=False, detail="KVM is unavailable")
        executable_hash, kernel_hash, rootfs_hash = await asyncio.gather(
            asyncio.to_thread(self._file_hash, config.executable),
            asyncio.to_thread(self._file_hash, config.kernel),
            asyncio.to_thread(self._file_hash, config.rootfs),
        )
        if executable_hash != config.executable_sha256:
            return SandboxHealth(available=False, detail="Firecracker executable integrity check failed")
        if kernel_hash != config.kernel_sha256 or rootfs_hash != config.rootfs_sha256:
            return SandboxHealth(available=False, detail="Firecracker kernel/rootfs integrity check failed")
        return SandboxHealth(available=True, detail="firecracker:kvm:vsock")

    async def run(self, task: TaskSpec, context: ExecutionContext | None = None) -> SandboxResult:
        if task.backend != SandboxBackend.FIRECRACKER:
            raise SandboxError("Firecracker backend does not match task profile")
        if task.network.mode != "none":
            raise SandboxError("Firecracker network requires a microVM egress profile")
        if task.memory_id is not None:
            raise SandboxError("Firecracker persistent memory is unavailable")
        if task.image_digest != self._config.image_digest:
            raise SandboxError("Firecracker rootfs was not built from the requested image")
        health = await self.health()
        if not health.available:
            raise SandboxError(health.detail)
        directory = self._root / str(task.id)
        if directory.exists():
            raise SandboxError("Firecracker task already exists and requires reconciliation")
        directory.mkdir(mode=0o700, parents=True)
        rootfs = directory / "rootfs.ext4"
        api_socket = directory / "firecracker.sock"
        vsock = directory / "vsock.sock"
        await self._copy(rootfs)
        process: asyncio.subprocess.Process | None = None
        completed = False
        started = time.monotonic()
        try:
            log = (directory / "firecracker.log").open("wb")
            process = await asyncio.create_subprocess_exec(
                str(self._config.executable),
                "--api-sock",
                str(api_socket),
                "--id",
                str(task.id),
                stdout=log,
                stderr=log,
            )
            await self._wait_for_api(api_socket)
            await asyncio.to_thread(self._configure, api_socket, rootfs, vsock, task)
            request = await self._request(task)
            raw_response = await self._call_guest(vsock, request, task.timeout_seconds + 10)
            value = json.loads(raw_response)
            status = SandboxStatus(value["status"])
            outputs = tuple(
                SandboxOutput(
                    name=item["name"],
                    payload=base64.b64decode(item["data"]),
                    media_type="application/octet-stream",
                )
                for item in value.get("outputs") or []
            )
            completed = True
            return SandboxResult(
                status=status,
                exit_code=value.get("exit_code"),
                stdout=base64.b64decode(value.get("stdout") or ""),
                stderr=base64.b64decode(value.get("stderr") or ""),
                outputs=outputs,
                receipt=f"firecracker-{task.id}",
                duration_ms=int((time.monotonic() - started) * 1000),
                output_truncated=value.get("output_truncated", False),
                reason=value.get("error") or "",
            )
        except BaseException as exc:
            if process is not None and process.returncode is None:
                process.kill()
                await process.wait()
            if not isinstance(exc, Exception):
                raise
            return SandboxResult(
                status=SandboxStatus.UNKNOWN,
                receipt=f"firecracker-{task.id}",
                duration_ms=int((time.monotonic() - started) * 1000),
                reason=f"Firecracker execution failed: {type(exc).__name__}",
            )
        finally:
            if completed:
                if process is not None and process.returncode is None:
                    process.kill()
                    await process.wait()
                shutil.rmtree(directory, ignore_errors=True)

    async def _request(self, task: TaskSpec) -> dict[str, object]:
        inputs = {}
        for index, artifact in enumerate(task.input_artifacts):
            payload = await self._artifacts.get(artifact)
            inputs[str(index)] = base64.b64encode(payload).decode("ascii")
        secrets = {}
        for index, reference in enumerate(task.secret_refs):
            payload = await self._vault.material(reference, capability="sandbox.shell")
            secrets[str(index)] = base64.b64encode(payload).decode("ascii")
        return {
            "command": list(task.command),
            "timeout_seconds": task.timeout_seconds,
            "max_output_bytes": task.resources.max_output_bytes,
            "max_artifacts": task.resources.max_artifacts,
            "inputs": inputs,
            "secrets": secrets,
        }

    async def _copy(self, destination: Path) -> None:
        process = await asyncio.create_subprocess_exec(
            "cp",
            "--reflink=auto",
            "--sparse=always",
            str(self._config.rootfs),
            str(destination),
        )
        if await process.wait() != 0:
            raise SandboxError("Cannot copy Firecracker rootfs")

    async def _wait_for_api(self, path: Path) -> None:
        for _ in range(100):
            if await asyncio.to_thread(path.exists):
                try:
                    await asyncio.to_thread(self._api, path, "GET", "/machine-config", None)
                    return
                except OSError:
                    pass
            await asyncio.sleep(0.02)
        raise SandboxError("Firecracker API did not become ready")

    def _configure(self, api_socket: Path, rootfs: Path, vsock: Path, task: TaskSpec) -> None:
        self._api(
            api_socket,
            "PUT",
            "/machine-config",
            {
                "vcpu_count": max(1, task.resources.cpu_milli // 1000),
                "mem_size_mib": task.resources.memory_mb,
            },
        )
        self._api(
            api_socket,
            "PUT",
            "/boot-source",
            {
                "kernel_image_path": str(self._config.kernel),
                "boot_args": "console=ttyS0 reboot=k panic=1 init=/usr/local/bin/dnoscanner-agent",
            },
        )
        self._api(
            api_socket,
            "PUT",
            "/drives/rootfs",
            {
                "drive_id": "rootfs",
                "path_on_host": str(rootfs),
                "is_root_device": True,
                "is_read_only": False,
            },
        )
        self._api(api_socket, "PUT", "/vsock", {"guest_cid": 3, "uds_path": str(vsock)})
        self._api(api_socket, "PUT", "/actions", {"action_type": "InstanceStart"})

    async def _call_guest(self, path: Path, request: dict[str, object], timeout_seconds: float) -> bytes:
        async def call() -> bytes:
            while True:
                try:
                    reader, writer = await asyncio.open_unix_connection(str(path))
                    writer.write(b"CONNECT 5000\n")
                    await writer.drain()
                    response = await asyncio.wait_for(reader.readline(), timeout=1)
                    if response.startswith(b"OK"):
                        break
                    writer.close()
                    await writer.wait_closed()
                except OSError:
                    pass
                await asyncio.sleep(0.05)
            payload = json.dumps(request, sort_keys=True, separators=(",", ":")).encode()
            writer.write(len(payload).to_bytes(4, "big") + payload)
            await writer.drain()
            size = int.from_bytes(await reader.readexactly(4), "big")
            if size < 1 or size > 512 * 1024 * 1024:
                raise SandboxError("Guest response exceeds protocol limits")
            return await reader.readexactly(size)

        return await asyncio.wait_for(call(), timeout=timeout_seconds)

    @staticmethod
    def _api(path: Path, method: str, endpoint: str, payload: object) -> None:
        connection = UnixHTTPConnection(path)
        connection.request(
            method,
            endpoint,
            body=json.dumps(payload) if payload is not None else None,
            headers={"Content-Type": "application/json"},
        )
        response = connection.getresponse()
        response.read()
        if response.status >= 300:
            raise SandboxError(f"Firecracker API {endpoint} returned {response.status}")
        connection.close()

    @staticmethod
    def _file_hash(path: Path) -> str:
        digest = hashlib.sha256()
        with path.open("rb") as stream:
            while chunk := stream.read(1024 * 1024):
                digest.update(chunk)
        return digest.hexdigest()
