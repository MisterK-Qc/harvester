"""
Multi Audio Merger — service wrapper.

Fusionne des fichiers MKV en plusieurs langues en un seul fichier multi-audio.
Utilise ffmpeg + alass. Supporte N langues simultanées.
"""

from app.i18n import tr
from app.services.audio_default_service import _base_lang, choose_default, get_priority, is_fr_ca
from app.services.mkvtoolnix_service import _parse_hms, detect_subtitle_offsets
import json
import logging
import os
import re
import shutil
import subprocess
import tempfile
import threading
from collections import deque
from dataclasses import dataclass, field
from pathlib import Path
from typing import Optional

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Patterns de détection de langue
# ---------------------------------------------------------------------------

EDITION_PATTERNS: dict[str, list[str]] = {
    "fr": [
        r"\{edition-Fran[çc]ais\}",
        r"\{edition-French\}",
        r"\.fre\.",
        r"\.fra\.",
        r"\.french\.",
        r"\bVFF\b",
        r"\bVF\b",
        r"\bVFQ\b",
        r"\bTRUEFRENCH\b",
        r"\bVOSTFR\b",
        r"\.vff\.",
        r"\.vf\.",
    ],
    "en": [
        r"\{edition-English\}",
        r"\{edition-Anglais\}",
        r"\.eng\.",
        r"\.english\.",
        r"\bENG\b",
        r"\bENGLISH\b",
    ],
    "de": [
        r"\{edition-German\}",
        r"\{edition-Deutsch\}",
        r"\.ger\.",
        r"\.deu\.",
        r"\.german\.",
    ],
    "es": [
        r"\{edition-Spanish\}",
        r"\{edition-Espagnol\}",
        r"\.spa\.",
        r"\.spanish\.",
    ],
    "it": [
        r"\{edition-Italian\}",
        r"\{edition-Italien\}",
        r"\.ita\.",
        r"\.italian\.",
    ],
    "pt": [
        r"\{edition-Portuguese\}",
        r"\{edition-Portugais\}",
        r"\.por\.",
        r"\.portuguese\.",
    ],
    "ja": [
        r"\{edition-Japanese\}",
        r"\{edition-Japonais\}",
        r"\.jpn\.",
        r"\.japanese\.",
    ],
    "ko": [
        r"\{edition-Korean\}",
        r"\{edition-Cor[eé]en\}",
        r"\.kor\.",
        r"\.korean\.",
    ],
    "zh": [
        r"\{edition-Chinese\}",
        r"\{edition-Chinois\}",
        r"\.zho\.",
        r"\.chi\.",
        r"\.chinese\.",
    ],
}

LANG_CODES: dict[str, str] = {
    "fr": "fre", "en": "eng", "de": "ger", "es": "spa",
    "it": "ita", "pt": "por", "ja": "jpn", "ko": "kor", "zh": "zho",
}

LANG_NAMES: dict[str, str] = {
    "fr": "Français", "en": "English", "de": "Deutsch", "es": "Español",
    "it": "Italiano", "pt": "Português", "ja": "日本語", "ko": "한국어", "zh": "中文",
}

# Indice faible : une release « MULTi » contient en général le français, mais
# la langue lue dans les pistes audio passe avant (fichier à piste unique).
_WEAK_FR_PATTERNS = (r"\bMULTi\b",)

EPISODE_PATTERN = re.compile(r"[Ss](\d{1,2})[Ee](\d{1,3})", re.IGNORECASE)
VIDEO_EXTENSIONS = {".mkv"}

# Heuristic pour détecter un titre français sans marqueur de langue
_FRENCH_ACCENTED = re.compile(r"[àâæçéèêëîïôœùûü]", re.IGNORECASE)
_FRENCH_WORDS = frozenset([
    "une", "les", "des", "est", "avec", "dans", "pour",
    "sur", "par", "que", "qui", "ses", "son", "aux",
    "leur", "leurs", "nous", "vous", "eux", "cette",
    "tout", "tous", "toute", "plus", "très",
])


def _looks_french(filename: str) -> bool:
    """Heuristic: le nom de fichier ressemble-t-il à un titre français ?
    Vérifie les caractères accentués ou ≥2 mots français communs dans le stem.
    """
    stem = Path(filename).stem
    if _FRENCH_ACCENTED.search(stem):
        return True
    words = set(re.sub(r"[._\-]+", " ", stem).lower().split())
    return sum(1 for w in words if w in _FRENCH_WORDS) >= 2


# ---------------------------------------------------------------------------
# État du job
# ---------------------------------------------------------------------------

_lock = threading.Lock()
_state: dict = {
    "running": False,
    "done": False,
    "log": deque(maxlen=500),
    "success": 0,
    "failed": 0,
    "total": 0,
    "processed": 0,
    # Marque le fichier fusionné comme "Custom" (tag global MKV + nom de piste)
    # pour que Rename Scene ajoute "Custom" après la source.
    "mark_custom": True,
}

# Tag global Matroska écrit par le Multi Audio Merger ; lu par Rename Scene.
CUSTOM_AUDIO_TAG = "HARVESTER_CUSTOM_AUDIO"

# Source dans un nom de release, après laquelle va « Custom » (convention P2P,
# comme build_scene_name) : « Amazon WEB-DL 1080p » → « Amazon WEB-DL Custom 1080p ».
_SOURCE_TOKEN_RE = re.compile(
    r"(?<![A-Za-z0-9])(?:WEB-DL|WEBRip|WEB|BluRay|Blu-Ray|BDRip|BRRip|HDLight|"
    r"HDTV|DVDRip|DVD|REMUX)(?![A-Za-z0-9-])",
    re.IGNORECASE,
)


def _with_custom_tag(stem: str) -> str:
    """Ajoute « Custom » après la source du nom ; inchangé sans source reconnue."""
    if re.search(r"(?<![A-Za-z0-9])Custom(?![A-Za-z0-9])", stem, re.IGNORECASE):
        return stem
    m = _SOURCE_TOKEN_RE.search(stem)
    if not m:
        return stem
    sep = "." if stem[m.end():m.end() + 1] == "." else " "
    return stem[:m.end()] + sep + "Custom" + stem[m.end():]


def get_multi_audio_status() -> dict:
    with _lock:
        return {
            "running": _state["running"],
            "done": _state["done"],
            "log": list(_state["log"]),
            "success": _state["success"],
            "failed": _state["failed"],
            "total": _state["total"],
            "processed": _state["processed"],
        }


def _log(msg: str) -> None:
    with _lock:
        _state["log"].append(msg)
    logger.info("[multi-audio] %s", msg)


# ---------------------------------------------------------------------------
# Data classes
# ---------------------------------------------------------------------------

@dataclass
class VideoInfo:
    path: Path
    width: int = 0
    height: int = 0
    video_bitrate: int = 0
    duration: float = 0.0
    audio_tracks: list = field(default_factory=list)
    subtitle_tracks: list = field(default_factory=list)
    file_size: int = 0
    fps: float = 0.0

    @property
    def quality_score(self) -> int:
        return self.width * self.height * (self.video_bitrate or 1)

    @property
    def quality_key(self) -> tuple:
        """Ordre de choix du fichier principal : résolution, puis débit vidéo."""
        return (self.width * self.height, self.video_bitrate or 0)


@dataclass
class MediaPair:
    files: dict = field(default_factory=dict)  # {lang_code: VideoInfo}
    match_key: str = ""
    match_type: str = ""

    @property
    def is_complete(self) -> bool:
        return len(self.files) >= 2

    @property
    def reference(self) -> Optional[VideoInfo]:
        if not self.files:
            return None
        return max(self.files.values(), key=lambda v: v.quality_key)

    @property
    def ref_lang(self) -> str:
        ref = self.reference
        return next((lang for lang, v in self.files.items() if v is ref), "")

    @property
    def secondaries(self) -> dict:
        """Dict {lang: VideoInfo} de toutes les pistes non-référence."""
        rl = self.ref_lang
        return {lang: v for lang, v in self.files.items() if lang != rl}


# ---------------------------------------------------------------------------
# ffprobe
# ---------------------------------------------------------------------------

_MIN_IO_RATE = 2_000_000  # octets/s : débit plancher toléré (disque très sollicité)


