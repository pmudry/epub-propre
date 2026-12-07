"""Lecture, nettoyage et réécriture d'un fichier EPUB (bibliothèque standard uniquement)."""
from __future__ import annotations

import datetime
import html
import posixpath
import re
import struct
import unicodedata
import xml.etree.ElementTree as ET
import zipfile
from dataclasses import dataclass, field

OPF = "http://www.idpf.org/2007/opf"
DC = "http://purl.org/dc/elements/1.1/"
NS = {"opf": OPF, "dc": DC}

# Fichiers sans utilité pour la lecture, laissés par des boutiques ou des outils.
JUNK = re.compile(
    r"(^|/)(iTunesMetadata(-original)?\.plist|iTunesArtwork|\.DS_Store|Thumbs\.db"
    r"|calibre_bookmarks\.txt|[^/]*\.kte)$|^__MACOSX/",
    re.I,
)
# Métadonnées EPUB 3 qui influencent le rendu ou l'accessibilité : on les conserve.
KEEP_META = re.compile(r'property="(rendition|media|schema|a11y|ibooks):')


class EpubError(Exception):
    pass


@dataclass
class Person:
    name: str
    role: str = "aut"


@dataclass
class Meta:
    title: str = ""
    subtitle: str = ""
    authors: list = field(default_factory=list)
    contributors: list = field(default_factory=list)  # Person (traducteur, etc.)
    series: str = ""
    series_index: float | None = None
    description: str = ""
    publisher: str = ""
    date: str = ""
    language: str = ""
    isbn: str = ""
    subjects: list = field(default_factory=list)


# ---------------------------------------------------------------- utilitaires

def norm(s: str) -> str:
    """Forme de comparaison : sans accents, minuscules, alphanumérique."""
    s = unicodedata.normalize("NFD", s.replace("œ", "oe").replace("Œ", "oe"))
    s = "".join(c for c in s if not unicodedata.combining(c)).lower()
    return " ".join(re.sub(r"[^a-z0-9]+", " ", s).split())


def fix_name(name: str) -> str:
    """« HUXLEY, Aldous » ou « Aldous HUXLEY » -> « Aldous Huxley »."""
    name = " ".join(name.split())
    if name.count(",") == 1:
        last, first = (p.strip() for p in name.split(","))
        if first and last:
            name = f"{first} {last}"
    out = []
    for tok in name.split(" "):
        if tok.isupper() and len(tok) > 2 and "." not in tok:
            tok = "-".join(p.capitalize() for p in tok.split("-"))
        out.append(tok)
    return " ".join(out)


def file_as(name: str) -> str:
    parts = name.split(" ")
    return name if len(parts) < 2 else f"{parts[-1]}, {' '.join(parts[:-1])}"


def valid_isbn(s: str) -> str:
    """Renvoie l'ISBN-13 (ou 10) nettoyé s'il est valide, sinon ''."""
    d = re.sub(r"[^0-9Xx]", "", s or "").upper()
    if len(d) == 13 and d.isdigit():
        if sum(int(c) * (1 if i % 2 == 0 else 3) for i, c in enumerate(d)) % 10 == 0:
            return d
    if len(d) == 10 and d[:9].isdigit():
        if sum((10 - i) * (10 if c == "X" else int(c)) for i, c in enumerate(d)) % 11 == 0:
            return d
    return ""


def clean_date(s: str) -> str:
    s = (s or "").strip()
    m = re.match(r"(\d{4})(-\d{2}-\d{2})?", s)
    if not m or m.group(1) < "1400":  # Calibre écrit 0101-01-01 pour « inconnu »
        return ""
    return m.group(0)


def clean_description(s: str) -> str:
    """Résumé -> suite de <p>…</p> sans mise en forme parasite."""
    if not s or not s.strip():
        return ""
    s = re.sub(r"(?i)<br\s*/?>|</p>|</div>|</li>|</h\d>", "\n", s)
    s = html.unescape(re.sub(r"<[^>]+>", "", s)).replace("\r", "\n")
    paras = [" ".join(p.split()) for p in s.split("\n")]
    return "".join(f"<p>{html.escape(p, quote=False)}</p>" for p in paras if p)


def description_text(s: str) -> str:
    return html.unescape(re.sub(r"<[^>]+>", " ", s or "")).strip()


