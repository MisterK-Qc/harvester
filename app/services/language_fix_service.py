"""
Language Fix — corrige l'étiquette de langue d'une piste audio sur un fichier
déjà présent dans la bibliothèque Plex (contrairement à mkvtoolnix_service, qui
traite les fichiers encore dans l'inbox). Plex affiche uniquement la langue
stockée dans le conteneur MKV ; il n'y a aucun moyen de la corriger depuis l'UI
Plex, d'où cet outil.
"""

import logging
import os
import re
import threading
import time

from . import mkvtoolnix_service as mkv
from .config_service import load_config
from app.i18n import tr

logger = logging.getLogger(__name__)


def search_media(plex, query: str, libtype: str = "") -> list:
    kwargs = {"title": query}
    if libtype in ("movie", "show"):
        kwargs["libtype"] = libtype
    results = plex.library.search(**kwargs)[:20]
    return [
        {
            "key":   str(r.ratingKey),
            "title": r.title,
            "year":  getattr(r, "year", None),
            "type":  r.type,
        }
        for r in results
    ]


def list_episodes(plex, show_key: int) -> list:
    show = plex.fetchItem(show_key)
    return [
        {
            "key":     str(ep.ratingKey),
            "season":  ep.seasonNumber,
            "episode": ep.index,
            "title":   ep.title,
        }
        for ep in show.episodes()
    ]


def _display_title(item) -> str:
    if item.type == "episode":
        season  = getattr(item, "parentIndex", None) or 0
        episode = getattr(item, "index", None) or 0
        return f"{item.grandparentTitle} — S{season:02d}E{episode:02d} — {item.title}"
    year = getattr(item, "year", None)
    return f"{item.title} ({year})" if year else item.title


def _resolve_path(plex_path: str) -> str:
    """
    Traduit le chemin tel que rapporté par Plex vers un chemin accessible par ce
    conteneur, via PLEX_PATH_FROM/PLEX_PATH_TO (Config > MKVToolNix). Nécessaire
    quand Plex et Harvester tournent dans des conteneurs Docker séparés avec des
    mappings de volumes différents pour la même bibliothèque (ex: Plex voit
    /data/Film.mkv, Harvester voit /mnt/user/Plex/Film.mkv).
    """
    cfg = load_config()
    prefix_from = cfg.get("PLEX_PATH_FROM", "")
    prefix_to = cfg.get("PLEX_PATH_TO", "")
    if prefix_from and plex_path.startswith(prefix_from):
        return prefix_to + plex_path[len(prefix_from):]
    return plex_path


def probe_item(plex, rating_key: int, mkvmerge_path: str):
    """
    Retourne (titre_affiché, parts) où parts est la liste des fichiers de l'item
    (généralement un seul) avec leurs pistes audio actuelles.
    """
    item = plex.fetchItem(rating_key)
    parts_out = []
    part_idx = 0
    for media in item.media:
        for part in media.parts:
            plex_path = part.file or ""
            file_path = _resolve_path(plex_path)
            exists = os.path.isfile(file_path)
            is_mkv = file_path.lower().endswith(mkv.MATROSKA_EXTS)

            error = None
            tracks = []
            if not exists:
                error = tr("msg.file_not_on_container", path=file_path)
                if file_path != plex_path:
                    error += tr("msg.original_plex_path", path=plex_path)
                error += tr("msg.check_path_mapping")
            elif is_mkv:
                tracks = mkv.extract_languages(file_path, mkvmerge_path)
                if len(tracks) == 1 and tracks[0].get("lang_code") == "erreur":
                    # Sentinelle extract_languages() : mkvmerge n'a pas pu lire le
                    # fichier (corrompu ?) — ce n'est pas une vraie piste éditable.
                    error = tr("msg.mkv_cannot_analyze", path=file_path)
                    tracks = []

            parts_out.append({
                "part_index": part_idx,
                "file":       file_path,
                "filename":   os.path.basename(file_path),
                "is_mkv":     is_mkv,
                "exists":     exists,
                "error":      error,
                "tracks":     tracks,
            })
            part_idx += 1
    return _display_title(item), parts_out


