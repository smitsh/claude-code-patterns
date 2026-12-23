"""One deployment for each customer: its own database, storage, keys and network. Nothing is shared but the code.

Rows of two customers are never in one table, so no forgotten filter can mix them up, and a customer's data can be
deleted for good by dropping its database, its storage and its key.
"""

from __future__ import annotations

import os
import re
import secrets
from pathlib import Path

import yaml
from cryptography.fernet import Fernet

from core.store import Refused

ROOT = Path(__file__).parent.parent


def create(name: str, root: Path, domain: str, gateway_port: int, console_port: int) -> Path:
    """Write everything a new customer's deployment needs. The keys are made here and shown to nobody."""
    if not re.fullmatch(r"[a-z][a-z0-9-]{1,30}", name):
        raise Refused("use 2 to 31 lower-case letters, digits and dashes, starting with a letter")
    folder = Path(root) / name
    if folder.exists():
        raise Refused(f"{folder} already exists; keys are never overwritten")
    for other in Path(root).glob("*/compose.yaml"):
        ports = {
            p.split(":")[-2] for s in yaml.safe_load(other.read_text())["services"].values() for p in s.get("ports", [])
        }
        if {str(gateway_port), str(console_port)} & ports:
            raise Refused(f"{other.parent.name} already uses one of these ports")
    folder.mkdir(parents=True, mode=0o700)
    password = secrets.token_urlsafe(24)
    env = {"DATABASE_URL": f"postgresql+psycopg://agents:{password}@db/agents", "POSTGRES_PASSWORD": password,
           "POSTGRES_USER": "agents", "POSTGRES_DB": "agents", "BLOBS": "/data/blobs", "DATA_KEY": Fernet.generate_key().decode(),
           "GATEWAY_TOKEN": secrets.token_urlsafe(32), "DOMAIN": domain, "CATALOG": "/customer/catalog.yaml",
           "CONSOLE_USERS": "/customer/users.yaml", "OPS_POLICY": "/customer/ops.yaml", "NEOCLOUDS": "/customer/neoclouds.yaml",
           "ROLLOUT_POLICY": "/customer/rollout.yaml"}  # fmt: skip
    with os.fdopen(os.open(folder / "secrets.env", os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w") as f:
        f.writelines(f"{k}={v}\n" for k, v in env.items())
    for source, target in ((ROOT / "configs" / domain / "catalog.yaml", "catalog.yaml"), (ROOT / "policies" / "ops.yaml", "ops.yaml"),
                           (ROOT / "policies" / "neoclouds.yaml", "neoclouds.yaml"),
                           (ROOT / "policies" / "rollout.yaml", "rollout.yaml")):  # fmt: skip
        (folder / target).write_text(source.read_text())
    (folder / "users.yaml").write_text("[]  # add people with: agenteval user NAME ROLE\n")

    def app(command: str, port: str | None = None) -> dict:
        s = {"build": str(ROOT), "command": command, "env_file": "secrets.env", "restart": "unless-stopped", "read_only": True,
             "tmpfs": ["/tmp"], "cap_drop": ["ALL"], "security_opt": ["no-new-privileges:true"],
             "volumes": ["blobs:/data", ".:/customer:ro"], "depends_on": {"db": {"condition": "service_healthy"}},
             "networks": ["inside", "outside"]}  # fmt: skip
        return s | ({"ports": [f"127.0.0.1:{port}"]} if port else {})

    compose = {
        "name": f"agents-{name}",  # its own project, so its networks and volumes are its own too
        "services": {
            "db": {"image": "postgres:16", "env_file": "secrets.env", "volumes": ["db:/var/lib/postgresql/data"],
                   "networks": ["inside"], "restart": "unless-stopped",
                   "healthcheck": {"test": ["CMD-SHELL", "pg_isready -U agents"], "interval": "5s", "retries": 20}},
            "gateway": app("serve gateway --host 0.0.0.0 --port 8000", f"{gateway_port}:8000"),
            "console": app("serve console --host 0.0.0.0 --port 8100", f"{console_port}:8100"),
            "worker": app("worker"),
        },
        "networks": {"inside": {"internal": True}, "outside": {}},
        "volumes": {"db": {}, "blobs": {}},
    }  # fmt: skip
    (folder / "compose.yaml").write_text(yaml.safe_dump(compose, sort_keys=False))
    return folder
