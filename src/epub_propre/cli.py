"""Ligne de commande : analyse, proposition avant/après, confirmation, rangement."""
from __future__ import annotations

import argparse
import subprocess
import sys
import tempfile
from pathlib import Path

from . import __version__
from .core import (DEFAULT_LIBRARY, FIELDS, analyse, better_cover, commit, destination,  # noqa: F401
                   duplicates, find_covers, library_spelling, load_cover, problems, safe, set_field)
from .epub import EpubError, Meta, description_text, image_size


def _short(s: str, n: int = 58) -> str:
    s = " ".join(str(s).split())
    return s if len(s) <= n else s[: n - 1] + "…"


def rows(m: Meta) -> list:
    d = description_text(m.description)
    others = ", ".join(f"{p.name} ({p.role})" for p in m.contributors)
    idx = "" if m.series_index is None else (str(int(m.series_index)) if m.series_index.is_integer() else str(m.series_index))
    return [("Titre", m.title), ("Sous-titre", m.subtitle), ("Auteur", " ; ".join(m.authors)),
            ("Autres", others), ("Série", m.series), ("Tome", idx if m.series else ""),
            ("Éditeur", m.publisher), ("Date", m.date), ("Langue", m.language), ("ISBN", m.isbn),
            ("Résumé", f"{len(d)} car. — {d}" if d else "")]


def show(current: Meta, proposed: Meta, cover_now: str, cover_new: str, out=print) -> None:
    out(f"  {'':1} {'Champ':<11} {'Actuel':<40} Proposé")
    for (label, a), (_, b) in zip(rows(current) + [("Couverture", cover_now)], rows(proposed) + [("Couverture", cover_new)]):
        if not a and not b:
            continue
        changed = cover_new.startswith("remplacer") if label == "Couverture" else a != b
        out(f"  {'*' if changed else ' '} {label:<11} {_short(a or '—', 38):<40} {_short(b or '—')}")


