"""
Shared configuration loader — reads all JSON config files.
All services import from here to ensure a single source of truth.
"""
import json
import os
import logging
from pathlib import Path
from typing import Any, Dict, Optional
from functools import lru_cache

logger = logging.getLogger(__name__)

# Resolve config directory relative to this file (works in Docker too)
CONFIG_DIR = Path(os.getenv("CONFIG_DIR", Path(__file__).parent.parent.parent / "config"))


def _load_json(filename: str) -> Dict[str, Any]:
    """Load a JSON config file by name."""
    path = CONFIG_DIR / filename
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    except FileNotFoundError:
        logger.error(f"Config file not found: {path}")
        raise
    except json.JSONDecodeError as e:
        logger.error(f"Invalid JSON in {path}: {e}")
        raise


@lru_cache(maxsize=None)
def get_models_config() -> Dict[str, Any]:
    return _load_json("models.json")


@lru_cache(maxsize=None)
def get_languages_config() -> Dict[str, Any]:
    return _load_json("languages.json")


@lru_cache(maxsize=None)
def get_channels_config() -> Dict[str, Any]:
    return _load_json("channels.json")


@lru_cache(maxsize=None)
def get_app_settings() -> Dict[str, Any]:
    return _load_json("settings.json")


def get_model_for_task(task_type: str) -> Dict[str, Any]:
    """
    Return model config for a given task type using routing rules.
    task_type: 'complex_reasoning' | 'high_speed_tasks' | 'roleplay_conversation' | 'bulk_simple'
    """
    cfg = get_models_config()
    routing = cfg.get("routing", {})
    model_key = routing.get(task_type, cfg.get("default_model", "minimax-m2.5"))
    return cfg["models"].get(model_key, cfg["models"][cfg["default_model"]])


def get_model_for_issue(issue_type: str, message_length: int, turn_count: int) -> Dict[str, Any]:
    """
    Intelligently route to best model based on issue characteristics.
    """
    cfg = get_models_config()
    thresholds = cfg.get("routing_thresholds", {})

    complex_issues = thresholds.get("issue_types_complex", [])
    simple_issues = thresholds.get("issue_types_simple", [])
    length_threshold = thresholds.get("message_length_complex", 150)
    turn_threshold = thresholds.get("conversation_turns_complex", 3)

    is_complex = (
        issue_type in complex_issues
        or message_length > length_threshold
        or turn_count >= turn_threshold
    )

    task = "complex_reasoning" if is_complex else "high_speed_tasks"
    return get_model_for_task(task)


def get_language_config(lang_code: str) -> Dict[str, Any]:
    """Return config for a specific language, falling back to default."""
    cfg = get_languages_config()
    supported = cfg.get("supported_languages", {})
    default = cfg.get("default_language", "en")
    return supported.get(lang_code, supported.get(default, {}))


def get_prompt(lang_code: str, prompt_key: str, **kwargs) -> str:
    """
    Return a localized prompt string, optionally formatted with kwargs.
    """
    lang_cfg = get_language_config(lang_code)
    prompts = lang_cfg.get("prompts", {})
    template = prompts.get(prompt_key, prompts.get("error_generic", "An error occurred."))
    try:
        return template.format(**kwargs)
    except KeyError as e:
        logger.warning(f"Missing format key {e} for prompt '{prompt_key}' in lang '{lang_code}'")
        return template


def get_channel_config(channel: str) -> Dict[str, Any]:
    """Return config for a specific channel: 'whatsapp' or 'email'."""
    cfg = get_channels_config()
    return cfg.get("channels", {}).get(channel, {})


def get_service_config(service_name: str) -> Dict[str, Any]:
    """Return port/host config for a named microservice."""
    cfg = get_app_settings()
    return cfg.get("services", {}).get(service_name, {})


def reload_configs() -> None:
    """Clear LRU cache and force reload of all configs (for hot reload)."""
    get_models_config.cache_clear()
    get_languages_config.cache_clear()
    get_channels_config.cache_clear()
    get_app_settings.cache_clear()
    logger.info("All configs reloaded.")
