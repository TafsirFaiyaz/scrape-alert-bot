"""Configuration loading: YAML -> Pydantic, plus .env notification settings."""

from __future__ import annotations

import os
import re
from pathlib import Path
from typing import Any

import yaml
from dotenv import load_dotenv
from pydantic import ValidationError

from models import AppConfig, NotificationSettings, SmtpConfig, TelegramConfig

_ENV_PATTERN = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)(?::-([^}]*))?\}")


class ConfigError(RuntimeError):
    """Raised when configuration cannot be loaded or validated."""


def _expand_env(value: Any) -> Any:
    """Recursively expand ``${VAR}`` / ``${VAR:-default}`` in YAML values."""
    if isinstance(value, dict):
        return {key: _expand_env(item) for key, item in value.items()}
    if isinstance(value, list):
        return [_expand_env(item) for item in value]
    if not isinstance(value, str):
        return value

    def replace(match: re.Match[str]) -> str:
        name, default = match.group(1), match.group(2)
        resolved = os.getenv(name)
        if resolved is None:
            if default is None:
                raise ConfigError(f"environment variable '{name}' is not set")
            resolved = default
        return resolved

    return _ENV_PATTERN.sub(replace, value)


def load_config(path: str | Path = "config.yaml") -> AppConfig:
    config_path = Path(path).expanduser().resolve()
    if not config_path.exists():
        raise ConfigError(f"config file not found: {config_path}")

    try:
        raw = yaml.safe_load(config_path.read_text(encoding="utf-8"))
    except yaml.YAMLError as exc:
        raise ConfigError(f"invalid YAML in {config_path}: {exc}") from exc

    if not isinstance(raw, dict):
        raise ConfigError(f"{config_path} must contain a YAML mapping")

    if "app" in raw:
        app_section = raw.get("app")
        if not isinstance(app_section, dict):
            raise ConfigError("'app' must be a YAML mapping")
        # Allow the conventional ``app:`` wrapper while keeping the Pydantic
        # model flat. Top-level keys win to make overrides predictable.
        raw = {**app_section, **{key: value for key, value in raw.items() if key != "app"}}

    try:
        return AppConfig.model_validate(_expand_env(raw))
    except ValidationError as exc:
        details = "\n".join(
            f"  - {'.'.join(str(part) for part in error['loc'])}: {error['msg']}"
            for error in exc.errors()
        )
        raise ConfigError(f"configuration validation failed:\n{details}") from exc


def load_notification_settings(env_file: str | Path = ".env") -> NotificationSettings:
    """Load notification credentials from the environment / .env file."""
    env_path = Path(env_file)
    load_dotenv(env_path if env_path.exists() else None, override=False)

    recipients = [
        address.strip() for address in os.getenv("SMTP_TO", "").split(",") if address.strip()
    ]
    sender = os.getenv("SMTP_FROM", "").strip()
    username = os.getenv("SMTP_USERNAME", "").strip()

    try:
        return NotificationSettings(
            telegram=TelegramConfig(
                bot_token=os.getenv("TELEGRAM_BOT_TOKEN", ""),
                chat_id=os.getenv("TELEGRAM_CHAT_ID", ""),
            ),
            smtp=SmtpConfig(
                host=os.getenv("SMTP_HOST", "").strip(),
                port=int(os.getenv("SMTP_PORT", "587")),
                username=username,
                password=os.getenv("SMTP_PASSWORD", ""),
                sender=sender or username,
                recipients=recipients,
                start_tls=os.getenv("SMTP_STARTTLS", "true").lower() in {"1", "true", "yes", "on"},
                use_ssl=os.getenv("SMTP_USE_SSL", "false").lower() in {"1", "true", "yes", "on"},
            ),
        )
    except (ValidationError, ValueError) as exc:
        raise ConfigError(f"invalid notification settings: {exc}") from exc


def resolve_runtime_paths(config: AppConfig, base_dir: Path) -> AppConfig:
    """Resolve relative runtime paths against the config file's directory."""
    updates = {
        "database_path": str((base_dir / config.database_path).resolve()),
        "log_dir": str((base_dir / config.log_dir).resolve()),
        "error_screenshot_dir": str((base_dir / config.error_screenshot_dir).resolve()),
    }
    return config.model_copy(update=updates)
