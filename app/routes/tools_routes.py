import re
import json
import logging
import time
from pathlib import Path

from flask import (
    Blueprint,
    render_template,
    session,
    redirect,
    url_for,
    request,
    jsonify,
    Response,
    current_app,
)
from plexapi.myplex import MyPlexAccount

from ..services.plex_label_service import (
    STREAMING_PROVIDERS_CA,
    get_job_status,
    start_label_job,
)
from ..services.rename_scene_service import (
    get_rename_job_status,
    start_rename_job,
    MEDIAINFO_AVAILABLE,
    FFMPEG_AVAILABLE,
)
from ..services.multi_audio_service import (
    get_multi_audio_status,
    start_multi_audio_job,
    check_multi_audio_deps,
    secondary_audio_choices,
    detect_file_language,
    LANG_NAMES,
    _parse_timecode,
)
from ..services.spotify_harvester_service import (
    get_spotify_job_status,
    start_spotify_job,
    check_spotdl_available,
)
from ..services.music_codec_label_service import (
    get_job_status as get_music_codec_status,
    start_music_codec_job,
)
from ..services.mkvtoolnix_service import get_mkvtoolnix_binaries, load_mkv_languages
from ..services import language_fix_service
from ..services.plex_token_service import get_plex_token
from ..i18n import tr

logger = logging.getLogger(__name__)
tools_bp = Blueprint("tools", __name__)


def _get_local_libraries(plex_token):
    account = MyPlexAccount(token=plex_token)
    server = next(
        (s for s in account.resources()
         if s.provides == "server" and getattr(s, "owned", False)),
        None,
    )
    if not server:
        return []
    plex = server.connect()
    libs = []
    for section in plex.library.sections():
        if section.type in ("movie", "show"):
            libs.append({
                "name": section.title,
                "type": section.type,
            })
    return libs


def _get_music_libraries(plex_token):
    account = MyPlexAccount(token=plex_token)
    server = next(
        (s for s in account.resources()
         if s.provides == "server" and getattr(s, "owned", False)),
        None,
    )
    if not server:
        return []
    plex = server.connect()
    return [
        {"name": section.title, "type": section.type}
        for section in plex.library.sections()
        if section.type == "artist"
    ]


def _get_local_plex(plex_token):
    account = MyPlexAccount(token=plex_token)
    server = next(
        (s for s in account.resources()
         if s.provides == "server" and getattr(s, "owned", False)),
        None,
    )
    if not server:
        return None
    return server.connect()


@tools_bp.route("/tools")
def tools_page():
    if not session.get("logged_in"):
        return redirect(url_for("auth.login"))

    libraries = []
    music_libraries = []
    error = None
    try:
        libraries = _get_local_libraries(get_plex_token())
        music_libraries = _get_music_libraries(get_plex_token())
    except Exception as e:
        error = str(e)
        logger.warning(f"[Tools] impossible de lister les bibliothèques: {e}")

    return render_template(
        "tools.html",
        libraries=libraries,
        music_libraries=music_libraries,
        providers=STREAMING_PROVIDERS_CA,
        job_status=get_job_status(),
        rename_status=get_rename_job_status(),
        multi_audio_status=get_multi_audio_status(),
        multi_audio_deps=check_multi_audio_deps(),
        mediainfo_available=MEDIAINFO_AVAILABLE,
        ffmpeg_available=FFMPEG_AVAILABLE,
        spotify_status=get_spotify_job_status(),
        spotdl_available=check_spotdl_available(),
        spotify_output_dir=current_app.config.get("SPOTIFY_OUTPUT_DIR", ""),
        music_codec_status=get_music_codec_status(),
        mkv_language_list=load_mkv_languages(),
        error=error,
        active_tool=request.args.get("tool", "streaming"),
    )