def image_size(data: bytes):
    """(largeur, hauteur, extension) d'un JPEG, PNG ou GIF ; None sinon."""
    try:
        if data[:8] == b"\x89PNG\r\n\x1a\n":
            w, h = struct.unpack(">II", data[16:24])
            return w, h, "png"
        if data[:6] in (b"GIF87a", b"GIF89a"):
            w, h = struct.unpack("<HH", data[6:10])
            return w, h, "gif"
        if data[:2] == b"\xff\xd8":
            i = 2
            while i < len(data) - 9:
                if data[i] != 0xFF:
                    i += 1
                    continue
                marker = data[i + 1]
                if marker in (0xC0, 0xC1, 0xC2):
                    h, w = struct.unpack(">HH", data[i + 5:i + 9])
                    return w, h, "jpg"
                if marker in (0xD8, 0x01) or 0xD0 <= marker <= 0xD7:
                    i += 2
                    continue
                i += 2 + struct.unpack(">H", data[i + 2:i + 4])[0]
    except (struct.error, IndexError):
        pass
    return None


def _x(s) -> str:
    return html.escape(str(s), quote=False)


def _xa(s) -> str:
    return html.escape(str(s), quote=True)


def _fmt_index(i: float) -> str:
    return str(int(i)) if float(i).is_integer() else str(i)


# ----------------------------------------------------------------------- EPUB

