import sys
import tempfile
import unittest
import zipfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from epub_propre import cli  # noqa: E402
from epub_propre.epub import (Epub, Meta, clean_date, clean_description, file_as,  # noqa: E402
                              fix_name, image_size, valid_isbn)

PNG = (b"\x89PNG\r\n\x1a\n" + b"\x00\x00\x00\rIHDR" + (1200).to_bytes(4, "big") + (1800).to_bytes(4, "big") + b"\x08\x02\x00\x00\x00")

OPF2 = """<?xml version="1.0" encoding="utf-8"?>
<package xmlns="http://www.idpf.org/2007/opf" version="2.0" unique-identifier="uid">
  <metadata xmlns:dc="http://purl.org/dc/elements/1.1/" xmlns:opf="http://www.idpf.org/2007/opf">
    <dc:title>  Le  meilleur des mondes </dc:title>
    <dc:creator opf:role="aut">HUXLEY, Aldous</dc:creator>
    <dc:creator opf:role="trl">Josée Kamoun</dc:creator>
    <dc:contributor opf:role="bkp">calibre (7.0) [https://calibre-ebook.com]</dc:contributor>
    <dc:identifier id="uid" opf:scheme="uuid">abc-123</dc:identifier>
    <dc:identifier opf:scheme="ISBN">978-2-266-28303-8</dc:identifier>
    <dc:date>0101-01-01T00:00:00+00:00</dc:date>
    <dc:language>fr</dc:language>
    <dc:description>&lt;div&gt;&lt;p&gt;Un  résumé.&lt;/p&gt;&lt;p&gt;Suite &amp;amp; fin.&lt;/p&gt;&lt;/div&gt;</dc:description>
    <meta name="calibre:series" content="Dystopies"/>
    <meta name="calibre:series_index" content="3.0"/>
    <meta name="calibre:timestamp" content="2020-01-01"/>
    <meta name="cover" content="img"/>
  </metadata>
  <manifest>
    <item id="ncx" href="toc.ncx" media-type="application/x-dtbncx+xml"/>
    <item id="c1" href="c1.xhtml" media-type="application/xhtml+xml"/>
    <item id="img" href="cover.png" media-type="image/png"/>
    <item id="junk" href="plugininfo.kte" media-type="text/plain"/>
  </manifest>
  <spine toc="ncx"><itemref idref="c1"/></spine>
</package>"""

OPF3 = OPF2.replace('version="2.0"', 'version="3.0"').replace(
    '<meta name="cover" content="img"/>',
    '<meta name="cover" content="img"/><meta property="rendition:layout">reflowable</meta>')


def make(path, opf):
    with zipfile.ZipFile(path, "w") as z:
        z.writestr("OEBPS/c1.xhtml", "<html><body><p>Bonjour.</p></body></html>")  # mimetype volontairement mal placé
        z.writestr("mimetype", "application/epub+zip")
        z.writestr("META-INF/container.xml", '<container><rootfiles><rootfile full-path="OEBPS/content.opf"/></rootfiles></container>')
        z.writestr("OEBPS/content.opf", opf)
        z.writestr("OEBPS/toc.ncx", "<ncx><navMap><navPoint/><navPoint/></navMap></ncx>")
        z.writestr("OEBPS/cover.png", PNG)
        z.writestr("OEBPS/plugininfo.kte", "x")
        z.writestr("META-INF/calibre_bookmarks.txt", "x")
        z.writestr("iTunesMetadata.plist", "x")


class Helpers(unittest.TestCase):
    def test_names(self):
        self.assertEqual(fix_name("HUXLEY, Aldous"), "Aldous Huxley")
        self.assertEqual(fix_name("Alicia GIMÉNEZ-BARTLETT"), "Alicia Giménez-Bartlett")
        self.assertEqual(fix_name("J.R.R. Tolkien"), "J.R.R. Tolkien")
        self.assertEqual(file_as("Georges Simenon"), "Simenon, Georges")

    def test_isbn_date_description(self):
        self.assertEqual(valid_isbn("978-2-08-049090-2"), "9782080490902")
        self.assertEqual(valid_isbn("9782080490903"), "")
        self.assertEqual(valid_isbn("2-07-036822-X"), "207036822X")
        self.assertEqual(clean_date("0101-01-01T00:00:00"), "")
        self.assertEqual(clean_date("2026-05-05T14:11:09+00:00"), "2026-05-05")
        self.assertEqual(clean_description("<div><p>A  b.</p>c<br/>d &amp; e&#13;</div>"), "<p>A b.</p><p>c</p><p>d &amp; e</p>")
        self.assertEqual(image_size(PNG), (1200, 1800, "png"))

    def test_destination(self):
        lib = Path("/bib")
        m = Meta(title="L’Inconnue: suite/fin?", authors=["Philippe Jaenada"])
        self.assertEqual(cli.destination(lib, m), lib / "Philippe Jaenada" / "L'Inconnue - suite - fin.epub")
        m.series, m.series_index = "Petra Delicado", 8.0
        self.assertEqual(cli.destination(lib, m).parent.name, "Petra Delicado")
        self.assertTrue(cli.destination(lib, m).name.startswith("08 - "))


