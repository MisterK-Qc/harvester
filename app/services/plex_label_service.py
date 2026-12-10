import logging
import re
import threading
import time
from pathlib import Path

import requests
from plexapi.myplex import MyPlexAccount

from .tmdb_service import find_streaming_offers_tmdb
from app.i18n import tr

logger = logging.getLogger(__name__)

STREAMING_PROVIDERS_CA = {
    8:   "Netflix",
    119: "Amazon Prime Video",
    337: "Disney Plus",
    350: "Apple TV Plus",
    230: "Crave",
    531: "Paramount Plus",
    283: "Crunchyroll",
    314: "CBC Gem",
    146: "iciTouTV",
    469: "Club Illico",
    73:  "Tubi TV",
    520: "Discovery Plus",
    11:  "MUBI",
    192: "YouTube",          # TMDb "YouTube" (gratuit/ads)
    188: "YouTube",          # TMDb "YouTube Premium" — même label, un seul badge YouTube
}

# Mapping tag scène → nom de label Plex (doit correspondre aux valeurs de STREAMING_PROVIDERS_CA)
_SCENE_TAG_TO_LABEL = {
    "NF":    "Netflix",
    "AMZN":  "Amazon Prime Video",
    "DSNP":  "Disney Plus",
    "ATVP":  "Apple TV Plus",
    "CRAV":  "Crave",
    "PMTP":  "Paramount Plus",
    "CR":    "Crunchyroll",
    "GEM":   "CBC Gem",
    "TOUTV": "iciTouTV",
    "CLUB":  "Club Illico",
    "TUBI":  "Tubi TV",
    "DSCP":  "Discovery Plus",
    "MUBI":  "MUBI",
    "YT":    "YouTube",
}

# Regex qui détecte un tag scène entouré de délimiteurs (point, espace, tiret, début/fin)
_SCENE_TAG_RE = re.compile(
    r'(?:^|[\s.\-])(' + '|'.join(re.escape(t) for t in _SCENE_TAG_TO_LABEL) + r')(?:[\s.\-]|$)',
    re.IGNORECASE,
)

_job_lock = threading.Lock()
_job_status = {
    "running": False,
    "done": False,
    "total": 0,
    "processed": 0,
    "labeled": 0,
    "skipped": 0,
    "already_labeled": 0,
    "errors": 0,
    "log": [],
}


def get_job_status():
    with _job_lock:
        s = dict(_job_status)
        s["log"] = list(_job_status["log"])
        return s


def _update(**kwargs):
    with _job_lock:
        _job_status.update(kwargs)


def _log(msg):
    with _job_lock:
        _job_status["log"].append(msg)
        if len(_job_status["log"]) > 500:
            _job_status["log"] = _job_status["log"][-500:]


def _get_tmdb_id(item):
    for guid in getattr(item, "guids", []):
        gid = str(guid.id)
        if gid.startswith("tmdb://"):
            return gid[7:].split("?")[0]
        if "themoviedb" in gid.lower():
            parts = gid.split("://")
            if len(parts) > 1:
                return parts[1].split("?")[0]
    return None


def _get_label_from_filename(item, providers):
    """
    Cherche un tag scène (NF, DSNP, AMZN…) dans le nom des fichiers média de l'item.
    Retourne le label Plex correspondant si le tag est dans les providers sélectionnés,
    sinon None.
    """
    try:
        for media in getattr(item, "media", []):
            for part in getattr(media, "parts", []):
                fname = Path(part.file).stem if part.file else ""
                m = _SCENE_TAG_RE.search(fname)
                if m:
                    label = _SCENE_TAG_TO_LABEL.get(m.group(1).upper())
                    if label and label in providers.values():
                        return label
    except Exception:
        pass
    return None


def _get_label_by_title(title, year, media_type, api_key, providers):
    """
    Repli quand l'item n'a aucun <Guid> exposé par l'agent Plex (observé même sur des
    films bien reconnus, pas seulement des ajouts récents mal matchés — ex. 'The Burbs',
    qui a pourtant un résumé/une note complets). Recherche TMDb par titre+année, comme le
    fait déjà le tableau de bord (tmdb_service.find_streaming_offers_tmdb), au lieu de
    dépendre d'un ID déjà résolu par Plex.
    """
    stream_availability, _, _, _ = find_streaming_offers_tmdb(api_key, title, year or 0, media_type)
    if not stream_availability:
        return None
    wanted = set(providers.values())
    for name in stream_availability:
        if name in wanted:
            return name
    return None


