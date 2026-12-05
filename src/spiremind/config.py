"""Runtime configuration, `.env` loading, secret redaction, and Web UI settings persistence."""

from __future__ import annotations

import json
import os
import re
import tomllib
from pathlib import Path
from typing import Any, Literal
from urllib.parse import urlparse, urlunparse

from pydantic import BaseModel, ConfigDict, Field, field_validator

ENV_LINE = re.compile(r"^\s*(?:export\s+)?([A-Za-z_][A-Za-z0-9_]*)\s*=\s*(.*)\s*$")
_SECRET_KEY_PARTS = ("key", "token", "secret", "password", "authorization", "credential", "bearer")
DEFAULT_MAX_TOKENS = 600
_MODEL_NULLABLE_DEFAULTS = ("max_tokens", "temperature")

PROVIDER_PRESETS: dict[str, dict[str, Any]] = {
    "deepseek": {
        "label": "DeepSeek",
        "base_url": "https://api.deepseek.com",
        "model": "deepseek-chat",
        "api_key_env": "DEEPSEEK_API_KEY",
        "json_mode": True,
        "calculator_mode": "auto",
        "extra_body": {"thinking": {"type": "disabled"}},
    },
    "openai": {
        "label": "OpenAI",
        "base_url": "https://api.openai.com/v1",
        "model": "gpt-4o-mini",
        "api_key_env": "OPENAI_API_KEY",
        "json_mode": True,
        "calculator_mode": "auto",
        "extra_body": {},
    },
    "ollama": {
        "label": "Ollama (Local)",
        "base_url": "http://127.0.0.1:11434/v1",
        "model": "qwen2.5:14b",
        "api_key_env": "OLLAMA_API_KEY",
        "json_mode": False,
        "calculator_mode": "auto",
        "extra_body": {},
    },
}


class Settings(BaseModel):
    model_config = ConfigDict(extra="ignore", validate_assignment=True, allow_inf_nan=False)


class ModelConfig(Settings):
    base_url: str = "https://api.openai.com/v1"
    model: str = "gpt-5.4-mini"
    api_key_env: str = Field(default="OPENAI_API_KEY", pattern=r"^[A-Za-z_][A-Za-z0-9_]*$")
    timeout_seconds: float = Field(default=60.0, gt=0)
    attempts: int = Field(default=3, ge=1, le=5)
    temperature: float | None = Field(default=0.1, ge=0, le=2)
    max_tokens: int | None = Field(default=DEFAULT_MAX_TOKENS, ge=128)
    max_completion_tokens: int | None = Field(default=None, ge=128)
    reasoning_effort: str | None = None
    json_mode: bool = False
    extra_body: dict[str, Any] = Field(default_factory=dict)
    calculator_mode: Literal["off", "auto", "required"] = "auto"
    calculator_max_rounds: int = Field(default=4, ge=1, le=8)
    require_exact_model: bool = False

    @field_validator(*_MODEL_NULLABLE_DEFAULTS, mode="before")
    @classmethod
    def disabled_toml_value(cls, value: Any) -> Any:
        return None if value is False else value

    @field_validator("base_url")
    @classmethod
    def validate_endpoint(cls, value: str) -> str:
        return _validate_http_endpoint(value)


class GameConfig(Settings):
    base_url: str = "http://127.0.0.1:8080"
    timeout_seconds: float = Field(default=10.0, gt=0)
    transition_timeout: float = Field(default=8.0, gt=0)
    character: str = "ironclad"
    ascension: int = Field(default=0, ge=0, le=20)

    @field_validator("base_url")
    @classmethod
    def normalize_endpoint(cls, value: str) -> str:
        return canonical_bridge_url(value)


class RuntimeConfig(Settings):
    runs_dir: str | Path = "runs"
    step_delay_seconds: float = Field(default=0.2, ge=0)
    context_tokens: int = Field(default=4000, ge=256)
    max_context_tokens: int = Field(default=16000, ge=512)
    max_steps: int = Field(default=3000, ge=1)
    error_retry_seconds: float = Field(default=180.0, ge=0)
    max_total_tokens: int | None = Field(default=None, gt=0)
    max_seconds: int | float | None = Field(default=None, gt=0)
    allow_fallback: bool = True


class StrategyConfig(Settings):
    combat_guards: bool = True
    boss_potion_damage_fraction: float = Field(default=0.20, ge=0.0, le=1.0)


class ServerConfig(Settings):
    host: str = "127.0.0.1"
    port: int = Field(default=8765, ge=1, le=65535)