def apply_fix(plex, rating_key: int, part_index: int, edits: list,
              mkvmerge_path: str, mkvpropedit_path: str) -> list:
    """
    edits : [{"track_index": int, "lang": str}, ...] — track_index 1-based (piste audio).
    Le chemin du fichier est résolu depuis Plex (jamais depuis le client) pour éviter
    qu'un appel malveillant ne cible un fichier arbitraire sur le serveur.
    Déclenche item.analyze() ensuite pour que Plex relise les pistes immédiatement.
    """
    item = plex.fetchItem(rating_key)
    file_path = _apply_to_item(item, part_index, edits, mkvmerge_path, mkvpropedit_path)
    try:
        item.analyze()
    except Exception as e:
        logger.warning("[LanguageFix] item.analyze() a échoué pour %s: %s", rating_key, e)

    return mkv.extract_languages(file_path, mkvmerge_path)


_LANG_RE = re.compile(r"[A-Za-z]{2,3}(-[A-Za-z0-9]{2,8}){0,3}")


def validate_edits(edits) -> list:
    """Normalise et valide [{track_index, lang}] ; lève ValueError si invalide."""
    out = []
    for edit in edits or []:
        lang = str((edit or {}).get("lang") or "")
        if not lang:
            continue
        # Code de langue IETF (ex. fr, fr-CA, en-US) : rien d'autre ne doit atteindre mkvpropedit
        if not _LANG_RE.fullmatch(lang):
            raise ValueError(tr("msg.invalid_lang_code", code=lang[:40]))
        idx = int(edit["track_index"])
        if idx < 1 or idx > 99:
            raise ValueError(tr("msg.missing_params"))
        out.append({"track_index": idx, "lang": lang})
    return out


def _apply_to_item(item, part_index: int, edits: list,
                   mkvmerge_path: str, mkvpropedit_path: str) -> str:
    """Applique les corrections à un fichier de l'item ; retourne son chemin."""
    flat_parts = [part for media in item.media for part in media.parts]
    if part_index < 0 or part_index >= len(flat_parts):
        raise ValueError(tr("msg.item_file_not_found"))

    plex_path = flat_parts[part_index].file or ""
    file_path = _resolve_path(plex_path)

    if not os.path.isfile(file_path):
        msg = tr("msg.file_not_on_container", path=file_path)
        if file_path != plex_path:
            msg += tr("msg.original_plex_path", path=plex_path)
        msg += tr("msg.check_path_mapping")
        raise ValueError(msg)

    if not file_path.lower().endswith(mkv.MATROSKA_EXTS):
        raise ValueError(tr("msg.lf_matroska_only"))

    # Noms actuels des pistes : un suffixe « (synchro) » est conservé au renommage.
    try:
        audio_names = [(t.get("properties") or {}).get("track_name") or ""
                       for t in mkv.probe_tracks(file_path, mkvmerge_path).get("tracks", [])
                       if t.get("type") == "audio"]
    except Exception:
        audio_names = []
    for edit in validate_edits(edits):
        idx = edit["track_index"]
        mkv.set_audio_track_language(
            file_path, mkvpropedit_path,
            track_index=idx,
            new_lang=edit["lang"],
            current_name=audio_names[idx - 1] if 0 < idx <= len(audio_names) else "",
        )
    return file_path


# ─── Traitement par lot (série complète ou saison) ──────────────────────────
#
# Un seul lot à la fois, en mémoire. Étape 1 : analyse de tous les épisodes,
# regroupés par « disposition » de pistes audio (mêmes étiquettes dans le même
# ordre) — la piste 1 n'est pas forcément la même langue d'un épisode à l'autre.
# Étape 2 : l'utilisateur choisit les corrections par groupe, appliquées à
# chaque fichier du groupe. L'état survit au changement de page.

_batch_lock = threading.Lock()
_batch: dict = {"status": "idle"}


def _ep_label(ep) -> str:
    s = getattr(ep, "parentIndex", None) or 0
    e = getattr(ep, "index", None) or 0
    return f"S{s:02d}E{e:02d}"


def get_batch_state() -> dict:
    with _batch_lock:
        b = dict(_batch)
        if "groups" in b:
            b["groups"] = [
                {k: v for k, v in g.items() if k != "targets"} | {"count": len(g["targets"])}
                for g in b["groups"]
            ]
        b["errors"] = list(b.get("errors") or [])[-200:]
        return b


def clear_batch() -> bool:
    with _batch_lock:
        if _batch.get("status") in ("probing", "applying"):
            return False
        _batch.clear()
        _batch["status"] = "idle"
        return True


