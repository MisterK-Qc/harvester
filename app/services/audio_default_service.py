"""Choix de la piste audio par défaut selon un ordre de priorité configurable.

Réglage DEFAULT_AUDIO_PRIORITY (page Config) : liste ordonnée de jetons, par
exemple ["fr-CA", "fr-FR", "en", "original"]. La première piste qui
correspond au premier jeton possible devient la piste par défaut.

Jetons :
  fr-CA     français canadien (ietf fr-CA, ou nom de piste VFQ / Québec / Canada…)
  fr-FR     français de France (ietf fr-FR, nom VFF / France / Truefrench, ou
            français sans indication canadienne)
  original  langue d'origine : piste marquée « original » (FlagOriginal), sinon
            la langue d'origine fournie par l'appelant, sinon la 1re piste audio
  en, es…   code ISO 639-1 ; correspond aussi au code 639-2 (eng, spa…)

Utilisé par l'onglet MKV (remux) et le Multi Audio Merger.
"""
from typing import Optional

DEFAULT_PRIORITY = ["fr-CA", "fr-FR", "en", "original"]
TOKENS = ["fr-CA", "fr-FR", "en", "es", "de", "it", "pt", "ja", "ko", "zh", "original"]

_ISO2 = {
    "fr": {"fr", "fre", "fra"}, "en": {"en", "eng"}, "es": {"es", "spa"},
    "de": {"de", "ger", "deu"}, "it": {"it", "ita"}, "pt": {"pt", "por"},
    "ja": {"ja", "jpn"}, "ko": {"ko", "kor"}, "zh": {"zh", "zho", "chi"},
}
_FR_CA_HINTS = ("vfq", "quebec", "québec", " canada", "(qc", "canadien",
                "french (canada)", "français (canada)", "fr-ca", "fr_ca", "fr ca")
_FR_FR_HINTS = ("vff", "vf2", "truefrench", "france", "fr-fr", "français (france)")


def get_priority(cfg: Optional[dict] = None) -> list:
    """Liste de priorités configurée (ancienne clé DEFAULT_AUDIO_LANG reprise si besoin)."""
    if cfg is None:
        try:
            from app.services.config_service import load_config
            cfg = load_config()
        except Exception:
            cfg = {}
    prio = cfg.get("DEFAULT_AUDIO_PRIORITY")
    if isinstance(prio, list):
        return [p for p in prio if p in TOKENS]
    legacy = (cfg.get("DEFAULT_AUDIO_LANG") or "").strip()
    if legacy == "en":
        return ["en", "fr-CA", "fr-FR", "original"]
    if legacy == "fr":
        return ["fr-FR", "fr-CA", "en", "original"]
    return list(DEFAULT_PRIORITY)


# Langue « und » mais nom explicite (ex. Hellraiser : pistes « Anglais » / « Français »).
_NAME_LANG = (
    ("fr", ("français", "francais", "french", "vff", "vfq", "vf2", "truefrench")),
    ("en", ("anglais", "english")),
    ("es", ("espagnol", "español", "spanish")),
    ("de", ("allemand", "deutsch", "german")),
    ("it", ("italien", "italiano", "italian")),
    ("ja", ("japonais", "japanese", "日本語")),
)


def _base_lang(props: dict) -> str:
    ietf = (props.get("language_ietf") or "").lower()
    lang = (props.get("language") or "").lower()
    code = ietf.split("-")[0] if ietf and ietf != "und" else lang.split("-")[0]
    for base, codes in _ISO2.items():
        if code in codes:
            return base
    if code in ("", "und"):
        name = (props.get("track_name") or "").lower()
        for base, words in _NAME_LANG:
            if any(w in name for w in words):
                return base
    return code or "und"


def is_fr_ca(props: dict) -> bool:
    ietf = (props.get("language_ietf") or "").lower()
    lang = (props.get("language") or "").lower()
    name = f" {(props.get('track_name') or '').lower()}"
    return ("fr-ca" in ietf or lang in {"fr-ca", "fra-ca", "fre-ca"}
            or any(h in name for h in _FR_CA_HINTS))


def track_matches(props: dict, token: str, original_lang: Optional[str] = None) -> bool:
    base = _base_lang(props)
    name = f" {(props.get('track_name') or '').lower()}"
    if token == "fr-CA":
        return is_fr_ca(props)
    if token == "fr-FR":
        if is_fr_ca(props):
            return False
        return base == "fr" or any(h in name for h in _FR_FR_HINTS)
    if token == "original":
        return bool(original_lang) and base == original_lang
    return base == token


def choose_default(tracks: list, priority: list, original_lang: Optional[str] = None) -> Optional[int]:
    """Index (dans `tracks`) de la piste à mettre par défaut, ou None si aucune ne correspond.

    tracks : propriétés de pistes audio façon mkvmerge -J (language,
    language_ietf, track_name, flag_original…), dans l'ordre du fichier.
    """
    if not tracks:
        return None
    if original_lang is None:
        flagged = next((t for t in tracks if t.get("flag_original")), None)
        original_lang = _base_lang(flagged or tracks[0])
    for token in priority:
        for i, props in enumerate(tracks):
            if track_matches(props, token, original_lang):
                return i
    return None
