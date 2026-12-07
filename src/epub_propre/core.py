"""Moteur commun à la ligne de commande et à l'interface graphique."""
from __future__ import annotations

import copy
import datetime
import os
import re
import unicodedata
from dataclasses import dataclass, field
from pathlib import Path

from . import sources
from .epub import (Epub, EpubError, Meta, clean_description, description_text, fix_name,
                   image_size, norm, valid_isbn)

DEFAULT_LIBRARY = Path(os.environ.get("EPUB_PROPRE_BIBLIOTHEQUE", "~/grimmory/books")).expanduser()
GOOD = 0.75  # vraisemblance minimale pour qu'un résultat en ligne serve à compléter
FIELDS = ("titre", "sous-titre", "auteur", "serie", "tome", "editeur", "date", "langue", "isbn", "resume")


# ------------------------------------------------------------- proposition

def hints_from_filename(path: Path) -> str:
    s = re.sub(r"\[[^\]]*\]|\([^)]*\)", " ", path.stem)
    s = re.sub(r"[._]+", " ", s)
    s = re.sub(r"(?i)\b(epub|fr|french|notag|retail|ebook|(19|20)\d\d)\b", " ", s)
    return " ".join(s.replace("-", " ").split())


def library_spelling(library: Path, name: str) -> str:
    """Reprend l'orthographe d'un dossier d'auteur déjà présent (accents, casse)."""
    if library.is_dir():
        for d in library.iterdir():
            if d.is_dir() and norm(d.name) == norm(name):
                return unicodedata.normalize("NFC", d.name)
    return name


def propose(current: Meta, candidates: list, library: Path, filename_hint: str) -> Meta:
    m = copy.deepcopy(current)
    good = [c for c in candidates if c.score >= GOOD]
    m.title = " ".join(m.title.split()) or (good[0].title if good else filename_hint)
    m.title = re.sub(r"(?i)\s*\((french|kindle) edition\)$", "", m.title)
    m.authors = [fix_name(a) for a in m.authors]
    if not m.authors and good:
        m.authors = list(good[0].authors[:3])
    m.authors = [library_spelling(library, a) for a in m.authors]
    for p in m.contributors:
        p.name = fix_name(p.name)
    m.description = clean_description(m.description)
    for c in good:
        m.publisher = m.publisher or c.publisher
        m.date = m.date or c.date
        m.isbn = m.isbn or c.isbn
        m.language = m.language or c.language
        if len(description_text(m.description)) < 80 and len(c.description) > 80:
            m.description = clean_description(c.description)
    m.language = (m.language or "").split("-")[0].lower()
    return m


def set_field(m: Meta, key: str, value: str) -> None:
    value = value.strip()
    if key == "titre":
        m.title = value
    elif key == "sous-titre":
        m.subtitle = value
    elif key == "auteur":
        m.authors = [fix_name(a) for a in re.split(r"\s*;\s*", value) if a]
    elif key == "serie":
        m.series = value
        if not value:
            m.series_index = None
    elif key == "tome":
        m.series_index = float(value.replace(",", ".")) if value else None
    elif key == "editeur":
        m.publisher = value
    elif key == "date":
        m.date = value
    elif key == "langue":
        m.language = value
    elif key == "isbn":
        if value and not valid_isbn(value):
            raise ValueError(f"ISBN invalide : {value}")
        m.isbn = valid_isbn(value)
    elif key == "resume":
        m.description = clean_description(value)
    else:
        raise ValueError(f"champ inconnu : {key} (champs : {', '.join(FIELDS)})")


# ------------------------------------------------------------ destination

def safe(name: str) -> str:
    name = unicodedata.normalize("NFC", name).replace("’", "'")
    name = re.sub(r'\s*[/\\:]\s*', " - ", name)
    name = re.sub(r'[*?"<>|]', "", name)
    return " ".join(name.split()).rstrip(". ")


def destination(library: Path, m: Meta) -> Path:
    author = safe(m.authors[0]) if m.authors else "Auteur inconnu"
    title = safe(m.title)
    if m.series:
        idx = m.series_index if m.series_index is not None else 1
        num = f"{int(idx):02d}" if float(idx).is_integer() else f"{idx:05.1f}"
        return library / author / safe(m.series) / f"{num} - {title}.epub"
    return library / author / f"{title}.epub"


