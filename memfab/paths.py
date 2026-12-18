"""Fabric vs standalone path resolution (plan section 6.2)."""
from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path
from typing import Mapping

WORKSPACE_NAME = "memory-fabric"


@dataclass(frozen=True)
class Paths:
    mode: str  # "fabric" | "standalone"
    module_dir: Path
    fabric_root: Path | None
    workspace: Path
    uv: Path | None

    # --- derived locations -------------------------------------------------
    @property
    def raw_dir(self) -> Path:
        return self.workspace / "raw"

    @property
    def blobs_dir(self) -> Path:
        return self.workspace / "blobs"

    @property
    def memory_db(self) -> Path:
        return self.workspace / "memory.db"

    @property
    def vault_db(self) -> Path:
        return self.workspace / "vault.db"

    @property
    def keys_dir(self) -> Path:
        return self.workspace / "keys"

    @property
    def clients_dir(self) -> Path:
        return self.workspace / "clients"

    @property
    def spool_dir(self) -> Path:
        return self.workspace / "spool"

    @property
    def views_dir(self) -> Path:
        return self.workspace / "views"

    @property
    def backups_dir(self) -> Path:
        return self.workspace / "backups"

    @property
    def logs_dir(self) -> Path:
        return self.workspace / "logs"

    @property
    def models_dir(self) -> Path:
        return self.module_dir / "models"

    def ensure_workspace(self) -> None:
        for d in (self.workspace, self.raw_dir, self.blobs_dir, self.keys_dir, self.clients_dir,
                  self.spool_dir, self.views_dir, self.backups_dir / "daily", self.logs_dir):
            d.mkdir(parents=True, exist_ok=True)


def module_dir_default() -> Path:
    return Path(__file__).resolve().parent.parent


def detect_fabric_root(module_dir: Path) -> Path | None:
    """Fabric root = two levels above the module dir if `core/` exists there."""
    cand = module_dir.resolve().parent.parent
    if (cand / "core").is_dir():
        return cand
    return None


def resolve(module_dir: Path | None = None, env: Mapping[str, str] | None = None,
            workspace_override: str | None = None) -> Paths:
    env = os.environ if env is None else env
    module_dir = (module_dir or module_dir_default()).resolve()
    fabric = detect_fabric_root(module_dir)
    if fabric is not None:
        mode = "fabric"
        workspace = fabric / "workspaces" / WORKSPACE_NAME
        uv = fabric / "core" / "toolchain" / "uv.exe"
    else:
        mode = "standalone"
        workspace = module_dir / "workspace"
        uv_env = env.get("MEMFAB_UV")
        uv = Path(uv_env) if uv_env else None
    ws = workspace_override or env.get("MEMFAB_WORKSPACE")
    if ws:
        workspace = Path(ws)
    return Paths(mode=mode, module_dir=module_dir, fabric_root=fabric, workspace=workspace, uv=uv)