@tools_bp.route("/tools/label/run", methods=["POST"])
def label_run():
    if not session.get("logged_in"):
        return jsonify({"error": tr("msg.not_logged_in")}), 401

    status = get_job_status()
    if status["running"]:
        return jsonify({"error": tr("msg.job_running")}), 409

    data = request.get_json(force=True)
    library_names = data.get("libraries", [])
    watch_region = data.get("watch_region", "CA")
    selected_ids = [int(p) for p in data.get("providers", list(STREAMING_PROVIDERS_CA.keys()))]

    if not library_names:
        return jsonify({"error": tr("msg.no_library_selected")}), 400

    providers = {pid: name for pid, name in STREAMING_PROVIDERS_CA.items()
                 if pid in selected_ids}

    # Résoudre les media_types
    library_configs = []
    try:
        libs = _get_local_libraries(get_plex_token())
        type_map = {lib["name"]: "tv" if lib["type"] == "show" else "movie" for lib in libs}
        for name in library_names:
            mt = type_map.get(name, "movie")
            library_configs.append((name, mt))
    except Exception as e:
        return jsonify({"error": str(e)}), 500

    api_key = current_app.config.get("TMDB_API_KEY", "")
    start_label_job(get_plex_token(), api_key, library_configs, watch_region, providers)
    return jsonify({"ok": True})


@tools_bp.route("/tools/label/status")
def label_status():
    if not session.get("logged_in"):
        return jsonify({"error": tr("msg.not_logged_in")}), 401
    return jsonify(get_job_status())


