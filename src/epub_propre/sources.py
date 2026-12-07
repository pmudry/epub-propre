"""Recherche de métadonnées et de couvertures en ligne (BnF, Apple Books, Google Books, Open Library).

Seuls le titre, l'auteur et l'ISBN du livre sont envoyés à ces services.
"""
from __future__ import annotations

import difflib
import json
import re
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field

from .epub import clean_date, fix_name, image_size, norm, valid_isbn

UA = "epub-propre/0.1"
TIMEOUT = 12


@dataclass
class Candidate:
    source: str
    title: str = ""
    subtitle: str = ""
    authors: list = field(default_factory=list)
    publisher: str = ""
    date: str = ""
    description: str = ""
    isbn: str = ""
    language: str = ""
    cover_urls: list = field(default_factory=list)
    score: float = 0.0


def fetch(url: str, limit: int = 20_000_000) -> bytes:
    req = urllib.request.Request(url, headers={"User-Agent": UA})
    with urllib.request.urlopen(req, timeout=TIMEOUT) as r:
        return r.read(limit)


def _sim(a: str, b: str) -> float:
    a, b = norm(a), norm(b)
    if not a or not b:
        return 0.0
    return difflib.SequenceMatcher(None, a, b).ratio()


def score(c: Candidate, title: str, authors: list, isbn: str) -> float:
    if isbn and c.isbn and isbn == c.isbn:
        return 1.0
    t = max(_sim(c.title, title), _sim(f"{c.title} {c.subtitle}", title))
    if not authors:
        return round(0.85 * t, 3)  # sans auteur connu, on reste prudent
    a = max((_sim(x, y) for x in c.authors for y in authors), default=0.0)
    return round(0.6 * t + 0.4 * a, 3)


# ------------------------------------------------------------------ sources

def google_books(title, authors, isbn) -> list:
    if isbn:
        q = f"isbn:{isbn}"
    else:
        q = f'intitle:"{title}"' + (f' inauthor:"{authors[0]}"' if authors else "")
    url = "https://www.googleapis.com/books/v1/volumes?" + urllib.parse.urlencode(
        {"q": q, "maxResults": 5, "printType": "books"})
    out = []
    for item in json.loads(fetch(url)).get("items", []):
        v = item.get("volumeInfo", {})
        ids = [valid_isbn(i.get("identifier", "")) for i in v.get("industryIdentifiers", [])]
        ids = sorted((i for i in ids if i), key=len, reverse=True)
        vid = item.get("id", "")
        out.append(Candidate(
            source="Google Books", title=v.get("title", ""), subtitle=v.get("subtitle", ""),
            authors=[fix_name(a) for a in v.get("authors", [])], publisher=v.get("publisher", ""),
            date=clean_date(v.get("publishedDate", "")), description=v.get("description", ""),
            isbn=ids[0] if ids else "", language=v.get("language", ""),
            cover_urls=[
                f"https://books.google.com/books/publisher/content/images/frontcover/{vid}?fife=w1200-h1800",
                f"https://books.google.com/books/content?id={vid}&printsec=frontcover&img=1&zoom=3",
            ] if vid and v.get("imageLinks") else []))
    return out


def open_library(title, authors, isbn) -> list:
    params = {"limit": 5, "fields": "title,subtitle,author_name,publisher,first_publish_year,isbn,cover_i,language"}
    if isbn:
        params["isbn"] = isbn
    else:
        params["title"] = title
        if authors:
            params["author"] = authors[0]
    data = json.loads(fetch("https://openlibrary.org/search.json?" + urllib.parse.urlencode(params)))
    out = []
    for d in data.get("docs", []):
        ids = sorted((i for i in map(valid_isbn, d.get("isbn", [])[:40]) if i), key=len, reverse=True)
        out.append(Candidate(
            source="Open Library", title=d.get("title", ""), subtitle=d.get("subtitle", ""),
            authors=[fix_name(a) for a in d.get("author_name", [])],
            publisher=(d.get("publisher") or [""])[0], date=str(d.get("first_publish_year") or ""),
            isbn=isbn if isbn and isbn in ids else "",
            language="fr" if "fre" in d.get("language", []) else "",
            cover_urls=[f"https://covers.openlibrary.org/b/id/{d['cover_i']}-L.jpg"] if d.get("cover_i") else []))
    return out


