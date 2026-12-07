"""Interface graphique : avant/après des métadonnées et choix visuel de la couverture."""
from __future__ import annotations

import copy
import html
import io
import os
import queue
import re
import subprocess
import sys
import threading
import urllib.parse
import webbrowser
import tkinter as tk
from pathlib import Path
from tkinter import filedialog, font as tkfont, ttk

from PIL import Image, ImageDraw, ImageTk

from . import sources
from .core import (DEFAULT_LIBRARY, GOOD, analyse, commit, destination, find_covers,
                   library_spelling, load_cover, problems, set_field)
from .epub import EpubError, clean_description, description_text, fix_name, norm

def _locate_tcl() -> None:
    """Les Python installés par uv ne trouvent pas Tcl/Tk depuis un environnement virtuel : on les y aide."""
    lib = Path(sys.base_prefix) / "lib"
    for var, pattern, marker in (("TCL_LIBRARY", "tcl[0-9]*.[0-9]*", "init.tcl"), ("TK_LIBRARY", "tk[0-9]*.[0-9]*", "tk.tcl")):
        hits = [d for d in sorted(lib.glob(pattern)) if (d / marker).exists()]
        if var not in os.environ and hits:
            os.environ[var] = str(hits[-1])


_locate_tcl()

PALETTES = {
    "light": dict(bg="#f3f2f5", card="#ffffff", text="#1d1d1f", muted="#6e6e73", border="#dcdbe0", field="#fafafb",
                  button="#f0eff3", hover="#e4e3e9", accent="#ec008b", accent_hover="#c70076", on_accent="#ffffff",
                  warn="#8a5a00", warn_bg="#fff3d1", bad="#c0392b", ok="#1a7f4b"),
    "dark": dict(bg="#19191b", card="#242427", text="#f2f2f7", muted="#a1a1a6", border="#3a3a3f", field="#1c1c1f",
                 button="#323236", hover="#3d3d42", accent="#f04ea3", accent_hover="#f472b6", on_accent="#ffffff",
                 warn="#e3b341", warn_bg="#3a2f12", bad="#ff7b72", ok="#56d364"),
}
PREVIEW = (212, 318)
THUMB = (54, 81)
ROWS = ((("titre", "Titre", 3), ("sous-titre", "Sous-titre", 2)),
        (("auteur", "Auteur — plusieurs séparés par ;", 1),),
        (("serie", "Série", 4), ("tome", "Tome", 1)),
        (("editeur", "Éditeur", 6), ("date", "Date", 4), ("langue", "Langue", 2), ("isbn", "ISBN", 5)))
FORM = tuple((key, label) for row in ROWS for key, label, _ in row)


def dark_mode() -> bool:
    if sys.platform != "darwin":
        return False
    try:
        out = subprocess.run(["defaults", "read", "-g", "AppleInterfaceStyle"], capture_output=True, text=True, timeout=2)
        return "Dark" in out.stdout
    except (OSError, subprocess.SubprocessError):
        return False


def form_values(m) -> dict:
    idx = "" if m.series_index is None else (str(int(m.series_index)) if m.series_index.is_integer() else str(m.series_index))
    return {"titre": m.title, "sous-titre": m.subtitle, "auteur": " ; ".join(m.authors), "serie": m.series,
            "tome": idx if m.series else "", "editeur": m.publisher, "date": m.date, "langue": m.language, "isbn": m.isbn}


def candidate_values(c) -> dict:
    return {"titre": c.title, "sous-titre": c.subtitle, "auteur": " ; ".join(c.authors), "editeur": c.publisher,
            "date": c.date, "langue": c.language, "isbn": c.isbn}


def summary_text(description: str) -> str:
    s = re.sub(r"(?i)</p>|<br\s*/?>", "\n\n", description or "")
    return html.unescape(re.sub(r"<[^>]+>", "", s)).strip()


def short(s: str, n: int) -> str:
    return s if len(s) <= n else s[: n - 1] + "…"