class Config(BaseModel):
    """Top-level configuration; tolerates removed legacy sections such as `[memory]`."""

    model_config = ConfigDict(extra="ignore", validate_assignment=True)

    model: ModelConfig = Field(default_factory=ModelConfig)
    game: GameConfig = Field(default_factory=GameConfig)
    runtime: RuntimeConfig = Field(default_factory=RuntimeConfig)
    strategy: StrategyConfig = Field(default_factory=StrategyConfig)
    server: ServerConfig = Field(default_factory=ServerConfig)

    @classmethod
    def load(cls, path: Path | None = None, *, env_path: Path | None = None) -> Config:
        return load_config(path, env_path=env_path)


def _strip_inline_comment(raw: str) -> str:
    raw = raw.strip()
    if not raw:
        return ""
    if raw[0] in {'"', "'"}:
        quote = raw[0]
        escaped = False
        chars: list[str] = []
        for idx, ch in enumerate(raw[1:], start=1):
            if escaped:
                chars.append(ch)
                escaped = False
                continue
            if ch == "\\" and quote == '"':
                escaped = True
                continue
            if ch == quote:
                rest = raw[idx + 1 :].strip()
                if rest and not rest.startswith("#"):
                    raise ValueError("trailing characters")
                return "".join(chars)
            chars.append(ch)
        raise ValueError("unclosed quote")
    comment_idx = raw.find(" #")
    if comment_idx != -1:
        return raw[:comment_idx].strip()
    if raw.startswith("#"):
        return ""
    return raw


def load_env_file(path: Path, *, override: bool = False) -> None:
    """Parse a literal `.env` file without evaluating expressions or overwriting process env."""
    if not path.exists():
        return
    text = path.read_text(encoding="utf-8-sig")
    for line_no, raw_line in enumerate(text.splitlines(), start=1):
        stripped = raw_line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        match = ENV_LINE.match(raw_line)
        if not match:
            raise ValueError(f"Invalid .env syntax at line {line_no}")
        name, raw_val = match.groups()
        try:
            value = _strip_inline_comment(raw_val)
        except ValueError as exc:
            raise ValueError(f"Invalid .env value at line {line_no}: {exc}") from None
        if override or name not in os.environ:
            os.environ[name] = value


def _read_windows_registry_env(name: str) -> str:
    if os.name != "nt":
        return ""
    try:
        import winreg

        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, "Environment") as key:
            value, _ = winreg.QueryValueEx(key, name)
            return str(value).strip()
    except OSError:
        return ""


def read_api_key(name: str, override: str | None = None) -> str:
    """Resolve an API key from explicit override, process environment, or Windows user env."""
    if override is not None and override.strip():
        return override.strip()
    env_val = os.getenv(name, "").strip()
    if env_val:
        return env_val
    return _read_windows_registry_env(name)


def mask_api_key(value: str | None) -> str | None:
    if not value:
        return None
    clean = value.strip()
    if not clean:
        return None
    if len(clean) >= 10:
        return f"{clean[:4]}****{clean[-4:]}"
    return "****"


def api_key_status(name: str) -> dict[str, Any]:
    val = read_api_key(name)
    return {
        "env_var": name,
        "configured": bool(val),
        "masked": mask_api_key(val),
    }


def safe_extra_body(value: Any) -> Any:
    """Recursively strip any secret-looking keys before serializing config or trace manifests."""
    if isinstance(value, dict):
        result: dict[str, Any] = {}
        for k, v in value.items():
            lowered = str(k).lower()
            if any(part in lowered for part in _SECRET_KEY_PARTS):
                continue
            result[str(k)] = safe_extra_body(v)
        return result
    if isinstance(value, list):
        return [safe_extra_body(item) for item in value]
    if isinstance(value, tuple):
        return [safe_extra_body(item) for item in value]
    return value


def redact_config(config: Config) -> dict[str, Any]:
    data = config.model_dump(mode="json")
    data["model"]["extra_body"] = safe_extra_body(data["model"].get("extra_body", {}))
    return data


def _validate_http_endpoint(url: str) -> str:
    url = url.strip()
    try:
        parsed = urlparse(url)
        valid = (
            parsed.scheme in {"http", "https"}
            and parsed.hostname
            and parsed.port != 0
            and parsed.username is None
            and parsed.password is None
            and not parsed.query
            and not parsed.fragment
            and not any(char.isspace() for char in url)
        )
    except ValueError:
        valid = False
    if not valid:
        raise ValueError("Endpoint must be an HTTP(S) URL without credentials, a query or a fragment")
    return url