class RoundTrip(unittest.TestCase):
    def run_one(self, opf):
        with tempfile.TemporaryDirectory() as d:
            src, lib = Path(d) / "livre.epub", Path(d) / "bib" / "books"
            make(src, opf)
            lib.mkdir(parents=True)
            (lib / "Aldous Huxley").mkdir()
            code = cli.main(["--oui", "--hors-ligne", "--bibliotheque", str(lib), str(src)])
            self.assertEqual(code, 0)
            dest = lib / "Aldous Huxley" / "Dystopies" / "03 - Le meilleur des mondes.epub"
            self.assertTrue(dest.exists())
            self.assertTrue(src.exists())
            with zipfile.ZipFile(dest) as z:
                names = z.namelist()
                self.assertEqual(names[0], "mimetype")
                self.assertEqual(z.infolist()[0].compress_type, zipfile.ZIP_STORED)
                for junk in ("OEBPS/plugininfo.kte", "META-INF/calibre_bookmarks.txt", "iTunesMetadata.plist"):
                    self.assertNotIn(junk, names)
                opf_out = z.read("OEBPS/content.opf").decode()
            self.assertNotIn("plugininfo", opf_out)
            self.assertNotIn("calibre:timestamp", opf_out)
            self.assertNotIn("calibre (7.0)", opf_out)
            book = Epub(dest)
            m = book.read_meta()
            self.assertEqual((m.title, m.authors), ("Le meilleur des mondes", ["Aldous Huxley"]))
            self.assertEqual([(p.name, p.role) for p in m.contributors], [("Josée Kamoun", "trl")])
            self.assertEqual((m.series, m.series_index, m.isbn, m.date), ("Dystopies", 3.0, "9782266283038", ""))
            self.assertEqual(m.description, "<p>Un résumé.</p><p>Suite &amp; fin.</p>")
            self.assertEqual(book.cover_name(), "OEBPS/cover.png")
            self.assertEqual(book.root.get("unique-identifier"), "uid")
            self.assertIn("abc-123", opf_out)
            # second passage : le doublon est refusé
            self.assertEqual(cli.main(["--oui", "--hors-ligne", "--bibliotheque", str(lib), str(src)]), 1)
            return opf_out

    def test_epub2(self):
        out = self.run_one(OPF2)
        self.assertIn('opf:file-as="Huxley, Aldous"', out)

    def test_epub3(self):
        out = self.run_one(OPF3)
        self.assertIn('property="belongs-to-collection"', out)
        self.assertIn("dcterms:modified", out)
        self.assertIn("rendition:layout", out)

    def test_no_write_without_confirmation(self):
        with tempfile.TemporaryDirectory() as d:
            src, lib = Path(d) / "livre.epub", Path(d) / "books"
            make(src, OPF2)
            lib.mkdir()
            self.assertEqual(cli.main(["--hors-ligne", "--bibliotheque", str(lib), str(src)]), 2)
            self.assertEqual(list(lib.rglob("*.epub")), [])

    def test_new_cover(self):
        with tempfile.TemporaryDirectory() as d:
            src, lib, jpg = Path(d) / "livre.epub", Path(d) / "books", Path(d) / "c.jpg"
            make(src, OPF3)
            lib.mkdir()
            jpg.write_bytes(b"\xff\xd8\xff\xc0\x00\x11\x08" + (1600).to_bytes(2, "big") + (1000).to_bytes(2, "big") + b"\x03" + b"\x00" * 20)
            self.assertEqual(cli.main(["--oui", "--hors-ligne", "--couverture", str(jpg), "--bibliotheque", str(lib), str(src)]), 0)
            book = Epub(next(lib.rglob("*.epub")))
            self.assertEqual(image_size(book.cover()[1]), (1000, 1600, "jpg"))


if __name__ == "__main__":
    unittest.main()
