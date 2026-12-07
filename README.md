# epub-propre

A small tool, with a graphical interface and a command line, that gives a freshly downloaded EPUB a first cleaning pass before it enters a Grimmory library: it tidies the metadata, completes what is missing from online catalogues, checks the cover, shows a before/after table, and only then files the book as `Author/Series/NN - Title.epub`. The engine and the command line are pure Python standard library; the graphical interface adds [Pillow](https://python-pillow.org/) in a project-local environment created by [uv](https://docs.astral.sh/uv/). The interface is in French.

## Features

- **Always asks first** — nothing is written until the before/after proposal is accepted, either interactively or with `--oui`
- **Metadata rewrite** — rebuilds the OPF metadata block in a canonical form for EPUB 2 and EPUB 3, dropping tool leftovers and keeping title, authors, translators, series, ISBN, publisher, date, language and summary
- **Name normalisation** — turns `HUXLEY, Aldous` into `Aldous Huxley` and reuses the spelling of an author folder already in the library
- **Online lookup** — queries the BnF catalogue, Apple Books, Google Books and Open Library by ISBN or title and author, and offers what it finds without overwriting anything
- **Graphical interface** — a single window with the editable fields, one-click suggestions under each field, and cover thumbnails with their sizes to choose from
- **Cover check** — keeps a good cover, and proposes a larger one when the current cover is missing or small
- **Archive cleanup** — puts `mimetype` first and uncompressed, and removes store and tool debris such as `iTunesMetadata.plist` or `calibre_bookmarks.txt`
- **Content diagnostics** — reports paragraphs cut mid-sentence, empty bullet lists, a missing table of contents and unsplit chapters, without touching the text
- **Safe filing** — refuses DRM-protected files and likely duplicates, keeps the original, re-reads the written file, and logs every addition

## Quick Start

```bash
# Graphical interface: edit the fields, compare the covers side by side, click the one to keep
./epub-propre-gui ~/Downloads/livre.epub

# Same engine in the terminal (accept, edit a field, pick a candidate, view covers)
./epub-propre ~/Downloads/livre.epub

# Apply the proposal without questions, fixing the series on the way
./epub-propre --oui --serie "Petra Delicado" --tome 8 ~/Downloads/livre.epub

# No network access, and a different destination than ~/grimmory/books
./epub-propre --hors-ligne --bibliotheque /chemin/vers/books ~/Downloads/*.epub

# Run the tests
python3 -m unittest discover -s tests
```

The destination defaults to `~/grimmory/books` and can also be set with the `EPUB_PROPRE_BIBLIOTHEQUE` environment variable. Every filed book is appended to `ajouts-epub-propre.tsv` next to the library folder.

## Pipeline

Each file goes through the same steps, driven by `./src/epub_propre/cli.py`:

1. **Reads** — opens the archive, refuses DRM, extracts the current metadata and cover
2. **Searches** — asks the online catalogues, sending only title, author and ISBN
3. **Proposes** — merges current and found values and prints the before/after table with warnings
4. **Confirms** — waits for approval or corrections
5. **Writes** — rewrites the metadata, replaces the cover if chosen, removes debris and verifies the result
6. **Files** — places the book in the library, where Grimmory's folder watcher picks it up

```mermaid
flowchart TD
    A["📄 downloaded EPUB"] -->|read| B["📝 current metadata + cover"]
    C["🌐 BnF · Apple Books · Google Books · Open Library"] -->|search| D["📊 before/after proposal"]
    B --> D
    D -->|confirm| E["📑 cleaned EPUB"]
    E -->|file| F["📚 Grimmory library"]
```

---

## License

Copyright © 2026 P.-A. Mudry. Released under the [MIT License](./LICENSE): use, modify and redistribute freely, provided the copyright notice is kept.

---

*Made with ♥ by mui, 2026*
