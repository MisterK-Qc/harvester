#!/usr/bin/env python3
"""
Détecte (et optionnellement corrige) les fichiers renommés à tort avec la team
« -MKQC » par le renommage scène post-remux, alors que la source n'était pas
un rip MKQC (fichiers FTP / releases de tiers).

Source de vérité : les logs Harvester. Chaque remux produit
    [MKV] queue remux start | job=... | src=<source> | dst=<destination>
suivi de
    [scene rename] <nom dst> → <nom final>

Règle : source SANS « MKQC » dans son nom  +  nom final se terminant par
« -MKQC »  ⇒  attribution erronée. Le fichier est renommé avec le nom
original de la source (extension .mkv), même dossier. Pour les films, la
balise Plex « {edition-…} » est ajoutée en fin de nom si une édition est
détectée (Extended, Unrated, Director's Cut…), comme le fait le remux.

Usage :
    python fix_mkqc_ftp_names.py                 # dry-run : liste seulement
    python fix_mkqc_ftp_names.py --apply         # renomme pour de vrai
    python fix_mkqc_ftp_names.py --csv rapport.csv
    python fix_mkqc_ftp_names.py --logs "X:/chemin/logs/app.log*" ...
    python fix_mkqc_ftp_names.py --map /mnt/user=//10.0.0.2

Les chemins des logs sont ceux du conteneur (/mnt/user/...) ; --map les
traduit vers les chemins accessibles depuis la machine qui exécute le script
(par défaut, les partages SMB d'Unraid). Sur Unraid même : --map /mnt/user=/mnt/user
"""
import argparse
import csv
import glob
import os
import re
import sys

# Même logique d'édition que le remux (balise Plex {edition-…} ajoutée aux films)
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from app.services.mkvtoolnix_service import edition_suffix_for_original  # noqa: E402

RE_EPISODE = re.compile(r"(?i)\bS\d{1,2}E\d{1,3}\b")

DEFAULT_LOGS = [
    "//10.0.0.2/appdata/harvester/logs/app.log*",
    "//10.0.0.2/appdata/harvester_alpha/logs/app.log*",
    "//10.0.0.2/appdata/harvester_beta/logs/app.log*",
    "//10.0.0.2/appdata/harvester_test/logs/app.log*",
    "//10.0.0.2/appdata/plexharvester/logs/app.log*",
]

RE_START = re.compile(r"^(\S+ \S+).*\[MKV\] queue remux start \| job=(\S+) \| src=(.*?) \| dst=(.*)$")
RE_RENAME = re.compile(r"^(\S+ \S+).*\[scene rename\] (.*?) → (.*)$")
RE_MKQC_END = re.compile(r"-MKQC\.mkv$", re.IGNORECASE)


def to_safe_filename(name: str) -> str:
    # Identique à mkvtoolnix_service.to_safe_filename
    name = re.sub(r"\s*:\s*", " - ", name)
    name = re.sub(r'[<>"/\\|?*]', "", name)
    return name.strip()


def map_path(p: str, mappings) -> str:
    for src, dst in mappings:
        if p.startswith(src):
            return dst + p[len(src):]
    return p


def parse_logs(patterns):
    files = sorted({f for pat in patterns for f in glob.glob(pat)})
    # Tri chronologique : app.log.YYYY-MM-DD avant app.log (fichier courant)
    files.sort(key=lambda f: (os.path.dirname(f), os.path.basename(f) == "app.log", f))

    results = {}  # final_path (conteneur) -> entrée ; la plus récente gagne
    for lf in files:
        pending = {}  # basename(dst) -> (ts, job, src, dst)
        try:
            fh = open(lf, encoding="utf-8", errors="replace")
        except OSError as e:
            print(f"[warn] {lf}: {e}", file=sys.stderr)
            continue
        with fh:
            for line in fh:
                line = line.rstrip("\n")
                m = RE_START.match(line)
                if m:
                    ts, job, src, dst = m.groups()
                    pending[os.path.basename(dst.strip())] = (ts, job, src.strip(), dst.strip())
                    continue
                m = RE_RENAME.match(line)
                if m:
                    ts, old_name, new_name = m.groups()
                    info = pending.pop(old_name.strip(), None)
                    if not info:
                        continue
                    _, job, src, dst = info
                    final_path = os.path.dirname(dst).rstrip("/") + "/" + new_name.strip()
                    results[final_path] = {
                        "date": ts, "job": job, "log": lf,
                        "src": src, "final": final_path,
                    }
    return results


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--logs", nargs="+", default=DEFAULT_LOGS, help="globs des fichiers app.log*")
    ap.add_argument("--map", action="append", default=None,
                    help="traduction de chemin CONTENEUR=LOCAL (répétable). Défaut: /mnt/user=//10.0.0.2")
    ap.add_argument("--apply", action="store_true", help="renommer réellement (sinon dry-run)")
    ap.add_argument("--csv", help="écrire le rapport dans ce fichier CSV")
    args = ap.parse_args()

    mappings = [tuple(m.split("=", 1)) for m in (args.map or ["/mnt/user=//10.0.0.2"])]

    entries = parse_logs(args.logs)
    wrong = [e for e in entries.values()
             if RE_MKQC_END.search(os.path.basename(e["final"]))
             and "mkqc" not in os.path.basename(e["src"]).lower()]
    wrong.sort(key=lambda e: e["date"])

    rows = []
    counts = {"ok": 0, "renamed": 0, "missing": 0, "conflict": 0, "error": 0}
    for e in wrong:
        src_stem = os.path.splitext(os.path.basename(e["src"]))[0]
        cur_local = map_path(e["final"], mappings)
        is_series = ("/Season " in e["final"]) or bool(RE_EPISODE.search(src_stem))
        edition = "" if is_series else edition_suffix_for_original(src_stem)
        target_name = to_safe_filename(src_stem + edition + ".mkv")
        tgt_local = os.path.join(os.path.dirname(cur_local), target_name)

        plain_local = os.path.join(os.path.dirname(cur_local), to_safe_filename(src_stem + ".mkv"))

        if not os.path.exists(cur_local):
            if os.path.exists(tgt_local):
                status = "déjà corrigé"
            elif edition and os.path.exists(plain_local):
                status = "déjà corrigé (sans balise édition)"
            else:
                status = "introuvable"
            counts["missing"] += 1
        elif os.path.exists(tgt_local):
            status = "conflit (cible existe)"
            counts["conflict"] += 1
        elif args.apply:
            try:
                os.rename(cur_local, tgt_local)
                status = "renommé"
                counts["renamed"] += 1
            except OSError as ex:
                status = f"erreur: {ex}"
                counts["error"] += 1
        else:
            status = "à renommer"
            counts["ok"] += 1

        rows.append({
            "statut": status, "date": e["date"],
            "actuel": cur_local, "original": target_name,
            "source": e["src"], "job": e["job"],
        })
        print(f"[{status}] {os.path.basename(cur_local)}\n    → {target_name}")

    mode = "APPLY" if args.apply else "DRY-RUN"
    print(f"\n[{mode}] {len(wrong)} fichier(s) MKQC à tort | à renommer={counts['ok']} "
          f"renommés={counts['renamed']} introuvables/déjà corrigés={counts['missing']} "
          f"conflits={counts['conflict']} erreurs={counts['error']}")

    if args.csv:
        with open(args.csv, "w", newline="", encoding="utf-8-sig") as f:
            w = csv.DictWriter(f, fieldnames=list(rows[0].keys()) if rows else ["statut"])
            w.writeheader()
            w.writerows(rows)
        print(f"Rapport : {args.csv}")


if __name__ == "__main__":
    main()
