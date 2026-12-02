"""Discover books in a directory.  Two kinds of library:

  calibre  a Calibre library (metadata.db at the root); titles/authors/formats come from Calibre.
  folder   any directory tree of .epub/.pdf files; an .epub and .pdf with the same name in the same
           folder are one book.  Title/author start as the file name and are refined from file
           metadata during ingest.
"""
import os, re, sqlite3, time
from dataclasses import dataclass
from typing import Optional

SKIP_DIRS = {"@eadir", "#recycle", ".cache", "$recycle.bin", "lost+found", "__macosx"}


@dataclass
class BookRef:
    key: str                  # stable id within the library (Calibre id, or relative path without extension)
    title: str
    author: str
    fmt: str                  # format used for extraction: 'epub' or 'pdf'
    rel: str                  # path of that file relative to the library root
    pdf_rel: Optional[str]    # path of the PDF (for the in-browser viewer), if any
    size: int
    mtime: float

    @property
    def sig(self):
        return f"{self.size}:{int(self.mtime)}"


def detect_kind(path):
    return "calibre" if os.path.isfile(os.path.join(path, "metadata.db")) else "folder"


def scan(path, kind=None):
    kind = kind or detect_kind(path)
    return scan_calibre(path) if kind == "calibre" else scan_folder(path)


def _stat(path):
    try:
        st = os.stat(path)
        return st.st_size, st.st_mtime
    except OSError:
        return None


def scan_calibre(root):
    m = sqlite3.connect(f"file:{os.path.join(root, 'metadata.db')}?mode=ro", uri=True, timeout=15)
    try:
        books = {bid: [t, a, p, {}] for bid, t, a, p in m.execute("select id,title,author_sort,path from books")}
        for bid, fmt, name in m.execute("select book,format,name from data"):
            if bid in books:
                books[bid][3][fmt.lower()] = name
    finally:
        m.close()
    out = []
    for bid, (title, author, path, fmts) in books.items():
        fmt = "epub" if "epub" in fmts else "pdf" if "pdf" in fmts else None
        if not fmt:
            continue
        rel = f"{path}/{fmts[fmt]}.{fmt}"
        st = _stat(os.path.join(root, rel))
        if not st:
            continue
        pdf_rel = f"{path}/{fmts['pdf']}.pdf" if "pdf" in fmts else None
        out.append(BookRef(str(bid), title, author or "", fmt, rel, pdf_rel, st[0], st[1]))
    return out


def clean_stem(stem):
    s = stem.replace("_", " ")
    s = re.sub(r"\s*[\[(](?:z-lib\.org|libgen[^\])]*|epub|pdf|retail)[\])]", "", s, flags=re.I)
    return re.sub(r"\s+", " ", s).strip()


def scan_folder(root):
    groups = {}
    for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
        dirnames[:] = sorted(d for d in dirnames if not d.startswith(".") and d.lower() not in SKIP_DIRS)
        for fn in filenames:
            stem, ext = os.path.splitext(fn)
            ext = ext.lower().lstrip(".")
            if ext not in ("epub", "pdf") or fn.startswith("."):
                continue
            rel = os.path.relpath(os.path.join(dirpath, fn), root).replace(os.sep, "/")
            key = os.path.relpath(os.path.join(dirpath, stem), root).replace(os.sep, "/")
            groups.setdefault(key, {})[ext] = (rel, os.path.join(dirpath, fn))
    out = []
    for key, g in groups.items():
        fmt = "epub" if "epub" in g else "pdf"
        rel, full = g[fmt]
        st = _stat(full)
        if not st:
            continue
        stem = os.path.splitext(os.path.basename(rel))[0]
        out.append(BookRef(key, clean_stem(stem), "", fmt, rel, g["pdf"][0] if "pdf" in g else None, st[0], st[1]))
    return out


def settled(ref, seconds):
    """False while a file was modified very recently (probably still being copied)."""
    return seconds <= 0 or time.time() - ref.mtime >= seconds
