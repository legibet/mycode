"""Config API: the effective config for a workspace, and the global config file.

``GET /config`` reports what a workspace runs with: available providers and
models, skills, and the compaction threshold. ``/settings`` reads and writes
``~/.mycode/config.json`` only. Project-level ``.mycode/config.json`` files are
not modified, and they continue to override the global file at runtime.
"""

from __future__ import annotations

import asyncio
import copy
import json
import os
import tempfile
from contextlib import suppress
from pathlib import Path
from typing import Annotated, Any

from fastapi import APIRouter, HTTPException, Query

from mycode.compact import DEFAULT_COMPACT_THRESHOLD
from mycode.providers import get_provider_adapter, list_env_discoverable_providers, list_supported_providers
from mycode_cli.config import (
    PERMISSION_LEVEL_OPTIONS,
    PERMISSION_MODE_OPTIONS,
    WEB_PROVIDER_ENV_VARS,
    ResolvedProvider,
    api_key_env_ref,
    get_settings,
    provider_models,
    resolve_mycode_home,
    resolve_provider,
    resolve_provider_choices,
    validate_global_config,
)
from mycode_cli.server.schemas import SettingsRequest
from mycode_cli.system_prompt import discover_slash_skills

router = APIRouter()


def _read_raw_config(path: Path) -> dict[str, Any]:
    if not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise HTTPException(status_code=500, detail=f"failed to parse {path}: {exc}") from exc
    if not isinstance(data, dict):
        raise HTTPException(status_code=500, detail=f"{path} must contain a JSON object")
    return data


def _present_config(raw: dict[str, Any]) -> dict[str, Any]:
    """Build the UI-facing view: deepcopy, mask literal secrets, normalise
    ``models`` to an ordered list of ids (keeping any per-model overrides
    alongside). ``mcp`` is left out: its ``env`` and ``headers`` hold secrets,
    and the UI does not edit it."""

    out = copy.deepcopy(raw)
    out.pop("mcp", None)
    providers = out.get("providers")
    if isinstance(providers, dict):
        for entry in providers.values():
            if not isinstance(entry, dict):
                continue
            _mask_api_key(entry)
            models = entry.get("models")
            if isinstance(models, dict):
                entry["models"] = list(models.keys())
                overrides = {k: v for k, v in models.items() if isinstance(v, dict) and v}
                if overrides:
                    entry["model_overrides"] = overrides

    web = out.get("web")
    if isinstance(web, dict):
        for provider in ("tavily", "exa"):
            entry = web.get(provider)
            if isinstance(entry, dict):
                _mask_api_key(entry)

    return out


def _mask_api_key(entry: dict[str, Any]) -> None:
    api_key = entry.get("api_key")
    if isinstance(api_key, str) and api_key.strip():
        if api_key_env_ref(api_key):
            entry["api_key_saved"] = False
        else:
            entry["api_key"] = None
            entry["api_key_saved"] = True
    else:
        entry["api_key"] = None
        entry["api_key_saved"] = False


def _env_presence(raw: dict[str, Any]) -> dict[str, bool]:
    """Booleans for the env vars the UI cares about: every built-in API-key var
    plus any ``${VAR}`` referenced by the saved config."""

    names: set[str] = set()
    for provider_id in list_env_discoverable_providers():
        names.update(get_provider_adapter(provider_id).env_api_key_names)
    names.update(WEB_PROVIDER_ENV_VARS.values())

    for entry in (raw.get("providers") or {}).values():
        if isinstance(entry, dict):
            api_key = entry.get("api_key")
            if isinstance(api_key, str):
                ref = api_key_env_ref(api_key)
                if ref:
                    names.add(ref)

    for entry in (raw.get("web") or {}).values():
        if isinstance(entry, dict):
            api_key = entry.get("api_key")
            if isinstance(api_key, str) and (ref := api_key_env_ref(api_key)):
                names.add(ref)

    return {name: bool((os.environ.get(name) or "").strip()) for name in sorted(names)}