def start_batch_probe(plex, show_key: int, season, mkvmerge_path: str) -> None:
    show = plex.fetchItem(show_key)
    episodes = show.episodes()
    if season is not None:
        episodes = [ep for ep in episodes if (getattr(ep, "parentIndex", None) or 0) == season]
    if not episodes:
        raise ValueError(tr("tools.lf_batch_no_episode"))

    scope = show.title
    if season is not None:
        scope += f" — {tr('tools.lf_batch_season', n=season)}"

    with _batch_lock:
        if _batch.get("status") in ("probing", "applying"):
            raise RuntimeError(tr("tools.lf_batch_busy"))
        _batch.clear()
        _batch.update({
            "status": "probing", "scope": scope, "total": len(episodes),
            "processed": 0, "groups": [], "errors": [], "skipped": 0,
            "started_at": time.time(),
        })

    def run():
        groups: dict = {}
        for ep in episodes:
            label = _ep_label(ep)
            try:
                part_idx = 0
                for media in ep.media:
                    for part in media.parts:
                        plex_path = part.file or ""
                        file_path = _resolve_path(plex_path)
                        err = None
                        if not os.path.isfile(file_path):
                            err = tr("msg.file_not_on_container", path=file_path)
                        elif not file_path.lower().endswith(mkv.MATROSKA_EXTS):
                            err = tr("tools.lf_unsupported")
                        if err:
                            with _batch_lock:
                                _batch["skipped"] += 1
                                _batch["errors"].append(f"{label} : {err}")
                            part_idx += 1
                            continue
                        tracks = mkv.extract_languages(file_path, mkvmerge_path)
                        if not tracks or tracks[0].get("lang_code") == "erreur":
                            with _batch_lock:
                                _batch["skipped"] += 1
                                _batch["errors"].append(
                                    f"{label} : " + tr("msg.mkv_cannot_analyze", path=file_path))
                            part_idx += 1
                            continue
                        sig = tuple(t["label"] for t in tracks)
                        g = groups.get(sig)
                        if g is None:
                            g = groups[sig] = {
                                "tracks": [{"track_index": t["track_index"], "label": t["label"]}
                                           for t in tracks],
                                "episodes": [], "targets": [],
                            }
                        g["targets"].append((str(ep.ratingKey), part_idx, label))
                        g["episodes"].append(label)
                        part_idx += 1
            except Exception as e:
                logger.exception("[LanguageFix] batch probe %s", label)
                with _batch_lock:
                    _batch["errors"].append(f"{label} : {e}")
            with _batch_lock:
                _batch["processed"] += 1
                _batch["groups"] = sorted(groups.values(), key=lambda g: -len(g["targets"]))
        with _batch_lock:
            _batch["status"] = "ready"

    threading.Thread(target=run, daemon=True, name="lf-batch-probe").start()


def start_batch_apply(plex, group_edits: dict, mkvmerge_path: str, mkvpropedit_path: str) -> None:
    """group_edits : {index_groupe(str|int): [{track_index, lang}]}"""
    with _batch_lock:
        if _batch.get("status") != "ready":
            raise RuntimeError(tr("tools.lf_batch_busy"))
        groups = _batch.get("groups") or []
        jobs = []
        for gi, edits in (group_edits or {}).items():
            gi = int(gi)
            if gi < 0 or gi >= len(groups):
                continue
            edits = validate_edits(edits)
            if edits:
                jobs.extend((t, edits) for t in groups[gi]["targets"])
        if not jobs:
            raise ValueError(tr("tools.lf_choose_lang"))
        _batch.update({"status": "applying", "total": len(jobs), "processed": 0,
                       "fixed": 0, "errors": []})

    def run():
        for (rating_key, part_idx, label), edits in jobs:
            try:
                item = plex.fetchItem(int(rating_key))
                _apply_to_item(item, part_idx, edits, mkvmerge_path, mkvpropedit_path)
                try:
                    item.analyze()
                except Exception as e:
                    logger.warning("[LanguageFix] analyze %s: %s", rating_key, e)
                with _batch_lock:
                    _batch["fixed"] += 1
            except Exception as e:
                logger.exception("[LanguageFix] batch apply %s", label)
                with _batch_lock:
                    _batch["errors"].append(f"{label} : {e}")
            with _batch_lock:
                _batch["processed"] += 1
        with _batch_lock:
            _batch["status"] = "done"
            _batch["finished_at"] = time.time()

    threading.Thread(target=run, daemon=True, name="lf-batch-apply").start()
