import json
import logging
import os

LANG_DIR = os.path.join(os.path.dirname(__file__), "languages")

_cache = {}  # { "fr": {key: value}, "en": {...} }

def load_language(lang_code: str = "fr") -> dict:
    """Charge (et met en cache) le dictionnaire de langue demandé."""
    lang_code = (lang_code or "fr").lower()
    if lang_code in _cache:
        return _cache[lang_code]

    path = os.path.join(LANG_DIR, f"{lang_code}.json")
    if not os.path.exists(path):
        logging.warning(f"[i18n] Fichier de langue introuvable: {path}, fallback fr.json")
        path = os.path.join(LANG_DIR, "fr.json")

    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
        _cache[lang_code] = data
    except Exception as e:
        logging.error(f"[i18n] Erreur de lecture de {path}: {e}", exc_info=True)
        data = {}
        _cache[lang_code] = data

    return data

def translate(lang_code: str, key: str, **kwargs) -> str:
    """Retourne la traduction pour une clé donnée, avec interpolation éventuelle."""
    lang = load_language(lang_code)
    text = lang.get(key, key)  # fallback = la clé brute
    try:
        if kwargs:
            text = text.format(**kwargs)
    except Exception as e:
        logging.error(f"[i18n] Erreur de formatage sur la clé {key}: {e}", exc_info=True)
    return text


# ----------------------------------------------------------------------
# Langue active côté serveur (messages JSON, flux SSE des outils, threads)
# ----------------------------------------------------------------------
# Un seul worker Gunicorn : une variable de module suffit pour que les threads
# d'arrière-plan (sans contexte Flask) connaissent la langue choisie dans Config.
_active_lang = "fr"


def set_language(lang_code: str) -> None:
    """Mémorise la langue active (appelé au démarrage et à l'enregistrement de la config)."""
    global _active_lang
    _active_lang = (lang_code or "fr").lower()


def current_language() -> str:
    try:
        from flask import current_app, has_app_context
        if has_app_context():
            return (current_app.config.get("LANGUAGE") or _active_lang).lower()
    except Exception:
        pass
    return _active_lang


def tr(key: str, **kwargs) -> str:
    """Traduit une clé dans la langue active — utilisable hors des templates."""
    return translate(current_language(), key, **kwargs)