def duplicates(library: Path, m: Meta) -> list:
    folder = library / (safe(m.authors[0]) if m.authors else "Auteur inconnu")
    if not folder.is_dir():
        return []
    key = norm(m.title)
    return [p for p in folder.rglob("*.epub") if key and key in norm(p.stem)]


# ---------------------------------------------------------------- analyse

@dataclass
class Analysis:
    path: Path
    book: Epub
    current: Meta
    proposed: Meta
    candidates: list = field(default_factory=list)
    notes: list = field(default_factory=list)
    cover: tuple | None = None  # (octets, largeur, hauteur) de la couverture actuelle


def analyse(path: Path, library: Path, online: bool = True, log=print) -> Analysis:
    book = Epub(path)
    if book.has_drm():
        raise EpubError("fichier protégé (DRM) : à convertir d'abord")
    current = book.read_meta()
    hint = hints_from_filename(path)
    candidates = []
    if online:
        candidates = sources.search(current.title or hint, [fix_name(a) for a in current.authors], current.isbn, log=log)
    cov = book.cover()
    size = image_size(cov[1]) if cov else None
    return Analysis(path, book, current, propose(current, candidates, library, hint), candidates,
                    book.diagnostics(), (cov[1], size[0], size[1]) if size else None)


def find_covers(candidates: list, limit: int = 4) -> list:
    """Couvertures des correspondances fiables : [(source, octets, largeur, hauteur)], la plus grande d'abord."""
    covers = []
    for c in [c for c in candidates if c.score >= GOOD and c.cover_urls][:limit]:
        got = sources.fetch_cover(c.cover_urls)
        if got:
            covers.append((c.source, *got))
    isbn = next((c.isbn for c in candidates if c.score >= GOOD and c.isbn), "")
    try:
        got = sources.amazon_cover(isbn)
        if got:
            covers.append(("Amazon", *got))
    except OSError:
        pass
    return sorted(covers, key=lambda c: c[3], reverse=True)


def better_cover(current: tuple | None, covers: list):
    """La couverture trouvée à proposer par défaut, ou None s'il vaut mieux garder l'actuelle."""
    if covers and (not current or (current[2] < 1000 and covers[0][3] > 1.2 * current[2])):
        return covers[0]
    return None


def load_cover(ref: str) -> tuple:
    data = sources.fetch(ref) if re.match(r"https?://", ref) else Path(ref).expanduser().read_bytes()
    size = image_size(data)
    if not size or size[2] == "gif":
        raise EpubError("image de couverture illisible (JPEG ou PNG attendu)")
    return ("fournie", data, size[0], size[1])


def problems(library: Path, m: Meta, force: bool = False) -> list:
    out = []
    if not m.title:
        out.append("titre manquant")
    if not m.authors:
        out.append("auteur manquant")
    dest = destination(library, m)
    if dest.exists():
        out.append("un fichier existe déjà à cet emplacement")
    dups = [p for p in duplicates(library, m) if p != dest]
    if dups and not force:
        out.append("livre peut-être déjà présent : " + ", ".join(str(p.relative_to(library)) for p in dups[:3]))
    return out


def commit(a: Analysis, m: Meta, cover_bytes, library: Path, delete_original: bool = False):
    """Écrit l'EPUB nettoyé dans la bibliothèque ; renvoie (destination, liste des changements)."""
    dest = destination(library, m)
    if dest.exists():
        raise EpubError(f"un fichier existe déjà : {dest}")
    changes = a.book.apply(m, cover_bytes)
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = dest.with_name(dest.name + ".tmp")
    try:
        a.book.save(tmp)
        os.replace(tmp, dest)
    finally:
        if tmp.exists():
            tmp.unlink()
    with open(library.parent / "ajouts-epub-propre.tsv", "a", encoding="utf-8") as j:
        j.write(f"{datetime.datetime.now():%Y-%m-%d %H:%M}\t{a.path}\t{dest}\n")
    if delete_original:
        a.path.unlink()
    return dest, changes
