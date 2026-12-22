"""Which model endpoints this deployment may call.

By default only Unity AI Gateway endpoints are accepted: a three-part Unity Catalog
name (``catalog.schema.endpoint``) called through the AI Gateway Responses API, so
all model traffic is governed in Unity Catalog. A deployment can opt out with the
bundle variable ``require_unity_gateway: "false"`` to also allow plain model-serving
endpoint names (for workspaces without Unity AI Gateway).

The setup job (``setup/postdeploy.py``) writes the deploy-time switch to
``{VOLUME_ROOT}/config/deployment.json``; this module and the pipeline watcher read
it. A missing or unreadable file means the default: Gateway-only.
"""
from __future__ import annotations

import json
import time

from . import config, volume

DEPLOYMENT_PATH = f"{config.VOLUME_ROOT}/config/deployment.json"

# deployment.json changes only on redeploy; re-read at most every few minutes.
_CACHE_TTL_S = 300
_cache: tuple[float, dict] | None = None


class ModelPolicyError(ValueError):
    """The model endpoint isn't allowed by this deployment's policy."""


def is_unity_gateway_endpoint(name: str | None) -> bool:
    """True for a three-part Unity Catalog name: catalog.schema.endpoint."""
    parts = (name or "").strip().split(".")
    return len(parts) == 3 and all(p.strip() for p in parts)


def _deployment(force: bool = False) -> dict:
    global _cache
    now = time.monotonic()
    if not force and _cache is not None and now - _cache[0] < _CACHE_TTL_S:
        return _cache[1]
    data: dict = {}
    try:
        raw = volume.read_text(DEPLOYMENT_PATH)
        parsed = json.loads(raw) if raw else {}
        data = parsed if isinstance(parsed, dict) else {}
    except Exception:
        data = {}
    _cache = (now, data)
    return data


def _truthy(v) -> bool:
    if isinstance(v, bool):
        return v
    return str(v).strip().lower() not in ("false", "0", "no", "off")


def gateway_required(force: bool = False) -> bool:
    """Gateway-only unless deployment.json explicitly says otherwise."""
    v = _deployment(force).get("require_unity_gateway")
    return True if v is None else _truthy(v)


def deploy_default_endpoint() -> str:
    """The model endpoint set at deploy time (bundle variable), or ''."""
    return str(_deployment().get("translation_model_endpoint") or "").strip()


def check(name: str | None) -> str:
    """Return the stripped endpoint name if this deployment allows it; otherwise
    raise ModelPolicyError with a message the UI can show as-is."""
    n = (name or "").strip()
    if not n:
        raise ModelPolicyError("No model endpoint is configured. Set one in Settings.")
    if gateway_required() and not is_unity_gateway_endpoint(n):
        raise ModelPolicyError(
            f"'{n}' is not a Unity AI Gateway endpoint. This deployment only accepts "
            "Unity AI Gateway endpoints, named catalog.schema.endpoint. To also allow "
            "plain model-serving endpoints, redeploy with require_unity_gateway set to false."
        )
    return n
