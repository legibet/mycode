"""Configuration document validation, settings loading, and provider resolution."""

from __future__ import annotations

import json
import os
import re
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any, Literal, cast, get_args

from mycode.models import ModelMetadata, resolve_model_metadata
from mycode.providers import (
    OpenAIChatAdapter,
    get_provider_adapter,
    is_supported_provider,
    list_env_discoverable_providers,
    list_supported_providers,
)

_DEFAULT_MYCODE_HOME = "~/.mycode"
_API_KEY_ENV_REF_RE = re.compile(r"^\$\{([A-Za-z_][A-Za-z0-9_]*)\}$")
# MCP tools are named ``mcp__<server>__<tool>``, so a server name has no ``__``.
_MCP_SERVER_NAME_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]*")

# "auto" means "do not send an explicit effort to the provider"; after
# normalization it is represented as None.
REASONING_EFFORT_OPTIONS = ("auto", "none", "minimal", "low", "medium", "high", "xhigh", "max")
MODEL_OVERRIDE_KEYS = (
    "context_window",
    "max_output_tokens",
    "reasoning_efforts",
    "supports_image_input",
    "supports_pdf_input",
)
_EFFORT_AUTO_ALIASES = frozenset({"", "auto", "default"})
_EFFORT_OFF_ALIASES = frozenset({"off", "disabled"})

PermissionLevel = Literal["readonly", "safe", "standard", "yolo"]
PermissionMode = Literal["ask", "deny"]
WebFetchProvider = Literal["local", "tavily", "exa"]
WebSearchProvider = Literal["off", "tavily", "exa"]
PERMISSION_LEVEL_OPTIONS: tuple[PermissionLevel, ...] = get_args(PermissionLevel)
PERMISSION_MODE_OPTIONS: tuple[PermissionMode, ...] = get_args(PermissionMode)

WEB_PROVIDER_ENV_VARS = {
    "tavily": "TAVILY_API_KEY",
    "exa": "EXA_API_KEY",
}


@dataclass(frozen=True)
class ModelConfig:
    context_window: int | None = None
    max_output_tokens: int | None = None
    reasoning_efforts: tuple[str, ...] | None = None
    supports_image_input: bool | None = None
    supports_pdf_input: bool | None = None


@dataclass(frozen=True)
class ProviderConfig:
    name: str
    type: str  # internal provider adapter id: anthropic | moonshotai | minimax | …
    models: dict[str, ModelConfig]
    api_key: str | None = None
    api_key_env_var: str | None = None
    base_url: str | None = None
    # Opt-in for generic openai_chat endpoints that accept the standard
    # top-level reasoning_effort param. Ignored for other provider types.
    supports_reasoning_effort: bool = False
    # Opt-in for generic openai_chat endpoints that only implement the legacy
    # max_tokens field. Ignored for other provider types.
    legacy_max_tokens: bool = False


@dataclass(frozen=True)
class PermissionConfig:
    level: PermissionLevel = "safe"
    mode: PermissionMode = "ask"


@dataclass(frozen=True)
class WebProviderConfig:
    api_key: str | None = None
    api_key_env_var: str | None = None


@dataclass(frozen=True)
class WebConfig:
    fetch: WebFetchProvider = "local"
    search: WebSearchProvider = "off"
    tavily: WebProviderConfig = field(default_factory=WebProviderConfig)
    exa: WebProviderConfig = field(default_factory=WebProviderConfig)


@dataclass(frozen=True)
class SubagentConfig:
    # Model references the agent tool lets the model choose from.
    models: tuple[str, ...] = ()


@dataclass(frozen=True)
class McpServerConfig:
    """One MCP server: a local command speaking stdio, or the URL of a Streamable HTTP endpoint."""

    command: str | None = None
    args: tuple[str, ...] = ()
    # Values may be ``${NAME}`` references, read from the environment at connect time.
    env: dict[str, str] = field(default_factory=dict)
    url: str | None = None
    headers: dict[str, str] = field(default_factory=dict)
    # The permission level a call of any of the server's tools needs.
    permission: PermissionLevel = "yolo"
    # One line telling the model what the server is for; the server's own title when unset.
    description: str | None = None
    # Seconds one tool call may take.
    timeout: int = 300
    # The model calls the server's tools itself, not from code. ``Settings.full_codemode`` overrides it.
    direct: bool = False