def _build_response(path: Path) -> dict[str, Any]:
    raw = _read_raw_config(path)
    adapters = [get_provider_adapter(ptype) for ptype in list_supported_providers()]
    return {
        "path": str(path),
        "exists": path.is_file(),
        "config": _present_config(raw),
        "options": {
            "provider_types": [adapter.provider_id for adapter in adapters],
            "permission_levels": list(PERMISSION_LEVEL_OPTIONS),
            "permission_modes": list(PERMISSION_MODE_OPTIONS),
        },
        "env": _env_presence(raw),
        "provider_type_env_vars": {
            adapter.provider_id: list(adapter.env_api_key_names) for adapter in adapters if adapter.env_api_key_names
        },
        "provider_type_default_models": {
            adapter.provider_id: list(adapter.default_models) for adapter in adapters if adapter.default_models
        },
    }


def _atomic_write(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=path.name + ".", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(payload, fh, indent=2, ensure_ascii=False)
            fh.write("\n")
        os.replace(tmp_name, path)
    except Exception:
        with suppress(OSError):
            os.unlink(tmp_name)
        raise


@router.get("/settings")
def get_settings_endpoint() -> dict[str, Any]:
    return _build_response(resolve_mycode_home() / "config.json")


@router.put("/settings")
def put_settings_endpoint(payload: SettingsRequest) -> dict[str, Any]:
    path = resolve_mycode_home() / "config.json"
    existing = _read_raw_config(path)
    incoming = copy.deepcopy(payload.config or {})

    # Three-state api_key merge: when the UI sends null / omits it, we copy the
    # existing literal forward so secrets survive a save without round-tripping.
    existing_providers = existing.get("providers") or {}
    incoming_providers = incoming.get("providers")
    if isinstance(incoming_providers, dict):
        for name, entry in incoming_providers.items():
            if not isinstance(entry, dict) or entry.get("api_key") is not None:
                continue
            prior = existing_providers.get(name) if isinstance(existing_providers, dict) else None
            if isinstance(prior, dict) and "api_key" in prior:
                entry["api_key"] = prior["api_key"]
            else:
                entry.pop("api_key", None)

    existing_web = existing.get("web") or {}
    incoming_web = incoming.get("web") or {}
    for provider in ("tavily", "exa"):
        entry = incoming_web.get(provider) if isinstance(incoming_web, dict) else None
        if not isinstance(entry, dict) or entry.get("api_key") is not None:
            continue
        prior = existing_web.get(provider) if isinstance(existing_web, dict) else None
        if isinstance(prior, dict) and "api_key" in prior:
            entry["api_key"] = prior["api_key"]
        else:
            entry.pop("api_key", None)

    # The UI never sees ``mcp``, so the file's own stays.
    incoming.pop("mcp", None)
    if "mcp" in existing:
        incoming["mcp"] = existing["mcp"]

    try:
        cleaned = validate_global_config(incoming)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    _atomic_write(path, cleaned)
    return _build_response(path)


@router.get("/config")
async def get_config(cwd: Annotated[str | None, Query()] = None) -> dict[str, Any]:
    settings = await asyncio.to_thread(get_settings, cwd)
    skills = await asyncio.to_thread(discover_slash_skills, settings.cwd)
    resolved: ResolvedProvider | None = None
    setup_error: dict[str, str] | None = None
    try:
        resolved = resolve_provider(settings)
    except ValueError as exc:
        setup_error = {"message": str(exc)}

    providers_info: dict[str, Any] = {}
    for provider in resolve_provider_choices(settings):
        models = [
            resolve_provider(settings, provider_name=provider.provider_name, model=model)
            for model in provider_models(settings, provider)
        ]
        providers_info[provider.provider_name] = {
            "name": provider.provider_name,
            "models": [model.model for model in models],
            "reasoning_efforts": {model.model: list(model.reasoning_efforts) for model in models},
            "image_input_models": [model.model for model in models if model.metadata.supports_image_input],
            "pdf_input_models": [model.model for model in models if model.metadata.supports_pdf_input],
        }

    default_payload = (
        {"provider": resolved.provider_name, "model": resolved.model}
        if resolved is not None
        else {"provider": "", "model": ""}
    )

    return {
        "providers": providers_info,
        "default": default_payload,
        "cwd": settings.cwd,
        "cwd_exists": os.path.isdir(settings.cwd),
        "project": settings.project,
        "config_paths": settings.config_paths,
        # Effective for this cwd; 0 disables automatic compaction.
        "compact_threshold": (
            settings.compact_threshold if settings.compact_threshold is not None else DEFAULT_COMPACT_THRESHOLD
        ),
        "skills": [{"name": skill.name, "description": skill.description} for skill in skills],
        "setup_error": setup_error,
    }
