from __future__ import annotations

from pathlib import Path

from dnoscanner.contracts.sandbox import SandboxBackend
from dnoscanner.infrastructure.firecracker.provider import FirecrackerConfig, FirecrackerSandboxProvider
from dnoscanner.infrastructure.sandbox.docker import DockerSandboxProvider
from dnoscanner.ports.artifacts import ArtifactStore
from dnoscanner.ports.sandbox import SandboxProvider
from dnoscanner.ports.secrets import SecretVault


def build_sandbox_providers(
    root: Path,
    artifacts: ArtifactStore,
    vault: SecretVault,
    *,
    proxy_image: str | None,
    firecracker: FirecrackerConfig | None,
) -> dict[SandboxBackend, SandboxProvider]:
    providers: dict[SandboxBackend, SandboxProvider] = {
        SandboxBackend.DOCKER: DockerSandboxProvider(root, artifacts, vault, proxy_image=proxy_image),
        SandboxBackend.GVISOR: DockerSandboxProvider(
            root,
            artifacts,
            vault,
            backend=SandboxBackend.GVISOR,
            runtime="runsc",
            proxy_image=proxy_image,
        ),
    }
    if firecracker is not None:
        providers[SandboxBackend.FIRECRACKER] = FirecrackerSandboxProvider(
            root.parent / "firecracker",
            firecracker,
            artifacts,
            vault,
        )
    return providers
