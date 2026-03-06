"""
Language detection utility.
Uses langdetect with phone number country hints as additional signal.
Extensible: add new languages to config/languages.json without code changes.
"""
import logging
import re
from typing import Optional, Tuple

logger = logging.getLogger(__name__)

try:
    from langdetect import detect, detect_langs, LangDetectException
    LANGDETECT_AVAILABLE = True
except ImportError:
    logger.warning("langdetect not installed. Falling back to simple detection.")
    LANGDETECT_AVAILABLE = False


def detect_language(
    text: str,
    sender_phone: Optional[str] = None,
    hint_lang: Optional[str] = None
) -> Tuple[str, float]:
    """
    Detect language of text.
    Returns (language_code, confidence) e.g. ('es', 0.92)
    
    Priority:
    1. hint_lang (explicit override)
    2. langdetect on message text
    3. phone number country hint
    4. default ('en')
    """
    from shared.config_loader import get_languages_config

    cfg = get_languages_config()
    default_lang = cfg.get("default_language", "en")
    detection_cfg = cfg.get("detection", {})
    threshold = detection_cfg.get("confidence_threshold", 0.85)
    supported = set(cfg.get("supported_languages", {}).keys())
    country_hints = detection_cfg.get("whatsapp_country_hints", {})

    # 1. Explicit hint
    if hint_lang and hint_lang in supported:
        return hint_lang, 1.0

    # 2. langdetect
    if LANGDETECT_AVAILABLE and text and len(text.strip()) >= 10:
        try:
            detected_langs = detect_langs(text)
            for lang_obj in detected_langs:
                lang_code = lang_obj.lang
                # Map variants: es-419 -> es, en-US -> en
                base_code = lang_code.split("-")[0].lower()
                if base_code in supported and lang_obj.prob >= threshold:
                    return base_code, round(lang_obj.prob, 3)
        except Exception as e:
            logger.debug(f"langdetect failed: {e}")

    # 3. Phone country hint
    if sender_phone:
        for prefix, lang in country_hints.items():
            if sender_phone.startswith(prefix) and lang in supported:
                return lang, 0.6

    # 4. Default
    return default_lang, 0.5


def normalize_language_code(code: str) -> str:
    """Normalize e.g. 'es-419', 'ES', 'español' -> 'es'"""
    code = code.lower().strip()
    mapping = {
        "english": "en", "inglés": "en", "ingles": "en",
        "spanish": "es", "español": "es", "espanol": "es",
    }
    if code in mapping:
        return mapping[code]
    return code.split("-")[0]


def is_supported_language(lang_code: str) -> bool:
    from shared.config_loader import get_languages_config
    cfg = get_languages_config()
    return lang_code in cfg.get("supported_languages", {})