@dataclass(frozen=True)
class McpConfig:
    servers: dict[str, McpServerConfig] = field(default_factory=dict)


@dataclass(frozen=True)
class Settings:
    providers: dict[str, ProviderConfig]
    cwd: str
    project: str
    compact_threshold: float | None = None
    permission: PermissionConfig = field(default_factory=PermissionConfig)
    web: WebConfig = field(default_factory=WebConfig)
    subagent: SubagentConfig = field(default_factory=SubagentConfig)
    # The model calls every tool but agent from the code it gives the python tool. When off, it calls
    # only the tools of MCP servers that are not ``direct`` from code.
    full_codemode: bool = False
    mcp: McpConfig = field(default_factory=McpConfig)
    config_paths: list[str] = field(default_factory=list)


@dataclass(frozen=True)
class ResolvedProvider:
    """A provider endpoint and model ready for Agent construction."""

    provider_name: str
    provider: str
    model: str
    api_key: str | None
    api_base: str | None
    # Catalog metadata with the model's config overrides applied.
    metadata: ModelMetadata
    # Efforts this endpoint accepts for the model; empty when effort is not configurable.
    reasoning_efforts: tuple[str, ...] = ()
    legacy_max_tokens: bool = False
    reasoning_effort: str | None = None

    def with_reasoning_effort(self, value: str | None) -> ResolvedProvider:
        """Return a copy that requests ``value``; ``None`` or ``auto`` leaves effort to the provider.

        Raises ``ValueError`` for an unknown effort or one the model does not accept.
        """

        effort = normalize_reasoning_effort(value)
        if effort is not None and effort not in self.reasoning_efforts:
            if not self.reasoning_efforts:
                raise ValueError(f"model {self.model!r} does not support reasoning effort")
            supported = ", ".join(self.reasoning_efforts)
            raise ValueError(
                f"reasoning effort {effort!r} is not supported by model {self.model!r}; supported efforts: {supported}"
            )
        return replace(self, reasoning_effort=effort)

    def with_effort_at_least(self, value: str | None) -> ResolvedProvider:
        """Return a copy that requests the lowest accepted effort at or above ``value``, else the highest one.

        ``None``, or a model that accepts no effort, leaves effort to the provider.
        """

        if value is None or not self.reasoning_efforts:
            return replace(self, reasoning_effort=None)
        rank = REASONING_EFFORT_OPTIONS.index
        accepted = sorted(self.reasoning_efforts, key=rank)
        effort = next((effort for effort in accepted if rank(effort) >= rank(value)), accepted[-1])
        return replace(self, reasoning_effort=effort)


def resolve_mycode_home() -> Path:
    """Resolve the mycode home directory (``$MYCODE_HOME`` or ``~/.mycode``)."""

    raw = os.environ.get("MYCODE_HOME", _DEFAULT_MYCODE_HOME)
    return Path(raw).expanduser().resolve(strict=False)


def resolve_sessions_dir() -> Path:
    """Resolve the directory used for persisted sessions."""

    return resolve_mycode_home() / "sessions"


def resolve_cwd(path: str | Path) -> str:
    """Normalize a workspace directory: absolute, with ``~`` and symlinks resolved.

    Settings, the session catalog, and tool context all use this form, so the
    TUI and the web server agree on which sessions belong to a workspace.
    """

    return str(Path(path).expanduser().resolve(strict=False))


def resolve_project(cwd: str) -> Path:
    """Return the nearest Git project root, or cwd when no .git is found."""

    cwd_path = Path(cwd).expanduser().resolve(strict=False)
    for path in (cwd_path, *cwd_path.parents):
        if (path / ".git").exists():
            return path
    return cwd_path


def project_dirs(cwd: str, project: str | Path | None = None) -> list[Path]:
    """Return directories from project to cwd, inclusive."""

    cwd_path = Path(cwd).expanduser().resolve(strict=False)
    if project is None:
        project_path = resolve_project(cwd)
    else:
        project_path = Path(project).expanduser().resolve(strict=False)

    ancestors = [cwd_path, *cwd_path.parents]
    if project_path in ancestors:
        ancestors = ancestors[: ancestors.index(project_path) + 1]
    return list(reversed(ancestors))


def _candidate_config_paths(cwd: str, project: str | Path) -> list[Path]:
    """Return config files in override order: global, then project to cwd."""

    paths = [resolve_mycode_home() / "config.json"]
    paths.extend(path / ".mycode" / "config.json" for path in project_dirs(cwd, project))
    return paths


