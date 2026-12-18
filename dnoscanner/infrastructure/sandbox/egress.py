from __future__ import annotations

import asyncio
import json
import os
import shutil
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any, cast

from dnoscanner.contracts.sandbox import NetworkRequestRecord, TaskSpec
from dnoscanner.ports.execution import ExecutionContext

from .errors import SandboxError

TASK_GATEWAY_OPTIONS = (
    "com.docker.network.bridge.gateway_mode_ipv4=isolated",
    "com.docker.network.bridge.gateway_mode_ipv6=isolated",
    "com.docker.network.bridge.inhibit_ipv4=true",
)


@dataclass(frozen=True)
class EgressSetup:
    network: str
    proxy: str
    audit: Path


class DockerEgressManager:
    def __init__(self, executable: str, proxy_image: str | None) -> None:
        self._executable = executable
        self._proxy_image = proxy_image
        self._egress_network = "dnoscanner-egress"

    @property
    def available(self) -> bool:
        return self._proxy_image is not None

    async def setup(self, task: TaskSpec, context: ExecutionContext) -> EgressSetup:
        if self._proxy_image is None:
            raise SandboxError("Scoped sandbox requires a pinned egress proxy image")
        network = f"dnoscanner-task-{task.id}"
        proxy = f"dnoscanner-egress-{task.id}"
        directory = self._root(task)
        audit = directory / "audit.jsonl"
        setup = EgressSetup(network, proxy, audit)
        try:
            image = await self._execute("image", "inspect", self._proxy_image)
            if image[0] != 0:
                raise SandboxError("Pinned egress proxy image is unavailable locally")
            await self._ensure_egress_network()
            create = await self._execute(
                "network",
                "create",
                "--driver",
                "bridge",
                "--internal",
                *[item for option in TASK_GATEWAY_OPTIONS for item in ("--opt", option)],
                network,
            )
            if create[0] != 0:
                raise SandboxError("Cannot create isolated task network")
            task_info = await self._network_info(network)
            options = task_info.get("Options", {})
            if not task_info.get("Internal") or any(
                options.get(item.split("=", 1)[0]) != item.split("=", 1)[1] for item in TASK_GATEWAY_OPTIONS
            ):
                raise SandboxError("Task network does not have isolated gateways")
            egress_info = await self._network_info(self._egress_network)
            never = self._subnets(task_info) + self._subnets(egress_info)
            scope = context.scope
            config = {
                "action_id": str(task.id),
                "scope_version": scope.version,
                "origins": [item.key for item in scope.origins],
                "networks": [str(item) for item in scope.networks],
                "expires_at": scope.expires_at.isoformat() if scope.expires_at else None,
                "revoked_at": scope.revoked_at.isoformat() if scope.revoked_at else None,
                "never_networks": never,
                "max_requests": task.network.max_requests,
                "requests_per_second": task.network.requests_per_second,
            }
            directory.mkdir(mode=0o700, parents=True)
            config_path = directory / "config.json"
            config_path.write_text(json.dumps(config, sort_keys=True, separators=(",", ":")))
            config_path.chmod(0o600)
            audit.touch(mode=0o600)
            proxy_source = Path(__file__).parents[1] / "egress" / "proxy.py"
            policy_source = Path(__file__).parents[1] / "egress" / "policy.py"
            run = await self._execute(
                "run",
                "-d",
                "--name",
                proxy,
                "--network",
                network,
                "--add-host",
                "host.docker.internal:host-gateway",
                "--read-only",
                "--cap-drop",
                "ALL",
                "--security-opt",
                "no-new-privileges",
                "--user",
                f"{os.getuid()}:{os.getgid()}",
                "--memory",
                "256m",
                "--pids-limit",
                "64",
                "--tmpfs",
                "/tmp:rw,noexec,nosuid,size=16m",
                "--mount",
                f"type=bind,source={config_path},target=/etc/egress/config.json,readonly=true",
                "--mount",
                f"type=bind,source={audit},target=/var/lib/egress/audit.jsonl,readonly=false",
                "--mount",
                f"type=bind,source={proxy_source},target=/opt/proxy.py,readonly=true",
                "--mount",
                f"type=bind,source={policy_source},target=/opt/dnoscanner_egress.py,readonly=true",
                self._proxy_image,
                "python",
                "/opt/proxy.py",
                "--config",
                "/etc/egress/config.json",
                "--audit",
                "/var/lib/egress/audit.jsonl",
            )
            if run[0] != 0:
                raise SandboxError("Cannot start scoped egress proxy")
            connected = await self._execute("network", "connect", self._egress_network, proxy)
            if connected[0] != 0:
                raise SandboxError("Cannot attach egress proxy to upstream network")
            await self._ready(proxy)
            return setup
        except BaseException:
            await self.cleanup(setup)
            raise

    async def cleanup(self, setup: EgressSetup) -> None:
        await self._execute("rm", "-f", setup.proxy)
        await self._execute("network", "rm", setup.network)
        shutil.rmtree(setup.audit.parent, ignore_errors=True)

    async def records(self, setup: EgressSetup) -> tuple[NetworkRequestRecord, ...]:
        if not setup.audit.exists():
            return ()
        records = []
        for line in setup.audit.read_text().splitlines():
            if line:
                records.append(NetworkRequestRecord.model_validate_json(line))
        return tuple(records)

    async def _ensure_egress_network(self) -> None:
        inspect = await self._execute("network", "inspect", self._egress_network)
        if inspect[0] == 0:
            return
        result = await self._execute("network", "create", "--driver", "bridge", self._egress_network)
        if result[0] != 0:
            inspect = await self._execute("network", "inspect", self._egress_network)
            if inspect[0] != 0:
                raise SandboxError("Cannot create egress network")

    async def _ready(self, proxy: str) -> None:
        for _ in range(50):
            result = await self._execute(
                "exec",
                proxy,
                "python",
                "-c",
                "import socket; socket.create_connection(('127.0.0.1', 3128), timeout=0.2).close()",
            )
            if result[0] == 0:
                return
            await asyncio.sleep(0.1)
        raise SandboxError("Scoped egress proxy did not become ready")

    async def _network_info(self, name: str) -> dict[str, Any]:
        result = await self._execute("network", "inspect", name)
        if result[0] != 0:
            raise SandboxError(f"Cannot inspect network {name}")
        value = json.loads(result[1])
        return cast(dict[str, Any], value[0])

    @staticmethod
    def _subnets(info: dict[str, Any]) -> list[str]:
        return [item["Subnet"] for item in info.get("IPAM", {}).get("Config", []) if item.get("Subnet")]

    @staticmethod
    def _root(task: TaskSpec) -> Path:
        return Path(tempfile.gettempdir()) / "dnoscanner-egress" / str(task.id)

    async def _execute(self, *args: str) -> tuple[int, bytes]:
        process = await asyncio.create_subprocess_exec(
            self._executable,
            *args,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        stdout, _ = await process.communicate()
        return process.returncode or 0, stdout
