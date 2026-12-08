from __future__ import annotations

import contextlib
import json
import os
from pathlib import Path

from .errors import ConfigError

TOKEN_ENV = ("TINVEST_TOKEN", "T_INVEST_TOKEN")
CURRENCIES = ("RUB", "USD", "EUR")


def config_dir() -> Path:
    if os.environ.get("TINVEST_CONFIG_DIR"):
        return Path(os.environ["TINVEST_CONFIG_DIR"])
    base = os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config"
    return Path(base) / "ti"


def config_path() -> Path:
    return config_dir() / "config.json"


def cache_path() -> Path:
    if os.environ.get("TINVEST_CACHE_DIR"):
        return Path(os.environ["TINVEST_CACHE_DIR"]) / "instruments.json"
    base = os.environ.get("XDG_CACHE_HOME") or Path.home() / ".cache"
    return Path(base) / "ti" / "instruments.json"


def load_settings(path: Path) -> dict:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}
    except (OSError, ValueError) as exc:
        raise ConfigError(
            f"Не удалось прочитать конфигурацию {path}",
            hint=f"{exc}. Исправьте файл или удалите его",
        ) from exc
    return data if isinstance(data, dict) else {}


def write_json(path: Path, data: object, *, private: bool = False) -> None:
    """Replace the file with pretty-printed JSON in one step; ``private`` is for the file that holds the token."""
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    if private:
        with contextlib.suppress(OSError):
            os.chmod(tmp, 0o600)  # the file holds the token
    tmp.replace(path)


def save_settings(path: Path, settings: dict) -> None:
    write_json(path, settings, private=True)


def resolve_token(cli_token: str | None, settings: dict, path: Path) -> tuple[str | None, str | None]:
    """(token, source): the --token flag wins, then env vars, then the config file."""
    if cli_token and cli_token.strip():
        return cli_token.strip(), "--token"
    for name in TOKEN_ENV:
        value = os.environ.get(name, "").strip()
        if value:
            return value, name
    value = str(settings.get("token") or "").strip()
    if value:
        return value, str(path)
    return None, None


def mask_token(token: str) -> str:
    """Token for logs: the ``t.`` type prefix and the length, never the secret itself."""
    head, sep, _ = token.partition(".")
    return f"{head}{sep}… ({len(token)} симв.)"