def api_key_env_ref(value: str) -> str | None:
    """Return the env var name when ``value`` is a ``${NAME}`` reference, else ``None``."""

    match = _API_KEY_ENV_REF_RE.fullmatch(value.strip())
    return match.group(1) if match else None


def resolve_env_refs(values: dict[str, str], label: str) -> dict[str, str]:
    """Return ``values`` with each ``${NAME}`` value read from the environment.

    Raises ``ValueError`` naming ``label`` and the key when a referenced variable is unset.
    """

    resolved: dict[str, str] = {}
    for key, value in values.items():
        if env_name := api_key_env_ref(value):
            value = (os.environ.get(env_name) or "").strip()
            if not value:
                raise ValueError(f"missing env var {env_name!r} referenced by {label}.{key}")
        resolved[key] = value
    return resolved


def mcp_module_name(server: str) -> str:
    """The Python module an MCP server's tools form in code mode: ``mcp_<server>`` with ``-`` as ``_``."""

    return "mcp_" + server.replace("-", "_")


def normalize_reasoning_effort(value: Any) -> str | None:
    """Normalize a reasoning effort setting."""

    if value is None:
        return None
    if not isinstance(value, str):
        raise ValueError(f"reasoning_effort must be a string, got {type(value).__name__}")

    effort = value.strip().lower()
    if effort in _EFFORT_AUTO_ALIASES:
        return None
    if effort in _EFFORT_OFF_ALIASES:
        return "none"
    if effort in REASONING_EFFORT_OPTIONS:
        return effort
    supported = ", ".join(REASONING_EFFORT_OPTIONS)
    raise ValueError(f"unsupported reasoning_effort {value!r}; supported: {supported}")


def normalize_reasoning_efforts(value: Any) -> tuple[str, ...] | None:
    """Normalize a model's advertised effort values."""

    if value is None:
        return None
    if not isinstance(value, list):
        raise ValueError("reasoning_efforts must be a list")

    efforts: list[str] = []
    for raw_effort in value:
        effort = normalize_reasoning_effort(raw_effort)
        if effort is None:
            raise ValueError("reasoning_efforts cannot include auto or default")
        efforts.append(effort)
    return tuple(dict.fromkeys(efforts))


def normalize_permission_level(value: Any) -> PermissionLevel:
    if not isinstance(value, str):
        raise ValueError(f"permission level must be a string, got {type(value).__name__}")
    level = value.strip().lower()
    if level in PERMISSION_LEVEL_OPTIONS:
        return level
    supported = ", ".join(PERMISSION_LEVEL_OPTIONS)
    raise ValueError(f"unsupported permission level {value!r}; supported: {supported}")


def normalize_permission_mode(value: Any) -> PermissionMode:
    if not isinstance(value, str):
        raise ValueError(f"permission mode must be a string, got {type(value).__name__}")
    mode = value.strip().lower()
    if mode in PERMISSION_MODE_OPTIONS:
        return mode
    supported = ", ".join(PERMISSION_MODE_OPTIONS)
    raise ValueError(f"unsupported permission mode {value!r}; supported: {supported}")


def parse_permission(value: Any, current: PermissionConfig | None = None) -> PermissionConfig:
    base = current or PermissionConfig()
    if value is None:
        return base
    if isinstance(value, str):
        return PermissionConfig(level=normalize_permission_level(value), mode=base.mode)
    if isinstance(value, dict):
        level = normalize_permission_level(value.get("level")) if "level" in value else base.level
        mode = normalize_permission_mode(value.get("mode")) if "mode" in value else base.mode
        return PermissionConfig(level=level, mode=mode)
    raise ValueError(f"permission must be a string or object, got {type(value).__name__}")


def validate_global_config(data: Any) -> dict[str, Any]:
    """Validate and clean a global config document before writing it to disk."""

    out = _clean_config_layer(data)
    providers = cast(dict[str, dict[str, Any]], out.get("providers", {}))
    for name, provider in providers.items():
        if "type" not in provider and not is_supported_provider(name):
            raise ValueError(f"provider {name!r} must set 'type'")
    return out


