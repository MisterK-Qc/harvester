#!/usr/bin/env python3
"""
Met la piste audio française « par défaut » dans les MKV d'une bibliothèque.

Deux cas sont corrigés (fichiers .mkv avec au moins 2 pistes audio, dont une FR) :
  NO_DEFAULT      aucune piste audio n'a le drapeau « par défaut ».
                  Signature du bug de l'onglet MKV (mkvpropedit track:{id} en
                  base 0 retirait le drapeau de la piste FR qu'on venait de choisir).
  NOT_FR_DEFAULT  la piste par défaut n'est pas française alors qu'une piste FR existe.

Cas laissés tels quels : déjà une piste FR par défaut, plusieurs pistes par
défaut, aucune piste FR, fichiers non-MKV (mp4, avi…).

Choix de la piste FR (même logique que le remux) : fr-CA / VFQ d'abord, puis
fr. Les pistes de description audio et de commentaires sont ignorées.

Seuls les en-têtes sont modifiés (mkvpropedit) : pas de remux, quelques
secondes par fichier.

Usage (dans le conteneur Harvester, qui a mkvtoolnix) :
    python fix_audio_default.py /mnt/user/Plex                 # simulation
    python fix_audio_default.py /mnt/user/Plex --apply         # corrige
    python fix_audio_default.py /mnt/user/Plex --only NO_DEFAULT --csv rapport.csv
"""
import argparse
import csv
import json
import os
import shutil
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor

SKIP_DIRS = {".Recycle.Bin", "$RECYCLE.BIN", "@eaDir", ".Trash"}
FR_CODES = {"fr", "fre", "fra"}
EXCLUDE_WORDS = ("descri", "commentaire", "commentary", " ad", "(ad", "[ad", "audiodesc")


def _name_indicates_fr_ca(name_l: str) -> bool:
    return (
        'vfq' in name_l or 'quebec' in name_l or 'québec' in name_l or
        ' canada' in name_l or '(qc' in name_l or 'canadien' in name_l or
        'french (canada)' in name_l or 'français (canada)' in name_l or
        'fr-ca' in name_l or 'fr_ca' in name_l or 'fr ca' in name_l
    )


def classify_track(props: dict):
    """Retourne (is_fr, is_fr_ca, excluded)."""
    ietf = (props.get("language_ietf") or "").lower()
    lang = (props.get("language") or "").lower()
    name = (props.get("track_name") or "").lower()
    is_fr_ca = "fr-ca" in ietf or lang in {"fr-ca", "fra-ca", "fre-ca"} or _name_indicates_fr_ca(name)
    is_fr = is_fr_ca or ietf.split("-")[0] in FR_CODES or lang.split("-")[0] in FR_CODES
    excluded = any(w in f" {name}" for w in EXCLUDE_WORDS)
    return is_fr, is_fr_ca, excluded


def analyse(path: str, mkvmerge: str):
    """Retourne (statut, index_a_cible (1-based) | None, description) ou None si rien à faire."""
    try:
        out = subprocess.run([mkvmerge, "-J", path], capture_output=True, text=True,
                             encoding="utf-8", errors="replace", timeout=120)
        meta = json.loads(out.stdout or "{}")
    except Exception as e:
        return "ERROR", None, f"mkvmerge -J: {e}"
    audio = [t for t in meta.get("tracks", []) if t.get("type") == "audio"]
    if len(audio) < 2:
        return None

    infos = []
    for i, t in enumerate(audio, start=1):
        p = t.get("properties", {}) or {}
        is_fr, is_fr_ca, excluded = classify_track(p)
        infos.append({
            "idx": i,
            "default": bool(p.get("default_track")),
            "fr": is_fr and not excluded,
            "fr_ca": is_fr_ca and not excluded,
            "label": f"a{i}:{p.get('language_ietf') or p.get('language') or 'und'}:{p.get('track_name') or ''}",
        })

    defaults = [x for x in infos if x["default"]]
    fr_tracks = [x for x in infos if x["fr"]]
    if not fr_tracks:
        return None
    if not defaults:
        status = "NO_DEFAULT"
    elif len(defaults) == 1 and not defaults[0]["fr"]:
        status = "NOT_FR_DEFAULT"
    else:
        return None

    target = next((x for x in fr_tracks if x["fr_ca"]), fr_tracks[0])
    desc = " | ".join(x["label"] + (" [DEF]" if x["default"] else "") for x in infos)
    return status, (target["idx"], len(infos), target["label"]), desc


