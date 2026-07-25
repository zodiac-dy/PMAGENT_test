from __future__ import annotations

from pathlib import Path

import yaml
from pydantic import ValidationError

from .models import AppConfig


class ConfigError(ValueError):
    pass


def load_config(path: Path) -> AppConfig:
    try:
        raw = yaml.safe_load(path.read_text(encoding="utf-8"))
    except FileNotFoundError as exc:
        raise ConfigError(f"配置文件不存在：{path}") from exc
    except yaml.YAMLError as exc:
        raise ConfigError(f"配置 YAML 无法解析：{exc}") from exc
    if not isinstance(raw, dict):
        raise ConfigError("配置文件顶层必须是对象")
    try:
        return AppConfig.model_validate(raw)
    except ValidationError as exc:
        raise ConfigError(f"配置校验失败：\n{exc}") from exc

