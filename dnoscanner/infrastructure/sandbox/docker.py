from __future__ import annotations

import asyncio
import json
import mimetypes
import os
import shutil
import time
from pathlib import Path

from dnoscanner.contracts.sandbox import (
    SandboxBackend,
    SandboxCapabilities,
    SandboxOutput,
    SandboxResult,
    SandboxStatus,
    TaskSpec,
)
from dnoscanner.ports.artifacts import ArtifactStore
from dnoscanner.ports.execution import ExecutionContext
from dnoscanner.ports.sandbox import SandboxHealth
from dnoscanner.ports.secrets import SecretVault

from .egress import DockerEgressManager, EgressSetup
from .errors import SandboxError


class DockerSandboxProvider:
    def __init__(
        self,
        root: Path,
        artifacts: ArtifactStore,
        vault: SecretVault,
        *,
        backend: SandboxBackend = SandboxBackend.DOCKER,
        runtime: str = "runc",
        executable: str = "docker",
        proxy_image: str | None = None,
    ) -> None:
        self._root = root.resolve()
        self._artifacts = artifacts
        self._vault = vault
        self._backend = backend
        self._runtime = runtime
        self._executable = executable
        self._egress = DockerEgressManager(executable, proxy_image)

    def capabilities(self) -> SandboxCapabilities:
        return SandboxCapabilities(
            backend=self._backend,
            hardened=self._runtime == "runsc",
            network=self._egress.available,
            persistent_memory=True,
        )

    async def health(self) -> SandboxHealth:
        result = await self._execute(self._executable, "version", "--format", "{{.Server.Version}}")
        if result[0] != 0:
            return SandboxHealth(available=False, detail="Docker daemon is unavailable")
        if self._runtime == "runsc":
            info = await self._execute(self._executable, "info", "--format", "{{json .Runtimes}}")
            try:
                runtimes = json.loads(info[1].decode())
            except (json.JSONDecodeError, UnicodeDecodeError):
                runtimes = {}
            if info[0] != 0 or "runsc" not in runtimes:
                return SandboxHealth(available=False, detail="gVisor runsc runtime is unavailable")
        return SandboxHealth(available=True, detail=f"{self._backend.value}:{self._runtime}")

    async def run(self, task: TaskSpec, context: ExecutionContext | None = None) -> SandboxResult:
        if task.backend != self._backend:
            raise SandboxError("Sandbox backend does not match task profile")
        health = await self.health()
        if not health.available:
            raise SandboxError(health.detail)
        inspect = await self._execute(self._executable, "image", "inspect", task.image_digest)
        if inspect[0] != 0:
            raise SandboxError("Pinned sandbox image is unavailable locally")
        container = f"dnoscanner-{task.id}"
        existing = await self._execute(self._executable, "container", "inspect", container)
        if existing[0] == 0:
            raise SandboxError("Sandbox container already exists and requires reconciliation")
        directory = self._root / str(task.id)
        if directory.exists():
            raise SandboxError("Sandbox task directory already exists")
        inputs = directory / "inputs"
        outputs = directory / "outputs"
        secrets = directory / "secrets"
        inputs.mkdir(mode=0o700, parents=True)
        outputs.mkdir(mode=0o700)
        secrets.mkdir(mode=0o700)
        try:
            for index, reference in enumerate(task.input_artifacts):
                payload = await self._artifacts.get(reference)
                path = inputs / str(index)
                path.write_bytes(payload)
                path.chmod(0o600)
            for index, secret_ref in enumerate(task.secret_refs):
                payload = await self._vault.material(secret_ref, capability="sandbox.shell")
                path = secrets / str(index)
                path.write_bytes(payload)
                path.chmod(0o400)
        except BaseException:
            shutil.rmtree(directory, ignore_errors=True)
            raise
        egress_setup: EgressSetup | None = None
        network = "none"
        proxy_url: str | None = None
        if task.network.mode == "scoped":
            if context is None:
                shutil.rmtree(directory, ignore_errors=True)
                raise SandboxError("Scoped sandbox requires execution context")
            try:
                egress_setup = await self._egress.setup(task, context)
            except BaseException:
                shutil.rmtree(directory, ignore_errors=True)
                raise
            network = egress_setup.network
            proxy_url = f"http://{egress_setup.proxy}:3128"
        command = self._run_command(task, container, inputs, outputs, secrets, network, proxy_url)
        started = time.monotonic()
        process: asyncio.subprocess.Process | None = None
        completed = False
        try:
            process = await asyncio.create_subprocess_exec(
                *command,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
            readers = [
                asyncio.create_task(self._read_stream(process.stdout, task.resources.max_output_bytes)),
                asyncio.create_task(self._read_stream(process.stderr, task.resources.max_output_bytes)),
            ]
            timed_out = False
            try:
                await asyncio.wait_for(process.wait(), timeout=task.timeout_seconds)
            except TimeoutError:
                timed_out = True
                await self._execute(self._executable, "kill", container)
                await process.wait()
            (stdout, stdout_truncated), (stderr, stderr_truncated) = await asyncio.gather(*readers)
            exit_code = process.returncode
            output_files = self._collect_outputs(outputs, task)
            network_requests = await self._egress.records(egress_setup) if egress_setup is not None else ()
            status = (
                SandboxStatus.TIMED_OUT
                if timed_out
                else SandboxStatus.SUCCEEDED
                if exit_code == 0
                else SandboxStatus.FAILED
            )
            completed = True
            return SandboxResult(
                status=status,
                exit_code=exit_code,
                stdout=stdout,
                stderr=stderr,
                outputs=output_files,
                receipt=container,
                duration_ms=int((time.monotonic() - started) * 1000),
                output_truncated=stdout_truncated or stderr_truncated,
                network_requests=network_requests,
            )
        except BaseException as exc:
            for reader in locals().get("readers", []):
                reader.cancel()
            if process is not None and process.returncode is None:
                await self._execute(self._executable, "kill", container)
                await process.wait()
            if not isinstance(exc, Exception):
                raise
            return SandboxResult(
                status=SandboxStatus.UNKNOWN,
                receipt=container,
                duration_ms=int((time.monotonic() - started) * 1000),
            )
        finally:
            if completed:
                await self._execute(self._executable, "rm", "-f", container)
                if egress_setup is not None:
                    await self._egress.cleanup(egress_setup)
            shutil.rmtree(directory, ignore_errors=True)

    def _run_command(
        self,
        task: TaskSpec,
        container: str,
        inputs: Path,
        outputs: Path,
        secrets: Path,
        network: str,
        proxy_url: str | None,
    ) -> tuple[str, ...]:
        memory_mount: tuple[str, ...] = ()
        if task.memory_id is not None:
            memory = self._root / "memory" / str(task.memory_id)
            memory.mkdir(mode=0o700, parents=True, exist_ok=True)
            memory_mount = (
                "--mount",
                f"type=bind,source={memory},target=/work/memory,readonly=false",
            )
        proxy_environment = (
            (
                "--env",
                f"HTTP_PROXY={proxy_url}",
                "--env",
                f"HTTPS_PROXY={proxy_url}",
                "--env",
                f"http_proxy={proxy_url}",
                "--env",
                f"https_proxy={proxy_url}",
                "--env",
                "NO_PROXY=",
                "--env",
                "no_proxy=",
            )
            if proxy_url is not None
            else ()
        )
        return (
            self._executable,
            "run",
            "--name",
            container,
            "--runtime",
            self._runtime,
            "--network",
            network,
            "--read-only",
            "--cap-drop",
            "ALL",
            "--security-opt",
            "no-new-privileges",
            "--init",
            "--user",
            f"{os.getuid()}:{os.getgid()}",
            "--cpus",
            f"{task.resources.cpu_milli / 1000:.3f}",
            "--memory",
            f"{task.resources.memory_mb}m",
            "--pids-limit",
            str(task.resources.pids),
            "--tmpfs",
            f"/tmp:rw,noexec,nosuid,size={min(64, task.resources.storage_mb)}m",  # noqa: S108
            "--mount",
            f"type=bind,source={inputs},target=/work/inputs,readonly=true",
            "--mount",
            f"type=bind,source={outputs},target=/work/outputs,readonly=false",
            "--mount",
            f"type=bind,source={secrets},target=/run/secrets,readonly=true",
            "--workdir",
            "/work",
            "--env",
            "DNOSCANNER_INPUT_DIR=/work/inputs",
            "--env",
            "DNOSCANNER_OUTPUT_DIR=/work/outputs",
            "--env",
            "DNOSCANNER_SECRET_DIR=/run/secrets",
            "--env",
            "DNOSCANNER_MEMORY_DIR=/work/memory",
            *memory_mount,
            *proxy_environment,
            task.image_digest,
            *task.command,
        )

    @staticmethod
    async def _read_stream(
        stream: asyncio.StreamReader | None,
        limit: int,
    ) -> tuple[bytes, bool]:
        if stream is None:
            return b"", False
        chunks = []
        size = 0
        truncated = False
        while chunk := await stream.read(65_536):
            if size + len(chunk) > limit:
                allowed = max(0, limit - size)
                chunks.append(chunk[:allowed])
                size += allowed
                truncated = True
            elif not truncated:
                chunks.append(chunk)
                size += len(chunk)
            else:
                truncated = True
        return b"".join(chunks), truncated

    @staticmethod
    def _collect_outputs(directory: Path, task: TaskSpec) -> tuple[SandboxOutput, ...]:
        files = sorted(directory.iterdir(), key=lambda path: path.name)
        if len(files) > task.resources.max_artifacts:
            raise SandboxError("Sandbox produced too many output artifacts")
        outputs = []
        total = 0
        for path in files:
            if path.is_symlink() or not path.is_file():
                raise SandboxError("Sandbox output must be a regular file")
            payload = path.read_bytes()
            total += len(payload)
            if len(payload) > task.resources.max_output_bytes or total > task.resources.storage_mb * 1024 * 1024:
                raise SandboxError("Sandbox output artifact exceeds resource limits")
            outputs.append(
                SandboxOutput(
                    name=path.name,
                    payload=payload,
                    media_type=mimetypes.guess_type(path.name)[0] or "application/octet-stream",
                )
            )
        return tuple(outputs)

    @staticmethod
    async def _execute(*command: str) -> tuple[int, bytes]:
        process = await asyncio.create_subprocess_exec(
            *command,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        stdout, _ = await process.communicate()
        return process.returncode or 0, stdout