def apply_fix(path: str, mkvpropedit: str, target_idx: int, n_audio: int):
    cmd = [mkvpropedit, path]
    for i in range(1, n_audio + 1):
        cmd += ["--edit", f"track:a{i}", "--set", f"flag-default={1 if i == target_idx else 0}"]
    res = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=120)
    # mkvpropedit : 0 = OK, 1 = avertissements, 2 = erreur
    if res.returncode >= 2:
        return False, (res.stdout or res.stderr).strip()[-300:]
    return True, ""


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("root", help="dossier racine à parcourir (ex. /mnt/user/Plex)")
    ap.add_argument("--apply", action="store_true", help="modifier les fichiers (sinon simulation)")
    ap.add_argument("--only", choices=["NO_DEFAULT", "NOT_FR_DEFAULT"], help="ne traiter qu'un des deux cas")
    ap.add_argument("--csv", help="écrire le rapport dans ce fichier CSV")
    ap.add_argument("--mkvmerge", default=shutil.which("mkvmerge") or "mkvmerge")
    ap.add_argument("--mkvpropedit", default=shutil.which("mkvpropedit") or "mkvpropedit")
    ap.add_argument("--workers", type=int, default=4)
    args = ap.parse_args()

    if not shutil.which(args.mkvmerge) and not os.path.isfile(args.mkvmerge):
        sys.exit(f"mkvmerge introuvable ({args.mkvmerge}) : lancer dans le conteneur Harvester ou passer --mkvmerge")

    files = []
    for dp, dns, fns in os.walk(args.root):
        dns[:] = [d for d in dns if d not in SKIP_DIRS]
        files += [os.path.join(dp, f) for f in fns if f.lower().endswith(".mkv")]
    print(f"{len(files)} fichiers .mkv sous {args.root} — mode {'CORRECTION' if args.apply else 'SIMULATION'}",
          flush=True)

    results, counts, targets = [], {}, {}
    with ThreadPoolExecutor(args.workers) as ex:
        for done, (path, res) in enumerate(zip(files, ex.map(lambda f: analyse(f, args.mkvmerge), files)), 1):
            if done % 1000 == 0:
                print(f"  analyse {done}/{len(files)} {counts}", flush=True)
            if not res:
                continue
            status, target, desc = res
            if args.only and status != args.only:
                continue
            counts[status] = counts.get(status, 0) + 1
            results.append([status, path, target[2] if target else "", desc, ""])
            targets[path] = target

    if args.apply:
        print(f"Correction de {sum(1 for r in results if r[0] != 'ERROR')} fichiers…", flush=True)
        ok = ko = 0
        for row in results:
            if row[0] == "ERROR":
                continue
            target_idx, n_audio, _ = targets[row[1]]
            success, err = apply_fix(row[1], args.mkvpropedit, target_idx, n_audio)
            row[4] = "OK" if success else f"ÉCHEC: {err}"
            ok += success
            ko += not success
        print(f"Corrigés : {ok}  Échecs : {ko}", flush=True)

    for status, path, target, desc, outcome in results[:20]:
        print(f"[{status}] {path}\n    {desc}\n    -> défaut : {target} {outcome}")
    if len(results) > 20:
        print(f"… {len(results) - 20} autres (voir --csv)")
    print(f"Total : {counts}")

    if args.csv:
        with open(args.csv, "w", newline="", encoding="utf-8-sig") as f:
            w = csv.writer(f)
            w.writerow(["statut", "fichier", "piste_cible", "pistes_audio", "resultat"])
            w.writerows(results)
        print(f"Rapport : {args.csv}")


if __name__ == "__main__":
    main()