def _clean_config_layer(data: Any) -> dict[str, Any]:
    """Validate and clean one possibly partial config document."""

    if data is None:
        return {}
    if not isinstance(data, dict):
        raise ValueError("config must be an object")

    out: dict[str, Any] = {}

    # ``false`` disables automatic compaction and is kept as written.
    compact_threshold = data.get("compact_threshold")
    if compact_threshold is False:
        out["compact_threshold"] = False
    elif compact_threshold is not None:
        is_number = isinstance(compact_threshold, int | float) and not isinstance(compact_threshold, bool)
        if not is_number or not 0 <= compact_threshold <= 1:
            raise ValueError("compact_threshold must be a number in [0, 1] or false")
        out["compact_threshold"] = float(compact_threshold)

    if data.get("permission") is not None:
        out["permission"] = _validate_permission_config(data["permission"])

    if data.get("web") is not None:
        web = _validate_web_config(data["web"])
        if web:
            out["web"] = web

    if data.get("subagent") is not None:
        out["subagent"] = _validate_subagent_config(data["subagent"])

    full_codemode = data.get("full_codemode")
    if full_codemode is not None:
        if not isinstance(full_codemode, bool):
            raise ValueError("full_codemode must be a boolean")
        out["full_codemode"] = full_codemode

    if data.get("mcp") is not None:
        out["mcp"] = _validate_mcp_config(data["mcp"])

    raw_providers = data.get("providers")
    if raw_providers is not None:
        if not isinstance(raw_providers, dict):
            raise ValueError("providers must be an object")
        providers: dict[str, dict[str, Any]] = {}
        for name, raw in raw_providers.items():
            if not isinstance(name, str) or not name.strip():
                raise ValueError("provider name must be a non-empty string")
            provider_name = name.strip()
            if "/" in provider_name:
                # `provider/model` model references split at the first slash.
                raise ValueError(f"provider name {provider_name!r} must not contain '/'")
            providers[provider_name] = _validate_provider_config(provider_name, raw)
        if providers:
            out["providers"] = providers

    return out


def _optional_config_string(raw: dict[str, Any], key: str, label: str) -> str | None:
    if key not in raw:
        return None
    value = raw[key]
    if value is None or value == "":
        return None
    if not isinstance(value, str):
        raise ValueError(f"{label} must be a string")
    return value.strip() or None


def _validate_permission_config(raw: Any) -> PermissionLevel | dict[str, Any]:
    if isinstance(raw, str):
        return normalize_permission_level(raw)
    if not isinstance(raw, dict):
        raise ValueError("permission must be a string or object")

    out: dict[str, Any] = {}
    if "level" in raw:
        out["level"] = normalize_permission_level(raw.get("level"))
    if "mode" in raw:
        out["mode"] = normalize_permission_mode(raw.get("mode"))
    return out


def _validate_web_config(raw: Any) -> dict[str, Any]:
    if not isinstance(raw, dict):
        raise ValueError("web must be an object")

    out: dict[str, Any] = {}
    options = {"fetch": get_args(WebFetchProvider), "search": get_args(WebSearchProvider)}
    for key, supported in options.items():
        if key not in raw:
            continue
        value = raw[key]
        if value not in supported:
            raise ValueError(f"web.{key} must be one of: {', '.join(supported)}")
        out[key] = value

    for provider in ("tavily", "exa"):
        if provider not in raw:
            continue
        entry = raw[provider]
        if not isinstance(entry, dict):
            raise ValueError(f"web.{provider} must be an object")
        api_key = _optional_config_string(entry, "api_key", f"web.{provider}.api_key")
        if api_key:
            out[provider] = {"api_key": api_key}

    return out


def _validate_subagent_config(raw: Any) -> dict[str, Any]:
    if not isinstance(raw, dict):
        raise ValueError("subagent must be an object")

    out: dict[str, Any] = {}
    if "models" in raw:
        models = raw["models"]
        if not isinstance(models, list) or not all(isinstance(model, str) and model.strip() for model in models):
            raise ValueError("subagent.models must be a list of model references")
        out["models"] = list(dict.fromkeys(model.strip() for model in models))
    return out


def _validate_mcp_config(raw: Any) -> dict[str, Any]:
    if not isinstance(raw, dict):
        raise ValueError("mcp must be an object")
    servers = raw.get("servers", {})
    if not isinstance(servers, dict):
        raise ValueError("mcp.servers must be an object")

    out: dict[str, dict[str, Any]] = {}
    for name, entry in servers.items():
        if not isinstance(name, str) or not _MCP_SERVER_NAME_RE.fullmatch(name) or "__" in name:
            raise ValueError(
                f"mcp server name {name!r} must start with a letter or digit, "
                + "contain only letters, digits, '_' and '-', and not contain '__'"
            )
        out[name] = _validate_mcp_server_config(f"mcp.servers.{name}", entry)
    _check_mcp_module_names(out)
    return {"servers": out}