def rounded(data: bytes, box: tuple, radius: int, bg: str) -> ImageTk.PhotoImage:
    """Vignette aux coins arrondis, posée sur la couleur de fond de la carte."""
    img = Image.open(io.BytesIO(data)).convert("RGB")
    img.thumbnail(box, Image.LANCZOS)
    mask = Image.new("L", img.size, 0)
    ImageDraw.Draw(mask).rounded_rectangle((0, 0, img.size[0] - 1, img.size[1] - 1), radius, fill=255)
    out = Image.new("RGB", img.size, bg)
    out.paste(img, (0, 0), mask)
    return ImageTk.PhotoImage(out)


class App(tk.Tk):
    def __init__(self, files=(), library: Path = DEFAULT_LIBRARY, online: bool = True):
        super().__init__()
        self.library, self.online = Path(library).expanduser(), online
        self.pending = [Path(f) for f in files]
        self.total = len(self.pending)
        self.analysis = None
        self.covers = []       # [{"label", "data", "bytes", "w", "h"}] ; data None = couverture actuelle
        self.selected = 0
        self.images = []       # références gardées pour que Tk n'efface pas les images
        self.events = queue.Queue()
        self.busy = False
        self.last_dest = None
        self.source_log = []
        self.c = PALETTES["dark" if dark_mode() else "light"]
        c = self.c
        families = set(tkfont.families(self))
        self.sans = "DM Sans" if "DM Sans" in families else ""        # "" = police du système
        self.mono = next((f for f in ("Fira Code", "Fira Mono") if f in families), self.sans)

        self.title("EPUB propre")
        self.minsize(1040, 660)
        self.configure(background=c["bg"])
        self.style()

        # ---- en-tête
        head = ttk.Frame(self, style="Card.TFrame", padding=(22, 9))
        head.pack(fill="x")
        ttk.Label(head, text="EPUB propre", style="Title.TLabel").pack(side="left")
        self.file_label = ttk.Label(head, style="Muted.TLabel")
        self.file_label.pack(side="left", padx=16, pady=(4, 0))
        self.pick_slot = ttk.Frame(head, style="Card.TFrame")
        self.pick_slot.pack(side="right")
        self.pick_btn = ttk.Button(self.pick_slot, text="Ouvrir d'autres EPUB…", command=self.pick_files)
        lib = self._pretty(self.library)
        ttk.Label(head, text="Bibliothèque : " + (lib if len(lib) <= 34 else "…" + lib[-33:]), style="Muted.TLabel").pack(side="right", padx=16, pady=(4, 0))
        tk.Frame(self, height=1, background=c["border"]).pack(fill="x")
        self.progress = ttk.Progressbar(self, mode="indeterminate")
        self.progress_slot = tk.Frame(self, height=3, background=c["bg"])
        self.progress_slot.pack(fill="x")

        # ---- pied : où le livre sera rangé, et les deux actions
        self.foot_line = tk.Frame(self, height=1, background=c["border"])
        self.foot = foot = ttk.Frame(self, style="Card.TFrame", padding=(22, 12))
        foot.columnconfigure(0, weight=1)
        where = ttk.Frame(foot, style="Card.TFrame")
        where.grid(row=0, column=0, sticky="w")
        ttk.Label(where, text="Sera rangé dans", style="Muted.TLabel").pack(side="left")
        self.dest_label = ttk.Label(where, style="Path.TLabel")
        self.dest_label.pack(side="left", padx=(8, 0))
        self.problem_label = ttk.Label(foot, style="Bad.TLabel", wraplength=620, justify="left")
        self.problem_label.grid(row=1, column=0, sticky="w", pady=(3, 0))
        opts = ttk.Frame(foot, style="Card.TFrame")
        opts.grid(row=2, column=0, sticky="w", pady=(4, 0))
        self.delete = tk.BooleanVar()
        ttk.Checkbutton(opts, text="Supprimer le fichier d'origine après rangement", variable=self.delete).pack(side="left")
        self.force = tk.BooleanVar()
        self.force_box = ttk.Checkbutton(opts, text="Ranger quand même", variable=self.force, command=self.refresh)
        buttons = ttk.Frame(foot, style="Card.TFrame")
        buttons.grid(row=0, column=1, rowspan=3, sticky="e")
        self.go = ttk.Button(buttons, text="Ranger dans Grimmory", style="Accent.TButton", command=self.commit, state="disabled")
        self.go.pack(side="right")
        self.skip_btn = ttk.Button(buttons, text="Passer ce livre", command=self.next_file)
        self.status = ttk.Label(buttons, style="Muted.TLabel", wraplength=300, justify="right")
        self.status.pack(side="right", padx=14)

        # ---- accueil (aucun livre ouvert)
        self.home = ttk.Frame(self)
        box = ttk.Frame(self.home)
        box.place(relx=0.5, rely=0.45, anchor="center")
        self.home_title = ttk.Label(box, style="Hero.TLabel", justify="center")
        self.home_title.pack()
        self.home_text = ttk.Label(box, style="Plain.TLabel", justify="center", wraplength=560)
        self.home_text.pack(pady=(10, 18))
        self.home_btn = ttk.Button(box, text="Choisir des EPUB…", style="Accent.TButton", command=self.pick_files)
        self.home_btn.pack()
        self.reveal_btn = ttk.Button(box, text="Afficher le dernier livre rangé dans le Finder", style="Link.TButton", command=self.reveal)

        # ---- corps (un livre ouvert)
        self.body = body = ttk.Frame(self, padding=(22, 12, 22, 14))
        body.columnconfigure(1, weight=1)
        body.rowconfigure(0, weight=1)

        cover_card = self.card(body)
        cover_card.master.grid(row=0, column=0, sticky="nsw", padx=(0, 16))
        ttk.Label(cover_card, text="Couverture", style="Head.TLabel").pack(anchor="w")
        self.preview = tk.Label(cover_card, background=c["card"], borderwidth=0)
        self.preview.pack(pady=(10, 6))
        self.preview_caption = ttk.Label(cover_card, style="Card.TLabel", justify="center")
        self.preview_caption.pack()
        self.tiles = ttk.Frame(cover_card, style="Card.TFrame")
        self.tiles.pack(pady=(10, 6))
        ttk.Label(cover_card, text="Utiliser une autre image", style="Field.TLabel").pack(anchor="w", pady=(6, 2))
        others = ttk.Frame(cover_card, style="Card.TFrame")
        others.pack(fill="x")
        others.columnconfigure((0, 1, 2), weight=1)
        self.image_btn = ttk.Button(others, text="Fichier…", style="Small.TButton", command=self.pick_image)
        self.image_btn.grid(row=0, column=0, sticky="ew")
        self.paste_btn = ttk.Button(others, text="Coller un lien", style="Small.TButton", command=self.paste_image)
        self.paste_btn.grid(row=0, column=1, sticky="ew", padx=4)
        self.web_btn = ttk.Button(others, text="Google Images ↗", style="Small.TButton", command=self.web_images)
        self.web_btn.grid(row=0, column=2, sticky="ew")

        meta = self.card(body)
        meta.master.grid(row=0, column=1, sticky="nsew")
        top = ttk.Frame(meta, style="Card.TFrame")
        top.pack(fill="x")
        ttk.Label(top, text="Métadonnées", style="Head.TLabel").pack(side="left")
        self.search_btn = ttk.Button(top, text="Relancer la recherche en ligne", style="Link.TButton", command=self.search_again)
        self.search_btn.pack(side="right")
        self.source_note = ttk.Label(meta, style="Field.TLabel", wraplength=600, justify="left")
        self.source_note.pack(anchor="w")
        self.banner = tk.Label(meta, background=c["warn_bg"], foreground=c["warn"], font=(self.sans, 12), justify="left",
                               anchor="w", padx=10, pady=6, wraplength=500)
        self.vars, self.hints = {}, {}
        self.form_rows = []
        for row in ROWS:
            line = ttk.Frame(meta, style="Card.TFrame")
            line.pack(fill="x", pady=(8, 0))
            self.form_rows.append(line)
            for col, (key, label, weight) in enumerate(row):
                cell = ttk.Frame(line, style="Card.TFrame")
                cell.grid(row=0, column=col, sticky="new", padx=(0 if col == 0 else 12, 0))
                line.columnconfigure(col, weight=weight, uniform=f"row{id(row)}")
                ttk.Label(cell, text=label, style="Field.TLabel").pack(anchor="w")
                var = tk.StringVar()
                var.trace_add("write", lambda *_: self.after_idle(self.refresh))
                ttk.Entry(cell, textvariable=var, width=4).pack(fill="x", pady=(2, 0))
                self.vars[key], self.hints[key] = var, ttk.Frame(cell, style="Card.TFrame")
        sumbar = ttk.Frame(meta, style="Card.TFrame")
        sumbar.pack(fill="x", pady=(10, 2))
        ttk.Label(sumbar, text="Résumé", style="Field.TLabel").pack(side="left")
        self.summary_hints = ttk.Frame(sumbar, style="Card.TFrame")
        self.summary_hints.pack(side="right")
        self.summary = tk.Text(meta, height=5, wrap="word", undo=True, font=(self.sans, 12), relief="flat", padx=8, pady=6,
                               background=c["field"], foreground=c["text"], insertbackground=c["text"],
                               highlightthickness=1, highlightbackground=c["border"], highlightcolor=c["accent"])
        self.summary.pack(fill="both", expand=True)

        self.geometry(f"1180x{min(840, self.winfo_screenheight() - 90)}")
        if not os.environ.get("EPUB_PROPRE_ARRIERE_PLAN"):
            # une fenêtre lancée depuis un terminal s'ouvre sinon derrière les autres applications
            self.lift()
            self.attributes("-topmost", True)
            self.after(600, lambda: self.attributes("-topmost", False))
            self.focus_force()
        self.show_home()
        self.after(100, self.poll)
        if self.pending:
            self.after(50, self.next_file)

    # ----------------------------------------------------------------- style
    def style(self) -> None:
        c, s = self.c, ttk.Style(self)
        sans, mono = self.sans, self.mono
        s.theme_use("clam")
        s.configure(".", background=c["bg"], foreground=c["text"], bordercolor=c["border"], focuscolor=c["accent"], font=(sans, 13))
        s.configure("TFrame", background=c["bg"])
        s.configure("Card.TFrame", background=c["card"])
        s.configure("Hero.TLabel", background=c["bg"], font=(mono, 20, "bold"))
        s.configure("Plain.TLabel", background=c["bg"], foreground=c["muted"], font=(sans, 13))
        for name, opts in (("Card.TLabel", {"font": (sans, 12)}), ("Title.TLabel", {"font": (mono, 17, "bold")}),
                           ("Head.TLabel", {"font": (mono, 13, "bold")}), ("Path.TLabel", {"font": (sans, 13, "bold")}),
                           ("Muted.TLabel", {"foreground": c["muted"], "font": (sans, 12)}),
                           ("Field.TLabel", {"foreground": c["muted"], "font": (sans, 11)}),
                           ("Bad.TLabel", {"foreground": c["bad"], "font": (sans, 12)})):
            s.configure(name, background=c["card"], **opts)
        s.configure("TEntry", fieldbackground=c["field"], foreground=c["text"], insertcolor=c["text"], bordercolor=c["border"],
                    lightcolor=c["field"], darkcolor=c["field"], padding=(8, 6))
        s.map("TEntry", bordercolor=[("focus", c["accent"])], lightcolor=[("focus", c["accent"])], darkcolor=[("focus", c["accent"])])
        flat = dict(bordercolor=c["button"], lightcolor=c["button"], darkcolor=c["button"], relief="flat")
        s.configure("TButton", background=c["button"], foreground=c["text"], padding=(14, 7), font=(sans, 12), **flat)
        s.map("TButton", background=[("disabled", c["button"]), ("active", c["hover"])], foreground=[("disabled", c["muted"])])
        s.configure("Small.TButton", padding=(6, 5), font=(sans, 11))
        s.configure("Chip.TButton", padding=(8, 1), font=(sans, 11), foreground=c["accent"])
        s.map("Chip.TButton", foreground=[("disabled", c["muted"])])
        s.configure("Link.TButton", background=c["card"], foreground=c["accent"], padding=(4, 2), font=(sans, 11),
                    bordercolor=c["card"], lightcolor=c["card"], darkcolor=c["card"])
        s.map("Link.TButton", background=[("disabled", c["card"]), ("active", c["button"])], foreground=[("disabled", c["muted"])])
        s.configure("Accent.TButton", background=c["accent"], foreground=c["on_accent"], bordercolor=c["accent"],
                    lightcolor=c["accent"], darkcolor=c["accent"], padding=(24, 10), font=(sans, 14, "bold"))
        s.map("Accent.TButton", background=[("disabled", c["border"]), ("active", c["accent_hover"])],
              foreground=[("disabled", c["muted"])], bordercolor=[("disabled", c["border"])],
              lightcolor=[("disabled", c["border"])], darkcolor=[("disabled", c["border"])])
        s.configure("TCheckbutton", background=c["card"], foreground=c["muted"], font=(sans, 11), indicatorcolor=c["field"])
        s.map("TCheckbutton", background=[("active", c["card"])], indicatorcolor=[("selected", c["accent"])])
        s.configure("Horizontal.TProgressbar", background=c["accent"], troughcolor=c["bg"], bordercolor=c["bg"],
                    lightcolor=c["accent"], darkcolor=c["accent"], thickness=3)

    def card(self, parent) -> ttk.Frame:
        """Carte à fin liseré ; renvoie le cadre intérieur (le cadre extérieur est son .master)."""
        outer = tk.Frame(parent, background=self.c["card"], highlightthickness=1, highlightbackground=self.c["border"])
        inner = ttk.Frame(outer, style="Card.TFrame", padding=(18, 12))
        inner.pack(fill="both", expand=True)
        return inner

    def say(self, text: str, kind: str = "muted") -> None:
        self.status.configure(text=text, foreground=self.c[kind])

    # ----------------------------------------------------------------- écrans
    def show_home(self, loading: str = "") -> None:
        self.body.pack_forget()
        self.foot.pack_forget()
        self.foot_line.pack_forget()
        self.pick_btn.pack_forget()
        self.home.pack(fill="both", expand=True)
        self.reveal_btn.pack_forget()
        if loading:
            self.home_title.configure(text="Analyse en cours…")
            self.home_text.configure(text=loading)
            self.home_btn.pack_forget()
            return
        self.file_label.configure(text="")
        if self.last_dest:
            self.home_title.configure(text="✓ Livre rangé", foreground=self.c["ok"])
            self.home_text.configure(text=self._pretty(self.last_dest) + "\n\nGrimmory le détectera tout seul dans sa bibliothèque.")
            self.reveal_btn.pack(pady=(12, 0))
        else:
            self.home_title.configure(text="Nettoyer un EPUB avant de le ranger", foreground=self.c["text"])
            self.home_text.configure(text="Choisissez un ou plusieurs fichiers. Pour chacun, vérifiez les métadonnées proposées, "
                                          "choisissez la couverture, puis rangez-le dans la bibliothèque. Rien n'est écrit avant votre accord.")
        self.home_btn.configure(text="Choisir d'autres EPUB…" if self.last_dest else "Choisir des EPUB…")
        self.home_btn.pack()

    def show_book(self) -> None:
        self.home.pack_forget()
        self.pick_btn.pack()
        self.foot.pack(side="bottom", fill="x")
        self.foot_line.pack(side="bottom", fill="x")
        self.body.pack(fill="both", expand=True)
        if self.pending:
            self.skip_btn.pack(side="right", padx=(0, 10))
        else:
            self.skip_btn.pack_forget()

    # ---------------------------------------------------------------- outils
    @staticmethod
    def _pretty(path) -> str:
        home = str(Path.home())
        s = str(path)
        return "~" + s[len(home):] if s.startswith(home) else s

    def run(self, work, done) -> None:
        """Exécute `work` hors du fil graphique, puis `done(résultat)` dans celui-ci."""
        self.set_busy(True)

        def target():
            try:
                self.events.put((done, work(), None))
            except Exception as e:  # tout est rapporté à l'écran plutôt que perdu
                self.events.put((done, None, e))
        threading.Thread(target=target, daemon=True).start()

    def poll(self) -> None:
        try:
            while True:
                done, result, error = self.events.get_nowait()
                self.set_busy(False)
                if error is not None:
                    if self.analysis is None:
                        self.home_title.configure(text="Ce fichier n'a pas pu être traité", foreground=self.c["bad"])
                        self.home_text.configure(text=str(error))
                        self.home_btn.configure(text="Livre suivant" if self.pending else "Choisir d'autres EPUB…",
                                                command=self.next_file if self.pending else self.pick_files)
                        self.home_btn.pack()
                    else:
                        self.say(f"✗ {error}", "bad")
                        self.refresh()
                else:
                    done(result)
        except queue.Empty:
            pass
        self.after(100, self.poll)

    def set_busy(self, busy: bool) -> None:
        self.busy = busy
        for b in (self.pick_btn, self.search_btn, self.image_btn, self.paste_btn, self.web_btn):
            b.configure(state="disabled" if busy else "normal")
        if busy:
            self.go.configure(state="disabled")
            self.progress.place(in_=self.progress_slot, relwidth=1, height=3)
            self.progress.start(12)
        else:
            self.progress.stop()
            self.progress.place_forget()

    # ------------------------------------------------------------- fichiers
    def pick_files(self) -> None:
        names = filedialog.askopenfilenames(title="Choisir des EPUB", filetypes=[("EPUB", "*.epub")],
                                            initialdir=str(Path.home() / "Downloads"))
        if names:
            self.pending = [Path(n) for n in names]
            self.total = len(self.pending)
            self.next_file()

    def next_file(self) -> None:
        self.analysis = None
        self.home_btn.configure(command=self.pick_files)
        if not self.pending:
            self.show_home()
            return
        path = self.pending.pop(0)
        n = self.total - len(self.pending)
        self.file_label.configure(text=(f"Livre {n} sur {self.total} · " if self.total > 1 else "") + short(path.name, 52))
        self.say("")
        self.show_home(loading=short(path.name, 70) + ("\nLecture du fichier et recherche en ligne…" if self.online else ""))

        def work():
            log = []
            a = analyse(path, self.library, online=self.online, log=log.append)
            return a, (find_covers(a.candidates) if self.online else []), log
        self.run(work, self.loaded)

    def loaded(self, result) -> None:
        self.analysis, found, log = result
        a = self.analysis
        self.force.set(False)
        for key, value in form_values(a.proposed).items():
            self.vars[key].set(value)
        self.set_summary(summary_text(a.proposed.description))
        self.covers = []
        if a.cover:
            self.covers.append({"label": "Actuelle", "data": None, "bytes": a.cover[0], "w": a.cover[1], "h": a.cover[2]})
        if a.notes:
            self.banner.configure(text="À savoir sur ce fichier :  " + "  ·  ".join(a.notes))
            self.banner.pack(fill="x", pady=(8, 0), before=self.form_rows[0])
        else:
            self.banner.pack_forget()
        self.show_book()
        self.set_candidates(a.candidates, found, log)

    def set_candidates(self, candidates, found, log=()) -> None:
        a = self.analysis
        a.candidates = candidates
        good = [c for c in candidates if c.score >= GOOD]
        names = sorted({c.source for c in good})
        note = ("Trouvé en ligne chez " + ", ".join(names) + " : les valeurs différentes sont proposées sous chaque champ."
                if good else "Aucune correspondance en ligne : corrigez le titre ou l'auteur, puis relancez la recherche."
                if self.online else "Recherche en ligne désactivée.")
        self.source_note.configure(text="  ".join([note] + [line.strip(" !") + "." for line in log]))
        self.covers = [c for c in self.covers if c["label"] in ("Actuelle", "Fichier", "Lien")]
        self.covers += [{"label": src, "data": data, "bytes": data, "w": w, "h": h} for src, data, w, h in found]
        # proposition par défaut : une image trouvée nettement plus grande que l'actuelle, sinon l'actuelle
        now = a.cover[2] if a.cover else 0
        sharper = [i for i, c in enumerate(self.covers) if c["data"] is not None and c["h"] >= 1.3 * now]
        self.selected = max(sharper, key=lambda i: self.covers[i]["h"]) if sharper else 0
        self.draw_covers()
        self.refresh()

    # ----------------------------------------------------------- couvertures
    def draw_covers(self) -> None:
        c = self.c
        for w in self.tiles.winfo_children():
            w.destroy()
        self.images = []
        if not self.covers:
            self.preview.configure(image="", text="Ce livre n'a pas de couverture.\nAjoutez-en une ci-dessous.",
                                   foreground=c["muted"], font=(self.sans, 12), width=28, height=12)
            self.preview_caption.configure(text="")
            return
        chosen = self.covers[self.selected]
        big = rounded(chosen["bytes"], PREVIEW, 10, c["card"])
        self.images.append(big)
        self.preview.configure(image=big, text="", width=PREVIEW[0], height=PREVIEW[1])
        self.preview_caption.configure(
            text="Couverture actuelle, conservée" if chosen["data"] is None else f"{chosen['label']} — remplacera l'actuelle",
            foreground=c["muted"] if chosen["data"] is None else c["accent"])
        now = self.analysis.cover[2] if self.analysis and self.analysis.cover else 0
        for i, cov in enumerate(self.covers):
            photo = rounded(cov["bytes"], THUMB, 4, c["card"])
            self.images.append(photo)
            on = i == self.selected
            tile = tk.Frame(self.tiles, background=c["card"], highlightthickness=2, cursor="hand2",
                            highlightbackground=c["accent"] if on else c["card"])
            tile.grid(row=0, column=i, padx=5)
            pic = tk.Label(tile, image=photo, borderwidth=0, background=c["card"])
            pic.pack(padx=2, pady=2)
            gain = f"\n+{round(100 * (cov['h'] / now - 1))} % plus nette" if now and cov["h"] >= 1.15 * now else ""
            cap = tk.Label(self.tiles, text=f"{cov['label']}\n{cov['w']}×{cov['h']}{gain}", justify="center", background=c["card"],
                           foreground=c["text"] if on else c["muted"], font=(self.sans, 11), cursor="hand2")
            cap.grid(row=1, column=i, padx=5, sticky="n")
            for w in (tile, pic, cap):
                w.bind("<Button-1>", lambda _e, i=i: self.select(i))

    def select(self, i: int) -> None:
        self.selected = i
        self.draw_covers()

    def add_cover(self, label: str, data: bytes, w: int, h: int) -> None:
        self.covers = [c for c in self.covers if c["label"] != label]
        self.covers.append({"label": label, "data": data, "bytes": data, "w": w, "h": h})
        self.select(len(self.covers) - 1)

    def pick_image(self) -> None:
        name = filedialog.askopenfilename(title="Choisir une image de couverture",
                                          filetypes=[("Images", "*.jpg *.jpeg *.png")], initialdir=str(Path.home() / "Downloads"))
        if not name:
            return
        try:
            _label, data, w, h = load_cover(name)
        except (EpubError, OSError) as e:
            self.say(f"✗ {e}", "bad")
            return
        self.add_cover("Fichier", data, w, h)

    def paste_image(self) -> None:
        try:
            url = self.clipboard_get().strip()
        except tk.TclError:
            url = ""
        if not re.match(r"https?://\S+$", url):
            self.say("Copiez d'abord l'adresse d'une image : clic droit sur l'image dans le navigateur, « Copier l'adresse de l'image ».", "warn")
            return
        self.say("Téléchargement de l'image…")

        def done(result):
            self.add_cover("Lien", *result[1:])
            self.say("Image ajoutée.", "ok")
        self.run(lambda: load_cover(url), done)

    def web_images(self) -> None:
        query = " ".join(x for x in (self.vars["titre"].get(), self.vars["auteur"].get().split(";")[0], "couverture livre") if x.strip())
        webbrowser.open("https://www.google.com/search?tbm=isch&q=" + urllib.parse.quote(query))
        self.say("Clic droit sur l'image voulue, « Copier l'adresse de l'image », puis « Coller un lien » ici.")

    # ------------------------------------------------------------ formulaire
    def set_summary(self, text: str) -> None:
        self.summary.delete("1.0", "end")
        self.summary.insert("1.0", text)
        self.after_idle(self.refresh)

    def meta(self):
        """Métadonnées du formulaire ; lève ValueError si une valeur est invalide."""
        m = copy.deepcopy(self.analysis.proposed)
        for key, _ in FORM:
            set_field(m, key, self.vars[key].get())
        m.authors = [library_spelling(self.library, x) for x in m.authors]
        m.description = clean_description(self.summary.get("1.0", "end").replace("\n\n", "\n"))
        return m

    def chips(self, frame, items) -> None:
        """Remplit `frame` de petits boutons (texte, action) ; le masque s'il n'y en a pas."""
        for w in frame.winfo_children():
            w.destroy()
        for text, action in items:
            ttk.Button(frame, text=text, style="Chip.TButton", command=action, cursor="hand2").pack(side="left", padx=(0, 6), pady=(3, 0))
        if items and frame is not self.summary_hints:
            frame.pack(anchor="w")
        elif frame is not self.summary_hints:
            frame.pack_forget()

    def refresh(self) -> None:
        a = self.analysis
        if not a:
            return
        before = form_values(a.current)
        good = [c for c in a.candidates if c.score >= GOOD]
        for key, _ in FORM:
            value = self.vars[key].get().strip()
            items = []
            if before[key] != value:
                label = "↺ " + (short(before[key], 14) or "vide") if key in ("date", "langue", "isbn", "tome") else f"↺ dans le fichier : {short(before[key], 30) or '(vide)'}"
                items.append((label, lambda k=key: self.vars[k].set(before[k])))
            seen = {norm(value), norm(before[key])}
            for c in good:
                offered = candidate_values(c).get(key, "")
                if offered and norm(offered) not in seen and len(items) < 3:
                    seen.add(norm(offered))
                    label = f"→ {offered}" if key in ("date", "langue", "isbn", "tome") else f"{c.source} : {short(offered, 30)}"
                    items.append((label, lambda k=key, v=offered: self.vars[k].set(v)))
            self.chips(self.hints[key], items)
        text = self.summary.get("1.0", "end").strip()
        items, seen = [], {norm(text)}
        original = summary_text(clean_description(a.current.description))
        if norm(original) not in seen:
            seen.add(norm(original))
            items.append((f"↺ celui du fichier ({len(original)} car.)", lambda: self.set_summary(original)))
        for c in good:
            offered = summary_text(clean_description(c.description))
            if len(offered) > 80 and norm(offered) not in seen and len(items) < 3:
                seen.add(norm(offered))
                items.append((f"{c.source} ({len(offered)} car.)", lambda v=offered: self.set_summary(v)))
        self.chips(self.summary_hints, items)

        try:
            m = self.meta()
            issues = problems(self.library, m, self.force.get())
            rel = destination(self.library, m).relative_to(self.library)
            self.dest_label.configure(text="  ›  ".join(rel.parts))
        except ValueError as e:
            issues = [str(e)]
        duplicate = any("déjà présent" in p for p in issues) or self.force.get()
        if duplicate:
            self.force_box.pack(side="left", padx=(18, 0))
        else:
            self.force_box.pack_forget()
        self.problem_label.configure(text="\n".join(f"✗ {p}" for p in issues))
        if issues:
            self.problem_label.grid()
        else:
            self.problem_label.grid_remove()
        self.go.configure(state="disabled" if issues or self.busy else "normal")

    def search_again(self) -> None:
        if not self.analysis:
            return
        title = self.vars["titre"].get().strip()
        authors = [fix_name(x) for x in re.split(r"\s*;\s*", self.vars["auteur"].get()) if x.strip()]
        isbn = re.sub(r"[^0-9Xx]", "", self.vars["isbn"].get())
        self.say("Recherche en ligne…")

        def work():
            log = []
            found = sources.search(title, authors, isbn, log=log.append)
            return found, find_covers(found), log

        def done(result):
            self.set_candidates(*result)
            self.say("")
        self.run(work, done)

    # -------------------------------------------------------------- écriture
    def commit(self) -> None:
        a = self.analysis
        try:
            m = self.meta()
            chosen = self.covers[self.selected] if self.covers else None
            dest, _changes = commit(a, m, chosen["data"] if chosen else None, self.library, self.delete.get())
        except (EpubError, OSError, ValueError) as e:
            self.say(f"✗ {e}", "bad")
            return
        self.last_dest = dest
        self.next_file()

    def reveal(self) -> None:
        if self.last_dest and sys.platform == "darwin":
            subprocess.run(["open", "-R", str(self.last_dest)], check=False)
        elif self.last_dest:
            subprocess.run(["xdg-open", str(self.last_dest.parent)], check=False)


def main(argv=None) -> int:
    import argparse
    p = argparse.ArgumentParser(prog="epub-propre-gui", description="Interface graphique d'epub-propre.")
    p.add_argument("fichiers", nargs="*", type=Path)
    p.add_argument("--bibliotheque", type=Path, default=DEFAULT_LIBRARY)
    p.add_argument("--hors-ligne", action="store_true")
    args = p.parse_args(argv)
    App(args.fichiers, args.bibliotheque, online=not args.hors_ligne).mainloop()
    return 0


if __name__ == "__main__":
    sys.exit(main())