class Epub:
    def __init__(self, path):
        self.path = str(path)
        try:
            with zipfile.ZipFile(self.path) as z:
                self.files = {i.filename: z.read(i) for i in z.infolist() if not i.is_dir()}
        except zipfile.BadZipFile as e:
            raise EpubError(f"archive illisible : {e}")
        try:
            container = ET.fromstring(self.files["META-INF/container.xml"])
            self.opf_path = next(e.get("full-path") for e in container.iter() if e.tag.endswith("rootfile"))
            self.opf = self.files[self.opf_path].decode("utf-8-sig")
            self.root = ET.fromstring(self.opf.encode("utf-8"))
        except (KeyError, StopIteration, ET.ParseError, UnicodeDecodeError) as e:
            raise EpubError(f"structure EPUB invalide : {e!r}")
        self.base = posixpath.dirname(self.opf_path)
        self.version = (self.root.get("version") or "2.0").strip()
        self.epub3 = self.version.startswith("3")
        self.manifest = {}  # id -> (chemin dans l'archive, type, propriétés)
        for it in self.root.iterfind("opf:manifest/opf:item", NS):
            href = posixpath.normpath(posixpath.join(self.base, _unquote(it.get("href", ""))))
            self.manifest[it.get("id")] = (href, it.get("media-type", ""), it.get("properties", ""))
        self.spine = [r.get("idref") for r in self.root.iterfind("opf:spine/opf:itemref", NS)]

    # -- protection
    def has_drm(self) -> bool:
        enc = self.files.get("META-INF/encryption.xml")
        if not enc:
            return False
        algos = re.findall(rb'Algorithm="([^"]+)"', enc)
        fonts = (b"http://www.idpf.org/2008/embedding", b"http://ns.adobe.com/pdf/enc#RC")
        return any(a not in fonts for a in algos)

    # -- lecture des métadonnées
    def read_meta(self) -> Meta:
        md = self.root.find("opf:metadata", NS)
        if md is None:
            raise EpubError("pas de bloc <metadata>")
        m = Meta()
        refines = {}
        named = {}
        props = []
        for e in md.iterfind("opf:meta", NS):
            if e.get("refines"):
                refines.setdefault(e.get("refines").lstrip("#"), {})[e.get("property", "")] = (e.text or "").strip()
            elif e.get("name"):
                named[e.get("name")] = e.get("content", "")
            elif e.get("property"):
                props.append(e)

        titles = md.findall("dc:title", NS)
        main = [t for t in titles if refines.get(t.get("id") or "", {}).get("title-type") == "main"]
        if titles:
            m.title = " ".join(((main or titles)[0].text or "").split())
        sub = [t for t in titles if refines.get(t.get("id") or "", {}).get("title-type") == "subtitle"]
        m.subtitle = named.get("booklore:subtitle", "") or (sub[0].text.strip() if sub and sub[0].text else "")

        for tag in ("creator", "contributor"):
            for e in md.iterfind(f"dc:{tag}", NS):
                name = " ".join((e.text or "").split())
                role = e.get(f"{{{OPF}}}role") or refines.get(e.get("id") or "", {}).get("role") or \
                    ("aut" if tag == "creator" else "")
                if not name or role == "bkp" or "calibre" in name.lower():
                    continue
                if role == "aut":
                    m.authors.append(name)
                else:
                    m.contributors.append(Person(name, role or "ctb"))

        m.series = named.get("calibre:series", "").strip()
        try:
            m.series_index = float(named["calibre:series_index"]) if m.series else None
        except (KeyError, ValueError):
            m.series_index = None
        for e in props:
            if e.get("property") == "belongs-to-collection" and not m.series:
                m.series = (e.text or "").strip()
                pos = refines.get(e.get("id") or "", {}).get("group-position")
                try:
                    m.series_index = float(pos) if pos else None
                except ValueError:
                    pass

        def first(tag):
            e = md.find(f"dc:{tag}", NS)
            return (e.text or "").strip() if e is not None else ""

        m.description = first("description")
        m.publisher = first("publisher")
        m.date = clean_date(first("date"))
        m.language = first("language")
        m.subjects = [s.text.strip() for s in md.iterfind("dc:subject", NS) if s.text and s.text.strip()]
        for e in md.iterfind("dc:identifier", NS):
            isbn = valid_isbn(re.sub(r"(?i)^urn:isbn:", "", (e.text or "").strip()))
            if isbn and (len(isbn) == 13 or not m.isbn):
                m.isbn = isbn
        if not m.isbn:
            m.isbn = self._isbn_from_text()
        return m

    def _isbn_from_text(self) -> str:
        docs = [self.manifest[i][0] for i in self.spine if i in self.manifest]
        for name in docs[:6] + docs[-4:]:
            text = re.sub(rb"<[^>]+>", b" ", self.files.get(name, b"")).decode("utf-8", "replace")
            for hit in re.findall(r"(?i)ISBN[^0-9]{0,25}((?:97[89][\s\-‐-―]?)?[0-9][0-9\s\-‐-―]{8,16}[0-9Xx])", text):
                isbn = valid_isbn(re.sub(r"[^0-9Xx]", "", hit))
                if isbn:
                    return isbn
        return ""

    # -- couverture
    def cover_name(self):
        md = self.root.find("opf:metadata", NS)
        for e in md.iterfind("opf:meta", NS):
            if e.get("name") == "cover" and e.get("content") in self.manifest:
                name = self.manifest[e.get("content")][0]
                if name in self.files and image_size(self.files[name]):
                    return name
        for href, _mt, prop in self.manifest.values():
            if "cover-image" in prop.split() and href in self.files:
                return href
        images = [(h, mt) for h, mt, _ in self.manifest.values() if mt.startswith("image/") and h in self.files]
        for href, _ in images:
            if re.search(r"cover|couv", posixpath.basename(href), re.I):
                return href
        return None

    def cover(self):
        name = self.cover_name()
        return (name, self.files[name]) if name else None

    # -- diagnostic du contenu (signalé, jamais corrigé automatiquement)
    def diagnostics(self) -> list:
        notes = []
        cut_docs = 0
        for idref in self.spine:
            href = self.manifest.get(idref, ("",))[0]
            raw = self.files.get(href)
            if raw is None:
                notes.append(f"fichier référencé mais absent : {href}")
                continue
            body = raw.decode("utf-8", "replace")
            blocks = re.findall(r"<(p|div)\b[^>]*>((?:(?!<(?:p|div)\b).)*?)</\1>", body, re.S)
            # les lignes contenant un lien (sommaire, notes) ne sont pas du texte courant
            texts = [html.unescape(re.sub(r"<[^>]+>", "", b)).strip() for _, b in blocks if "<a " not in b]
            texts = [t for t in texts if t]
            cut = [t for t in texts if len(t) > 40 and (t[-1].isalpha() or t[-1] == ",")]
            if len(cut) >= 5 and len(cut) >= 0.4 * len(texts):
                cut_docs += 1
                notes.append(f"paragraphes coupés en milieu de phrase dans {posixpath.basename(href)} ({len(cut)} sur {len(texts)})")
            if len(re.findall(r"<li\b[^>]*>\s*</li>", body)) >= 5:
                notes.append(f"puces vides dans {posixpath.basename(href)}")
            if len(raw) > 400_000:
                notes.append(f"fichier interne très gros ({len(raw) // 1024} Ko) : {posixpath.basename(href)} — chapitres probablement non séparés")
        toc = 0
        for name, data in self.files.items():
            if name.lower().endswith(".ncx"):
                toc = max(toc, data.count(b"<navPoint"))
        for href, _mt, prop in self.manifest.values():
            if "nav" in prop.split() and href in self.files:
                toc = max(toc, self.files[href].count(b"<li"))
        if toc <= 1:
            notes.append("table des matières absente ou vide")
        cov = self.cover()
        if not cov:
            notes.append("aucune couverture déclarée")
        else:
            size = image_size(cov[1])
            if size and size[1] < 1000:
                notes.append(f"couverture petite ({size[0]}×{size[1]})")
        return notes

    # -- écriture
    def apply(self, m: Meta, cover_bytes: bytes | None = None) -> list:
        """Réécrit le bloc de métadonnées, retire les fichiers inutiles, pose la couverture."""
        changes = []
        junk = [n for n in self.files if JUNK.search(n)]
        for name in junk:
            del self.files[name]
            changes.append(f"fichier inutile retiré : {name}")
        for iid, (href, _mt, _p) in list(self.manifest.items()):
            if href in junk:
                self.opf = re.sub(r"\s*<(?:\w+:)?item\b[^>]*\bid=\"%s\"[^>]*/>" % re.escape(iid), "", self.opf)
                del self.manifest[iid]

        cover_id = next((i for i, v in self.manifest.items() if v[0] == self.cover_name()), None)
        if cover_bytes:
            size = image_size(cover_bytes)
            if not size:
                raise EpubError("la nouvelle couverture n'est pas une image JPEG/PNG lisible")
            ext = size[2]
            current = self.cover_name()
            if current and current.lower().rsplit(".", 1)[-1].replace("jpeg", "jpg") == ext:
                self.files[current] = cover_bytes
            else:
                fname = f"couverture-epub-propre.{ext}"
                new = posixpath.join(self.base, fname) if self.base else fname
                self.files[new] = cover_bytes
                cover_id = "couverture-epub-propre"
                mt = "image/jpeg" if ext == "jpg" else f"image/{ext}"
                if self.epub3:
                    self.opf = re.sub(r'(\sproperties="[^"]*?)\s*\bcover-image\b', r"\1", self.opf)
                    self.opf = self.opf.replace(' properties=""', "")
                prop = ' properties="cover-image"' if self.epub3 else ""
                item = f'<item id="{cover_id}" href="{fname}" media-type="{mt}"{prop}/>'
                self.opf, n = re.subn(r"(\s*)(</(?:\w+:)?manifest>)", r"\1  " + item + r"\1\2", self.opf, count=1)
                if not n:
                    raise EpubError("manifeste introuvable")
                self.manifest[cover_id] = (new, mt, "cover-image" if self.epub3 else "")
            changes.append(f"couverture remplacée ({size[0]}×{size[1]})")

        block = self._metadata_block(m, cover_id)
        self.opf, n = re.subn(r"<((?:\w+:)?)metadata\b[^>]*>.*?</\1metadata>", lambda _m: block, self.opf, count=1, flags=re.S)
        if not n:
            raise EpubError("bloc <metadata> introuvable dans le texte de l'OPF")
        ET.fromstring(self.opf.encode("utf-8"))  # doit rester du XML valide
        self.files[self.opf_path] = self.opf.encode("utf-8")
        changes.append("métadonnées réécrites")
        return changes

    def _metadata_block(self, m: Meta, cover_id) -> str:
        mt = re.search(r"<((?:\w+:)?)metadata\b([^>]*)>(.*?)</\1metadata>", self.opf, re.S)
        prefix, attrs, old = mt.group(1), mt.group(2), mt.group(3)
        if "xmlns:dc=" not in attrs:
            attrs += f' xmlns:dc="{DC}"'
        if "xmlns:opf=" not in attrs:
            attrs += f' xmlns:opf="{OPF}"'
        meta = f"{prefix}meta"
        L = []
        uid_ref = self.root.get("unique-identifier")
        uid = next((e for e in self.root.iterfind("opf:metadata/dc:identifier", NS) if e.get("id") == uid_ref), None)
        uid_text = (uid.text or "").strip() if uid is not None else ""
        L.append(f"<dc:title>{_x(m.title)}</dc:title>")
        people = [Person(a, "aut") for a in m.authors] + list(m.contributors)
        for n, p in enumerate(people, 1):
            tag = "creator" if p.role == "aut" else "contributor"
            if self.epub3:
                L.append(f'<dc:{tag} id="personne{n:02d}">{_x(p.name)}</dc:{tag}>')
                L.append(f'<{meta} refines="#personne{n:02d}" property="role" scheme="marc:relators">{_x(p.role)}</{meta}>')
                L.append(f'<{meta} refines="#personne{n:02d}" property="file-as">{_x(file_as(p.name))}</{meta}>')
            else:
                L.append(f'<dc:{tag} opf:role="{_xa(p.role)}" opf:file-as="{_xa(file_as(p.name))}">{_x(p.name)}</dc:{tag}>')
        if uid is not None:
            scheme = uid.get(f"{{{OPF}}}scheme")
            sch = f' opf:scheme="{_xa(scheme)}"' if scheme and not self.epub3 else ""
            L.append(f'<dc:identifier id="{_xa(uid_ref)}"{sch}>{_x(uid_text)}</dc:identifier>')
        if m.isbn and m.isbn not in re.sub(r"[^0-9Xx]", "", uid_text):
            L.append(f"<dc:identifier>urn:isbn:{m.isbn}</dc:identifier>" if self.epub3
                     else f'<dc:identifier opf:scheme="ISBN">{m.isbn}</dc:identifier>')
        L.append(f"<dc:language>{_x(m.language or 'und')}</dc:language>")
        if m.publisher:
            L.append(f"<dc:publisher>{_x(m.publisher)}</dc:publisher>")
        if m.date:
            L.append(f"<dc:date>{_x(m.date)}</dc:date>")
        if m.description:
            L.append(f"<dc:description>{_x(m.description)}</dc:description>")
        for s in m.subjects:
            L.append(f"<dc:subject>{_x(s)}</dc:subject>")
        if m.series:
            idx = _fmt_index(m.series_index if m.series_index is not None else 1)
            L.append(f'<{meta} name="calibre:series" content="{_xa(m.series)}"/>')
            L.append(f'<{meta} name="calibre:series_index" content="{idx}"/>')
            if self.epub3:
                L.append(f'<{meta} id="serie01" property="belongs-to-collection">{_x(m.series)}</{meta}>')
                L.append(f'<{meta} refines="#serie01" property="collection-type">series</{meta}>')
                L.append(f'<{meta} refines="#serie01" property="group-position">{idx}</{meta}>')
        if m.subtitle:
            L.append(f'<{meta} name="booklore:subtitle" content="{_xa(m.subtitle)}"/>')
        if cover_id:
            L.append(f'<{meta} name="cover" content="{_xa(cover_id)}"/>')
        if self.epub3:
            now = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
            L.append(f'<{meta} property="dcterms:modified">{now}</{meta}>')
            for kept in re.findall(r"<(?:\w+:)?meta\b[^>]*>[^<]*</(?:\w+:)?meta>", old):
                if KEEP_META.search(kept) and "refines=" not in kept:
                    L.append(kept)
        body = "".join(f"\n    {line}" for line in L)
        return f"<{prefix}metadata{attrs}>{body}\n  </{prefix}metadata>"

    def save(self, dest) -> None:
        with zipfile.ZipFile(dest, "w") as z:
            z.writestr(zipfile.ZipInfo("mimetype"), self.files.get("mimetype", b"application/epub+zip").strip(),
                       compress_type=zipfile.ZIP_STORED)
            for name, data in self.files.items():
                if name != "mimetype":
                    z.writestr(name, data, compress_type=zipfile.ZIP_DEFLATED)
        check = Epub(dest)  # relecture complète : zip, conteneur, OPF
        with zipfile.ZipFile(dest) as z:
            if z.testzip() is not None or z.namelist()[0] != "mimetype":
                raise EpubError("archive produite invalide")
        missing = [h for h, _mt, _p in check.manifest.values() if h not in check.files]
        before = [h for h, _mt, _p in self.manifest.values() if h not in self.files]
        if set(missing) - set(before):
            raise EpubError(f"fichiers du manifeste manquants après écriture : {sorted(set(missing) - set(before))}")


def _unquote(s: str) -> str:
    from urllib.parse import unquote
    return unquote(s.split("#")[0])