def _validate_mcp_server_config(label: str, raw: Any) -> dict[str, Any]:
    if not isinstance(raw, dict):
        raise ValueError(f"{label} must be an object")

    out: dict[str, Any] = {}
    command = _optional_config_string(raw, "command", f"{label}.command")
    url = _optional_config_string(raw, "url", f"{label}.url")
    if (command is None) == (url is None):
        raise ValueError(f"{label} must set exactly one of 'command' and 'url'")

    if command is not None:
        out["command"] = command
        if "headers" in raw:
            raise ValueError(f"{label}.headers needs 'url'")
        args = raw.get("args", [])
        if not isinstance(args, list) or not all(isinstance(arg, str) for arg in args):
            raise ValueError(f"{label}.args must be a list of strings")
        if args:
            out["args"] = args
        if env := _validate_string_map(raw.get("env", {}), f"{label}.env"):
            out["env"] = env
    elif url is not None:
        if not url.startswith(("http://", "https://")):
            raise ValueError(f"{label}.url must start with http:// or https://")
        out["url"] = url
        if "args" in raw or "env" in raw:
            raise ValueError(f"{label}: 'args' and 'env' need 'command'")
        if headers := _validate_string_map(raw.get("headers", {}), f"{label}.headers"):
            out["headers"] = headers

    if "permission" in raw:
        out["permission"] = normalize_permission_level(raw["permission"])
    if description := _optional_config_string(raw, "description", f"{label}.description"):
        out["description"] = description
    if "timeout" in raw:
        timeout = raw["timeout"]
        if type(timeout) is not int or timeout <= 0:
            raise ValueError(f"{label}.timeout must be a positive integer")
        out["timeout"] = timeout
    if "direct" in raw:
        if not isinstance(raw["direct"], bool):
            raise ValueError(f"{label}.direct must be a boolean")
        out["direct"] = raw["direct"]
    return out


def _validate_string_map(raw: Any, label: str) -> dict[str, str]:
    if not isinstance(raw, dict) or not all(isinstance(value, str) for value in raw.values()):
        raise ValueError(f"{label} must be an object of strings")
    return raw


def _check_mcp_module_names(servers: dict[str, Any]) -> None:
    """Reject servers whose code-mode modules would share a name, such as ``a-b`` and ``a_b``."""

    seen: dict[str, str] = {}
    for name in servers:
        module = mcp_module_name(name)
        if module in seen:
            raise ValueError(f"mcp servers {seen[module]!r} and {name!r} both become Python module {module!r}")
        seen[module] = name


def _validate_provider_config(name: str, raw: Any) -> dict[str, Any]:
    if not isinstance(raw, dict):
        raise ValueError(f"provider {name!r} must be an object")

    out: dict[str, Any] = {}
    raw_type = raw.get("type")
    if raw_type not in (None, "") and not isinstance(raw_type, str):
        raise ValueError(f"provider {name!r}: type must be a string")
    if isinstance(raw_type, str) and raw_type and not is_supported_provider(raw_type):
        supported = ", ".join(list_supported_providers())
        raise ValueError(f"provider {name!r}: unsupported type {raw_type!r}; supported: {supported}")
    if isinstance(raw_type, str) and raw_type:
        out["type"] = raw_type

    for key in ("api_key", "base_url"):
        value = _optional_config_string(raw, key, f"provider {name!r}: {key}")
        if value:
            out[key] = value

    supports_effort = raw.get("supports_reasoning_effort")
    if supports_effort is not None:
        if not isinstance(supports_effort, bool):
            raise ValueError(f"provider {name!r}: supports_reasoning_effort must be a boolean")
        out["supports_reasoning_effort"] = supports_effort

    legacy_max_tokens = raw.get("legacy_max_tokens")
    if legacy_max_tokens is not None:
        if not isinstance(legacy_max_tokens, bool):
            raise ValueError(f"provider {name!r}: legacy_max_tokens must be a boolean")
        out["legacy_max_tokens"] = legacy_max_tokens

    raw_models = raw.get("models")
    if raw_models is not None:
        models = _validate_model_config_entries(name, raw_models)
        if models:
            out["models"] = models

    return out


