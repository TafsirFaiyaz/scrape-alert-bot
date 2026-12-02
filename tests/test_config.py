from __future__ import annotations

from pathlib import Path

import pytest
import yaml

from config import (
    ConfigError,
    load_config,
    load_notification_settings,
    resolve_runtime_paths,
)


def project_root() -> Path:
    return Path(__file__).resolve().parents[1]


def test_shipped_config_is_valid() -> None:
    config = load_config(project_root() / "config.yaml")
    assert config.name == "scrape-alert-bot"
    assert len(config.targets) >= 2
    assert config.enabled_targets[0].name == "books-to-scrape"
    assert config.enabled_targets[0].alert.currency == "GBP"
    assert config.jitter_min_seconds == 2.0
    assert config.jitter_max_seconds == 6.0


def test_relative_paths_resolve_against_config_dir() -> None:
    config = load_config(project_root() / "config.yaml")
    resolved = resolve_runtime_paths(config, project_root())
    assert Path(resolved.database_path) == (project_root() / "data" / "scraper.db").resolve()
    assert Path(resolved.log_dir) == (project_root() / "logs").resolve()


def test_env_expansion(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("TEST_DATABASE", "./custom.db")
    payload = {
        "database_path": "${TEST_DATABASE}",
        "log_dir": "${MISSING_VAR:-./fallback-logs}",
        "targets": [
            {
                "name": "demo",
                "url": "https://example.com",
                "item_selector": {"css": "article"},
                "fields": {"title": {"primary": {"css": "h2"}}},
            }
        ],
    }
    path = tmp_path / "config.yaml"
    path.write_text(yaml.safe_dump(payload), encoding="utf-8")
    config = load_config(path)
    assert config.database_path == "./custom.db"
    assert config.log_dir == "./fallback-logs"


def test_missing_env_without_default_fails(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("DEFINITELY_MISSING", raising=False)
    path = tmp_path / "config.yaml"
    path.write_text(
        yaml.safe_dump({"database_path": "${DEFINITELY_MISSING}", "targets": []}),
        encoding="utf-8",
    )
    with pytest.raises(ConfigError, match="DEFINITELY_MISSING"):
        load_config(path)


def test_unknown_key_fails_fast(tmp_path: Path) -> None:
    path = tmp_path / "config.yaml"
    path.write_text(
        yaml.safe_dump(
            {
                "typo_key": True,
                "targets": [
                    {
                        "name": "demo",
                        "url": "https://example.com",
                        "item_selector": {"css": "article"},
                        "fields": {"title": {"primary": {"css": "h2"}}},
                    }
                ],
            }
        ),
        encoding="utf-8",
    )
    with pytest.raises(ConfigError, match="typo_key"):
        load_config(path)


def test_selector_requires_exactly_one_locator(tmp_path: Path) -> None:
    path = tmp_path / "config.yaml"
    path.write_text(
        yaml.safe_dump(
            {
                "targets": [
                    {
                        "name": "demo",
                        "url": "https://example.com",
                        "item_selector": {"css": "article", "xpath": "//article"},
                        "fields": {"title": {"primary": {"css": "h2"}}},
                    }
                ]
            }
        ),
        encoding="utf-8",
    )
    with pytest.raises(ConfigError, match="exactly one"):
        load_config(path)


def test_duplicate_target_names_rejected(tmp_path: Path) -> None:
    target = {
        "name": "demo",
        "url": "https://example.com",
        "item_selector": {"css": "article"},
        "fields": {"title": {"primary": {"css": "h2"}}},
    }
    path = tmp_path / "config.yaml"
    path.write_text(yaml.safe_dump({"targets": [target, target]}), encoding="utf-8")
    with pytest.raises(ConfigError, match="duplicate target names"):
        load_config(path)


def test_jitter_validation(tmp_path: Path) -> None:
    path = tmp_path / "config.yaml"
    path.write_text(
        yaml.safe_dump(
            {
                "jitter_min_seconds": 10,
                "jitter_max_seconds": 5,
                "targets": [
                    {
                        "name": "demo",
                        "url": "https://example.com",
                        "item_selector": {"css": "article"},
                        "fields": {"title": {"primary": {"css": "h2"}}},
                    }
                ],
            }
        ),
        encoding="utf-8",
    )
    with pytest.raises(ConfigError, match="jitter_min_seconds"):
        load_config(path)


def test_notification_settings_from_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "123:abc")
    monkeypatch.setenv("TELEGRAM_CHAT_ID", "99")
    monkeypatch.setenv("SMTP_HOST", "smtp.example.com")
    monkeypatch.setenv("SMTP_PORT", "465")
    monkeypatch.setenv("SMTP_USERNAME", "bot@example.com")
    monkeypatch.setenv("SMTP_PASSWORD", "secret")
    monkeypatch.setenv("SMTP_FROM", "bot@example.com")
    monkeypatch.setenv("SMTP_TO", "a@example.com, b@example.com")
    monkeypatch.setenv("SMTP_STARTTLS", "false")
    monkeypatch.setenv("SMTP_USE_SSL", "true")

    settings = load_notification_settings(tmp_path / "missing.env")
    assert settings.telegram.enabled
    assert settings.smtp.enabled
    assert settings.smtp.port == 465
    assert settings.smtp.recipients == ["a@example.com", "b@example.com"]
    assert settings.smtp.start_tls is False
    assert settings.smtp.use_ssl is True
    assert settings.enabled_channels == ["telegram", "email"]


def test_smtp_conflicting_transport_rejected() -> None:
    from models import NotificationSettings

    with pytest.raises(ValueError, match="mutually exclusive"):
        NotificationSettings.model_validate(
            {
                "smtp": {
                    "host": "smtp.example.com",
                    "start_tls": True,
                    "use_ssl": True,
                    "recipients": ["a@example.com"],
                }
            }
        )


def test_partial_telegram_credentials_rejected() -> None:
    from models import NotificationSettings

    with pytest.raises(ValueError, match="both TELEGRAM"):
        NotificationSettings.model_validate({"telegram": {"bot_token": "123:abc", "chat_id": ""}})


def test_smtp_host_without_recipients_rejected() -> None:
    from models import NotificationSettings

    with pytest.raises(ValueError, match="SMTP_TO"):
        NotificationSettings.model_validate(
            {"smtp": {"host": "smtp.example.com", "username": "bot@example.com"}}
        )