def _get_streaming_labels(tmdb_id, media_type, api_key, watch_region, providers):
    url = f"https://api.themoviedb.org/3/{media_type}/{tmdb_id}/watch/providers"
    try:
        resp = requests.get(url, params={"api_key": api_key}, timeout=10)
        if resp.status_code != 200:
            return set()
        region_data = resp.json().get("results", {}).get(watch_region, {})
        # TMDb trie les providers par display_priority (le plus pertinent en premier).
        # On prend uniquement le premier match dans chaque catégorie par priorité.
        for category in ("flatrate", "free", "ads"):
            for p in region_data.get(category, []):
                pid = p.get("provider_id")
                if pid in providers:
                    return {providers[pid]}
        return set()
    except Exception as e:
        logger.warning(f"[LabelService] TMDb error for {media_type}/{tmdb_id}: {e}")
        return set()


def _worker(plex_token, api_key, library_configs, watch_region, providers):
    _update(running=True, done=False, total=0, processed=0,
            labeled=0, skipped=0, already_labeled=0, errors=0, log=[])
    try:
        account = MyPlexAccount(token=plex_token)
        server = next(
            (s for s in account.resources()
             if s.provides == "server" and getattr(s, "owned", False)),
            None,
        )
        if not server:
            _log(tr("msg.log_local_server_not_found"))
            return

        plex = server.connect()

        all_items = []
        for lib_name, media_type in library_configs:
            try:
                section = plex.library.section(lib_name)
                for item in section.all():
                    all_items.append((item, media_type))
            except Exception as e:
                _log(tr("msg.log_library_error", library=lib_name, error=e))

        _update(total=len(all_items))
        _log(tr("msg.log_sl_items", items=len(all_items), libraries=len(library_configs)))

        labeled = skipped = already_labeled = errors = 0

        for i, (item, media_type) in enumerate(all_items):
            try:
                existing = {lbl.tag for lbl in item.labels}

                # Déjà étiqueté lors d'un run précédent : l'étiquette de service streaming
                # ne doit être posée qu'une seule fois (à la première vérification de l'item).
                # On ne la retouche jamais après ça, même si le service disponible change sur
                # TMDb — seul un retrait manuel de l'étiquette dans Plex permet de re-vérifier.
                if existing & set(STREAMING_PROVIDERS_CA.values()):
                    already_labeled += 1
                    _update(processed=i + 1, already_labeled=already_labeled)
                    time.sleep(0.05)
                    continue

                # Étape 1 : tag scène dans le nom de fichier (priorité)
                label = _get_label_from_filename(item, providers)
                source = "fichier"

                # Étape 2 : fallback TMDb par ID (si l'agent Plex expose un <Guid> tmdb://)
                if not label:
                    tmdb_id = _get_tmdb_id(item)
                    if tmdb_id:
                        services = _get_streaming_labels(tmdb_id, media_type, api_key, watch_region, providers)
                        label = next(iter(services), None)
                        source = "TMDb (guid)"

                # Étape 3 : fallback TMDb par titre+année si aucun <Guid> n'est exposé —
                # arrive plus souvent qu'on pense, même sur des items bien reconnus par Plex.
                if not label:
                    label = _get_label_by_title(item.title, getattr(item, "year", None), media_type, api_key, providers)
                    source = tr("log.sl_source_title_year")

                if not label:
                    skipped += 1
                    _update(processed=i + 1, skipped=skipped)
                    time.sleep(0.05)
                    continue

                if label:
                    item.addLabel(label)
                    labeled += 1
                    _log(f"✅ {item.title} → {label} ({source})")

                _update(processed=i + 1, labeled=labeled, skipped=skipped, errors=errors)

            except Exception as e:
                errors += 1
                _log(f"❌ {item.title}: {e}")
                _update(processed=i + 1, errors=errors)

            time.sleep(0.25)

        _log(tr("msg.log_sl_done", labeled=labeled, already=already_labeled, skipped=skipped, errors=errors))

    except Exception as e:
        _log(tr("msg.log_fatal_error", error=e))
        logger.error("[LabelService] Fatal error", exc_info=True)
    finally:
        _update(running=False, done=True)


def start_label_job(plex_token, api_key, library_configs, watch_region, providers):
    """
    library_configs : list of (lib_name, media_type) tuples
    providers       : dict {provider_id: label_name}
    """
    t = threading.Thread(
        target=_worker,
        args=(plex_token, api_key, library_configs, watch_region, providers),
        daemon=True,
    )
    t.start()