def _validate_model_config_entries(name: str, raw: Any) -> dict[str, dict[str, Any]]:
    # The settings UI sends a model list, while stored config uses a model map.
    if isinstance(raw, list):
        items: list[tuple[Any, Any]] = [(model, None) for model in raw]
    elif isinstance(raw, dict):
        items = list(raw.items())
    else:
        raise ValueError(f"provider {name!r}: models must be a list or object")

    out: dict[str, dict[str, Any]] = {}
    for model_id, overrides in items:
        if not isinstance(model_id, str) or not model_id.strip():
            raise ValueError(f"provider {name!r}: model id must be a non-empty string")
        key = model_id.strip()
        if overrides is None:
            out[key] = {}
        elif isinstance(overrides, dict):
            model_config = {
                k: v
                for k, v in overrides.items()
                if isinstance(k, str) and k in MODEL_OVERRIDE_KEYS and k != "reasoning_efforts" and v is not None
            }
            for field in ("context_window", "max_output_tokens"):
                if field in model_config and type(model_config[field]) is not int:
                    raise ValueError(f"provider {name!r}: model {key!r}: {field} must be an integer")
            for field in ("supports_image_input", "supports_pdf_input"):
                if field in model_config and type(model_config[field]) is not bool:
                    raise ValueError(f"provider {name!r}: model {key!r}: {field} must be a boolean")
            if overrides.get("reasoning_efforts") is not None:
                model_config["reasoning_efforts"] = (
                    normalize_reasoning_efforts(overrides.get("reasoning_efforts")) or ()
                )
            out[key] = model_config
        else:
            raise ValueError(f"provider {name!r}: model {key!r} config must be an object")
    return out


def get_settings(cwd: str | None = None) -> Settings:
    """Load settings from global and project config files."""

    resolved_cwd = resolve_cwd(cwd or os.getcwd())
    resolved_project = str(resolve_project(resolved_cwd))

    raw_providers: dict[str, dict[str, Any]] = {}
    compact_threshold: float | None = None
    permission = PermissionConfig()
    raw_web: dict[str, Any] = {}
    subagent = SubagentConfig()
    full_codemode = False
    raw_mcp_servers: dict[str, dict[str, Any]] = {}
    config_paths: list[str] = []

    for path in _candidate_config_paths(resolved_cwd, resolved_project):
        data = _load_config(path)
        if data is None:
            continue

        resolved_path = str(path.resolve(strict=False))
        if resolved_path not in config_paths:
            config_paths.append(resolved_path)

        # Layers are cleaned by ``_load_config``; a later layer overrides the keys it sets.
        for name, raw in data.get("providers", {}).items():
            merged = raw_providers.setdefault(name, {})
            merged |= raw
            if "api_key" in raw:
                merged["api_key"], merged["api_key_env_var"] = _split_api_key(raw["api_key"])

        if "compact_threshold" in data:
            compact_threshold = float(data["compact_threshold"])

        if "permission" in data:
            permission = parse_permission(data["permission"], permission)

        if "web" in data:
            web = data["web"]
            raw_web |= {key: web[key] for key in ("fetch", "search") if key in web}
            for provider in WEB_PROVIDER_ENV_VARS:
                if provider in web:
                    api_key, api_key_env_var = _split_api_key(web[provider]["api_key"])
                    raw_web[provider] = WebProviderConfig(api_key=api_key, api_key_env_var=api_key_env_var)

        if "models" in data.get("subagent", {}):
            subagent = SubagentConfig(models=tuple(data["subagent"]["models"]))

        if "full_codemode" in data:
            full_codemode = data["full_codemode"]

        # A later layer replaces a server of the same name as a whole.
        raw_mcp_servers |= data.get("mcp", {}).get("servers", {})

    _check_mcp_module_names(raw_mcp_servers)
    mcp_servers = {
        name: replace(McpServerConfig(**raw), args=tuple(raw.get("args", ()))) for name, raw in raw_mcp_servers.items()
    }

    return Settings(
        providers=_build_providers(raw_providers),
        compact_threshold=compact_threshold,
        permission=permission,
        web=WebConfig(**raw_web),
        subagent=subagent,
        full_codemode=full_codemode,
        mcp=McpConfig(servers=mcp_servers),
        cwd=resolved_cwd,
        project=resolved_project,
        config_paths=config_paths,
    )


