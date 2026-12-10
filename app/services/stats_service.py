from app.i18n import tr

# Genre Plex (anglais ou français, en minuscules) -> identifiant canonique.
# Le libellé affiché vient de languages/*.json (clé genre.<id>) dans la langue active.
GENRE_IDS = {
    "action": "action",
    "adventure": "adventure", "aventure": "adventure",
    "animation": "animation",
    "comedy": "comedy", "comédie": "comedy",
    "crime": "crime",
    "documentary": "documentary", "documentaire": "documentary",
    "drama": "drama", "drame": "drama",
    "family": "family", "familial": "family", "famille": "family",
    "fantasy": "fantasy", "fantastique": "fantasy",
    "history": "history", "histoire": "history",
    "horror": "horror", "horreur": "horror",
    "music": "music", "musique": "music",
    "mystery": "mystery", "mystère": "mystery",
    "romance": "romance",
    "science fiction": "science_fiction", "science-fiction": "science_fiction",
    "tv movie": "tv_movie", "téléfilm": "tv_movie",
    "thriller": "thriller",
    "war": "war", "guerre": "war",
    "western": "western",
    "action & adventure": "action_adventure", "action & aventure": "action_adventure",
    "sci-fi & fantasy": "scifi_fantasy", "science-fiction & fantastique": "scifi_fantasy",
}


def normalize_genre(genre_tag):
    if not genre_tag:
        return tr("genre.unknown")
    genre_id = GENRE_IDS.get(genre_tag.lower().strip())
    return tr(f"genre.{genre_id}") if genre_id else genre_tag.capitalize()


def parse_resolution(res_str):
    try:
        if not res_str:
            return None
        res_str = str(res_str).lower()
        if '4k' in res_str:
            return 2160
        elif '1080' in res_str:
            return 1080
        elif '720' in res_str:
            return 720
        elif 'sd' in res_str:
            return 480
        elif res_str.endswith('p'):
            return int(res_str.replace('p', ''))
    except Exception:
        return None
    return None


def build_empty_stats():
    return {
        "total_items": 0,
        "total_movies": 0,
        "total_shows": 0,
        "total_artists": 0,
        "total_albums": 0,
        "average_per_lib": 0,
        "top_services": [],
        "resolutions": {},
        "genres": {},
        "movie_genres": {},
        "show_genres": {}
    }


def build_stats_context(total_items, total_movies, total_shows, total_artists, total_albums,
                        libs_count, service_counter, resolution_counter, genre_counter,
                        movie_genre_counter, show_genre_counter):
    average_per_lib = round(total_items / max(libs_count, 1), 1)
    top_services = service_counter.most_common(10)

    return {
        "total_items": total_items,
        "total_movies": total_movies,
        "total_shows": total_shows,
        "total_artists": total_artists,
        "total_albums": total_albums,
        "average_per_lib": average_per_lib,
        "top_services": top_services,
        "resolutions": dict(resolution_counter),
        "genres": dict(genre_counter),
        "movie_genres": dict(movie_genre_counter),
        "show_genres": dict(show_genre_counter)
    }