@tools_bp.route("/tools/label/stream")
def label_stream():
    if not session.get("logged_in"):
        return redirect(url_for("auth.login"))

    def generate():
        sent = 0
        while True:
            status = get_job_status()
            log = status.get("log", [])

            while sent < len(log):
                yield f"data: {json.dumps({'type': 'log', 'msg': log[sent]})}\n\n"
                sent += 1

            yield f"data: {json.dumps({'type': 'status', 'running': status['running'], 'done': status['done'], 'total': status['total'], 'processed': status['processed'], 'labeled': status['labeled'], 'skipped': status['skipped'], 'already_labeled': status['already_labeled'], 'errors': status['errors']})}\n\n"

            if status["done"] and sent >= len(log):
                yield f"data: {json.dumps({'type': 'done'})}\n\n"
                break

            time.sleep(1)

    return Response(
        generate(),
        mimetype="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


# ─── Codec Musique ──────────────────────────────────────────────────────────

@tools_bp.route("/tools/music_codec/run", methods=["POST"])
def music_codec_run():
    if not session.get("logged_in"):
        return jsonify({"error": tr("msg.not_logged_in")}), 401

    status = get_music_codec_status()
    if status["running"]:
        return jsonify({"error": tr("msg.job_running")}), 409

    data = request.get_json(force=True)
    library_name = data.get("library")
    if not library_name:
        return jsonify({"error": tr("msg.no_library_selected")}), 400

    start_music_codec_job(get_plex_token(), library_name)
    return jsonify({"ok": True})


@tools_bp.route("/tools/music_codec/status")
def music_codec_status():
    if not session.get("logged_in"):
        return jsonify({"error": tr("msg.not_logged_in")}), 401
    return jsonify(get_music_codec_status())


@tools_bp.route("/tools/music_codec/stream")
def music_codec_stream():
    if not session.get("logged_in"):
        return redirect(url_for("auth.login"))

    def generate():
        sent = 0
        while True:
            status = get_music_codec_status()
            log = status.get("log", [])

            while sent < len(log):
                yield f"data: {json.dumps({'type': 'log', 'msg': log[sent]})}\n\n"
                sent += 1

            yield f"data: {json.dumps({'type': 'status', 'running': status['running'], 'done': status['done'], 'total': status['total'], 'processed': status['processed'], 'labeled': status['labeled'], 'unchanged': status['unchanged'], 'errors': status['errors']})}\n\n"

            if status["done"] and sent >= len(log):
                yield f"data: {json.dumps({'type': 'done'})}\n\n"
                break

            time.sleep(1)

    return Response(
        generate(),
        mimetype="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


# ─── Spotify Harvester ──────────────────────────────────────────────────────

_SPOTDL_ALLOWED_HOSTS = {
    "open.spotify.com", "play.spotify.com", "spotify.link",
    "www.youtube.com", "youtube.com", "m.youtube.com", "music.youtube.com", "youtu.be",
}


def _is_valid_spotdl_url(value):
    """
    Accepte seulement des liens Spotify/YouTube (ou URI spotify:...). Empêche qu'une
    entrée commençant par « - » soit interprétée comme une option de spotdl.
    spotdl accepte aussi « lien_youtube|lien_spotify » : chaque partie est validée.
    """
    from urllib.parse import urlsplit
    if len(value) > 2000:
        return False
    for part in value.split("|"):
        part = part.strip()
        if re.fullmatch(r"spotify:[A-Za-z]+:[A-Za-z0-9]+", part):
            continue
        try:
            parsed = urlsplit(part)
        except ValueError:
            return False
        if parsed.scheme not in ("http", "https") or (parsed.hostname or "").lower() not in _SPOTDL_ALLOWED_HOSTS:
            return False
    return True


@tools_bp.route("/tools/spotify/run", methods=["POST"])
def spotify_run():
    if not session.get("logged_in"):
        return jsonify({"error": tr("msg.not_logged_in")}), 401

    status = get_spotify_job_status()
    if status["running"]:
        return jsonify({"error": tr("msg.job_running")}), 409

    if not check_spotdl_available():
        return jsonify({"error": tr("msg.spotdl_missing")}), 400

    cfg = current_app.config
    output_dir = cfg.get("SPOTIFY_OUTPUT_DIR", "")
    if not output_dir:
        return jsonify({"error": tr("msg.spotify_output_missing")}), 400

    data = request.get_json(silent=True) or {}

    urls = [str(u).strip() for u in (data.get("urls") or []) if str(u).strip()]
    if not urls:
        return jsonify({"error": tr("msg.spotify_no_link")}), 400
    invalid = [u for u in urls if not _is_valid_spotdl_url(u)]
    if invalid:
        return jsonify({"error": tr("msg.spotify_link_refused", link=invalid[0][:200])}), 400

    playlists = [
        {"url": u, "name": f"Lien {i + 1}", "format": "", "bitrate": ""}
        for i, u in enumerate(urls)
    ]

    started = start_spotify_job(
        playlists=playlists,
        output_dir=output_dir,
        audio_format=cfg.get("SPOTIFY_FORMAT", "mp3"),
        bitrate=cfg.get("SPOTIFY_BITRATE", "auto"),
        threads=cfg.get("SPOTIFY_THREADS", 4),
        client_id=cfg.get("SPOTIFY_CLIENT_ID", ""),
        client_secret=cfg.get("SPOTIFY_CLIENT_SECRET", ""),
        cookie_file=cfg.get("SPOTIFY_COOKIE_FILE", ""),
        max_retries=cfg.get("SPOTIFY_MAX_RETRIES", 2),
        dry_run=bool(data.get("dry_run", False)),
        user_auth=cfg.get("SPOTIFY_USER_AUTH", False),
    )
    if not started:
        return jsonify({"error": tr("msg.job_running")}), 409
    return jsonify({"ok": True})


@tools_bp.route("/tools/spotify/status")
def spotify_status():
    if not session.get("logged_in"):
        return jsonify({"error": tr("msg.not_logged_in")}), 401
    return jsonify(get_spotify_job_status())


@tools_bp.route("/tools/spotify/stream")
def spotify_stream():
    if not session.get("logged_in"):
        return redirect(url_for("auth.login"))

    def generate():
        sent = 0
        while True:
            status = get_spotify_job_status()
            log = status.get("log", [])

            while sent < len(log):
                yield f"data: {json.dumps({'type': 'log', 'msg': log[sent]})}\n\n"
                sent += 1

            yield f"data: {json.dumps({'type': 'status', 'running': status['running'], 'done': status['done'], 'total': status['total'], 'processed': status['processed'], 'success': status['success'], 'failed': status['failed']})}\n\n"

            if status["done"] and sent >= len(log):
                yield f"data: {json.dumps({'type': 'done'})}\n\n"
                break

            time.sleep(1)

    return Response(
        generate(),
        mimetype="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


# ─── Rename Scene ─────────────────────────────────────────────────────────────

@tools_bp.route("/tools/rename/run", methods=["POST"])
def rename_run():
    if not session.get("logged_in"):
        return jsonify({"error": tr("msg.not_logged_in")}), 401

    status = get_rename_job_status()
    if status["running"]:
        return jsonify({"error": tr("msg.job_running")}), 409

    data = request.get_json(force=True)
    path = (data.get("path") or "").strip()
    if not path:
        return jsonify({"error": tr("msg.path_missing")}), 400

    api_key = current_app.config.get("TMDB_API_KEY", "")

    start_rename_job(
        path=path,
        tmdb_api_key=api_key,
        dry_run=bool(data.get("dry_run", True)),
        recursive=bool(data.get("recursive", False)),
        no_justwatch=bool(data.get("no_justwatch", False)),
        service=data.get("service") or None,
        source=data.get("source") or None,
        resolution=data.get("resolution") or None,
        vcodec=data.get("vcodec") or None,
        acodec=data.get("acodec") or None,
        reprocess=bool(data.get("reprocess", False)),
        force=bool(data.get("force", False)),
        team=data.get("team") or None,
        country=data.get("country") or "CA",
        tmdb_id_override=data.get("tmdb_id") or None,
        name_filter=data.get("name_filter") or None,
        validate=bool(data.get("validate", False)),
        corrupted_dir=(data.get("corrupted_dir") or "").strip() or None,
        output_dir=(data.get("output_dir") or "").strip() or None,
    )
    return jsonify({"ok": True})


@tools_bp.route("/tools/rename/status")
def rename_status():
    if not session.get("logged_in"):
        return jsonify({"error": tr("msg.not_logged_in")}), 401
    return jsonify(get_rename_job_status())


@tools_bp.route("/tools/rename/stream")
def rename_stream():
    if not session.get("logged_in"):
        return redirect(url_for("auth.login"))

    def generate():
        sent = 0
        while True:
            status = get_rename_job_status()
            log = status.get("log", [])

            while sent < len(log):
                yield f"data: {json.dumps({'type': 'log', 'msg': log[sent]})}\n\n"
                sent += 1

            yield f"data: {json.dumps({'type': 'status', 'running': status['running'], 'done': status['done'], 'total': status['total'], 'processed': status['processed'], 'renamed': status['renamed'], 'already_ok': status['already_ok'], 'errors': status['errors'], 'corrupted': status['corrupted'], 'unidentified': status['unidentified']})}\n\n"

            if status["done"] and sent >= len(log):
                yield f"data: {json.dumps({'type': 'done'})}\n\n"
                break

            time.sleep(1)

    return Response(
        generate(),
        mimetype="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


# ─── Multi Audio Merger ───────────────────────────────────────────────────────

@tools_bp.route("/tools/multi-audio/run", methods=["POST"])
def multi_audio_run():
    if not session.get("logged_in"):
        return jsonify({"error": tr("msg.not_logged_in")}), 401

    status = get_multi_audio_status()
    if status["running"]:
        return jsonify({"error": tr("msg.job_running")}), 409

    data = request.get_json(force=True)
    mode = data.get("mode", "auto")

    if mode == "manual":
        file_ref = (data.get("file_ref") or "").strip()
        file_sec = (data.get("file_sec") or "").strip()
        if not file_ref or not file_sec:
            return jsonify({"error": tr("msg.two_paths_required")}), 400
    else:
        directory = (data.get("directory") or "").strip()
        if not directory:
            return jsonify({"error": tr("msg.folder_path_missing")}), 400
        file_ref = file_sec = ""

    # Optional segmented-correction params (manual mode only)
    raw_sync_points = data.get("sync_points") or []
    sync_points = None
    if mode == "manual" and raw_sync_points:
        sync_points = []
        for pt in raw_sync_points:
            try:
                sync_points.append({
                    "en": _parse_timecode(str(pt.get("en", "0"))),
                    "fr": _parse_timecode(str(pt.get("fr", "0"))),
                })
            except (ValueError, TypeError):
                pass
        if not sync_points:
            sync_points = None

    prev_offset_ms = float(data.get("prev_offset_ms") or 0)
    prev_speed = float(data.get("prev_speed") or 1.0)
    hint_offset_ms = float(data.get("hint_offset_ms") or 0)
    hint_atempo = float(data.get("hint_atempo") or 0)
    # Pistes audio cochées du fichier secondaire (mode manuel) ; None = sélection auto.
    raw_tracks = data.get("sec_tracks")
    sec_tracks = None
    if mode == "manual" and isinstance(raw_tracks, list):
        sec_tracks = [int(x) for x in raw_tracks if str(x).lstrip("-").isdigit()]

    # Parmi elles, celles qui remplacent les pistes de même langue du principal.
    raw_replace = data.get("replace_tracks")
    replace_tracks = None
    if sec_tracks and isinstance(raw_replace, list):
        replace_tracks = [int(x) for x in raw_replace if str(x).isdigit()]

    # Langue principale imposée en auto ; vide = meilleure résolution puis débit.
    ref_lang = str(data.get("ref_lang") or "").strip().lower()
    if ref_lang not in LANG_NAMES:
        ref_lang = ""

    start_multi_audio_job(
        directory=data.get("directory", ""),
        dry_run=bool(data.get("dry_run", True)),
        recursive=bool(data.get("recursive", False)),
        preferred_ref_lang=ref_lang,
        mode=mode,
        file_ref=file_ref,
        file_sec=file_sec,
        lang_ref=data.get("lang_ref", ""),
        lang_sec=data.get("lang_sec", ""),
        sync_points=sync_points,
        prev_offset_ms=prev_offset_ms,
        prev_speed=prev_speed,
        tmdb_api_key=current_app.config.get("TMDB_API_KEY", ""),
        hint_offset_ms=hint_offset_ms,
        hint_atempo=hint_atempo,
        mark_custom=bool(data.get("mark_custom", True)),
        sec_tracks=sec_tracks,
        replace_tracks=replace_tracks,
    )
    return jsonify({"ok": True})


@tools_bp.route("/tools/multi-audio/tracks", methods=["POST"])
def multi_audio_tracks():
    """Pistes audio du fichier secondaire (mode manuel), avec la sélection proposée."""
    if not session.get("logged_in"):
        return jsonify({"error": tr("msg.not_logged_in")}), 401
    data = request.get_json(force=True) or {}
    file_ref = Path((data.get("file_ref") or "").strip())
    file_sec = Path((data.get("file_sec") or "").strip())
    if not file_ref.is_file() or not file_sec.is_file():
        return jsonify({"error": tr("msg.two_paths_required")}), 400
    lang_ref = data.get("lang_ref") or detect_file_language(file_ref) or ""
    lang_sec = data.get("lang_sec") or detect_file_language(file_sec) or ""
    return jsonify({"tracks": secondary_audio_choices(file_ref, file_sec, lang_sec, lang_ref)})


@tools_bp.route("/tools/multi-audio/status")
def multi_audio_status_route():
    if not session.get("logged_in"):
        return jsonify({"error": tr("msg.not_logged_in")}), 401
    return jsonify(get_multi_audio_status())


@tools_bp.route("/tools/multi-audio/stream")
def multi_audio_stream():
    if not session.get("logged_in"):
        return redirect(url_for("auth.login"))

    def generate():
        sent = 0
        while True:
            status = get_multi_audio_status()
            log = status.get("log", [])

            while sent < len(log):
                yield f"data: {json.dumps({'type': 'log', 'msg': log[sent]})}\n\n"
                sent += 1

            yield f"data: {json.dumps({'type': 'status', 'running': status['running'], 'done': status['done'], 'total': status['total'], 'processed': status['processed'], 'success': status['success'], 'failed': status['failed']})}\n\n"

            if status["done"] and sent >= len(log):
                yield f"data: {json.dumps({'type': 'done'})}\n\n"
                break

            time.sleep(1)

    return Response(
        generate(),
        mimetype="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


# ─── Correction langue (fichiers déjà dans la bibliothèque Plex) ─────────────

@tools_bp.route("/tools/language-fix/search")
def language_fix_search():
    if not session.get("logged_in"):
        return jsonify({"ok": False, "error": tr("msg.not_logged_in")}), 401

    q = (request.args.get("q") or "").strip()
    libtype = (request.args.get("type") or "").strip()
    if not q:
        return jsonify({"ok": True, "results": []})

    try:
        plex = _get_local_plex(get_plex_token())
        if not plex:
            return jsonify({"ok": False, "error": tr("msg.local_server_not_found")}), 500
        results = language_fix_service.search_media(plex, q, libtype)
        return jsonify({"ok": True, "results": results})
    except Exception as e:
        logger.exception("[LanguageFix] search")
        return jsonify({"ok": False, "error": str(e)}), 500


@tools_bp.route("/tools/language-fix/episodes/<int:show_key>")
def language_fix_episodes(show_key):
    if not session.get("logged_in"):
        return jsonify({"ok": False, "error": tr("msg.not_logged_in")}), 401
    try:
        plex = _get_local_plex(get_plex_token())
        if not plex:
            return jsonify({"ok": False, "error": tr("msg.local_server_not_found")}), 500
        episodes = language_fix_service.list_episodes(plex, show_key)
        return jsonify({"ok": True, "episodes": episodes})
    except Exception as e:
        logger.exception("[LanguageFix] episodes")
        return jsonify({"ok": False, "error": str(e)}), 500


@tools_bp.route("/tools/language-fix/probe/<int:rating_key>")
def language_fix_probe(rating_key):
    if not session.get("logged_in"):
        return jsonify({"ok": False, "error": tr("msg.not_logged_in")}), 401

    mkvmerge_path, mkvpropedit_path = get_mkvtoolnix_binaries(current_app.config)
    if not mkvmerge_path:
        return jsonify({"ok": False, "error": tr("msg.mkvtoolnix_missing")}), 500

    try:
        plex = _get_local_plex(get_plex_token())
        if not plex:
            return jsonify({"ok": False, "error": tr("msg.local_server_not_found")}), 500
        title, parts = language_fix_service.probe_item(plex, rating_key, mkvmerge_path)
        return jsonify({"ok": True, "title": title, "parts": parts})
    except Exception as e:
        logger.exception("[LanguageFix] probe")
        return jsonify({"ok": False, "error": str(e)}), 500


@tools_bp.route("/tools/language-fix/apply", methods=["POST"])
def language_fix_apply():
    if not session.get("logged_in"):
        return jsonify({"ok": False, "error": tr("msg.not_logged_in")}), 401

    mkvmerge_path, mkvpropedit_path = get_mkvtoolnix_binaries(current_app.config)
    if not (mkvmerge_path and mkvpropedit_path):
        return jsonify({"ok": False, "error": tr("msg.mkvtoolnix_missing")}), 500

    data = request.get_json(silent=True) or {}
    rating_key = data.get("rating_key")
    part_index = data.get("part_index")
    edits = data.get("edits") or []

    if rating_key is None or part_index is None or not edits:
        return jsonify({"ok": False, "error": tr("msg.missing_params")}), 400

    try:
        plex = _get_local_plex(get_plex_token())
        if not plex:
            return jsonify({"ok": False, "error": tr("msg.local_server_not_found")}), 500
        if language_fix_service.has_removals(edits):
            # Suppression de pistes = remux complet du fichier : en arrière-plan
            language_fix_service.start_single_apply(
                plex, int(rating_key), int(part_index), edits, mkvmerge_path, mkvpropedit_path
            )
            return jsonify({"ok": True, "background": True})
        tracks = language_fix_service.apply_fix(
            plex, int(rating_key), int(part_index), edits, mkvmerge_path, mkvpropedit_path
        )
        return jsonify({"ok": True, "tracks": tracks})
    except RuntimeError as e:
        return jsonify({"ok": False, "error": str(e)}), 409
    except ValueError as e:
        return jsonify({"ok": False, "error": str(e)}), 400
    except Exception as e:
        logger.exception("[LanguageFix] apply")
        return jsonify({"ok": False, "error": str(e)}), 500


@tools_bp.route("/tools/language-fix/batch/status")
def language_fix_batch_status():
    if not session.get("logged_in"):
        return jsonify({"ok": False, "error": tr("msg.not_logged_in")}), 401
    return jsonify({"ok": True, "batch": language_fix_service.get_batch_state()})


@tools_bp.route("/tools/language-fix/batch/clear", methods=["POST"])
def language_fix_batch_clear():
    if not session.get("logged_in"):
        return jsonify({"ok": False, "error": tr("msg.not_logged_in")}), 401
    if not language_fix_service.clear_batch():
        return jsonify({"ok": False, "error": tr("tools.lf_batch_busy")}), 409
    return jsonify({"ok": True})


@tools_bp.route("/tools/language-fix/batch/probe", methods=["POST"])
def language_fix_batch_probe():
    if not session.get("logged_in"):
        return jsonify({"ok": False, "error": tr("msg.not_logged_in")}), 401

    mkvmerge_path, _ = get_mkvtoolnix_binaries(current_app.config)
    if not mkvmerge_path:
        return jsonify({"ok": False, "error": tr("msg.mkvtoolnix_missing")}), 500

    data = request.get_json(silent=True) or {}
    try:
        show_key = int(data.get("show_key"))
        season = data.get("season")
        season = None if season in (None, "") else int(season)
    except (TypeError, ValueError):
        return jsonify({"ok": False, "error": tr("msg.missing_params")}), 400

    try:
        plex = _get_local_plex(get_plex_token())
        if not plex:
            return jsonify({"ok": False, "error": tr("msg.local_server_not_found")}), 500
        language_fix_service.start_batch_probe(plex, show_key, season, mkvmerge_path)
        return jsonify({"ok": True})
    except RuntimeError as e:
        return jsonify({"ok": False, "error": str(e)}), 409
    except Exception as e:
        logger.exception("[LanguageFix] batch probe")
        return jsonify({"ok": False, "error": str(e)}), 500


@tools_bp.route("/tools/language-fix/batch/apply", methods=["POST"])
def language_fix_batch_apply():
    if not session.get("logged_in"):
        return jsonify({"ok": False, "error": tr("msg.not_logged_in")}), 401

    mkvmerge_path, mkvpropedit_path = get_mkvtoolnix_binaries(current_app.config)
    if not (mkvmerge_path and mkvpropedit_path):
        return jsonify({"ok": False, "error": tr("msg.mkvtoolnix_missing")}), 500

    data = request.get_json(silent=True) or {}
    group_edits = data.get("groups")
    if not isinstance(group_edits, dict) or not group_edits:
        return jsonify({"ok": False, "error": tr("tools.lf_choose_lang")}), 400

    try:
        plex = _get_local_plex(get_plex_token())
        if not plex:
            return jsonify({"ok": False, "error": tr("msg.local_server_not_found")}), 500
        language_fix_service.start_batch_apply(plex, group_edits, mkvmerge_path, mkvpropedit_path)
        return jsonify({"ok": True})
    except RuntimeError as e:
        return jsonify({"ok": False, "error": str(e)}), 409
    except ValueError as e:
        return jsonify({"ok": False, "error": str(e)}), 400
    except Exception as e:
        logger.exception("[LanguageFix] batch apply")
        return jsonify({"ok": False, "error": str(e)}), 500