def _load_config(path: Path) -> dict[str, Any] | None:
    """Load and validate one config layer."""

    if not path.is_file():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        raise ValueError(f"invalid config {path}: {exc}") from exc
    if not isinstance(data, dict):
        raise ValueError(f"invalid config {path}: config must be an object")

    try:
        cleaned = _clean_config_layer(data)
    except ValueError as exc:
        raise ValueError(f"invalid config {path}: {exc}") from exc
    return cleaned


def _split_api_key(value: str) -> tuple[str | None, str | None]:
    """Split a cleaned config ``api_key`` into ``(literal key, env var name)``; one of them is set."""

    env_name = api_key_env_ref(value)
    return (None, env_name) if env_name else (value, None)


def _build_providers(raw_providers: dict[str, dict[str, Any]]) -> dict[str, ProviderConfig]:
    """Build runtime provider configs after layered config files are merged."""

    providers: dict[str, ProviderConfig] = {}

    for name, raw in raw_providers.items():
        if "type" in raw:
            provider_type = raw["type"]
        elif is_supported_provider(name):
            # Built-in providers can be overridden by name without repeating type.
            provider_type = name
        else:
            raise ValueError(f"provider {name!r} must set 'type'")

        models = {model: ModelConfig(**config) for model, config in raw.get("models", {}).items()}
        if not models:
            models = {model: ModelConfig() for model in get_provider_adapter(provider_type).default_models}
        providers[name] = ProviderConfig(
            name=name,
            type=provider_type,
            models=models,
            api_key=raw.get("api_key"),
            api_key_env_var=raw.get("api_key_env_var"),
            base_url=raw.get("base_url"),
            supports_reasoning_effort=raw.get("supports_reasoning_effort", False),
            legacy_max_tokens=raw.get("legacy_max_tokens", False),
        )

    return providers


def resolve_web_api_key(web: WebConfig, provider: Literal["tavily", "exa"]) -> str | None:
    """Resolve a web provider key without requiring one to exist."""

    config = getattr(web, provider)
    if config.api_key:
        return config.api_key
    if config.api_key_env_var:
        value = (os.environ.get(config.api_key_env_var) or "").strip()
        if value:
            return value
        raise ValueError(f"missing API key env var {config.api_key_env_var!r} referenced by web.{provider}")
    return (os.environ.get(WEB_PROVIDER_ENV_VARS[provider]) or "").strip() or None


def provider_is_available(provider: ProviderConfig) -> bool:
    """Return whether a configured provider can authenticate right now."""

    if provider.api_key_env_var:
        return bool((os.environ.get(provider.api_key_env_var) or "").strip())
    if provider.api_key:
        return True
    return get_provider_adapter(provider.type).can_authenticate_from_env()


def resolve_provider(
    settings: Settings,
    *,
    provider_name: str | None = None,
    model: str | None = None,
) -> ResolvedProvider:
    """Resolve a provider and model to a runnable endpoint, without a reasoning effort.

    Without a provider name, the first available provider is used; without a
    model, the provider's first configured or default model.
    """

    selected_name = (provider_name or "").strip()
    if not selected_name:
        refs = _available_provider_references(settings)
        if not refs:
            env_names = list(
                dict.fromkeys(
                    env_name
                    for provider_id in list_env_discoverable_providers()
                    for env_name in get_provider_adapter(provider_id).env_api_key_names
                )
            )
            checked = ", ".join(env_names) or "<api key env>"
            raise ValueError(
                "no available providers found; set one of the supported API key env vars "
                + f"({checked}) or configure a provider in ~/.mycode/config.json or a project .mycode/config.json"
            )
        selected_name = refs[0]

    return _resolve_provider_runtime(settings, selected_name=selected_name, model=model)


def resolve_provider_choices(settings: Settings) -> list[ResolvedProvider]:
    """Return currently selectable providers in stable selection order."""

    choices: list[ResolvedProvider] = []
    for selected_name in _available_provider_references(settings):
        try:
            choices.append(_resolve_provider_runtime(settings, selected_name=selected_name))
        except ValueError:
            continue
    return choices


def provider_models(settings: Settings, provider: ResolvedProvider) -> list[str]:
    """Return a resolved provider's selectable models: configured ones, else the adapter defaults."""

    provider_config = settings.providers.get(provider.provider_name)
    if provider_config and provider_config.models:
        return list(provider_config.models)
    return list(get_provider_adapter(provider.provider).default_models) or [provider.model]