def canonical_bridge_url(url: str) -> str:
    parsed = urlparse(_validate_http_endpoint(url))
    scheme, host, port = parsed.scheme, parsed.hostname or "", parsed.port
    netloc = f"[{host}]" if ":" in host else host
    default_port = {"http": 80, "https": 443}.get(scheme)
    if port is not None and port != default_port:
        netloc += f":{port}"
    return urlunparse((scheme, netloc, parsed.path.rstrip("/").removesuffix("/mcp"), "", "", ""))


def load_config(config_path: Path | None = None, *, env_path: Path | None = None) -> Config:
    """Load configuration from `.env`, TOML file (`config.local.toml` default), and env overrides."""
    load_env_file(env_path or Path(".env"), override=False)
    target = config_path or (Path("config.local.toml") if Path("config.local.toml").exists() else None)
    raw: dict[str, Any] = {}
    if target is not None and target.exists():
        raw = tomllib.loads(target.read_text(encoding="utf-8-sig"))
    cfg = Config.model_validate(raw)

    if env_model := os.getenv("SPIREMIND_MODEL", "").strip():
        cfg.model.model = env_model
    if env_base := os.getenv("SPIREMIND_BASE_URL", "").strip():
        cfg.model.base_url = env_base
    if env_game := os.getenv("SPIREMIND_GAME_URL", "").strip():
        cfg.game.base_url = env_game

    return cfg


def _toml_value(value: Any) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (int, float)):
        return str(value)
    if isinstance(value, str):
        return json.dumps(value, ensure_ascii=False).replace("\x7f", r"\u007f")
    if isinstance(value, list):
        return "[" + ", ".join(_toml_value(v) for v in value) + "]"
    if isinstance(value, dict):
        items = ", ".join(f"{_toml_value(k)} = {_toml_value(v)}" for k, v in value.items() if v is not None)
        return "{ " + items + " }"
    raise ValueError("Settings contain a value that TOML cannot represent")


def render_config_toml(config: Config) -> str:
    lines = ["# Generated by SpireMind configuration manager", ""]
    for section, values in redact_config(config).items():
        lines.append(f"[{section}]")
        if section == "model":
            for key in _MODEL_NULLABLE_DEFAULTS:
                if values[key] is None:
                    values[key] = False
        lines.extend(f"{key} = {_toml_value(value)}" for key, value in values.items() if value is not None)
        lines.append("")
    return "\n".join(lines).rstrip() + "\n"


def _atomic_write(target: Path, content: bytes) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_suffix(target.suffix + ".tmp")
    try:
        tmp.write_bytes(content)
        tmp.replace(target)
    finally:
        tmp.unlink(missing_ok=True)


def save_settings(
    config: Config,
    config_path: Path,
    env_path: Path,
    new_api_key: str | None = None,
) -> None:
    """Persist validated settings to TOML and optionally update the configured `.env` API key."""
    rendered = render_config_toml(config).encode("utf-8")
    if new_api_key is not None and any(ord(char) < 32 or char in "\x85\u2028\u2029" for char in new_api_key):
        raise ValueError("API key must be a single line without control characters")
    clean_key = (new_api_key or "").strip()
    if not clean_key:
        _atomic_write(config_path, rendered)
        return
    if config_path.resolve() == env_path.resolve():
        raise ValueError("Settings and the API key require separate files")

    env_var = config.model.api_key_env
    if re.fullmatch(r"[A-Za-z0-9._~+/=:-]+", clean_key):
        env_value = clean_key
    else:
        env_value = '"' + clean_key.replace("\\", "\\\\").replace('"', '\\"') + '"'
    existing_lines = env_path.read_text(encoding="utf-8-sig").splitlines() if env_path.exists() else []
    updated_lines = [
        line
        for line in existing_lines
        if (match := ENV_LINE.match(line)) is None or match.group(1) != env_var
    ]
    updated_lines.append(f"{env_var}={env_value}")
    env_content = ("\n".join(updated_lines) + "\n").encode("utf-8")
    previous = config_path.read_bytes() if config_path.exists() else None

    _atomic_write(config_path, rendered)
    try:
        _atomic_write(env_path, env_content)
    except OSError:
        if previous is None:
            config_path.unlink(missing_ok=True)
        else:
            _atomic_write(config_path, previous)
        raise
    os.environ[env_var] = clean_key
