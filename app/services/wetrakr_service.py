"""
wetrakr_service.py — Lecture des listes publiques WeTrakr (remplace Trakt).

API : https://api.wetrakr.com, version passée dans l'en-tête `wetrakr-api-version`.
Une liste publique se lit avec la seule clé d'application (`wetrakr-api-key`),
sans OAuth utilisateur ; une liste privée répond 403 PRIVATE.

Sortie : même forme normalisée que trakt_service.normalize_items() (type, title,
year, tmdb_id, imdb_id, tvdb_id, et pour saisons/épisodes : show_title, season,
episode, show_tmdb_id, show_tvdb_id, show_imdb_id) — le matching Plex, la
réserve et le scheduler n'ont donc rien à savoir de la source.
"""
import logging
import os
import re
import time

import requests

from app.i18n import tr

logger = logging.getLogger(__name__)

BASE_URL    = "https://api.wetrakr.com"
API_VERSION = "1"
PAGE_LIMIT  = 100
MAX_PAGES   = 100          # garde-fou : 10 000 éléments
TIMEOUT     = 20

_URL_RE = re.compile(r"^(?:https?://)?(?:www\.)?wetrakr\.com/(?:.*/)?lists?/(\d+)(?:[/?#].*)?$", re.I)


def is_wetrakr_url(url: str) -> bool:
    url = (url or "").strip()
    return bool(_URL_RE.match(url) or url.isdigit())


def parse_list_id(url: str) -> int:
    """`https://wetrakr.com/lists/376`, `wetrakr.com/lists/376/...` ou `376` → 376."""
    url = (url or "").strip()
    if url.isdigit():
        return int(url)
    m = _URL_RE.match(url)
    if not m:
        raise ValueError(tr("msg.wetrakr_url_unrecognized"))
    return int(m.group(1))


def _headers(api_key: str) -> dict:
    return {
        "wetrakr-api-key":     api_key,
        "wetrakr-api-version": API_VERSION,
        "Accept":              "application/json",
        "User-Agent":          f"Harvester/{os.environ.get('BUILD_NUMBER', 'dev')} (+https://github.com/MisterK-Qc/harvester)",
    }


def _get(api_key: str, path: str, params: dict | None = None) -> requests.Response:
    """GET avec une seule attente si la limite par minute est atteinte (429)."""
    url = f"{BASE_URL}{path}"
    for attempt in range(2):
        resp = requests.get(url, headers=_headers(api_key), params=params, timeout=TIMEOUT)
        if resp.status_code == 429 and attempt == 0:
            body = _json(resp)
            if body.get("error") == "QUOTA_EXCEEDED":
                break  # quota quotidien : inutile d'attendre
            wait = min(int(resp.headers.get("RateLimit-Reset", "10") or 10), 60)
            logger.warning("[WETRAKR] Limite de requêtes atteinte, nouvel essai dans %ss", wait)
            time.sleep(wait)
            continue
        break
    _raise_for_status(resp)
    return resp


def _json(resp) -> dict:
    try:
        data = resp.json()
        return data if isinstance(data, dict) else {}
    except ValueError:
        return {}


def _raise_for_status(resp) -> None:
    if resp.ok:
        return
    body = _json(resp)
    code = body.get("error", "")
    if resp.status_code == 403 and code == "PRIVATE":
        raise ValueError(tr("msg.wetrakr_list_private"))
    if resp.status_code == 404:
        raise ValueError(tr("msg.wetrakr_list_not_found"))
    client_invalid = resp.status_code == 400 and "client" in str(body.get("message", "")).lower()
    if resp.status_code in (401, 403, 423) or client_invalid:
        raise ValueError(tr("msg.wetrakr_key_rejected", error=body.get("message") or code or resp.status_code))
    if resp.status_code == 429:
        raise ValueError(tr("msg.wetrakr_rate_limited"))
    raise RuntimeError(f"WeTrakr HTTP {resp.status_code}: {body.get('message') or resp.text[:200]}")


def _year(*dates) -> int | None:
    for d in dates:
        if d and len(str(d)) >= 4 and str(d)[:4].isdigit():
            return int(str(d)[:4])
    return None


def normalize_items(raw_items: list) -> list[dict]:
    """Éléments WeTrakr → forme normalisée (voir l'en-tête du module)."""
    result, skipped = [], {}
    for raw in raw_items:
        t   = raw.get("type")
        ids = raw.get("ids") or {}

        if t in ("movie", "show"):
            result.append({
                "type":    t,
                "title":   raw.get("title") or raw.get("original_title") or "",
                "year":    _year(raw.get("release_date"), raw.get("first_air_date"), raw.get("air_date")),
                "tmdb_id": ids.get("tmdb"),
                "imdb_id": ids.get("imdb"),
                "tvdb_id": ids.get("tvdb"),
            })
            continue

        if t in ("season", "episode"):
            show     = raw.get("show") or {}
            show_ids = show.get("ids") or raw.get("show_ids") or {}
            item = {
                "type":         t,
                "show_title":   show.get("title") or show.get("original_title") or "",
                "year":         _year(show.get("first_air_date"), raw.get("air_date")),
                "tmdb_id":      ids.get("tmdb"),
                "imdb_id":      ids.get("imdb"),
                "tvdb_id":      ids.get("tvdb"),
                "show_tmdb_id": show_ids.get("tmdb"),
                "show_tvdb_id": show_ids.get("tvdb"),
                "show_imdb_id": show_ids.get("imdb"),
            }
            if t == "season":
                item["title"]  = item["show_title"]
                item["season"] = raw.get("number") if raw.get("number") is not None else raw.get("season_number")
            else:
                item["title"]   = raw.get("title") or ""
                item["season"]  = raw.get("season_number")
                item["episode"] = raw.get("number") if raw.get("number") is not None else raw.get("episode_number")
            result.append(item)
            continue

        skipped[t or "unknown"] = skipped.get(t or "unknown", 0) + 1

    if skipped:
        logger.debug("[WETRAKR] Types ignorés : %s", skipped)
    return result


def fetch_wetrakr_list(api_key: str, url: str) -> tuple[str, list[dict]]:
    """
    Lit une liste publique WeTrakr. Retourne (nom_de_la_liste, items_normalisés),
    dans l'ordre de la liste (list_item_rank quand la liste est triée par rang).
    Lève ValueError pour une URL invalide, une liste privée/introuvable ou une clé refusée.
    """
    if not api_key:
        raise ValueError(tr("msg.wetrakr_key_missing"))
    list_id = parse_list_id(url)

    meta = _get(api_key, f"/lists/{list_id}").json()
    name = meta.get("name") or f"WeTrakr {list_id}"

    raw_items, page = [], 1
    while page <= MAX_PAGES:
        resp = _get(api_key, f"/lists/{list_id}/items/all", {"page": page, "limit": PAGE_LIMIT})
        batch = resp.json() or []
        raw_items.extend(batch)
        page_count = int(resp.headers.get("X-Pagination-Page-Count", "1") or 1)
        if page >= page_count or not batch:
            break
        page += 1

    if meta.get("sort_by", "rank") == "rank" and all(i.get("list_item_rank") is not None for i in raw_items):
        raw_items.sort(key=lambda i: i["list_item_rank"])
        if meta.get("sort_how") == "desc":
            raw_items.reverse()

    items = normalize_items(raw_items)
    logger.info("[WETRAKR] Liste %s « %s » : %d éléments (%d normalisés)", list_id, name, len(raw_items), len(items))
    return name, items