def find_model(settings: Settings, query: str, *, prefer: str | None = None) -> tuple[str, str] | None:
    """Return the ``(provider name, model)`` a model reference selects, or ``None`` if nothing matches.

    A model listed by an available provider selects that provider, preferring ``prefer``;
    listed ids may contain slashes (``openrouter/auto``). Otherwise ``provider/model``
    splits at the first slash and names the model directly, listed or not.
    """

    names = [
        choice.provider_name
        for choice in resolve_provider_choices(settings)
        if query in provider_models(settings, choice)
    ]
    if names:
        return (prefer if prefer in names else names[0]), query
    provider_name, slash, model = query.partition("/")
    if not slash:
        return None
    if not provider_name or not model:
        raise ValueError(f"invalid model reference {query!r}; expected provider/model")
    return provider_name, model


def _available_provider_references(settings: Settings) -> list[str]:
    """Return usable provider names: configured providers in order, then env-discovered built-ins."""

    available: list[str] = []
    configured_types: set[str] = set()
    for name, config in settings.providers.items():
        if is_supported_provider(config.type) and provider_is_available(config):
            available.append(name)
            configured_types.add(config.type)

    for provider_id in list_env_discoverable_providers():
        if (
            provider_id not in configured_types
            and provider_id not in settings.providers
            and get_provider_adapter(provider_id).api_key_from_env()
        ):
            available.append(provider_id)

    return available


def _resolve_provider_runtime(
    settings: Settings,
    *,
    selected_name: str,
    model: str | None = None,
) -> ResolvedProvider:
    """Resolve one configured alias or raw provider id into a runnable config."""

    provider_config = settings.providers.get(selected_name)
    provider_type = provider_config.type if provider_config else selected_name
    adapter = get_provider_adapter(provider_type)

    requested_model = (model or "").strip()
    if requested_model:
        resolved_model = requested_model
    elif provider_config and provider_config.models:
        resolved_model = next(iter(provider_config.models))
    else:
        defaults = adapter.default_models
        if not defaults:
            raise ValueError(f"provider {selected_name!r} does not define any default models")
        resolved_model = defaults[0]

    model_config = (provider_config.models.get(resolved_model) if provider_config else None) or ModelConfig()
    metadata = resolve_model_metadata(
        provider=provider_type,
        model=resolved_model,
        context_window=model_config.context_window,
        max_output_tokens=model_config.max_output_tokens,
        reasoning_efforts=model_config.reasoning_efforts,
        supports_image_input=model_config.supports_image_input,
        supports_pdf_input=model_config.supports_pdf_input,
    )
    # Whether this endpoint accepts the effort knob: the adapter declares it
    # natively, or a generic openai_chat provider opts in via config.
    supports_effort = adapter.supports_reasoning_effort or bool(
        provider_config and provider_config.supports_reasoning_effort and isinstance(adapter, OpenAIChatAdapter)
    )
    # The legacy max_tokens opt-in only applies to generic openai_chat providers.
    legacy_max_tokens = bool(provider_config and provider_config.legacy_max_tokens and provider_type == "openai_chat")
    resolved_api_key: str | None = None
    if provider_config:
        if env_name := provider_config.api_key_env_var:
            resolved_api_key = (os.environ.get(env_name) or "").strip()
            if not resolved_api_key:
                raise ValueError(
                    f"missing API key env var {env_name!r} referenced by provider {provider_config.name!r}"
                )
        elif provider_config.api_key:
            resolved_api_key = provider_config.api_key
    if not resolved_api_key:
        resolved_api_key = adapter.api_key_from_env()

    if not resolved_api_key and not adapter.can_authenticate_from_env():
        checked = ", ".join(adapter.env_api_key_names) or "<api key env>"
        raise ValueError(f"provider {selected_name!r} is selected but no API key is available; checked: {checked}")

    return ResolvedProvider(
        provider_name=selected_name,
        provider=provider_type,
        model=resolved_model,
        api_key=resolved_api_key,
        api_base=provider_config.base_url if provider_config else None,
        metadata=metadata,
        reasoning_efforts=(metadata.reasoning_efforts or ()) if supports_effort else (),
        legacy_max_tokens=legacy_max_tokens,
    )