def _io_timeout(minimum: int, *paths) -> int:
    """Délai maximal (s) d'une commande qui lit ces fichiers en entier.

    Une limite fixe coupait des opérations saines : un film 4K de 15 Go sur un
    disque occupé (vérification de parité, transferts) dépasse vite 10 minutes.
    """
    total = 0
    for p in paths:
        try:
            total += Path(p).stat().st_size
        except OSError:
            pass
    return max(minimum, total // _MIN_IO_RATE)


def _run_ffprobe(filepath: Path) -> dict:
    cmd = ["ffprobe", "-v", "quiet", "-print_format", "json",
           "-show_format", "-show_streams", str(filepath)]
    try:
        result = subprocess.run(cmd, capture_output=True, text=True, check=True, timeout=60)
        return json.loads(result.stdout)
    except Exception as e:
        logger.debug("ffprobe failed for %s: %s", filepath, e)
        return {}


def _get_video_info(filepath: Path) -> VideoInfo:
    info = VideoInfo(path=filepath, file_size=filepath.stat().st_size)
    probe = _run_ffprobe(filepath)
    if not probe:
        return info
    fmt = probe.get("format", {})
    info.duration = float(fmt.get("duration", 0))
    for stream in probe.get("streams", []):
        ct = stream.get("codec_type", "")
        if ct == "video":
            # Pochette (PNG/JPEG en pièce jointe) : pas la vraie vidéo.
            if (stream.get("disposition") or {}).get("attached_pic"):
                continue
            if not info.fps:
                try:
                    num, _, den = (stream.get("r_frame_rate") or "0/1").partition("/")
                    info.fps = float(num) / float(den or 1)
                except (ValueError, ZeroDivisionError):
                    info.fps = 0.0
            info.width = int(stream.get("width", 0))
            info.height = int(stream.get("height", 0))
            br = stream.get("bit_rate")
            if br:
                info.video_bitrate = int(br)
            elif not info.video_bitrate:
                fmt_br = fmt.get("bit_rate")
                if fmt_br:
                    info.video_bitrate = int(fmt_br)
        elif ct == "audio":
            info.audio_tracks.append({
                "index": stream.get("index"),
                "codec": stream.get("codec_name", "unknown"),
                "channels": stream.get("channels", 0),
                "language": stream.get("tags", {}).get("language", "und"),
                "title": stream.get("tags", {}).get("title", ""),
                "bitrate": int(stream.get("bit_rate", 0)),
                "sample_rate": int(stream.get("sample_rate", 0) or 0),
                "channel_layout": stream.get("channel_layout", "") or "",
            })
        elif ct == "subtitle":
            info.subtitle_tracks.append({
                "index": stream.get("index"),
                "codec": stream.get("codec_name", "unknown"),
                "language": stream.get("tags", {}).get("language", "und"),
                "title": stream.get("tags", {}).get("title", ""),
            })
    return info


# ---------------------------------------------------------------------------
# Détection de langue & matching
# ---------------------------------------------------------------------------

def _detect_language(filename: str) -> Optional[str]:
    for lang, patterns in EDITION_PATTERNS.items():
        for pattern in patterns:
            if re.search(pattern, filename, re.IGNORECASE):
                return lang
    return None


def _detect_language_from_tracks(filepath: Path) -> Optional[str]:
    """Langue lue dans les tags des pistes audio (hors commentaire/AD).

    Retourne la langue seulement si toutes les pistes principales en ont une
    seule, connue : un fichier déjà multilingue reste ambigu.
    """
    probe = _run_ffprobe(filepath)
    langs = set()
    for stream in probe.get("streams", []):
        if stream.get("codec_type") != "audio":
            continue
        tags = stream.get("tags") or {}
        disp = stream.get("disposition") or {}
        props = {"language": tags.get("language", ""), "track_name": tags.get("title", ""),
                 "flag_commentary": disp.get("comment"),
                 "flag_visual_impaired": disp.get("visual_impaired")}
        if _is_extra_audio(props):
            continue
        langs.add(_base_lang(props))
    if len(langs) == 1:
        lang = langs.pop()
        if lang in EDITION_PATTERNS:
            return lang
    return None


def detect_file_language(path: Path, log: bool = False) -> Optional[str]:
    """Langue d'un fichier : marqueur du nom, sinon pistes audio, sinon « MULTi » → fr."""
    path = Path(path)
    lang = _detect_language(path.name)
    if lang is None:
        lang = _detect_language_from_tracks(path)
        if lang is not None and log:
            _log(tr("log.ma_lang_from_tracks", f_name=path.name, lang=lang))
    if lang is None and any(re.search(p, path.name, re.IGNORECASE) for p in _WEAK_FR_PATTERNS):
        lang = "fr"
    return lang


def _extract_episode_key(filename: str) -> Optional[str]:
    match = EPISODE_PATTERN.search(filename)
    if match:
        return f"S{int(match.group(1)):02d}E{int(match.group(2)):02d}"
    return None


def _normalize_title(filename: str) -> str:
    name = Path(filename).stem
    for patterns in (*EDITION_PATTERNS.values(), _WEAK_FR_PATTERNS):
        for pattern in patterns:
            name = re.sub(pattern, "", name, flags=re.IGNORECASE)
    tech_patterns = [
        r"\b\d{3,4}p\b", r"\bx26[45]\b", r"\b[Hh]\.?26[45]\b",
        r"\bHEVC\b", r"\bAVC\b", r"\bBlu-?[Rr]ay\b",
        r"\bWEB-?(?:DL|Rip)\b", r"\bRemux\b", r"\bHDR\d*\b",
        r"\bDV\b", r"\bDoVi\b", r"\bDTS(?:-HD)?(?:\.MA)?\b",
        r"\bTrueHD\b", r"\bAtmos\b", r"\bAAC\b", r"\bFLAC\b",
        r"\bAC3\b", r"\bEAC3\b", r"\b5\.1\b", r"\b7\.1\b",
        r"\b\d+bit\b", r"\[\w+\]", r"\(\w+\)",
    ]
    for pattern in tech_patterns:
        name = re.sub(pattern, "", name, flags=re.IGNORECASE)
    name = re.sub(r"[._\-]+", " ", name)
    return re.sub(r"\s+", " ", name).strip().lower()


_YEAR_PATTERN = re.compile(r"[(\[.\s_-]((?:19|20)\d{2})(?=[)\].\s_-]|$)")


def _pair_movies_by_year(detected: dict, match_types: dict) -> None:
    """Réunit deux films seuls (une langue chacun) de la même année.

    Seulement si l'année n'a que ces deux films isolés, en langues
    différentes : sinon on ne devine pas.
    """
    by_year: dict[str, list] = {}
    for key, lang_map in detected.items():
        if match_types.get(key) != "movie" or len(lang_map) != 1:
            continue
        path = next(iter(lang_map.values()))
        m = _YEAR_PATTERN.search(Path(path).stem)
        if m:
            by_year.setdefault(m.group(1), []).append(key)
    for year, keys in by_year.items():
        if len(keys) != 2:
            continue
        k0, k1 = keys
        (l0, p0), = detected[k0].items()
        (l1, p1), = detected[k1].items()
        if l0 == l1:
            continue
        detected[k0][l1] = p1
        del detected[k1]
        _log(tr("log.ma_paired_by_year", year=year, f0=Path(p0).name, f1=Path(p1).name))


def _find_pairs(directory: Path, default_lang: str = "en") -> list:
    mkv_files = sorted(
        f for f in directory.iterdir()
        if f.is_file() and f.suffix.lower() in VIDEO_EXTENSIONS
    )
    if not mkv_files:
        return []

    # Pass 1: group files by episode/title key, recording detected langs and undetected
    detected: dict[str, dict[str, Path]] = {}   # key → {lang: path}
    undetected: dict[str, list[Path]] = {}       # key → [path, ...]
    match_types: dict[str, str] = {}

    for f in mkv_files:
        ep_key = _extract_episode_key(f.name)
        if ep_key:
            key, mt = ep_key, "series"
        else:
            key, mt = _normalize_title(f.name), "movie"
        match_types.setdefault(key, mt)

        lang = detect_file_language(f, log=True)
        if lang is not None:
            detected.setdefault(key, {})[lang] = f
        else:
            undetected.setdefault(key, []).append(f)

    # Pass 2: assign languages to undetected files where possible
    for key, undetected_files in undetected.items():
        detected_langs = detected.get(key, {})

        if len(undetected_files) == 1 and detected_langs and default_lang not in detected_langs:
            # One undetected alongside a detected partner — assign default_lang
            f = undetected_files[0]
            _log(tr("log.ma_lang_default", f_name=f.name, default_lang=default_lang))
            detected.setdefault(key, {})[default_lang] = f

        elif len(undetected_files) == 1 and detected_langs and default_lang in detected_langs:
            # default_lang already taken — try French heuristic for the undetected file
            f = undetected_files[0]
            if _looks_french(f.name) and "fr" not in detected_langs:
                _log(tr("log.ma_lang_fr_title", f_name=f.name))
                detected.setdefault(key, {})["fr"] = f
            else:
                _log(tr("log.ma_lang_skipped", f_name=f.name))

        elif len(undetected_files) == 2 and not detected_langs:
            # Both files undetected — use French heuristic to distinguish FR from default_lang
            f0, f1 = undetected_files
            f0_fr, f1_fr = _looks_french(f0.name), _looks_french(f1.name)
            if f0_fr ^ f1_fr:
                fr_file, other_file = (f0, f1) if f0_fr else (f1, f0)
                _log(tr("log.ma_lang_fr_title", f_name=fr_file.name))
                _log(tr("log.ma_lang_default", default_lang=default_lang, f_name=other_file.name))
                detected.setdefault(key, {})["fr"] = fr_file
                detected.setdefault(key, {})[default_lang] = other_file
            else:
                for f in undetected_files:
                    _log(tr("log.ma_lang_skipped", f_name=f.name))

        else:
            for f in undetected_files:
                _log(tr("log.ma_lang_skipped", f_name=f.name))

    # Pass 2b: films au titre traduit (« Adventures in Babysitting » / « Escapades
    # d'un soir ») : deux films seuls de la même année, en langues différentes.
    _pair_movies_by_year(detected, match_types)

    # Pass 3: build MediaPair objects
    pairs_dict: dict[str, MediaPair] = {}
    for key, lang_map in detected.items():
        pair = MediaPair(match_key=key, match_type=match_types.get(key, "movie"))
        for lang, path in lang_map.items():
            info = _get_video_info(path)
            if lang in pair.files:
                _log(tr("log.ma_lang_duplicate", lang=lang.upper(), name=key, path_name=path.name))
                continue
            pair.files[lang] = info
        pairs_dict[key] = pair

    complete = []
    for key, pair in sorted(pairs_dict.items()):
        if pair.is_complete:
            complete.append(pair)
        elif pair.files:
            langs = [lang.upper() for lang in pair.files]
            _log(tr("log.ma_only_langs", name=key, langs=", ".join(langs)))
    return complete


# ---------------------------------------------------------------------------
# TMDB original-language lookup
# ---------------------------------------------------------------------------

def _extract_search_title(d: Path) -> str:
    """Extract a searchable title from a directory for TMDB lookup."""
    try:
        for f in sorted(d.iterdir()):
            if f.suffix.lower() == ".mkv":
                m = EPISODE_PATTERN.search(f.name)
                if m:
                    title = f.name[:m.start()].strip(" ._-")
                    title = re.sub(r"[._\-]+", " ", title).strip()
                    if title:
                        return title
    except OSError:
        pass
    name = d.name
    if re.search(r"\bSeason\s*\d+\b|\bS\d{1,2}$", name, re.IGNORECASE):
        name = d.parent.name
    name = re.sub(r"\(\d{4}\)", "", name)
    name = re.sub(r"\b(19|20)\d{2}\b", "", name)
    name = re.sub(r"[._\-]+", " ", name).strip()
    return name


def _tmdb_original_language(title: str, api_key: str) -> Optional[str]:
    """Query TMDB multi-search and return the original_language of the best result."""
    if not api_key or not title:
        return None
    try:
        import urllib.request
        import urllib.parse
        params = urllib.parse.urlencode({
            "api_key": api_key,
            "query": title,
            "language": "en-US",
        })
        url = f"https://api.themoviedb.org/3/search/multi?{params}"
        with urllib.request.urlopen(url, timeout=5) as resp:
            data = json.loads(resp.read().decode())
        results = [r for r in data.get("results", [])
                   if r.get("media_type") in ("movie", "tv")]
        if results:
            lang = results[0].get("original_language", "")
            if lang and 2 <= len(lang) <= 3:
                return lang
    except Exception as e:
        logger.debug("[multi-audio] TMDB lookup '%s': %s", title, e)
    return None


# ---------------------------------------------------------------------------
# Audio sync & muxing
# ---------------------------------------------------------------------------

_ENVELOPE_RATE = 20.0   # frames/sec → 50ms résolution (8000 / 20 = 400 samples)
_SPEECH_BAND_AF = "highpass=f=200,lowpass=f=3500,aresample=8000"  # filtre voix pour xcorr sur films atmosphériques


def _parse_timecode(s: str) -> float:
    """Parse 'HH:MM:SS.mmm', 'MM:SS.mmm' or plain seconds to float seconds."""
    s = s.strip()
    parts = s.split(":")
    try:
        if len(parts) == 3:
            return int(parts[0]) * 3600 + int(parts[1]) * 60 + float(parts[2])
        if len(parts) == 2:
            return int(parts[0]) * 60 + float(parts[1])
        return float(s)
    except (ValueError, IndexError):
        return float(s)


def _compute_energy_envelope(path: Path, start_sec: float, duration_sec: float,
                              af_filter: str = ""):
    """Extrait l'enveloppe d'énergie RMS (50ms/fenêtre → 20 valeurs/sec).

    Indépendante de la langue : les patterns loudness/silence sont identiques
    entre les versions FR et EN d'un même épisode.
    af_filter : chaîne ffmpeg -af optionnelle (ex: _SPEECH_BAND_AF pour filtrer sur les voix).
    """
    cmd = [
        "ffmpeg", "-y",
        "-ss", f"{start_sec:.3f}", "-t", f"{duration_sec:.3f}",
        "-i", str(path),
        "-ac", "1",
    ]
    if af_filter:
        cmd.extend(["-af", af_filter])
    else:
        cmd.extend(["-ar", "8000"])
    cmd.extend(["-f", "s16le", "pipe:1"])
    try:
        result = subprocess.run(cmd, capture_output=True, timeout=60)
        if result.returncode != 0 or not result.stdout:
            return None
        import numpy as np
        pcm = np.frombuffer(result.stdout, dtype=np.int16).astype(np.float32)
        w = int(8000 / _ENVELOPE_RATE)  # 400 samples = 50ms @ 8kHz
        n_win = len(pcm) // w
        if n_win < 50:
            return None
        return np.sqrt(np.mean(pcm[:n_win * w].reshape(n_win, w) ** 2, axis=1))
    except Exception as exc:
        logger.debug("Energy envelope failed (%s): %s", path.name, exc)
        return None


def _compute_vad_signal(path: Path, start_sec: float, duration_sec: float):
    """Binary VAD signal: 1=speech-like, 0=silence/music.

    Thresholds the speech-band energy envelope at the 30th percentile so that
    the top 70 % of frames are marked as speech.  Correlating binary patterns
    is robust when FR and EN have different music/effects (dubbed series,
    different broadcast packages) since only the rhythm of speech matters.
    """
    env = _compute_energy_envelope(path, start_sec, duration_sec, af_filter=_SPEECH_BAND_AF)
    if env is None:
        return None
    import numpy as np
    threshold = np.percentile(env, 30)
    return (env > threshold).astype(np.float32)


def _xcorr_envelope(ref_env, sec_env, max_search_sec: float) -> tuple[float, float]:
    """Cross-corrélation normalisée sur enveloppes d'énergie.

    Retourne (offset_sec, peak_strength) :
      - offset_sec  : positif = sec en avance sur ref. 0.0 si hors ±max_search_sec.
      - peak_strength : max |corr| normalisé [0..1] — indicateur de confiance.

    Les enveloppes sont centrées (demean) avant la corrélation pour éviter que la
    composante DC (toujours positive sur le RMS) domine le lag 0 et masque les vrais pics.
    """
    import numpy as np
    ENVELOPE_RATE = _ENVELOPE_RATE
    # Centrer pour supprimer la dominance DC (bug classique sur signaux toujours positifs)
    ref_c = ref_env - np.mean(ref_env)
    sec_c = sec_env - np.mean(sec_env)
    ref_n = ref_c / (np.max(np.abs(ref_c)) + 1e-8)
    sec_n = sec_c / (np.max(np.abs(sec_c)) + 1e-8)
    n = len(ref_n) + len(sec_n) - 1
    fft_size = 1 << (n - 1).bit_length()
    R = np.fft.rfft(ref_n, fft_size) * np.conj(np.fft.rfft(sec_n, fft_size))
    corr = np.fft.irfft(R)
    peak = int(np.argmax(np.abs(corr)))
    if peak > fft_size // 2:
        peak -= fft_size
    offset = peak / ENVELOPE_RATE
    peak_strength = float(np.abs(corr[peak]) / (np.sum(corr ** 2) ** 0.5 + 1e-12))
    if abs(offset) > max_search_sec:
        return 0.0, peak_strength
    return offset, peak_strength


def _extract_merged_track_envelope(
    path: Path, audio_track_idx: int, start_sec: float, duration_sec: float,
    af_filter: str = "",
):
    """Extrait l'enveloppe d'énergie d'une piste audio spécifique du fichier fusionné.

    af_filter : chaîne ffmpeg -af complète (ex: "highpass=f=120,lowpass=f=500,aresample=8000").
    Utile pour isoler une bande partagée entre pistes EN/FR et exclure les voix et le LFE.
    """
    cmd = [
        "ffmpeg", "-y",
        "-ss", f"{start_sec:.3f}", "-t", f"{duration_sec:.3f}",
        "-i", str(path),
        "-map", f"0:a:{audio_track_idx}",
        "-ac", "1",
    ]
    if af_filter:
        cmd.extend(["-af", af_filter])
    else:
        cmd.extend(["-ar", "8000"])
    cmd.extend(["-f", "s16le", "pipe:1"])
    try:
        result = subprocess.run(cmd, capture_output=True, timeout=120)
        if result.returncode != 0 or not result.stdout:
            return None
        import numpy as np
        pcm = np.frombuffer(result.stdout, dtype=np.int16).astype(np.float32)
        w = int(8000 / _ENVELOPE_RATE)
        n_win = len(pcm) // w
        if n_win < 50:
            return None
        return np.sqrt(np.mean(pcm[:n_win * w].reshape(n_win, w) ** 2, axis=1))
    except Exception as exc:
        logger.debug("Merged track envelope failed (track %d): %s", audio_track_idx, exc)
        return None


def _analyze_audio_sync(ref_path: Path, sec_path: Path,
                         ref_duration: float, sec_duration: float) -> tuple[float, float]:
    """Détecte l'offset initial et le facteur de vitesse entre deux fichiers.

    Étape 1 — offset initial : cross-corrélation sur le début des fichiers.
               offset > 0 = sec en avance → retarder de offset s (--sync +N ms)
               offset < 0 = sec en retard  → avancer de |offset| s (--sync -N ms)

    Étape 2 — facteur de vitesse :
      • Grande dérive (>0.5%, ex. PAL/NTSC) : ratio des durées totales.
      • Petite dérive (<0.5%) : deux corrélations (début + milieu) pour mesurer
        directement la dérive accumulée → speed = 1 - drift/mid_t.
        Évite de confondre la différence d'intro avec une vraie dérive de vitesse.

    Retourne (0.0, 1.0) si numpy est absent ou si l'analyse échoue.
    """
    try:
        import numpy  # noqa: F401  (test de disponibilité)
    except ImportError:
        logger.warning("numpy non disponible — sync audio désactivé")
        return 0.0, 1.0

    SEARCH_SEC = 30.0
    DRIFT_SEARCH = 30.0   # élargi : à 70% du fichier la dérive accumulée peut dépasser 20s
    WINDOW_SEC = 120.0

    # ── Étape 1 : offset au début du fichier ─────────────────────────────────
    ref_env0 = _compute_energy_envelope(ref_path, 0, WINDOW_SEC)
    sec_env0 = _compute_energy_envelope(sec_path, 0, WINDOW_SEC + SEARCH_SEC * 2)

    if ref_env0 is None or sec_env0 is None or len(ref_env0) < 50 or len(sec_env0) < 50:
        logger.debug("Enveloppe début indisponible — offset=0, vitesse=1.0")
        return 0.0, 1.0

    offset_0, _ = _xcorr_envelope(ref_env0, sec_env0, SEARCH_SEC)

    # ── Étape 2a : grande dérive → ratio de durées (PAL/NTSC, >0.5%) ────────
    if ref_duration > 0 and sec_duration > 0:
        d_speed = sec_duration / ref_duration
        if abs(d_speed - 1.0) > 0.005:
            if 0.90 <= d_speed <= 1.10:
                return offset_0, d_speed
            logger.warning("Facteur de vitesse suspect (%.4f) — ignoré", d_speed)
            return offset_0, 1.0

    # ── Étape 2b : petite dérive → corrélation à 70% du fichier ────────────
    mid_t = min(ref_duration * 0.70, 70 * 60.0)
    sec_mid = mid_t - offset_0

    if (mid_t < WINDOW_SEC * 2
            or mid_t + WINDOW_SEC > ref_duration
            or sec_mid < 0
            or sec_mid + WINDOW_SEC + DRIFT_SEARCH * 2 > sec_duration):
        return offset_0, 1.0

    ref_env_mid = _compute_energy_envelope(ref_path, mid_t, WINDOW_SEC)
    sec_env_mid = _compute_energy_envelope(sec_path, sec_mid, WINDOW_SEC + DRIFT_SEARCH * 2)

    if ref_env_mid is None or sec_env_mid is None or len(ref_env_mid) < 50 or len(sec_env_mid) < 50:
        logger.debug("Enveloppe milieu indisponible — vitesse=1.0")
        return offset_0, 1.0

    # drift > 0 : sec plus en avance qu'attendu → ralentir (speed < 1)
    # drift < 0 : sec moins en avance = en retard → accélérer (speed > 1)
    drift, _ = _xcorr_envelope(ref_env_mid, sec_env_mid, DRIFT_SEARCH)
    speed = 1.0 - drift / mid_t
    logger.debug("Dérive mesurée à %.0fmin : %+.2fs → vitesse %.6f", mid_t / 60, drift, speed)

    if not (0.90 <= speed <= 1.10):
        logger.warning("Vitesse dérivée suspecte (%.4f) — ignorée", speed)
        return offset_0, 1.0

    return offset_0, speed


def _robust_linear_fit(
    points: list[tuple[float, float]],
    weights: Optional[list[float]] = None,
) -> tuple[float, float]:
    """Theil-Sen robust estimator: median pairwise slopes + median intercept.

    Robust to ~50 % outlier points (spurious xcorr peaks).
    Returns (slope, intercept) such that y ≈ slope * x + intercept.
    """
    import numpy as np
    n = len(points)
    if n < 2:
        return 1.0, 0.0
    xs = np.array([p[0] for p in points], dtype=np.float64)
    ys = np.array([p[1] for p in points], dtype=np.float64)
    slopes = []
    for i in range(n):
        for j in range(i + 1, n):
            dx = xs[j] - xs[i]
            if abs(dx) > 0.5:
                slopes.append(float((ys[j] - ys[i]) / dx))
    if not slopes:
        return 1.0, 0.0
    slope = float(np.median(slopes))
    intercept = float(np.median(ys - slope * xs))
    return slope, intercept


def _analyze_multi_segment_sync(
    ref_path: Path, sec_path: Path,
    ref_duration: float, sec_duration: float,
    hint_offset_ms: float = 0.0,
    hint_atempo: float = 0.0,
) -> tuple[float, list]:
    """Multi-point xcorr: detect variable-speed drift automatically.

    Probes at N equally-spaced points (15%–85% of file) and computes per-segment
    atempo values.  For each probe at EN time t_en:
        t_fr_actual = (t_en - offset_0) - drift
    where drift < 0 when FR has run faster than expected.

    hint_offset_ms : known initial offset (ms) measured externally (e.g. Audition).
        When provided, the initial xcorr is skipped and this value is used directly as
        offset_0.  Probes still run with the correctly-positioned sec_center, which
        dramatically improves confidence on dubbed content with different intros/outros.

    Returns (offset_sec, segments) where segments is ready for _apply_segmented_correction.
    Returns (offset, []) on analysis failure — caller should fall back to constant speed.
    """
    try:
        import numpy as np  # noqa: F401
    except ImportError:
        return 0.0, []

    SEARCH_SEC  = 30.0
    DRIFT_SEARCH = 45.0
    WINDOW_SEC  = 90.0
    # ~1 probe per 10 min, min 3, max 8
    n_probes = max(3, min(8, int(ref_duration / 600)))

    # ── Step 1: initial offset ────────────────────────────────────────────────
    if hint_offset_ms != 0.0:
        # User-supplied offset: skip xcorr entirely and use it as-is.
        # Set conf0=1.0 so tier initial-offset xcorrs don't accidentally override it
        # (they're unreliable when intro/outro content differs between files).
        offset_0 = hint_offset_ms / 1000.0
        conf0 = 1.0
        _log(tr("log.ma_offset_manual", offset_0=f"{offset_0:+.3f}"))
        # If atempo is also known, skip all xcorr and return a single segment directly.
        if hint_atempo != 0.0:
            _log(tr("log.ma_speed_manual", hint_atempo=f"{hint_atempo:.5f}"))
            drift_pct = abs(hint_atempo - 1.0) * 100
            _log(tr("log.ma_one_segment"))
            _log(tr("log.ma_seg1", hint_atempo=f"{hint_atempo:.5f}", drift_pct=f"{drift_pct:.3f}"))
            return offset_0, [{"fr_start": 0.0, "fr_end": None, "atempo": hint_atempo}]
    else:
        ref_env0 = _compute_energy_envelope(ref_path, 0, WINDOW_SEC)
        sec_env0 = _compute_energy_envelope(sec_path, 0, WINDOW_SEC + SEARCH_SEC * 2)
        if ref_env0 is None or sec_env0 is None or len(ref_env0) < 50 or len(sec_env0) < 50:
            _log(tr("log.ma_multiseg_no_env"))
            return 0.0, []

        offset_0, conf0 = _xcorr_envelope(ref_env0, sec_env0, SEARCH_SEC)
        _log(tr("log.ma_offset_initial", offset_0=f"{offset_0:+.3f}", conf0=f"{conf0:.3f}"))

    # ── Step 2: probes at n_probes equally-spaced points (15%–85%) ───────────
    probe_times = [
        ref_duration * (0.15 + 0.78 * i / max(n_probes - 1, 1))
        for i in range(n_probes)
    ]

    MIN_CONF = 0.10  # probes below this are likely false peaks — discarded

    # Ratio durée sec/ref : corrige la position des probes quand la vitesse diverge
    # significativement (ex: 3.3%). Sans ça, à 28min la position EN est décalée de
    # 55s, ce qui dépasse DRIFT_SEARCH=45s et rend l'xcorr impossible.
    speed_ratio = sec_duration / ref_duration if ref_duration > 0 else 1.0

    # All probe results across every tier — used for regression fallback when dubbed
    # content causes initial xcorr failure (different network intros, recaps, cold opens).
    all_candidates: list[tuple[float, float, float]] = []

    def _run_probes(
        af: str = "", vad: bool = False, min_conf: float = MIN_CONF,
    ) -> tuple[list[tuple[float, float, float]], list[tuple[float, float, float]]]:
        """Run all probe positions — full-spectrum, speech-band, low-freq, or binary VAD.

        Returns (passing, all_in_tier):
          passing     — probes at or above min_conf
          all_in_tier — every probe including low-confidence, for regression fallback
        """
        if vad:
            tag = " [VAD]"
        elif af and "lowpass=f=200" in af:
            tag = " [basses]"
        elif af:
            tag = " [voix]"
        else:
            tag = ""
        found: list[tuple[float, float, float]] = []
        tier_cands: list[tuple[float, float, float]] = []
        for t_en in probe_times:
            sec_center = t_en * speed_ratio - offset_0
            if (t_en + WINDOW_SEC > ref_duration
                    or sec_center < 0
                    or sec_center + WINDOW_SEC + DRIFT_SEARCH * 2 > sec_duration):
                continue
            if vad:
                ref_env = _compute_vad_signal(ref_path, t_en, WINDOW_SEC)
                sec_env = _compute_vad_signal(sec_path, sec_center,
                                              WINDOW_SEC + DRIFT_SEARCH * 2)
            else:
                ref_env = _compute_energy_envelope(ref_path, t_en, WINDOW_SEC, af_filter=af)
                sec_env = _compute_energy_envelope(sec_path, sec_center,
                                                   WINDOW_SEC + DRIFT_SEARCH * 2, af_filter=af)
            if ref_env is None or sec_env is None or len(ref_env) < 50 or len(sec_env) < 50:
                continue
            mins = int(t_en // 60)
            if not vad:
                ref_cv = float(np.std(ref_env) / (np.mean(ref_env) + 1e-8))
                if ref_cv < 0.12:
                    _log(tr("log.ma_probe_flat", mins=mins, tag=tag, ref_cv=f"{ref_cv:.3f}"))
                    continue
            drift, conf = _xcorr_envelope(ref_env, sec_env, DRIFT_SEARCH)
            t_fr = sec_center - drift
            tier_cands.append((t_en, t_fr, conf))
            if conf < min_conf:
                _log(tr("log.ma_probe_lowconf", mins=mins, tag=tag, conf=f"{conf:.3f}", min_conf=min_conf))
                continue
            found.append((t_en, t_fr, conf))
            _log(f"  Probe @{mins}min{tag}: FR src={t_fr:.1f}s drift={drift:+.3f}s conf={conf:.3f}")
        return found, tier_cands

    probes, _cands = _run_probes()
    all_candidates.extend(_cands)

    # Tier 2: speech-band filter — films with atmospheric audio/score
    if len(probes) < max(2, n_probes // 2):
        _log(tr("log.ma_few_probes_voice", v=len(probes), n_probes=n_probes))
        ref_env0_sb = _compute_energy_envelope(ref_path, 0, WINDOW_SEC,
                                                af_filter=_SPEECH_BAND_AF)
        sec_env0_sb = _compute_energy_envelope(sec_path, 0, WINDOW_SEC + SEARCH_SEC * 2,
                                                af_filter=_SPEECH_BAND_AF)
        if (ref_env0_sb is not None and sec_env0_sb is not None
                and len(ref_env0_sb) >= 50 and len(sec_env0_sb) >= 50):
            off_sb, conf_sb = _xcorr_envelope(ref_env0_sb, sec_env0_sb, SEARCH_SEC)
            if conf_sb > conf0:
                offset_0 = off_sb
                _log(tr("log.ma_offset_voice", offset_0=f"{offset_0:+.3f}", conf_sb=f"{conf_sb:.3f}"))
        probes_sb, _cands = _run_probes(af=_SPEECH_BAND_AF)
        all_candidates.extend(_cands)
        if probes_sb:
            probes = probes_sb

    # Tier 3: low-frequency band (40–200 Hz) — music bass lines and effects are
    # identical between the original and dub; only dialogue has been replaced.
    _LOW_FREQ_AF = "highpass=f=40,lowpass=f=200,aresample=8000"
    if len(probes) < max(2, n_probes // 2):
        _log(tr("log.ma_few_probes_bass", v=len(probes), n_probes=n_probes))
        ref_env0_lf = _compute_energy_envelope(ref_path, 0, WINDOW_SEC,
                                                af_filter=_LOW_FREQ_AF)
        sec_env0_lf = _compute_energy_envelope(sec_path, 0, WINDOW_SEC + SEARCH_SEC * 2,
                                                af_filter=_LOW_FREQ_AF)
        if (ref_env0_lf is not None and sec_env0_lf is not None
                and len(ref_env0_lf) >= 50 and len(sec_env0_lf) >= 50):
            off_lf, conf_lf = _xcorr_envelope(ref_env0_lf, sec_env0_lf, SEARCH_SEC)
            if conf_lf > conf0:
                offset_0 = off_lf
                _log(tr("log.ma_offset_bass", offset_0=f"{offset_0:+.3f}", conf_lf=f"{conf_lf:.3f}"))
        probes_lf, _cands = _run_probes(af=_LOW_FREQ_AF)
        all_candidates.extend(_cands)
        if probes_lf:
            probes = probes_lf

    # Tier 4: binary VAD signal — dubbed content where FR/EN have different music/effects.
    # Correlates the *rhythm* of speech rather than its energy level.
    # Uses ±60 s initial search to handle series with different intro/recap lengths.
    # MIN_CONF lowered to 0.07 — VAD on dubbed content yields weaker but valid peaks.
    if len(probes) < max(2, n_probes // 2):
        _log(tr("log.ma_retry_vad"))
        VAD_SEARCH = 60.0
        ref_vad0 = _compute_vad_signal(ref_path, 0, WINDOW_SEC)
        sec_vad0 = _compute_vad_signal(sec_path, 0, WINDOW_SEC + VAD_SEARCH * 2)
        if (ref_vad0 is not None and sec_vad0 is not None
                and len(ref_vad0) >= 50 and len(sec_vad0) >= 50):
            off_vad, conf_vad = _xcorr_envelope(ref_vad0, sec_vad0, VAD_SEARCH)
            if conf_vad > conf0:
                offset_0 = off_vad
                _log(tr("log.ma_offset_vad", offset_0=f"{offset_0:+.3f}", conf_vad=f"{conf_vad:.3f}"))
        probes_vad, _cands = _run_probes(vad=True, min_conf=0.07)
        all_candidates.extend(_cands)
        if probes_vad:
            probes = probes_vad

    # Hint refinement: when an offset hint was provided and probes passed with good
    # confidence, refine offset_0 via linear regression on those probes.
    # The hint positions probes correctly; the regression then extracts the exact offset
    # from the measured (t_ref, t_sec) pairs — correcting a hint that's off by tens to
    # hundreds of ms without any extra xcorr passes.
    if hint_offset_ms != 0.0 and len(probes) >= max(2, n_probes // 2):
        pts_r = [(t, f) for t, f, _ in probes]
        ws_r  = [c for _, _, c in probes]
        slope_r, intercept_r = _robust_linear_fit(pts_r, ws_r)
        if 0.90 <= slope_r <= 1.10:
            refined = -intercept_r / slope_r if abs(slope_r) > 0.01 else 0.0
            # Sanity: refuse correction that's more than 30 s away from the hint
            if abs(refined - offset_0) <= 30.0:
                delta = refined - offset_0
                _log(tr("log.ma_offset_refined", v=len(probes), refined=f"{refined:+.3f}", delta=f"{delta:+.3f}", slope_r=f"{slope_r:.5f}"))
                offset_0 = refined

    # Regression fallback: infer offset_0 from accumulated low-confidence candidates.
    # Handles dubbed series where the first 90 s has completely different content
    # (network cards, recaps, cold opens in different languages) so all xcorr tiers
    # fail for the initial offset. Multiple mid-episode probes with conf < threshold
    # but consistent drift patterns can still triangulate the correct offset via a
    # robust median-slope linear fit (Theil-Sen estimator).
    # Triggered only when fewer probes than needed passed the confidence threshold.
    _reg_slope: Optional[float] = None
    _reg_intercept: Optional[float] = None
    if len(probes) < max(2, n_probes // 2) and len(all_candidates) >= 3:
        import numpy as np  # noqa: F401
        MIN_CAND_CONF = 0.035
        cand_by_t: dict[float, tuple[float, float, float]] = {}
        for t, f, c in all_candidates:
            if c >= MIN_CAND_CONF and (t not in cand_by_t or c > cand_by_t[t][2]):
                cand_by_t[t] = (t, f, c)
        unique_cands = list(cand_by_t.values())
        if len(unique_cands) >= 3:
            pts = [(t, f) for t, f, _ in unique_cands]
            ws = [c for _, _, c in unique_cands]
            slope, intercept = _robust_linear_fit(pts, ws)
            if 0.90 <= slope <= 1.10:
                reg_offset = -intercept / slope if abs(slope) > 0.01 else 0.0
                if -120.0 <= reg_offset <= 120.0:
                    avg_conf = sum(ws) / len(ws)
                    _reg_slope = slope
                    _reg_intercept = intercept
                    if hint_offset_ms != 0.0:
                        # Hint provided — trust it for offset; only take the slope
                        # (speed estimate) from the regression.  Overwriting offset_0
                        # here would defeat the purpose of the hint.
                        _log(tr("log.ma_reg_keep_hint", v=len(unique_cands), slope=f"{slope:.5f}", avg_conf=f"{avg_conf:.3f}", offset_0=f"{offset_0:+.3f}"))
                    else:
                        _log(tr("log.ma_reg_inferred", v=len(unique_cands), slope=f"{slope:.5f}", reg_offset=f"{reg_offset:+.3f}", avg_conf=f"{avg_conf:.3f}"))
                        offset_0 = reg_offset

    # Prune passing probes that deviate too far from the regression line.
    # A large deviation means xcorr latched onto a spurious peak — using it as a
    # segment boundary would corrupt the atempo (e.g. a VAD probe just above 0.07
    # but 25 s off anchors a single-segment atempo that drifts throughout the episode).
    if _reg_slope is not None and _reg_intercept is not None and probes:
        REG_OUTLIER_SEC = 20.0
        pruned: list[tuple[float, float, float]] = []
        for t, f, c in probes:
            expected = _reg_slope * t + _reg_intercept
            if abs(f - expected) <= REG_OUTLIER_SEC:
                pruned.append((t, f, c))
            else:
                _log(tr("log.ma_probe_outlier", v=int(t // 60), f=f"{f:.1f}", expected=f"{expected:.1f}", v2=f"{abs(f - expected):.1f}", REG_OUTLIER_SEC=f"{REG_OUTLIER_SEC:.0f}"))
        probes = pruned

    if not probes:
        if _reg_slope is not None:
            # No valid probes remain but regression succeeded — synthesize a probe at
            # mid-episode so segment boundaries use the regression-derived speed.
            mid_t = ref_duration * 0.5
            mid_f = _reg_slope * (mid_t - offset_0)
            _log(tr("log.ma_probe_synth_reg", v=int(mid_t // 60), mid_f=f"{mid_f:.1f}", reg_slope=f"{_reg_slope:.5f}"))
            probes = [(mid_t, mid_f, 0.0)]
        elif hint_offset_ms != 0.0:
            # Hint provided but no regression data — use file duration ratio as speed
            mid_t = ref_duration * 0.5
            mid_f = speed_ratio * (mid_t - offset_0)
            _log(tr("log.ma_probe_synth_hint", v=int(mid_t // 60), mid_f=f"{mid_f:.1f}", speed_ratio=f"{speed_ratio:.5f}"))
            probes = [(mid_t, mid_f, 0.0)]
        else:
            _log(tr("log.ma_multiseg_no_probe"))
            return offset_0, []

    # ── Step 3: build segments from consecutive boundaries ────────────────────
    # boundaries: [(en_time, fr_src_time), ...]
    boundaries = [(offset_0, 0.0)] + [(t_en, t_fr) for t_en, t_fr, _ in probes]

    segments: list[dict] = []
    for i in range(len(boundaries) - 1):
        en_start, fr_start = boundaries[i]
        en_end,   fr_end   = boundaries[i + 1]
        en_dur = en_end - en_start
        fr_dur = fr_end - fr_start
        if en_dur <= 0:
            continue
        atempo = fr_dur / en_dur
        if not (0.90 <= atempo <= 1.10):
            _log(f"  ⚠️ Multi-seg: atempo={atempo:.4f} suspect (seg {i+1}), fallback")
            return offset_0, []
        segments.append({"fr_start": fr_start, "fr_end": fr_end, "atempo": atempo})

    # Extend last segment to EOF with same speed
    if segments:
        segments.append({
            "fr_start": segments[-1]["fr_end"],
            "fr_end":   None,
            "atempo":   segments[-1]["atempo"],
        })

    # Log segment summary
    _log(tr("log.ma_segments_detected", v=len(segments)))
    for j, seg in enumerate(segments):
        fr_end_str = f"{seg['fr_end']:.0f}s" if seg["fr_end"] is not None else "fin"
        drift_pct  = abs(seg["atempo"] - 1.0) * 100
        _log(f"    Seg {j+1}: FR {seg['fr_start']:.0f}→{fr_end_str}"
             f" | atempo={seg['atempo']:.5f}x ({drift_pct:.3f}%)")

    return offset_0, segments


def _compute_segments(sync_points: list, prev_offset_sec: float, prev_speed: float) -> list:
    """Compute FR source segments from Audition sync-point measurements.

    sync_points : [{'en': float_sec, 'fr': float_sec}, ...]
                  Timestamps in the merged output file (EN=reference track, FR=secondary track).
    prev_offset_sec : delay applied to FR in the previous merge (mkvmerge --sync value / 1000).
    prev_speed      : atempo factor applied to FR source in the previous merge.

    Returns list of dicts:
        {'fr_start': float, 'fr_end': float|None, 'atempo': float}
    The last segment always has fr_end=None (runs to EOF).
    """
    # Convert FR merged positions → FR source positions
    #   FR_source = (FR_merged_time - prev_offset_sec) * prev_speed
    boundaries = [(prev_offset_sec, 0.0)]  # implied start: at EN=offset, FR source=0
    for pt in sync_points:
        fr_src = (pt["fr"] - prev_offset_sec) * prev_speed
        boundaries.append((pt["en"], fr_src))

    segments = []
    for i in range(len(boundaries) - 1):
        en_start, fr_start = boundaries[i]
        en_end, fr_end = boundaries[i + 1]
        en_dur = en_end - en_start
        fr_dur = fr_end - fr_start
        if en_dur <= 0:
            logger.warning("Segment %d: en_dur=%.3fs <= 0, ignoré", i, en_dur)
            continue
        atempo = fr_dur / en_dur
        segments.append({"fr_start": fr_start, "fr_end": fr_end, "atempo": atempo})

    # Extend last segment to end of file with the same speed
    if segments:
        last_atempo = segments[-1]["atempo"]
        last_fr_start = segments[-1]["fr_end"]
        segments.append({"fr_start": last_fr_start, "fr_end": None, "atempo": last_atempo})

    return segments


def _apply_segmented_correction(source_path: Path, segments: list,
                                 output_path: Path, tmp_dir: Path, lang: str) -> bool:
    """Extract + atempo each FR source segment, then concat to output_path."""

    # When all segments share the same speed, a single ffmpeg pass is simpler,
    # faster, and avoids multi-channel AAC re-encoding issues during concat.
    first_atempo = segments[0]["atempo"]
    if all(abs(s["atempo"] - first_atempo) < 1e-5 for s in segments):
        _log(tr("log.ma_uniform_speed", lang=lang.upper(), first_atempo=f"{first_atempo:.5f}"))
        cmd = ["ffmpeg", "-y"]
        if segments[0]["fr_start"] > 0.01:
            cmd.extend(["-ss", f"{segments[0]['fr_start']:.3f}"])
        cmd.extend([
            "-i", str(source_path), "-map", "0:a", "-vn",
            "-af", f"atempo={first_atempo:.6f}",
            "-c:a", "aac", "-b:a", "192k",
            str(output_path),
        ])
        try:
            result = subprocess.run(cmd, capture_output=True, text=True,
                                    timeout=_io_timeout(600, source_path))
            if result.returncode != 0:
                _log(f"  ❌ ({lang.upper()}) ffmpeg: {result.stderr[-300:]}")
                return False
            return True
        except subprocess.TimeoutExpired:
            _log(f"  ❌ ({lang.upper()}) timeout")
            return False

    seg_files = []
    for i, seg in enumerate(segments):
        seg_path = tmp_dir / f"seg_{lang}_{i}.mka"
        cmd = ["ffmpeg", "-y", "-ss", f"{seg['fr_start']:.3f}"]
        if seg["fr_end"] is not None:
            cmd.extend(["-t", f"{seg['fr_end'] - seg['fr_start']:.3f}"])
        cmd.extend([
            "-i", str(source_path), "-map", "0:a", "-vn",
            "-af", f"atempo={seg['atempo']:.6f}",
            "-c:a", "aac", "-b:a", "192k",
            str(seg_path),
        ])
        fr_end_str = f"{seg['fr_end']:.1f}s" if seg["fr_end"] is not None else "fin"
        _log(f"  ({lang.upper()}) Segment {i+1}/{len(segments)}: "
             f"src {seg['fr_start']:.1f}→{fr_end_str} atempo={seg['atempo']:.5f}x")
        try:
            result = subprocess.run(cmd, capture_output=True, text=True,
                                    timeout=_io_timeout(600, source_path))
            if result.returncode != 0:
                _log(f"  ❌ Segment {i+1} ffmpeg: {result.stderr[-300:]}")
                return False
            if not seg_path.exists() or seg_path.stat().st_size < 1000:
                _log(tr("log.ma_segment_empty", v=i+1))
                return False
        except subprocess.TimeoutExpired:
            _log(f"  ❌ Segment {i+1} timeout")
            return False
        seg_files.append(seg_path)

    if len(seg_files) == 1:
        shutil.copy2(str(seg_files[0]), str(output_path))
        return True

    # Concat via the concat demuxer + stream copy — avoids re-encoding the already-AAC
    # segments, which prevents the EINVAL / channel-layout failures with EAC3 5.1 sources.
    n = len(seg_files)
    list_path = tmp_dir / f"concat_{lang}.txt"
    list_path.write_text("".join(f"file '{sf.absolute()}'\n" for sf in seg_files))
    concat_cmd = [
        "ffmpeg", "-y",
        "-f", "concat", "-safe", "0",
        "-i", str(list_path),
        "-c:a", "copy",
        str(output_path),
    ]
    _log(f"  ({lang.upper()}) Concat {n} segments...")
    try:
        result = subprocess.run(concat_cmd, capture_output=True, text=True, timeout=_io_timeout(600, *seg_files))
        if result.returncode != 0:
            _log(f"  ❌ Concat ffmpeg: {result.stderr[-300:]}")
            return False
    except subprocess.TimeoutExpired:
        _log("  ❌ Concat timeout")
        return False
    return True


def _correct_audio_speed(sec_path: Path, output_path: Path,
                          speed_factor: float, trim_start_sec: float = 0.0) -> bool:
    """Corrige la vitesse de la piste audio secondaire via ffmpeg atempo.

    Produit un fichier .mka en AAC pour compatibilité maximale avec Plex.
    atempo accepte [0.5, 2.0] — couverture largement suffisante pour les cas réels.
    """
    cmd = ["ffmpeg", "-y"]
    if trim_start_sec > 0.05:
        cmd.extend(["-ss", f"{trim_start_sec:.3f}"])
    cmd.extend(["-i", str(sec_path), "-vn"])
    cmd.extend(["-af", f"atempo={speed_factor:.6f}"])
    cmd.extend(["-c:a", "aac", "-b:a", "192k"])
    cmd.append(str(output_path))
    try:
        result = subprocess.run(cmd, capture_output=True, text=True, timeout=_io_timeout(600, sec_path))
        if result.returncode != 0:
            logger.warning("atempo failed: %s", result.stderr[-300:])
        return result.returncode == 0
    except subprocess.TimeoutExpired:
        return False


def _mkv_tracks(path: Path) -> list:
    """Pistes vues par mkvmerge -J (indépendant de la langue de mkvmerge)."""
    try:
        result = subprocess.run(
            ["mkvmerge", "-J", str(path)],
            capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=60,
        )
        return json.loads(result.stdout or "{}").get("tracks", []) or []
    except Exception:
        return []


def _get_audio_track_id(path: Path) -> int:
    """Retourne le track ID mkvmerge de la première piste audio (défaut : 1)."""
    for t in _mkv_tracks(path):
        if t.get("type") == "audio" and t.get("id") is not None:
            return int(t["id"])
    return 1


def _stream_durations(path: Path) -> tuple[float, float]:
    """(durée de la 1re piste vidéo, durée de la plus longue piste audio), en s.

    Lit la durée de chaque piste (tag DURATION Matroska ou durée du flux), pas
    celle du conteneur : un sous-titre aberrant peut gonfler cette dernière
    (ex. Grimm S03E12, conteneur de 23 h pour 43 min d'image). 0.0 si inconnu.
    """
    probe = _run_ffprobe(path)
    video = audio = 0.0
    for s in probe.get("streams", []):
        if (s.get("disposition") or {}).get("attached_pic"):
            continue
        d = 0.0
        try:
            d = float(s.get("duration") or 0)
        except (TypeError, ValueError):
            pass
        if not d:
            d = _parse_hms((s.get("tags") or {}).get("DURATION", "")) or 0.0
        if s.get("codec_type") == "video" and not video:
            video = d
        elif s.get("codec_type") == "audio":
            audio = max(audio, d)
    return video, audio


# Tolérance entre la fin de l'image et celle des autres pistes (génériques, arrondis).
_END_MARGIN_S = 30.0


def _reference_is_truncated(ref: VideoInfo) -> Optional[tuple[float, float]]:
    """(vidéo, audio) si l'image de la référence s'arrête bien avant son audio.

    Cas vu en bibliothèque (Precure, Cardcaptor Sakura…) : fichier incomplet,
    image arrêtée à 0:32 pour 24 min d'audio. Fusionner dessus donnerait un
    fichier tout aussi cassé — et déplacerait les originaux.
    """
    video, audio = _stream_durations(ref.path)
    if video and audio and audio - video > max(_END_MARGIN_S, audio * 0.05):
        return video, audio
    return None


def _ids_arg(track_ids) -> str:
    if isinstance(track_ids, int):
        return str(track_ids)
    return ",".join(str(i) for i in track_ids)


_EXTRA_AUDIO_HINTS = ("comment", "audiodescription", "audio description",
                      "audio-description", "descriptive", "description audio")


def _audio_lang_key(props: dict, fallback: str = "und") -> str:
    """Langue d'une piste pour la comparaison : fr-CA et fr-FR sont distinctes."""
    base = _base_lang(props)
    if base in ("", "und"):
        base = (fallback or "und").split("_")[0]
    if base == "fr":
        return "fr-CA" if is_fr_ca(props) else "fr-FR"
    return base


def _is_extra_audio(props: dict) -> bool:
    """Commentaire ou audiodescription : pas une langue à ajouter d'office."""
    name = (props.get("track_name") or "").lower()
    return (bool(props.get("flag_commentary") or props.get("flag_visual_impaired"))
            or any(h in name for h in _EXTRA_AUDIO_HINTS))


_VFQ_NAME_RE = re.compile(r"(?<![A-Za-z0-9])VFQ(?![A-Za-z0-9])", re.IGNORECASE)


def _single_track_props(props: dict, sec_lang: str, path: Optional[Path] = None) -> dict:
    """Une source à piste unique prend la langue de son fichier (souvent mal étiquetée).

    Une piste déjà étiquetée dans la bonne langue garde son étiquette (fr-CA
    compris). Une piste française sans fr-CA devient fr-CA si le nom du fichier
    dit VFQ, pour rester distincte d'une VFF déjà présente.
    """
    code = LANG_CODES.get((sec_lang or "").split("_")[0])
    if not code:
        return props
    props = dict(props)
    if _base_lang(props) != (sec_lang or "").split("_")[0]:
        props["language"], props["language_ietf"] = code, ""
    if (code == "fre" and path is not None and not is_fr_ca(props)
            and _VFQ_NAME_RE.search(path.name)):
        props["language"], props["language_ietf"] = code, "fr-CA"
    return props


def _audio_format_label(track: dict) -> str:
    """« AAC 2.0 », « E-AC-3 5.1 »… pour l'affichage."""
    channels = (track.get("properties") or {}).get("audio_channels") or 0
    layout = {1: "1.0", 2: "2.0", 6: "5.1", 7: "6.1", 8: "7.1"}.get(
        channels, f"{channels}ch" if channels else "")
    return f"{track.get('codec') or '?'} {layout}".strip()


def secondary_audio_choices(ref_path: Path, sec_path: Path, sec_lang: str = "",
                            ref_lang: str = "") -> list:
    """Pistes audio de la secondaire, avec la sélection proposée par défaut.

    Retenues : les langues absentes du principal (fr-CA et fr-FR comptent
    séparément), une piste par langue, hors commentaires et audiodescription.
    """
    ref_keys = set()
    replaceable = {}  # langue → pistes du principal qu'un remplacement retirerait
    for t in _mkv_tracks(ref_path):
        if t.get("type") != "audio":
            continue
        props = t.get("properties") or {}
        key = _audio_lang_key(props, ref_lang)
        ref_keys.add(key)
        if t.get("id") is not None and not _is_extra_audio(props):
            replaceable.setdefault(key, []).append(t)
    sec_audio = [t for t in _mkv_tracks(sec_path)
                 if t.get("type") == "audio" and t.get("id") is not None]
    seen = set()
    out = []
    for pos, t in enumerate(sec_audio):
        props = t.get("properties") or {}
        if len(sec_audio) == 1:
            props = _single_track_props(props, sec_lang, sec_path)
        key = _audio_lang_key(props, sec_lang)
        in_ref = key in ref_keys
        extra = _is_extra_audio(props)
        selected = not in_ref and not extra and key not in seen
        if selected:
            seen.add(key)
        # Remplacement possible des pistes de même langue du principal (jamais
        # ses commentaires/audiodescriptions) ; proposé si on gagne des canaux.
        channels = props.get("audio_channels") or 0
        olds = [] if extra else replaceable.get(key, [])
        old_channels = max(((o.get("properties") or {}).get("audio_channels") or 0
                            for o in olds), default=0)
        out.append({
            "pos": pos, "id": t["id"], "key": key,
            "language": props.get("language") or "und",
            "language_ietf": props.get("language_ietf") or "",
            "name": props.get("track_name") or "",
            "codec": t.get("codec") or "",
            "channels": props.get("audio_channels") or 0,
            "in_ref": in_ref, "extra": extra, "selected": selected,
            "ref_ids": [o["id"] for o in olds],
            "ref_formats": ", ".join(_audio_format_label(o) for o in olds),
            "suggest_replace": bool(olds) and channels > old_channels,
        })
    return out


def _trim_audio(src: Path, track_ids, end_sec: float, dst: Path) -> bool:
    """Extrait les pistes audio `track_ids` de `src`, coupées à `end_sec` (temps source).

    Un --split sur le fichier final ne coupe rien après la dernière image-clé ;
    sur un fichier audio seul, la coupe tombe sur la trame audio.
    """
    cmd = ["mkvmerge", "-q", "-o", str(dst), "--no-video", "--no-subtitles",
           "--no-chapters", "--no-attachments", "--no-global-tags",
           "--audio-tracks", _ids_arg(track_ids),
           "--split", f"parts:00:00:00-{_fmt_ts(end_sec)}", str(src)]
    try:
        res = subprocess.run(cmd, capture_output=True, text=True, timeout=_io_timeout(600, src))
        return res.returncode < 2 and dst.exists()
    except subprocess.TimeoutExpired:
        return False


def _sub_key(track: dict) -> tuple:
    p = track.get("properties", {}) or {}
    return ((p.get("language") or "und").lower(), bool(p.get("forced_track")))


def _subtitle_sync_args(path: Path, sub_tracks: list, delay_ms: int,
                        keep_ids: Optional[set] = None) -> list:
    """--sync pour les sous-titres : délai de l'audio + recalage d'heures entières.

    Les SRT issus d'une source broadcast commencent parfois à 01:00:00 (12 Monkeys
    S02 : piste FR forcée à +1 h, conteneur de 89 min pour 43 min d'image).
    """
    offsets, warnings = detect_subtitle_offsets(str(path))
    for w in warnings:
        _log(tr("log.ma_sub_warning", name=path.name, detail=w))
    args = []
    for rank, t in enumerate(sub_tracks):
        tid = t.get("id")
        if tid is None or (keep_ids is not None and tid not in keep_ids):
            continue
        total = delay_ms + offsets.get(rank, 0)
        if total:
            args += ["--sync", f"{tid}:{total}"]
    return args


def _fmt_ts(sec: float) -> str:
    sec = max(sec, 0.0)
    h, rem = divmod(sec, 3600)
    m, s = divmod(rem, 60)
    return f"{int(h):02d}:{int(m):02d}:{s:06.3f}"


def _mux_multi_audio(
    ref_video: VideoInfo,
    ref_lang: str,
    secondary_audios: list,  # [(fichier, lang, VideoInfo source, offset_s, [(pos fichier, pos source)…]), …]
    output_path: Path,
    extra_subs: Optional[list] = None,  # [(fichier, propriétés mkvmerge -J), ...]
    drop_ref_ids: Optional[set] = None,  # pistes audio du principal remplacées
    expected_added: int = 0,  # nb de pistes à ajouter, exigé si drop_ref_ids
) -> bool:
    """Muxe via mkvmerge — le délai est stocké dans le header MKV (pas en timestamp).
      < 0 → -ss (avance, coupe le début)
    Les fichiers secondaires sont les vidéos sources originales ; seul l'audio est mappé.
    """
    ref_lang_code = LANG_CODES.get(ref_lang, "und")
    ref_tracks = _mkv_tracks(ref_video.path)
    ref_audio = [t for t in ref_tracks if t.get("type") == "audio" and t.get("id") is not None]
    ref_subs = [t for t in ref_tracks if t.get("type") == "subtitles"]
    ref_audio_tid = ref_audio[0]["id"] if ref_audio else 1
    # La langue de référence ne sert qu'à étiqueter une 1re piste sans langue :
    # une étiquette existante (EN, VFF, fr-CA…) n'est jamais réécrite.
    first_props = (ref_audio[0].get("properties") or {}) if ref_audio else {}
    relabel_ref = (ref_lang_code != "und" and all(
        (first_props.get(k) or "und").lower() == "und" for k in ("language", "language_ietf")))

    # Une seule piste audio par défaut, choisie selon l'ordre de priorité de la
    # config (DEFAULT_AUDIO_PRIORITY). Sans drapeau explicite, chaque source
    # gardait le sien (deux pistes « par défaut » dans le même fichier).
    # Les drapeaux sont posés à la fin, une fois toutes les pistes connues.
    default_slots = []  # (index dans cmd, track id, propriétés pour le choix)
    added_langs = []    # langues ajoutées, pour le tag global

    ref_video_end, _ = _stream_durations(ref_video.path)
    ref_video_end = ref_video_end or ref_video.duration

    # mkvmerge stocke le délai dans le header MKV (CodecDelay/TrackDelay),
    # contrairement à ffmpeg -itsoffset qui manipule les timestamps — Plex
    # gère nativement le format mkvmerge.
    cmd = ["mkvmerge", "-o", str(output_path)]
    kept_audio = [t for t in ref_audio if t["id"] not in (drop_ref_ids or set())]
    if len(kept_audio) < len(ref_audio):
        cmd += (["--audio-tracks", _ids_arg([t["id"] for t in kept_audio])]
                if kept_audio else ["--no-audio"])
    if relabel_ref and ref_audio_tid not in (drop_ref_ids or set()):
        cmd += ["--language", f"{ref_audio_tid}:{ref_lang_code}"]
    for t in kept_audio:
        props = dict(t.get("properties") or {})
        if relabel_ref and t["id"] == ref_audio_tid:
            props["language"], props["language_ietf"] = ref_lang_code, ""
        cmd += ["--default-track-flag", ""]
        default_slots.append((len(cmd) - 1, t["id"], props))
    if ref_subs:
        cmd += _subtitle_sync_args(ref_video.path, ref_subs, 0)
    cmd.append(str(ref_video.path))
    present_subs = {_sub_key(t) for t in ref_subs}

    with _lock:
        mark_custom = bool(_state.get("mark_custom", True))

    VIDEO_EXTS = {".mkv", ".mp4", ".avi", ".mov", ".m4v", ".ts"}
    for n, entry in enumerate(secondary_audios):
        sec_path, sec_lang, sec_info, offset_sec = entry[:4]
        # (position dans sec_path, position dans la source d'origine) par piste ajoutée
        track_map = entry[4] if len(entry) > 4 and entry[4] else [(0, 0)]
        sec_lang_code = LANG_CODES.get(sec_lang, "und")
        # offset > 0 = secondaire en avance (content plus tôt dans le fichier)
        #             → retarder de offset secondes dans le mux (+delay_ms)
        # offset < 0 = secondaire en retard → avancer (–delay_ms = négatif = trim)
        delay_ms = int(offset_sec * 1000) if abs(offset_sec) > 0.05 else 0
        src_path = sec_path
        src_tracks = _mkv_tracks(src_path)
        src_audio = [t for t in src_tracks if t.get("type") == "audio" and t.get("id") is not None]
        if not src_audio:
            continue
        # Propriétés (langue, nom) : celles du fichier d'origine, pas du fichier
        # intermédiaire (vitesse corrigée, paliers) qui peut les avoir perdues.
        orig_path = sec_info.path if sec_info is not None else src_path
        orig_audio = (src_audio if orig_path == src_path else
                      [t for t in _mkv_tracks(orig_path) if t.get("type") == "audio"])
        selected = []  # (piste dans src_path, propriétés d'origine)
        for i, o in track_map:
            if i < len(src_audio):
                orig = orig_audio[o] if o < len(orig_audio) else src_audio[i]
                props = dict(orig.get("properties") or {})
                if len(orig_audio) == 1:
                    props = _single_track_props(props, sec_lang, orig_path)
                selected.append((src_audio[i], props))
        if not selected:
            continue
        sel_ids = [t["id"] for t, _ in selected]
        is_video_src = src_path.suffix.lower() in VIDEO_EXTS
        no_extras = ["--no-chapters", "--no-attachments", "--no-global-tags"]

        # Sous-titres de la source secondaire : seulement ceux absents de la
        # référence (langue + forcé), recalés du même délai que l'audio.
        src_subs = [t for t in src_tracks if t.get("type") == "subtitles"]
        keep = [t for t in src_subs if _sub_key(t) not in present_subs and t.get("id") is not None]
        present_subs |= {_sub_key(t) for t in keep}
        sub_args = []
        if keep:
            sub_args = (["--subtitle-tracks", ",".join(str(t["id"]) for t in keep)]
                        + _subtitle_sync_args(src_path, src_subs, delay_ms, {t["id"] for t in keep}))

        # Audio qui continuerait après la dernière image (autre montage, délai
        # positif) : la durée du fichier s'allonge d'autant et Plex ne marque
        # jamais l'épisode comme vu. On coupe l'audio à la fin de l'image.
        trimmed = None
        _, sec_audio_end = _stream_durations(src_path)
        source_limit = ref_video_end - offset_sec
        if ref_video_end and sec_audio_end and sec_audio_end - source_limit > _END_MARGIN_S:
            candidate = output_path.parent / f"trim_{n}_{sec_lang}.mka"
            if _trim_audio(src_path, sel_ids, source_limit + 1.0, candidate):
                _log(tr("log.ma_sec_trimmed", lang=sec_lang.upper(),
                        cut=f"{sec_audio_end - source_limit:.0f}"))
                trimmed = candidate

        audio_path, audio_ids = src_path, sel_ids
        if trimmed:
            audio_path = trimmed
            t_audio = [t["id"] for t in _mkv_tracks(trimmed) if t.get("type") == "audio"]
            audio_ids = t_audio[:len(sel_ids)] if len(t_audio) >= len(sel_ids) else sel_ids
            cmd += ["--audio-tracks", _ids_arg(audio_ids), "--no-subtitles"] + no_extras
        else:
            if is_video_src:
                cmd.append("--no-video")
            # Seules les pistes audio choisies : les autres arriveraient sans --sync.
            cmd += ["--audio-tracks", _ids_arg(audio_ids)] + no_extras
            cmd += sub_args or ["--no-subtitles"]

        for tid, (_, props) in zip(audio_ids, selected):
            base = _base_lang(props)
            if base in ("", "und"):
                props["language"], props["language_ietf"] = sec_lang_code, ""
                base = _base_lang(props)
            ietf = props.get("language_ietf") or ""
            lang_tag = ietf if ietf and ietf.lower() != "und" else (props.get("language") or sec_lang_code)
            name = props.get("track_name") or LANG_NAMES.get(base, base)
            if base == "fr" and is_fr_ca(props) and not is_fr_ca({"track_name": name}):
                # VFQ nommée « Français » comme la VFF : on la distingue.
                name = f"{name} (Canada)" if name else "Français (Canada)"
            if mark_custom:
                name = tr("log.ma_track_synced", name=name)
            cmd += ["--default-track-flag", ""]
            default_slots.append((len(cmd) - 1, tid, props))
            cmd.extend(["--language", f"{tid}:{lang_tag}"])
            cmd.extend(["--track-name", f"{tid}:{name}"])
            added_langs.append(lang_tag)
            if delay_ms:
                cmd.extend(["--sync", f"{tid}:{delay_ms}"])
        cmd.append(str(audio_path))

        if trimmed and sub_args:
            # Les sous-titres gardés viennent du fichier d'origine.
            cmd += ["--no-video", "--no-audio"] + no_extras + sub_args + [str(src_path)]

    if drop_ref_ids and len(added_langs) < expected_added:
        # Ne jamais retirer une piste dont la remplaçante manque.
        _log(tr("log.ma_replace_missing"))
        return False

    # Sous-titres déjà recalés à part (synchronisation par montage).
    for sub_file, props in extra_subs or []:
        key = _sub_key({"properties": props})
        if key in present_subs:
            continue
        present_subs.add(key)
        cmd += ["--language", f"0:{props.get('language') or 'und'}",
                "--forced-display-flag", f"0:{'yes' if props.get('forced_track') else 'no'}",
                "--default-track-flag", "0:no", "--sub-charset", "0:UTF-8"]
        if props.get("track_name"):
            cmd += ["--track-name", f"0:{props['track_name']}"]
        cmd.append(str(sub_file))

    chosen = choose_default([p for _, _, p in default_slots], get_priority())
    for k, (idx, tid, _props) in enumerate(default_slots):
        cmd[idx] = f"{tid}:{'yes' if k == chosen else 'no'}"
    if chosen is not None:
        props = default_slots[chosen][2]
        _log(tr("log.ma_default_audio", lang=props.get("track_name") or props.get("language") or "?"))

    tags_file = None
    if mark_custom:
        # Tag global persistant : survit aux renommages, lisible par mediainfo.
        langs = ",".join(added_langs) or ",".join(LANG_CODES.get(e[1], "und") for e in secondary_audios)
        tags_xml = (
            '<?xml version="1.0" encoding="UTF-8"?>\n'
            '<Tags><Tag><Targets><TargetTypeValue>50</TargetTypeValue></Targets>'
            f'<Simple><Name>{CUSTOM_AUDIO_TAG}</Name><String>{langs}</String></Simple>'
            '</Tag></Tags>\n'
        )
        fd, tags_file = tempfile.mkstemp(suffix=".xml", prefix="harvester_tags_")
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(tags_xml)
        cmd[3:3] = ["--global-tags", tags_file]

    _log(f"  mkvmerge: {' '.join(cmd)}")
    try:
        sources = {ref_video.path, *(e[0] for e in secondary_audios)}
        result = subprocess.run(cmd, capture_output=True, text=True,
                                timeout=_io_timeout(600, *sources))
        # mkvmerge: 0=succès, 1=avertissements, 2=erreur
        if result.returncode == 2:
            _log(f"  ❌ mkvmerge: {result.stdout[-500:]}")
            return False
        for line in result.stdout.splitlines():
            if any(k in line.lower() for k in ("warning", "error")):
                _log(f"  ⚠️ mkvmerge: {line}")
        # Contrôle final : la durée annoncée doit suivre l'image.
        container = float(_run_ffprobe(output_path).get("format", {}).get("duration", 0) or 0)
        out_video, _ = _stream_durations(output_path)
        if out_video and container - out_video > _END_MARGIN_S:
            _log(tr("log.ma_output_too_long", container=_fmt_ts(container), video=_fmt_ts(out_video)))
        return True
    except subprocess.TimeoutExpired:
        _log("  ❌ mkvmerge timeout")
        return False
    finally:
        if tags_file:
            try:
                os.unlink(tags_file)
            except OSError:
                pass


# ---------------------------------------------------------------------------
# Synchronisation par montage (décalage constant par paliers)
# ---------------------------------------------------------------------------
#
# Deux releases d'un même film diffèrent souvent par le montage plutôt que par
# la vitesse : logo de plateforme au début, plans coupés ou ajoutés, images
# perdues aux changements de bobine. Le décalage est alors constant par paliers
# (Warlock 1989, Amazon vs VFF : −8,33 s au début, 7 sauts dont +4,84 s vers
# 97 min) et un modèle de vitesse (atempo) l'étale à tort sur des minutes.
# Ici, on mesure le décalage chaque minute, on localise chaque saut à moins
# d'une seconde près, puis on assemble l'audio secondaire sans réencodage :
# les morceaux en trop sont retirés, les manques deviennent du silence.

_EDL_RATE = 100          # enveloppe à 10 ms
_EDL_STEP_S = 60.0       # une mesure par minute
_EDL_WINDOW_S = 30.0     # longueur de la fenêtre de référence
_EDL_SEARCH_S = 15.0     # recherche autour du décalage courant
_EDL_INIT_SEARCH_S = 120.0
_EDL_MIN_CONF = 0.25
_EDL_STRONG_CONF = 0.5     # point large retenu seul, faute d'accord entre points
_EDL_SAME_OFFSET_S = 0.05
_EDL_CROSS_LANG_OFFSET_S = 0.25  # tolérance quand les deux pistes comparées diffèrent de langue
_EDL_BOUNDARY_PRECISION_S = 0.75
_EDL_PROBE_WINDOW_S = 6.0
_EDL_MISMATCH_CONF = 0.4   # même langue : en dessous partout, ce n'est pas le même épisode


class ContentMismatch(Exception):
    """La secondaire ne contient pas le même épisode/film que la référence."""

    def __init__(self, conf: float):
        super().__init__(f"best conf {conf:.2f}")
        self.conf = conf


def _edl_envelope(path: Path, audio_idx: int, start: float, dur: float, af: str = ""):
    """Enveloppe log-RMS (10 ms) de la piste audio n° audio_idx (ordre ffmpeg a:N)."""
    import numpy as np
    start = max(start, 0.0)
    cmd = ["ffmpeg", "-v", "error", "-ss", f"{start:.3f}", "-t", f"{dur:.3f}",
           "-i", str(path), "-map", f"0:a:{audio_idx}", "-ac", "1", "-ar", "8000"]
    if af:
        cmd += ["-af", af]
    cmd += ["-f", "s16le", "pipe:1"]
    try:
        out = subprocess.run(cmd, capture_output=True, timeout=120).stdout
    except subprocess.TimeoutExpired:
        return None
    pcm = np.frombuffer(out, dtype=np.int16).astype(np.float32)
    w = 8000 // _EDL_RATE
    n = len(pcm) // w
    if n < _EDL_RATE:
        return None
    return np.log1p(np.sqrt(np.mean(pcm[:n * w].reshape(n, w) ** 2, axis=1)))


def _edl_locate(ref_path, ref_idx, sec_path, sec_idx, t, guess, search,
                window: float = _EDL_WINDOW_S, af: str = ""):
    """Décalage (temps secondaire − temps référence) du contenu en t, et confiance."""
    import numpy as np
    a = _edl_envelope(ref_path, ref_idx, t, window, af)
    sec_start = max(t + guess - search, 0.0)
    b = _edl_envelope(sec_path, sec_idx, sec_start, window + 2 * search, af)
    if a is None or b is None or len(b) <= len(a):
        return None, 0.0
    a = a - a.mean()
    b = b - b.mean()
    n = len(a) + len(b)
    size = 1 << (n - 1).bit_length()
    corr = np.fft.irfft(np.fft.rfft(b, size) * np.conj(np.fft.rfft(a, size)), size)
    valid = corr[:len(b) - len(a) + 1]
    k = int(np.argmax(valid))
    # Confiance = corrélation de Pearson à ce décalage.
    seg = b[k:k + len(a)] - b[k:k + len(a)].mean()
    conf = float(np.dot(seg, a) / (np.linalg.norm(seg) * np.linalg.norm(a) + 1e-9))
    return sec_start + k / _EDL_RATE - t, conf


def _edl_score(ref_path, ref_idx, sec_path, sec_idx, t, offset):
    """Corrélation entre ref[t, t+W] et sec[t+offset, t+offset+W] (fenêtre courte)."""
    import numpy as np
    if t + offset < 0:
        return -1.0
    a = _edl_envelope(ref_path, ref_idx, t, _EDL_PROBE_WINDOW_S)
    b = _edl_envelope(sec_path, sec_idx, t + offset, _EDL_PROBE_WINDOW_S)
    if a is None or b is None:
        return -1.0
    m = min(len(a), len(b))
    a, b = a[:m] - a[:m].mean(), b[:m] - b[:m].mean()
    return float(np.dot(a, b) / (np.linalg.norm(a) * np.linalg.norm(b) + 1e-9))


def _pick_analysis_track(ref: VideoInfo, sec: VideoInfo) -> int:
    """Piste audio de la secondaire à comparer : même langue que la référence si
    elle existe (EN contre EN est bien plus fiable que EN contre FR)."""
    ref_lang = (ref.audio_tracks[0]["language"] if ref.audio_tracks else "und").lower()
    for i, t in enumerate(sec.audio_tracks):
        if ref_lang != "und" and (t.get("language") or "").lower() == ref_lang:
            return i
    return 0


_SPEED_RATES = (24000 / 1001, 24.0, 25.0)


def _speed_factor(ref: VideoInfo, sec: VideoInfo) -> float:
    """Facteur de vitesse à appliquer à l'audio secondaire (1.0 = aucun).

    Une version PAL (25 i/s) d'un film à 23,976/24 i/s est accélérée de ~4 % :
    l'audio suit l'image. On ne le déduit que des cadences connues ; 29,97 contre
    23,976 (télécinéma) garde la même durée et ne demande aucune correction.
    """
    def snap(f):
        return next((r for r in _SPEED_RATES if abs(f - r) < 0.01), None)
    a, b = snap(ref.fps), snap(sec.fps)
    if not a or not b or a == b:
        return 1.0
    return ref.fps / sec.fps


def _speed_adjust_audio(sec: VideoInfo, factor: float, dst: Path) -> Optional[VideoInfo]:
    """Copie les pistes audio de la secondaire à la vitesse de la référence."""
    cmd = ["ffmpeg", "-v", "error", "-y", "-i", str(sec.path), "-map", "0:a",
           "-vn", "-sn", "-dn", "-af", f"atempo={factor:.8f}"]
    for i, t in enumerate(sec.audio_tracks):
        rate = max(t.get("bitrate") or 0, 96000 * max(2, t.get("channels") or 2))
        codec = "eac3" if t.get("codec") in ("ac3", "eac3") else "aac"
        cmd += [f"-c:a:{i}", codec, f"-b:a:{i}", str(min(rate, 1536000))]
    cmd.append(str(dst))
    try:
        res = subprocess.run(cmd, capture_output=True, text=True, timeout=_io_timeout(1800, sec.path))
    except subprocess.TimeoutExpired:
        return None
    if res.returncode != 0 or not dst.exists():
        logger.warning("speed adjust failed: %s", res.stderr[-300:])
        return None
    return _get_video_info(dst)


_VOICE_AF = "highpass=f=300,lowpass=f=3400"


def _estimate_speed(ref: VideoInfo, sec: VideoInfo, refine: bool = False) -> Optional[float]:
    """Facteur atempo pour ramener la secondaire à la vitesse de la référence, ou None.

    Une vitesse différente fait dériver le décalage linéairement, coupes en plus.
    On mesure le décalage chaque minute et on prend la pente commune des
    tronçons sans coupe (régression groupée). Première passe : fenêtres de 20 s
    filtrées sur la voix, que le glissement brouille moins ; refine=True : audio
    déjà corrigé, fenêtres de 30 s non filtrées, pour l'écart résiduel.
    """
    import numpy as np
    duration = _stream_durations(ref.path)[0] or ref.duration
    if duration < 5 * 60:
        return None
    idx = _pick_analysis_track(ref, sec)
    window, af = (30.0, "") if refine else (20.0, _VOICE_AF)
    min_conf = 0.5 if refine else 0.3
    pts = []
    t = 60.0
    while t + window < duration - 30:
        off, conf = _edl_locate(ref.path, 0, sec.path, idx, t, 0.0, 150.0, window=window, af=af)
        if off is not None and conf >= min_conf:
            pts.append((t, off))
        t += _EDL_STEP_S
    pairs = [(a, b) for a, b in zip(pts, pts[1:]) if b[0] - a[0] <= _EDL_STEP_S + 1]
    if len(pairs) < 5:
        return None
    slopes = [(b[1] - a[1]) / (b[0] - a[0]) for a, b in pairs]
    med = float(np.median(slopes))
    # Tronçons sans coupe : pas d'une minute proche de la pente médiane (±0,18 s/min).
    runs, cur = [], []
    for (a, b), s in zip(pairs, slopes):
        if abs(s - med) > 0.003:
            continue
        if cur and cur[-1] == a:
            cur.append(b)
        else:
            if len(cur) >= 3:
                runs.append(cur)
            cur = [a, b]
    if len(cur) >= 3:
        runs.append(cur)
    if sum(len(r) for r in runs) < max(6, len(pts) // 2):
        return None
    num = den = 0.0
    for r in runs:
        ts = np.array([p[0] for p in r]); os_ = np.array([p[1] for p in r])
        num += float(np.sum((ts - ts.mean()) * (os_ - os_.mean())))
        den += float(np.sum((ts - ts.mean()) ** 2))
    slope = num / den if den else 0.0
    factor = 1.0 + slope
    lo, hi = (0.00005, 0.01) if refine else (0.005, 0.06)
    if not lo <= abs(factor - 1.0) <= hi:
        return None
    return factor


_EDL_GAP_JUMP_S = 1.0      # saut entre paliers au-delà duquel on sonde l'intervalle
_EDL_GAP_STEP_S = 20.0
_EDL_GAP_DISTINCT_S = 0.5  # écart minimal avec les paliers voisins pour un palier inséré


def _edl_fill_gaps(ref: VideoInfo, sec: VideoInfo, sec_idx: int, levels: list,
                   tol: float) -> list:
    """Sonde l'intervalle entre deux paliers séparés d'un grand saut.

    Un palier plus court que deux mesures (une par minute) est écarté comme
    aberration : Daria S01E02 avait 1 min 30 à −47 s entre +23 s et −53 s,
    rendue décalée de 70 s. On sonde ici toutes les 20 s (recherche large) et on
    insère tout palier fiable, distinct des voisins, vu par deux mesures de suite.
    """
    import numpy as np
    out = [levels[0]]
    for nxt in levels[1:]:
        prev = out[-1]
        if abs(nxt[2] - prev[2]) > _EDL_GAP_JUMP_S:
            found = []
            t = prev[1] + _EDL_GAP_STEP_S
            while t < nxt[0]:
                off, conf = _edl_locate(ref.path, 0, sec.path, sec_idx, t, prev[2],
                                        _EDL_INIT_SEARCH_S, window=_EDL_GAP_STEP_S)
                ok = (off is not None and conf >= _EDL_STRONG_CONF
                      and abs(off - prev[2]) > _EDL_GAP_DISTINCT_S
                      and abs(off - nxt[2]) > _EDL_GAP_DISTINCT_S)
                found.append((t, off) if ok else None)
                t += _EDL_GAP_STEP_S
            group = []
            for item in found + [None]:
                if item is not None and (not group or abs(item[1] - group[-1][1]) <= max(tol, 0.1)):
                    group.append(item)
                    continue
                if len(group) >= 2:
                    out.append((group[0][0], group[-1][0],
                                float(np.median([g[1] for g in group]))))
                group = [item] if item is not None else []
        out.append(nxt)
    return out


def _analyze_edit_sync(ref: VideoInfo, sec: VideoInfo, lang: str,
                       retimed: bool = False) -> Optional[list]:
    """Mesure le décalage par paliers. Retourne [(début_ref_s, décalage_s), …] ou None.

    décalage = temps secondaire − temps référence pour un même instant.
    None si les mesures ne forment pas des paliers (dérive de vitesse, mesures
    trop peu fiables) : l'appelant garde alors l'analyse multi-segments.
    """
    ref_video, _ = _stream_durations(ref.path)
    duration = ref_video or ref.duration
    if duration < 5 * 60:
        return None
    sec_idx = _pick_analysis_track(ref, sec)
    if sec_idx:
        _log(tr("log.ma_edl_track", lang=lang.upper(),
                track=(sec.audio_tracks[sec_idx].get("language") or "?")))
    # Langues différentes (FR doublé contre EN) : le doublage ne tombe pas
    # exactement sur le dialogue, les mesures varient de ±0,2 s sans montage réel.
    ref_track_lang = (ref.audio_tracks[0].get("language") if ref.audio_tracks else "") or "und"
    sec_track_lang = (sec.audio_tracks[sec_idx].get("language")
                      if sec_idx < len(sec.audio_tracks) else "") or "und"
    cross_lang = ref_track_lang.lower() == "und" or ref_track_lang.lower() != sec_track_lang.lower()
    # Audio rééchantillonné (atempo) : mesures bruitées de ±0,15 s, même à langue égale.
    tol = _EDL_CROSS_LANG_OFFSET_S if (cross_lang or retimed) else _EDL_SAME_OFFSET_S

    # 1. Décalage initial : recherche large en 4 points ; on retient une valeur
    #    confirmée par au moins deux d'entre eux (une seule mesure large peut
    #    s'accrocher à une fausse correspondance).
    wide = []
    best_conf = 0.0
    for frac in (0.15, 0.35, 0.55, 0.75):
        off, conf = _edl_locate(ref.path, 0, sec.path, sec_idx, duration * frac, 0.0,
                                _EDL_INIT_SEARCH_S, window=60.0)
        best_conf = max(best_conf, conf)
        if off is not None and conf >= _EDL_MIN_CONF:
            wide.append((off, conf))
    # Même langue des deux côtés : un même épisode corrèle à ~0,99. Rien nulle
    # part = pas le même contenu (numérotation décalée entre les deux sources).
    if not cross_lang and best_conf < _EDL_MISMATCH_CONF:
        raise ContentMismatch(best_conf)
    agreed = [w for w in wide if sum(abs(w[0] - o[0]) <= 1.0 for o in wide) >= 2]
    if agreed:
        guess = max(agreed, key=lambda w: w[1])[0]
    else:
        # Plusieurs coupures : les 4 points peuvent tous différer. On part alors du
        # premier point très fiable, le suivi minute par minute fait le reste.
        strong = [w for w in wide if w[1] >= _EDL_STRONG_CONF]
        if not strong:
            return None
        guess = strong[0][0]

    # 2. Une mesure par minute, en suivant le décalage courant.
    probes = []
    t = 30.0
    while t + _EDL_WINDOW_S < duration - 10:
        off, conf = _edl_locate(ref.path, 0, sec.path, sec_idx, t, guess, _EDL_SEARCH_S)
        if off is None or conf < _EDL_MIN_CONF:
            # Hors de portée du décalage courant (début avant le 1er saut, saut de
            # plus de 15 s) : recherche large, retenue seulement si très fiable.
            w_off, w_conf = _edl_locate(ref.path, 0, sec.path, sec_idx, t, guess,
                                        _EDL_INIT_SEARCH_S)
            if w_off is not None and w_conf >= _EDL_STRONG_CONF:
                off, conf = w_off, w_conf
        if off is not None and conf >= _EDL_MIN_CONF:
            probes.append((t, off))
            # Suit le décalage seulement quand deux mesures de suite concordent.
            if len(probes) > 1 and abs(probes[-2][1] - off) <= tol:
                guess = off
        t += _EDL_STEP_S
    if len(probes) < 5:
        return None

    # 3. Une mesure n'est retenue que si une voisine la confirme (anti-aberrations).
    def same(a, b):
        return abs(a - b) <= tol
    kept = [p for i, p in enumerate(probes)
            if (i > 0 and same(p[1], probes[i - 1][1]))
            or (i + 1 < len(probes) and same(p[1], probes[i + 1][1]))]
    if len(kept) < max(5, len(probes) // 2):
        return None

    # 4. Paliers. Chaque mesure est comparée à la médiane du palier en cours
    #    (et non à la précédente) : une dérive lente ne s'y fond pas.
    import numpy as np
    runs = [[kept[0]]]
    for p in kept[1:]:
        if same(p[1], float(np.median([q[1] for q in runs[-1]]))):
            runs[-1].append(p)
        else:
            runs.append([p])
    # Une dérive de vitesse donne un palier par mesure (ou presque), séparés de
    # petits pas : ce n'est pas un montage. Des paliers stables de plusieurs
    # mesures, ou des sauts francs (coupes), restent un montage même nombreux
    # sur un épisode court (Daria : coupes de 7–10 s suivies d'ajustements < 1 s).
    if len(runs) > max(2, len(kept) // 4):
        jumps = [abs(float(np.median([q[1] for q in b])) - float(np.median([q[1] for q in a])))
                 for a, b in zip(runs, runs[1:])]
        if float(np.median(jumps)) < 1.0 and len(kept) / len(runs) < 2.5:
            return None
    # Un palier d'une seule mesure est une aberration : on l'écarte, puis on
    # réunit les paliers voisins redevenus identiques.
    runs = [r for r in runs if len(r) >= 2]
    if not runs:
        return None
    merged = [runs[0]]
    for r in runs[1:]:
        if same(float(np.median([q[1] for q in r])), float(np.median([q[1] for q in merged[-1]]))):
            merged[-1] = merged[-1] + r
        else:
            merged.append(r)
    runs = merged
    levels = [(r[0][0], r[-1][0], float(np.median([p[1] for p in r]))) for r in runs]
    levels = _edl_fill_gaps(ref, sec, sec_idx, levels, tol)

    # 5. Localise chaque saut entre la dernière mesure d'un palier et la première du suivant.
    edl = [(0.0, levels[0][2])]
    for (_, a_end, a_off), (b_start, _, b_off) in zip(levels, levels[1:]):
        # La 1re mesure du palier B couvre [b_start, b_start + W] : le saut peut
        # se trouver n'importe où entre la dernière mesure A et la fin de cette fenêtre.
        lo, hi = a_end, b_start + _EDL_WINDOW_S
        half = _EDL_PROBE_WINDOW_S / 2
        while hi - lo > _EDL_BOUNDARY_PRECISION_S:
            mid = (lo + hi) / 2
            # Fenêtre centrée sur mid : B l'emporte dès que mid a passé le saut.
            if (_edl_score(ref.path, 0, sec.path, sec_idx, mid - half, b_off)
                    > _edl_score(ref.path, 0, sec.path, sec_idx, mid - half, a_off)):
                hi = mid
            else:
                lo = mid
        edl.append((round((lo + hi) / 2, 3), b_off))

    if len(edl) > 1:
        _log(tr("log.ma_edl_detected", lang=lang.upper(), n=len(edl)))
    for start, off in edl:
        _log(tr("log.ma_edl_segment", start=_fmt_ts(start), offset=f"{-off:+.3f}"))
    return edl


def _edl_plan(edl: list, end_sec: float) -> tuple[float, list]:
    """Transforme les paliers en un plan d'assemblage de la source secondaire.

    Retourne (retard_initial_s, [(src_début, src_fin, silence_avant_s), …]).
    Décalage qui augmente = contenu en trop dans la secondaire (sauté) ;
    qui diminue = contenu manquant (silence de la même durée).
    """
    lead = 0.0
    parts = []
    prev_end = None
    for k, (r_start, off) in enumerate(edl):
        r_end = edl[k + 1][0] if k + 1 < len(edl) else end_sec
        s, e = r_start + off, r_end + off
        gap = 0.0
        if prev_end is None:
            if s < 0:
                lead, s = -s, 0.0
        elif s < prev_end:
            gap, s = prev_end - s, prev_end
        if e - s > 0.05:
            parts.append((s, e, gap))
            prev_end = e
    return lead, parts


def _edl_has_gaps(edl: list, end_sec: float) -> bool:
    """Vrai si la piste recalée commencerait après 0 s ou aurait des trous."""
    lead, parts = _edl_plan(edl, end_sec)
    return lead > 0.05 or any(gap > 0.01 for _, _, gap in parts)


def _build_edl_audio(sec_path: Path, track_ids, edl: list, end_sec: float,
                     out_path: Path, tmp_dir: Path) -> Optional[float]:
    """Assemble l'audio secondaire selon le plan, sans réencodage (mkvmerge).

    Retourne le retard initial (s) à appliquer au mux, ou None en cas d'échec.
    """
    lead, parts = _edl_plan(edl, end_sec)
    if not parts:
        return None
    base = ["--no-video", "--no-subtitles", "--no-chapters", "--no-attachments",
            "--no-global-tags", "--audio-tracks", _ids_arg(track_ids)]
    try:
        if not any(gap for _, _, gap in parts):
            ranges = ",+".join(f"{_fmt_ts(s)}-{_fmt_ts(e)}" for s, e, _ in parts)
            cmd = ["mkvmerge", "-q", "-o", str(out_path), *base,
                   "--split", f"parts:{ranges}", str(sec_path)]
            res = subprocess.run(cmd, capture_output=True, text=True, timeout=_io_timeout(1200, sec_path))
            return lead if res.returncode < 2 and out_path.exists() else None

        # Avec des manques : un fichier par morceau, assemblés avec un trou
        # (--sync) là où la secondaire n'a pas le contenu.
        piece_files = []
        for i, (s, e, gap) in enumerate(parts):
            piece = tmp_dir / f"edl_part_{i}.mka"
            cmd = ["mkvmerge", "-q", "-o", str(piece), *base,
                   "--split", f"parts:{_fmt_ts(s)}-{_fmt_ts(e)}", str(sec_path)]
            res = subprocess.run(cmd, capture_output=True, text=True, timeout=_io_timeout(1200, sec_path))
            if res.returncode >= 2 or not piece.exists():
                return None
            piece_files.append((piece, gap))
            if gap:
                _log(tr("log.ma_edl_gap", gap=f"{gap:.2f}", at=_fmt_ts(s - edl[0][1])))
        cmd = ["mkvmerge", "-q", "-o", str(out_path)]
        for i, (piece, gap) in enumerate(piece_files):
            if i:
                cmd.append("+")
            if gap:
                n_tracks = 1 if isinstance(track_ids, int) else len(track_ids)
                for k in range(n_tracks):
                    cmd += ["--sync", f"{k}:{int(gap * 1000)}"]
            cmd.append(str(piece))
        res = subprocess.run(cmd, capture_output=True, text=True, timeout=_io_timeout(1200, sec_path))
        return lead if res.returncode < 2 and out_path.exists() else None
    except subprocess.TimeoutExpired:
        return None


_LAYOUT_BY_CHANNELS = {1: "mono", 2: "stereo", 3: "2.1", 4: "quad", 5: "5.0", 6: "5.1", 7: "6.1", 8: "7.1"}


def _render_edl_audio(sec: VideoInfo, positions: list, speed: float, edl: list,
                      end_sec: float, out_path: Path, tmp_dir: Path) -> bool:
    """Produit les pistes audio choisies, recalées, sous forme de pistes continues dès 0 s.

    Le retard initial et les manques sont remplis d'un vrai silence encodé : une
    piste qui ne commence qu'après 20 s ou 80 s bloque le transcodeur de Plex
    (aucun segment audio à produire, la lecture tourne en boucle). Un seul
    encodage depuis l'original (vitesse, coupes, silences), en flux brut remis
    en conteneur par mkvmerge (pas de « codec delay » ni de profondeur 32 bits
    ajoutés par le muxer de ffmpeg).
    """
    lead, parts = _edl_plan(edl, end_sec)
    if not parts:
        return False
    pieces = []
    for pos in positions:
        info = sec.audio_tracks[pos] if pos < len(sec.audio_tracks) else {}
        channels = info.get("channels") or 2
        layout = info.get("channel_layout") or _LAYOUT_BY_CHANNELS.get(channels, "stereo")
        layout = layout.replace("(side)", "").replace("(back)", "") or "stereo"
        rate = info.get("sample_rate") or 48000
        codec = info.get("codec")
        if codec in ("ac3", "eac3"):
            enc, fmt, ext = codec, codec, f".{codec}"
        else:
            enc, fmt, ext = "aac", "adts", ".aac"
        bitrate = min(max(info.get("bitrate") or 0, 96000 * max(2, channels)), 1536000)
        if enc == "ac3":
            bitrate = min(bitrate, 640000)

        cmd = ["ffmpeg", "-v", "error", "-y"]
        branches = []
        norm = f"aformat=sample_fmts=fltp:sample_rates={rate}:channel_layouts={layout}"
        n_in = 0

        def silence(duration):
            nonlocal n_in
            cmd.extend(["-f", "lavfi", "-t", f"{duration:.3f}",
                        "-i", f"anullsrc=r={rate}:cl={layout}"])
            branches.append(f"[{n_in}:a]{norm}[c{n_in}]")
            n_in += 1

        if lead > 0.01:
            silence(lead)
        for s_, e_, gap in parts:
            if gap > 0.01:
                silence(gap)
            # Temps du plan = temps après correction de vitesse ; la source est lue
            # à son propre rythme (× speed) puis remise à la vitesse de la référence.
            cmd.extend(["-ss", f"{s_ * speed:.3f}", "-t", f"{(e_ - s_) * speed:.3f}",
                        "-i", str(sec.path)])
            tempo = f"atempo={speed:.8f}," if abs(speed - 1.0) > 1e-6 else ""
            branches.append(f"[{n_in}:a:{pos}]{tempo}{norm}[c{n_in}]")
            n_in += 1
        graph = ";".join(branches) + ";" + "".join(f"[c{i}]" for i in range(n_in)) \
            + f"concat=n={n_in}:v=0:a=1[out]"
        piece = tmp_dir / f"render_{out_path.stem}_{pos}{ext}"
        cmd += ["-filter_complex", graph, "-map", "[out]", "-c:a", enc,
                "-b:a", str(bitrate), "-f", fmt, str(piece)]
        try:
            res = subprocess.run(cmd, capture_output=True, text=True, timeout=_io_timeout(3600, sec.path))
        except subprocess.TimeoutExpired:
            return False
        if res.returncode != 0 or not piece.exists():
            _log(f"  ❌ ffmpeg: {res.stderr[-300:]}")
            return False
        pieces.append(piece)
    res = subprocess.run(["mkvmerge", "-q", "-o", str(out_path), *map(str, pieces)],
                         capture_output=True, text=True, timeout=1200)
    return res.returncode < 2 and out_path.exists()


_ASS_TIME = re.compile(r"(\d+):(\d\d):(\d\d)[.,](\d\d)")
_SRT_TIME = re.compile(r"(\d+):(\d\d):(\d\d)[.,](\d{3})")


def _edl_map_time(t: float, lead: float, parts: list) -> Optional[float]:
    """Temps source secondaire → temps du fichier final ; None si coupé."""
    pos = lead
    for s, e, gap in parts:
        pos += gap
        if s <= t < e:
            return pos + (t - s)
        pos += e - s
    return None


def _remap_text_subtitles(src: Path, dst: Path, lead: float, parts: list,
                          scale: float = 1.0) -> bool:
    """Réécrit les temps d'un SRT/ASS extrait selon le plan de montage.

    scale : facteur de vitesse appliqué à l'audio (temps source / scale).
    """
    is_ass = src.suffix.lower() in (".ass", ".ssa")
    try:
        text = src.read_text(encoding="utf-8-sig", errors="replace")
    except OSError:
        return False

    def to_sec(m, ass):
        h, mi, s, f = (int(x) for x in m.groups())
        return h * 3600 + mi * 60 + s + f / (100 if ass else 1000)

    def fmt(v, ass):
        cs = int(round(v * (100 if ass else 1000)))
        div = 100 if ass else 1000
        h, r = divmod(cs, 3600 * div)
        mi, r = divmod(r, 60 * div)
        s, f = divmod(r, div)
        return f"{h}:{mi:02d}:{s:02d}.{f:02d}" if ass else f"{h:02d}:{mi:02d}:{s:02d},{f:03d}"

    out = []
    if is_ass:
        for line in text.splitlines():
            if line.startswith("Dialogue:"):
                head, rest = line.split(":", 1)
                fields = rest.split(",", 3)
                if len(fields) == 4:
                    ms, me = _ASS_TIME.fullmatch(fields[1].strip()), _ASS_TIME.fullmatch(fields[2].strip())
                    if ms and me:
                        a = _edl_map_time(to_sec(ms, True) / scale, lead, parts)
                        if a is None:
                            continue
                        b = a + (to_sec(me, True) - to_sec(ms, True)) / scale
                        line = f"{head}:{fields[0]},{fmt(a, True)},{fmt(b, True)},{fields[3]}"
            out.append(line)
    else:
        for block in re.split(r"\n\s*\n", text.strip()):
            lines = block.splitlines()
            idx = next((i for i, l in enumerate(lines) if "-->" in l), None)
            if idx is None:
                continue
            start_s, end_s = (x.strip() for x in lines[idx].split("-->", 1))
            ms, me = _SRT_TIME.match(start_s), _SRT_TIME.match(end_s)
            if not (ms and me):
                continue
            a = _edl_map_time(to_sec(ms, False) / scale, lead, parts)
            if a is None:
                continue
            b = a + (to_sec(me, False) - to_sec(ms, False)) / scale
            lines[idx] = f"{fmt(a, False)} --> {fmt(b, False)}"
            out.append("\n".join(lines[idx - 1:] if idx else lines))
        out = ["\n\n".join(out) + "\n"]
    try:
        dst.write_text("\n".join(out), encoding="utf-8")
        return True
    except OSError:
        return False


def _edl_subtitles(sec_path: Path, edl: list, end_sec: float, tmp_dir: Path,
                   scale: float = 1.0, skip_keys: Optional[set] = None) -> list:
    """Extrait les sous-titres texte de la secondaire et les recale selon le montage.

    skip_keys : (langue, forcé) déjà présents dans la référence, inutiles à extraire.
    Toutes les pistes sont extraites en une seule lecture du fichier.

    Retourne [(fichier, propriétés mkvmerge -J), …] prêts à muxer.
    """
    lead, parts = _edl_plan(edl, end_sec)
    wanted = []
    for t in _mkv_tracks(sec_path):
        if t.get("type") != "subtitles" or _sub_key(t) in (skip_keys or set()):
            continue
        codec_id = ((t.get("properties") or {}).get("codec_id") or "").upper()
        ext = {"S_TEXT/ASS": ".ass", "S_TEXT/SSA": ".ass", "S_TEXT/UTF8": ".srt"}.get(codec_id)
        if not ext:
            continue  # sous-titres image (PGS/VobSub) : non recalables ici
        wanted.append((t, tmp_dir / f"edl_sub_{t['id']}{ext}"))
    if not wanted:
        return []
    try:
        res = subprocess.run(["mkvextract", str(sec_path), "tracks",
                              *(f"{t['id']}:{raw}" for t, raw in wanted)],
                             capture_output=True, text=True,
                             timeout=_io_timeout(600, sec_path))
        failed = res.returncode >= 2
    except subprocess.TimeoutExpired:
        failed = True
    if failed:
        # Fichiers peut-être tronqués : la fusion continue sans ces sous-titres.
        _log(tr("log.ma_subs_failed", path_name=sec_path.name))
        return []
    result = []
    for t, raw in wanted:
        fixed = raw.with_name(f"{raw.stem}_fixed{raw.suffix}")
        if raw.exists() and _remap_text_subtitles(raw, fixed, lead, parts, scale):
            result.append((fixed, t.get("properties", {}) or {}))
    return result


# ---------------------------------------------------------------------------
# Permissions helpers
# ---------------------------------------------------------------------------

def _apply_media_permissions(path: Path, is_dir: bool = False) -> None:
    """Applique owner + permissions du répertoire parent au fichier/dossier créé.

    Dossiers : 775 (owner+group peuvent créer/supprimer des fichiers)
    Fichiers  : 664 (owner+group peuvent lire/écrire)
    """
    try:
        st = path.parent.stat()
        os.chown(path, st.st_uid, st.st_gid)
        os.chmod(path, 0o775 if is_dir else 0o664)
    except OSError:
        pass


# ---------------------------------------------------------------------------
# Merge workflow
# ---------------------------------------------------------------------------

def _merge_pair(pair: MediaPair, output_dir: Path, originals_dir: Path,
                dry_run: bool, preferred_ref_lang: str = "",
                sync_points: Optional[list] = None,
                prev_offset_ms: float = 0.0,
                prev_speed: float = 1.0,
                force_ref: bool = False,
                hint_offset_ms: float = 0.0,
                hint_atempo: float = 0.0,
                sec_tracks: Optional[list] = None,
                replace_tracks: Optional[list] = None) -> bool:
    # Sans préférence : meilleure résolution, puis meilleur débit. Avec force_ref
    # (manuel, ou langue principale choisie en auto), la langue demandée sert de base
    # dès qu'elle est dans la paire ; sinon elle ne gagne qu'à qualité égale ou meilleure.
    best = pair.reference
    if best is None:
        return False
    best_lang = pair.ref_lang
    _log(f"━━━ {pair.match_key} ({pair.match_type})")
    if preferred_ref_lang and preferred_ref_lang not in pair.files:
        _log(tr("log.ma_pref_missing", lang=preferred_ref_lang.upper(), ref_lang=best_lang.upper()))
        preferred_ref_lang = ""
    if preferred_ref_lang and preferred_ref_lang in pair.files:
        candidate = pair.files[preferred_ref_lang]
        if force_ref or candidate.quality_key >= best.quality_key:
            ref_lang = preferred_ref_lang
            ref = candidate
            forced = True
        else:
            ref = best
            ref_lang = best_lang
            forced = False
            _log(tr("log.ma_pref_ignored", preferred_ref_lang=preferred_ref_lang.upper(), ref_lang=ref_lang.upper(), quality_score=f"{best.quality_score:,}", quality_score2=f"{candidate.quality_score:,}"))
    else:
        ref = best
        ref_lang = best_lang
        forced = False
    sec_items = {lang: v for lang, v in pair.files.items() if lang != ref_lang}

    suffix = tr("log.ma_forced") if forced else " [auto]"
    _log(tr("log.ma_reference", ref_lang=ref_lang.upper(), suffix=suffix, path_name=ref.path.name))
    _log(f"  {ref.width}×{ref.height}, "
         f"{ref.video_bitrate // 1000 if ref.video_bitrate else '?'}kbps, "
         f"score {ref.quality_score:,}")
    for lang, vinfo in sec_items.items():
        _log(tr("log.ma_secondary", lang=lang.upper(), path_name=vinfo.path.name))
        _log(tr("log.ma_duration_delta", v=f"{abs(ref.duration - vinfo.duration):.1f}"))

    truncated = _reference_is_truncated(ref)
    if truncated:
        _log(tr("log.ma_ref_truncated", video=_fmt_ts(truncated[0]), audio=_fmt_ts(truncated[1])))
        return False

    # Pistes audio à ajouter : toutes les langues de la secondaire absentes du
    # principal (mode auto) ou celles cochées (mode manuel, sec_tracks).
    # Pistes du principal à retirer : celles de même langue qu'une piste cochée
    # « remplacer » (mode manuel, replace_tracks).
    drop_ref_ids = set()
    sec_positions = {}
    for lang, vinfo in list(sec_items.items()):
        choices = secondary_audio_choices(ref.path, vinfo.path, lang, ref_lang)
        if sec_tracks is not None and len(sec_items) == 1:
            wanted = {int(x) for x in sec_tracks}
            positions = [c["pos"] for c in choices if c["pos"] in wanted]
        else:
            positions = [c["pos"] for c in choices if c["selected"]]
        if not positions:
            _log(tr("log.ma_no_new_audio", lang=lang.upper(), path_name=vinfo.path.name))
            del sec_items[lang]
            continue
        sec_positions[lang] = positions
        labels = ", ".join(c["key"] + (f" « {c['name']} »" if c["name"] else "")
                           for c in choices if c["pos"] in positions)
        _log(tr("log.ma_sec_tracks", lang=lang.upper(), tracks=labels))
        if replace_tracks and sec_tracks is not None and len(sec_items) == 1:
            for c in choices:
                if (c["pos"] in positions and c["pos"] in replace_tracks
                        and not drop_ref_ids.issuperset(c["ref_ids"])):
                    drop_ref_ids.update(c["ref_ids"])
                    _log(tr("log.ma_replaced", track=c["key"], formats=c["ref_formats"]))
    if not sec_items:
        _log(tr("log.ma_no_secondary_left"))
        return False

    if dry_run:
        _log(tr("log.ma_dry_none"))
        return True

    output_name = ref.path.name
    for patterns in EDITION_PATTERNS.values():
        for pattern in patterns:
            output_name = re.sub(pattern, "", output_name, flags=re.IGNORECASE)
    output_name = re.sub(r"\s*-\s*-\s*", " - ", output_name)
    output_name = re.sub(r"\s{2,}", " ", output_name)
    # Strip trailing dots/spaces from stem (e.g. "{edition-English}." → residual ".")
    _p = Path(output_name)
    output_name = _p.stem.rstrip(". ").strip() + _p.suffix

    with _lock:
        mark_custom = bool(_state.get("mark_custom", True))
    if mark_custom:
        output_name = _with_custom_tag(Path(output_name).stem) + Path(output_name).suffix

    output_path = output_dir / output_name
    # Même nom qu'un fichier d'entrée : pas de suffixe. Le fusionné prend sa place
    # une fois les originaux déplacés dans originals/.
    input_paths = {v.path.resolve() for v in pair.files.values()}
    replaces_input = output_path.resolve() in input_paths
    if output_path.exists() and not replaces_input:
        _log(tr("log.ma_output_exists", output_name=output_name))
        return False

    def _finalize(tmp_output: Path) -> None:
        originals_dir.mkdir(parents=True, exist_ok=True)
        _apply_media_permissions(originals_dir, is_dir=True)
        # Hors du dossier temporaire avant tout déplacement d'original : il est
        # effacé à la sortie du bloc, le fusionné ne doit jamais y rester.
        staged = output_dir / f".{output_path.stem}.merging{output_path.suffix}"
        shutil.move(str(tmp_output), str(staged))
        for _lang, vinfo in {ref_lang: ref, **sec_items}.items():
            dest = originals_dir / vinfo.path.name
            if dest.exists():
                dest = originals_dir / f"{vinfo.path.stem}_dup{vinfo.path.suffix}"
            shutil.move(str(vinfo.path), str(dest))
            _apply_media_permissions(dest)
            _log(tr("log.ma_original_moved", path_name=vinfo.path.name))
        # Le nom est libre même quand il reprend celui d'une entrée.
        os.replace(staged, output_path)
        _apply_media_permissions(output_path)

    if sync_points:
        # ── Mode segmenté : mesures manuelles Audition ────────────────────────
        prev_offset_sec = prev_offset_ms / 1000.0
        _log(tr("log.ma_segmented_mode", v=len(sync_points), prev_offset_sec=f"{prev_offset_sec:.3f}", prev_speed=f"{prev_speed:.5f}"))
        segments = _compute_segments(sync_points, prev_offset_sec, prev_speed)
        for j, seg in enumerate(segments):
            fr_end_str = f"{seg['fr_end']:.1f}s" if seg["fr_end"] is not None else "fin"
            _log(f"  Segment {j+1}: src FR {seg['fr_start']:.1f}→{fr_end_str}"
                 f" | atempo={seg['atempo']:.5f}x")

        with tempfile.TemporaryDirectory(prefix="multi_audio_", dir=output_dir) as tmpdir:
            tmp = Path(tmpdir)
            secondary_audios_final = []
            for lang, vinfo in sec_items.items():
                corrected = tmp / f"segmented_{lang}.mka"
                if not _apply_segmented_correction(vinfo.path, segments, corrected, tmp, lang):
                    _log(tr("log.ma_seg_fix_failed", lang=lang.upper()))
                    return False
                secondary_audios_final.append((corrected, lang, vinfo, prev_offset_sec,
                                               [(p, p) for p in sec_positions[lang]]))

            tmp_output = tmp / output_name
            _log(tr("log.ma_final_mux_seg"))
            if not _mux_multi_audio(ref_video=ref, ref_lang=ref_lang,
                                     secondary_audios=secondary_audios_final,
                                     drop_ref_ids=drop_ref_ids,
                                     expected_added=sum(map(len, sec_positions.values())),
                                     output_path=tmp_output):
                _log(tr("log.ma_mux_failed"))
                return False

            if tmp_output.stat().st_size < ref.file_size * 0.8:
                _log(tr("log.ma_output_small"))

            _finalize(tmp_output)

    else:
        # ── Analyse sync automatique multi-segments ───────────────────────────
        with tempfile.TemporaryDirectory(prefix="multi_audio_", dir=output_dir) as tmpdir:
            tmp = Path(tmpdir)
            # (langue, source, décalage, segments atempo, paliers, fichier audio, vitesse)
            sync_results = []
            for lang, vinfo in sec_items.items():
                delta = abs(ref.duration - vinfo.duration)
                # Montage différent (paliers) : assemblage sans perte. Les indices
                # manuels (hint_*) gardent l'analyse multi-segments.
                if not (hint_offset_ms or hint_atempo):
                    speed = _speed_factor(ref, vinfo)
                    try:
                        if speed != 1.0:
                            # Cadence différente (PAL) : audio remis à la vitesse de la
                            # référence avant l'analyse, qui ne voit plus qu'un décalage.
                            _log(tr("log.ma_speed_adjust", lang=lang.upper(), factor=f"{speed:.5f}",
                                    sec_fps=f"{vinfo.fps:.3f}", ref_fps=f"{ref.fps:.3f}"))
                            adjusted = _speed_adjust_audio(vinfo, speed, tmp / f"speed_{lang}.mka")
                            edl = _analyze_edit_sync(ref, adjusted, lang) if adjusted else None
                            if edl is not None:
                                sync_results.append((lang, vinfo, 0.0, [], edl, adjusted.path, speed))
                                continue
                            _log(tr("log.ma_speed_adjust_failed", lang=lang.upper()))
                        else:
                            edl = _analyze_edit_sync(ref, vinfo, lang)
                            if edl is not None:
                                sync_results.append((lang, vinfo, 0.0, [], edl, vinfo.path, 1.0))
                                continue
                        mismatch = None
                    except ContentMismatch as exc:
                        mismatch = exc
                    if speed == 1.0:
                        # Vitesse différente que la cadence n'annonce pas (Daria S01E04 :
                        # 3,2 %) : elle brouille les mesures, d'où l'échec ou un faux
                        # « autre épisode ». Mesurée sur la pente du décalage, corrigée,
                        # puis analyse refaite ; 2e passe = affinage sur l'audio corrigé.
                        factor, src, found = 1.0, vinfo, False
                        for attempt in range(2):
                            est = _estimate_speed(ref, src, refine=attempt > 0)
                            if est is None:
                                break
                            factor *= est
                            _log(tr("log.ma_speed_detected", lang=lang.upper(),
                                    factor=f"{factor:.5f}", pct=f"{(1 - factor) * 100:+.3f}"))
                            adjusted = _speed_adjust_audio(vinfo, factor, tmp / f"speed_{lang}_{attempt}.mka")
                            if adjusted is None:
                                break
                            try:
                                edl = _analyze_edit_sync(ref, adjusted, lang, retimed=True)
                                mismatch = None
                            except ContentMismatch as exc:
                                mismatch = exc
                                break
                            if edl is not None:
                                sync_results.append((lang, vinfo, 0.0, [], edl, adjusted.path, factor))
                                found = True
                                break
                            src = adjusted
                        if found:
                            continue
                    if mismatch is not None:
                        # Fusionner donnerait l'audio d'un autre épisode : fichiers laissés intacts.
                        _log(tr("log.ma_content_mismatch", lang=lang.upper(),
                                path_name=vinfo.path.name, conf=f"{mismatch.conf:.2f}"))
                        return False
                _log(tr("log.ma_delta_multiseg", lang=lang.upper(), delta=f"{delta:.1f}"))
                offset, segs = _analyze_multi_segment_sync(
                    ref.path, vinfo.path, ref.duration, vinfo.duration,
                    hint_offset_ms=hint_offset_ms,
                    hint_atempo=hint_atempo,
                )
                if not segs:
                    # Fallback: single constant-speed correction
                    _log(tr("log.ma_fallback_constant", lang=lang.upper()))
                    offset, speed = _analyze_audio_sync(
                        ref.path, vinfo.path, ref.duration, vinfo.duration
                    )
                    drift_pct = abs(speed - 1.0) * 100
                    _log(tr("log.ma_offset_speed", lang=lang.upper(), offset=f"{offset:+.3f}", speed=f"{speed:.5f}", v='  ⚠️ ' + f'{drift_pct:.3f}%' if drift_pct > 0.01 else ''))
                    segs = [{"fr_start": 0.0, "fr_end": None, "atempo": speed}] if abs(speed - 1.0) > 0.0001 else []
                sync_results.append((lang, vinfo, offset, segs, None, vinfo.path, 1.0))

            secondary_audios_final = []
            extra_subs = []
            ref_end = _stream_durations(ref.path)[0] or ref.duration
            ref_sub_keys = {_sub_key(t) for t in _mkv_tracks(ref.path)
                            if t.get("type") == "subtitles"}
            for lang, vinfo, offset, segs, edl, audio_src, speed in sync_results:
                positions = sec_positions[lang]
                same_order = [(p, p) for p in positions]
                if edl and speed == 1.0 and len(edl) == 1 and abs(edl[0][1]) < 0.005:
                    # Déjà synchrone : la source va directement au mux final, sans
                    # assemblage ni extraction (deux lectures complètes en moins).
                    secondary_audios_final.append((vinfo.path, lang, vinfo, 0.0, same_order))
                elif edl and (abs(speed - 1.0) > 1e-6 or _edl_has_gaps(edl, ref_end + 5.0)):
                    # Vitesse corrigée, retard initial ou manques : piste réencodée,
                    # continue dès 0 s (silence encodé là où la source n'a rien).
                    rendered = tmp / f"render_{lang}.mka"
                    # Rendu arrêté à la dernière image : la durée du fichier reste celle de la vidéo.
                    if not _render_edl_audio(vinfo, positions, speed, edl, ref_end,
                                             rendered, tmp):
                        _log(tr("log.ma_fix_failed", lang=lang.upper()))
                        return False
                    secondary_audios_final.append((rendered, lang, vinfo, 0.0,
                                                   list(enumerate(positions))))
                    extra_subs += _edl_subtitles(vinfo.path, edl, ref_end + 5.0, tmp,
                                                 scale=speed, skip_keys=ref_sub_keys)
                elif edl:
                    # Coupes seules : assemblage sans perte (mkvmerge).
                    src_ids = [t["id"] for t in _mkv_tracks(audio_src) if t.get("type") == "audio"]
                    positions = [p for p in positions if p < len(src_ids)]
                    assembled = tmp / f"edl_{lang}.mka"
                    lead = _build_edl_audio(audio_src, [src_ids[p] for p in positions], edl,
                                            ref_end + 5.0, assembled, tmp) if positions else None
                    if lead is None:
                        _log(tr("log.ma_fix_failed", lang=lang.upper()))
                        return False
                    # Le fichier assemblé ne contient que les pistes choisies, renumérotées.
                    secondary_audios_final.append((assembled, lang, vinfo, lead,
                                                   list(enumerate(positions))))
                    extra_subs += _edl_subtitles(vinfo.path, edl, ref_end + 5.0, tmp,
                                                 scale=speed, skip_keys=ref_sub_keys)
                elif segs:
                    corrected = tmp / f"auto_{lang}.mka"
                    if not _apply_segmented_correction(vinfo.path, segs, corrected, tmp, lang):
                        _log(tr("log.ma_fix_failed", lang=lang.upper()))
                        return False
                    secondary_audios_final.append((corrected, lang, vinfo, offset, same_order))
                else:
                    secondary_audios_final.append((vinfo.path, lang, vinfo, offset, same_order))

            tmp_output = tmp / output_name
            _log(tr("log.ma_final_mux"))
            if not _mux_multi_audio(ref_video=ref, ref_lang=ref_lang,
                                     secondary_audios=secondary_audios_final,
                                     drop_ref_ids=drop_ref_ids,
                                     expected_added=sum(map(len, sec_positions.values())),
                                     output_path=tmp_output,
                                     extra_subs=extra_subs):
                _log(tr("log.ma_mux_failed"))
                return False

            if tmp_output.stat().st_size < ref.file_size * 0.8:
                _log(tr("log.ma_output_small"))

            _finalize(tmp_output)

    _log(tr("log.ma_merge_ok", output_name=output_name))
    return True


# ---------------------------------------------------------------------------
# Mode manuel — paire explicite
# ---------------------------------------------------------------------------

def _manual_pair(file_ref: str, file_sec: str,
                 lang_ref: str = "", lang_sec: str = "") -> Optional[tuple]:
    ref_path = Path(file_ref)
    sec_path = Path(file_sec)
    if not ref_path.is_file():
        _log(tr("log.ma_ref_not_found", file_ref=file_ref))
        return None
    if not sec_path.is_file():
        _log(tr("log.ma_sec_not_found", file_sec=file_sec))
        return None
    if not lang_ref:
        lang_ref = detect_file_language(ref_path) or "und"
    if not lang_sec:
        lang_sec = detect_file_language(sec_path) or "und"
    if lang_ref == lang_sec:
        lang_sec = lang_sec + "_2"
    pair = MediaPair(
        files={
            lang_ref: _get_video_info(ref_path),
            lang_sec: _get_video_info(sec_path),
        },
        match_key=ref_path.stem,
        match_type="manuel",
    )
    return pair, lang_ref


# ---------------------------------------------------------------------------
# Job worker
# ---------------------------------------------------------------------------

def _run_job(directory: str, dry_run: bool, recursive: bool,
             preferred_ref_lang: str = "",
             mode: str = "auto",
             file_ref: str = "", file_sec: str = "",
             lang_ref: str = "", lang_sec: str = "",
             sync_points: Optional[list] = None,
             prev_offset_ms: float = 0.0,
             prev_speed: float = 1.0,
             tmdb_api_key: str = "",
             hint_offset_ms: float = 0.0,
             hint_atempo: float = 0.0,
             sec_tracks: Optional[list] = None,
             replace_tracks: Optional[list] = None) -> None:
    try:
        prod = "DRY RUN" if dry_run else "PRODUCTION"

        if mode == "manual":
            _log(tr("log.ma_mode_manual", prod=prod))
            result = _manual_pair(file_ref, file_sec, lang_ref, lang_sec)
            if result is None:
                return
            pair, forced_ref_lang = result
            with _lock:
                _state["total"] = 1
            output_dir = Path(file_ref).parent
            try:
                ok = _merge_pair(pair, output_dir=output_dir,
                                 originals_dir=output_dir / "originals",
                                 dry_run=dry_run,
                                 preferred_ref_lang=forced_ref_lang,
                                 sync_points=sync_points,
                                 prev_offset_ms=prev_offset_ms,
                                 prev_speed=prev_speed,
                                 force_ref=True,
                                 sec_tracks=sec_tracks,
                                 replace_tracks=replace_tracks)
                with _lock:
                    _state["processed"] += 1
                    if ok:
                        _state["success"] += 1
                    else:
                        _state["failed"] += 1
            except Exception as e:
                logger.exception("Erreur merge manuel")
                _log(tr("log.ma_error", e=e))
                with _lock:
                    _state["processed"] += 1
                    _state["failed"] += 1

        else:
            dir_path = Path(directory)
            if preferred_ref_lang:
                ref_label = LANG_NAMES.get(preferred_ref_lang, preferred_ref_lang) + tr("log.ma_forced")
            else:
                ref_label = tr("log.ma_ref_label_quality")
            _log(tr("log.ma_folder", directory=directory))
            _log(tr("log.ma_mode_auto", prod=prod, v=tr('common.yes') if recursive else tr('common.no'), ref_label=ref_label))

            dirs_to_process = []
            if recursive:
                for root, dirs, files in os.walk(dir_path):
                    dirs[:] = [d for d in dirs if d != "originals"]
                    if any(f.lower().endswith(".mkv") for f in files):
                        dirs_to_process.append(Path(root))
            else:
                dirs_to_process = [dir_path]

            tmdb_cache: dict[str, str] = {}
            all_pairs: list[tuple[MediaPair, Path, str]] = []
            for d in dirs_to_process:
                _log(f"Scan: {d}")
                eff_ref = preferred_ref_lang
                if not eff_ref and tmdb_api_key:
                    title = _extract_search_title(d)
                    if title:
                        if title not in tmdb_cache:
                            found = _tmdb_original_language(title, tmdb_api_key)
                            tmdb_cache[title] = found or ""
                            if found:
                                _log(tr("log.ma_tmdb_lang", title=title, found=found))
                            else:
                                _log(tr("log.ma_tmdb_not_found", title=title))
                        eff_ref = tmdb_cache.get(title) or ""
                dir_fallback = eff_ref or "en"
                pairs = _find_pairs(d, default_lang=dir_fallback)
                all_pairs.extend((p, d, eff_ref) for p in pairs)

            with _lock:
                _state["total"] = len(all_pairs)

            if not all_pairs:
                _log(tr("log.ma_no_pairs"))
            else:
                _log(tr("log.ma_pairs_found", v=len(all_pairs)))

            for pair, d, _eff_ref in all_pairs:
                try:
                    ok = _merge_pair(pair, output_dir=d,
                                     originals_dir=d / "originals",
                                     dry_run=dry_run,
                                     preferred_ref_lang=preferred_ref_lang,
                                     force_ref=bool(preferred_ref_lang),
                                     hint_offset_ms=hint_offset_ms,
                                     hint_atempo=hint_atempo)
                    with _lock:
                        _state["processed"] += 1
                        if ok:
                            _state["success"] += 1
                        else:
                            _state["failed"] += 1
                except Exception as e:
                    logger.exception("Erreur inattendue pour '%s'", pair.match_key)
                    _log(tr("log.ma_unexpected", e=e))
                    with _lock:
                        _state["processed"] += 1
                        _state["failed"] += 1

            with _lock:
                s, f = _state["success"], _state["failed"]
            _log(tr("log.ma_summary", s=s, f=f, v=len(all_pairs)))

    except Exception as e:
        logger.exception("Erreur fatale multi-audio job")
        _log(tr("log.ma_fatal", e=e))
    finally:
        with _lock:
            _state["running"] = False
            _state["done"] = True


def start_multi_audio_job(directory: str = "", dry_run: bool = True,
                          recursive: bool = False, preferred_ref_lang: str = "",
                          mode: str = "auto",
                          file_ref: str = "", file_sec: str = "",
                          lang_ref: str = "", lang_sec: str = "",
                          sync_points: Optional[list] = None,
                          prev_offset_ms: float = 0.0,
                          prev_speed: float = 1.0,
                          tmdb_api_key: str = "",
                          hint_offset_ms: float = 0.0,
                          hint_atempo: float = 0.0,
                          mark_custom: bool = True,
                          sec_tracks: Optional[list] = None,
                          replace_tracks: Optional[list] = None) -> bool:
    with _lock:
        if _state["running"]:
            return False
        _state.update({
            "mark_custom": bool(mark_custom),
            "running": True,
            "done": False,
            "log": deque(maxlen=500),
            "success": 0,
            "failed": 0,
            "total": 0,
            "processed": 0,
        })
    threading.Thread(
        target=_run_job,
        kwargs=dict(
            directory=directory, dry_run=dry_run, recursive=recursive,
            preferred_ref_lang=preferred_ref_lang,
            mode=mode, file_ref=file_ref, file_sec=file_sec,
            lang_ref=lang_ref, lang_sec=lang_sec,
            sync_points=sync_points, prev_offset_ms=prev_offset_ms,
            prev_speed=prev_speed, tmdb_api_key=tmdb_api_key,
            hint_offset_ms=hint_offset_ms,
            hint_atempo=hint_atempo,
            sec_tracks=sec_tracks,
            replace_tracks=replace_tracks,
        ),
        daemon=True,
    ).start()
    return True


# ---------------------------------------------------------------------------
# Dépendances
# ---------------------------------------------------------------------------

def check_multi_audio_deps() -> list[str]:
    return [tool for tool in ["ffmpeg", "ffprobe", "alass"]
            if shutil.which(tool) is None]