def process(path: Path, args, out=print) -> int:
    out(f"\n=== {path.name}")
    if not args.hors_ligne:
        out("  recherche en ligne (BnF, Apple Books, Google Books, Open Library)…")
    a = analyse(path, args.bibliotheque, online=not args.hors_ligne, log=out)
    proposed, candidates = a.proposed, a.candidates
    for key in FIELDS:
        value = getattr(args, key.replace("-", "_"))
        if value is not None:
            set_field(proposed, key, value)

    cover_now = f"{a.cover[1]}×{a.cover[2]}" if a.cover else ""
    covers, new_cover = [], None
    if args.couverture not in (None, "garder", "auto"):
        covers = [load_cover(args.couverture)]
        new_cover = covers[0]
    elif args.couverture != "garder" and not args.hors_ligne and (not a.cover or a.cover[2] < 1000 or args.couverture == "auto"):
        covers = find_covers(candidates)
        new_cover = covers[0] if covers and args.couverture == "auto" else better_cover(a.cover, covers)

    def cover_label():
        return f"remplacer : {new_cover[0]} {new_cover[2]}×{new_cover[3]}" if new_cover else (f"garder ({cover_now})" if cover_now else "")

    while True:
        out("")
        show(a.current, proposed, cover_now, cover_label(), out)
        if candidates:
            best = candidates[0]
            out(f"\n  Meilleure correspondance en ligne : {best.source} — « {_short(best.title, 40)} », "
                f"{', '.join(best.authors) or 'auteur ?'} ({best.date or '?'}) — vraisemblance {best.score:.0%}")
        elif not args.hors_ligne:
            out("\n  Aucune correspondance en ligne.")
        for n in a.notes:
            out(f"  ⚠ {n}")
        out(f"\n  Destination : {destination(args.bibliotheque, proposed)}")
        blocking = problems(args.bibliotheque, proposed, args.forcer)
        for p in blocking:
            out(f"  ✗ {p}")

        if args.oui:
            answer = "o"
        elif not sys.stdin.isatty():
            out("\n  Rien n'a été écrit. Relancez avec --oui pour appliquer cette proposition"
                " (et --titre, --auteur, --serie, --tome… pour la corriger).")
            return 2
        else:
            answer = input("\n  [o] appliquer  [m] modifier un champ  [c] candidats  [v] voir les couvertures  [n] abandonner > ").strip().lower()

        if answer == "n":
            out("  abandonné, rien n'a été écrit.")
            return 2
        if answer == "m":
            key, _, value = input(f"  champ=valeur ({', '.join(FIELDS)}) > ").partition("=")
            try:
                set_field(proposed, key.strip().lower(), value)
            except ValueError as e:
                out(f"  ✗ {e}")
        elif answer == "c":
            for i, c in enumerate(candidates[:9], 1):
                out(f"  {i}. {c.score:.0%} {c.source:<13} {_short(c.title, 36)} — {', '.join(c.authors)} — {c.publisher} {c.date} {c.isbn}")
            pick = input("  numéro à reprendre (titre, auteur, éditeur, date, ISBN), Entrée pour revenir > ").strip()
            if pick.isdigit() and 1 <= int(pick) <= len(candidates[:9]):
                c = candidates[int(pick) - 1]
                proposed.title, proposed.publisher, proposed.date = c.title, c.publisher or proposed.publisher, c.date or proposed.date
                proposed.authors = [library_spelling(args.bibliotheque, x) for x in c.authors] or proposed.authors
                proposed.isbn = c.isbn or proposed.isbn
        elif answer == "v":
            tmp = Path(tempfile.mkdtemp(prefix="epub-propre-"))
            shown = ([("actuelle", a.cover[0])] if a.cover else []) + [(f"{i}-{c[0]}", c[1]) for i, c in enumerate(covers, 1)]
            for label, data in shown:
                f = tmp / f"{safe(label)}.{image_size(data)[2]}"
                f.write_bytes(data)
                if sys.platform == "darwin":
                    subprocess.run(["open", str(f)], check=False)
                out(f"  {f}")
            if covers:
                pick = input("  numéro de la couverture à utiliser, 0 pour garder l'actuelle, Entrée pour ne rien changer > ").strip()
                if pick.isdigit():
                    new_cover = covers[int(pick) - 1] if 1 <= int(pick) <= len(covers) else None
        elif answer == "o":
            if not blocking:
                break
            if args.oui:
                return 1

    dest, changes = commit(a, proposed, new_cover[1] if new_cover else None, args.bibliotheque, args.supprimer_original)
    for c in changes:
        out(f"  ✓ {c}")
    out(f"  ✓ rangé : {dest}")
    out(f"  ✓ original supprimé : {path}" if args.supprimer_original else f"  (original conservé : {path})")
    return 0


def main(argv=None) -> int:
    p = argparse.ArgumentParser(
        prog="epub-propre",
        description="Nettoie un EPUB, complète ses métadonnées et sa couverture, puis le range dans la bibliothèque Grimmory.")
    p.add_argument("fichiers", nargs="+", type=Path, help="fichiers .epub à traiter")
    p.add_argument("--bibliotheque", type=Path, default=DEFAULT_LIBRARY, help=f"dossier de destination (défaut : {DEFAULT_LIBRARY})")
    p.add_argument("--oui", action="store_true", help="applique la proposition sans poser de question")
    p.add_argument("--hors-ligne", action="store_true", help="aucune recherche en ligne")
    p.add_argument("--forcer", action="store_true", help="range même si un livre semblable existe déjà")
    p.add_argument("--supprimer-original", action="store_true", help="supprime le fichier d'origine après rangement")
    p.add_argument("--couverture", metavar="garder|auto|CHEMIN|URL", help="couverture à utiliser (défaut : remplacée seulement si absente ou petite)")
    for key in FIELDS:
        p.add_argument(f"--{key}", help=f"impose le champ « {key} »" + (" (plusieurs auteurs séparés par ;)" if key == "auteur" else ""))
    p.add_argument("--version", action="version", version=f"epub-propre {__version__}")
    args = p.parse_args(argv)
    args.bibliotheque = args.bibliotheque.expanduser()
    status = 0
    for f in args.fichiers:
        try:
            status = max(status, process(f.expanduser(), args))
        except (EpubError, OSError, ValueError) as e:
            print(f"  ✗ {f.name} : {e}")
            status = max(status, 1)
        except (KeyboardInterrupt, EOFError):
            print("\n  interrompu, rien n'a été écrit pour ce fichier.")
            return 130
    return status


if __name__ == "__main__":
    sys.exit(main())