def bnf(title, authors, isbn) -> list:
    """Catalogue général de la BnF : la meilleure source pour l'édition française."""
    if isbn:
        query = f'bib.isbn adj "{isbn}"'
    else:
        query = f'bib.title all "{_q(title)}"' + (f' and bib.author all "{_q(authors[0])}"' if authors else "")
        query += ' and bib.doctype any "a"'
    url = "https://catalogue.bnf.fr/api/SRU?" + urllib.parse.urlencode({
        "version": "1.2", "operation": "searchRetrieve", "query": query,
        "recordSchema": "dublincore", "maximumRecords": 5})
    root = ET.fromstring(fetch(url))
    dc = "{http://purl.org/dc/elements/1.1/}"
    out = []
    for rec in root.iter("{http://www.openarchives.org/OAI/2.0/oai_dc/}dc"):
        def all_(tag):
            return [(e.text or "").strip() for e in rec.iter(dc + tag) if e.text]
        raw_title = (all_("title") or [""])[0]
        t = raw_title.split(" / ")[0].strip()
        t, _, sub = t.partition(" : ")
        people = [re.sub(r"\s*\(.*", "", c) for c in all_("creator") if "Auteur du texte" in c or "(" not in c]
        isbns = [valid_isbn(m) for i in all_("identifier") for m in re.findall(r"ISBN\s*([0-9Xx\-]+)", i)]
        isbns = sorted((i for i in isbns if i), key=len, reverse=True)
        ark = next((i for i in all_("identifier") if "ark:/" in i), "")
        ark = ark[ark.find("ark:/"):] if ark else ""
        langs = all_("language")
        out.append(Candidate(
            source="BnF", title=t, subtitle=sub.strip(), authors=[fix_name(p) for p in people],
            publisher=re.sub(r"\s*\(.*\)$", "", (all_("publisher") or [""])[0]),
            date=clean_date((all_("date") or [""])[0]), isbn=isbns[0] if isbns else "",
            language="fr" if "fre" in langs else "",
            cover_urls=[f"https://catalogue.bnf.fr/couverture?&appName=NE&idArk={ark}&couverture=1"] if ark else []))
    return out


def apple_books(title, authors, isbn) -> list:
    """Catalogue Apple Books (France) : bien fourni en nouveautés, avec de grandes couvertures."""
    term = isbn or " ".join([title] + authors[:1])
    url = "https://itunes.apple.com/search?" + urllib.parse.urlencode(
        {"term": term, "country": "fr", "media": "ebook", "limit": 5})
    out = []
    for r in json.loads(fetch(url)).get("results", []):
        art = r.get("artworkUrl100", "")
        found = valid_isbn((re.search(r"/(97[89]\d{10})\.", art) or [None, ""])[1])
        out.append(Candidate(
            source="Apple Books", title=r.get("trackName", ""), authors=[fix_name(r.get("artistName", ""))] if r.get("artistName") else [],
            date=clean_date(r.get("releaseDate", "")), description=r.get("description", ""), isbn=found, language="",
            cover_urls=[re.sub(r"/\d+x\d+bb\.", "/2000x2000bb.", art)] if art else []))
    return out


def amazon_cover(isbn: str):
    """Couverture Amazon d'un livre imprimé, retrouvée par son ISBN-10 ; None si absente."""
    if not isbn or not isbn.startswith("978"):
        return None
    core = isbn[3:12]
    check = (11 - sum((10 - i) * int(c) for i, c in enumerate(core)) % 11) % 11
    isbn10 = core + ("X" if check == 10 else str(check))
    return fetch_cover([f"https://m.media-amazon.com/images/P/{isbn10}.01._SCRM_SL2000_.jpg"])


def _q(s: str) -> str:
    return re.sub(r'["\\]', " ", s)


SOURCES = (bnf, apple_books, google_books, open_library)
NAMES = {"bnf": "BnF", "apple_books": "Apple Books", "google_books": "Google Books", "open_library": "Open Library"}


def search(title: str, authors: list, isbn: str, log=print) -> list:
    """Interroge toutes les sources ; renvoie les candidats triés par vraisemblance."""
    found = []
    for src in SOURCES:
        try:
            found += src(title, authors, isbn)
            if isbn:  # l'ISBN peut manquer dans une source : on tente aussi par titre
                found += src(title, authors, "")
        except (urllib.error.URLError, TimeoutError, ValueError, ET.ParseError, OSError) as e:
            why = "trop de demandes, réessayez plus tard" if getattr(e, "code", 0) == 429 else str(e)
            log(f"  ! {NAMES[src.__name__]} indisponible : {why}")
    seen, out = set(), []
    for c in found:
        c.score = score(c, title, authors, isbn)
        key = (c.source, norm(c.title), c.isbn, c.date)
        if c.title and key not in seen:
            seen.add(key)
            out.append(c)
    return sorted(out, key=lambda c: c.score, reverse=True)


def fetch_cover(urls: list):
    """Télécharge la meilleure image parmi des adresses ; (octets, largeur, hauteur) ou None."""
    best = None
    for url in urls:
        try:
            data = fetch(url)
        except (urllib.error.URLError, TimeoutError, OSError):
            continue
        size = image_size(data)
        # en dessous, c'est une vignette ou une image de remplacement « pas de couverture »
        if not size or size[2] == "gif" or size[0] < 300 or len(data) < 8000:
            continue
        if not best or size[1] > best[2]:
            best = (data, size[0], size[1])
    return best
