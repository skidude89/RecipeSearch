"""Printed page number <-> PDF page number.

In many books the number printed on the page differs from the page's position in the electronic file
(cover, front matter, plates...).  Each book can carry a small list of *anchors* ``[pdf_page, printed_page]``
("PDF page 14 is printed page 1").  Between two anchors the offset is constant, so a book with a restart
(e.g. an insert of plates, or a second volume) just gets one more anchor.

What a recipe's stored ``page`` means depends on where the text came from:
  * PDF-sourced books: the PDF page (1-based).  Printed page is derived through the anchors.
  * EPUB-sourced books: the printed page label from the EPUB's page-break markers.  PDF page is derived.
"""
import json, re
from collections import Counter

DIGITS = re.compile(r"^\d{1,4}$")
EDGE_NUM = re.compile(r"^(?:(\d{1,4})\b\s*\S.*|.*\S\s*\b(\d{1,4}))$")


def parse(raw):
    """Anchors from the db column (JSON text) -> sorted list of (pdf, printed) ints."""
    if not raw:
        return []
    try:
        pairs = json.loads(raw) if isinstance(raw, str) else raw
        out = sorted({(int(a), int(b)) for a, b in pairs})
    except (ValueError, TypeError):
        return []
    return out


def clean(pairs, n_pages=None):
    """Validate user input; raises ValueError with a message fit to show."""
    out = []
    for p in pairs or []:
        try:
            pdf, printed = int(p[0]), int(p[1])
        except (ValueError, TypeError, IndexError):
            raise ValueError("each anchor needs a PDF page and a printed page, both whole numbers")
        if pdf < 1 or printed < 1:
            raise ValueError("page numbers start at 1")
        if n_pages and pdf > n_pages:
            raise ValueError(f"PDF page {pdf} is past the end of the file ({n_pages} pages)")
        out.append((pdf, printed))
    out = sorted(set(out))
    if len(out) > 50:
        raise ValueError("too many anchors (max 50)")
    if len({a for a, _ in out}) != len(out):
        raise ValueError("a PDF page can only have one printed page number")
    return out


def dump(pairs):
    return json.dumps([list(p) for p in pairs]) if pairs else None


def as_int(label):
    """A stored page value -> int, or None for roman numerals / blanks / ranges."""
    if label is None:
        return None
    s = str(label).strip()
    return int(s) if s.isdigit() else None


def pdf_to_printed(pdf, anchors):
    if pdf is None or not anchors:
        return None
    a = [x for x in anchors if x[0] <= pdf]
    base = a[-1] if a else anchors[0]
    n = base[1] + (pdf - base[0])
    return n if n >= 1 else None


def printed_to_pdf(printed, anchors):
    if printed is None or not anchors:
        return None
    by_printed = sorted(anchors, key=lambda x: x[1])
    a = [x for x in by_printed if x[1] <= printed]
    base = a[-1] if a else by_printed[0]
    n = base[0] + (printed - base[1])
    return n if n >= 1 else None


def resolve(book_format, page, anchors, located=None):
    """-> (printed, pdf) for one recipe; either may be None when unknown.

    PDF-sourced: stored page is the PDF page.  EPUB-sourced: stored page is the printed label.
    `located` is a PDF page found by searching the PDF text (EPUB-sourced books); it wins over the offset arithmetic."""
    if book_format == "pdf":
        pdf = as_int(page)
        return pdf_to_printed(pdf, anchors), pdf
    printed = as_int(page)
    label = None if page is None else str(page).strip() or None
    pdf = located or printed_to_pdf(printed, anchors)
    if label is None and pdf:
        label = pdf_to_printed(pdf, anchors)        # no printed label in the EPUB: derive it from the located page
    return (printed if printed is not None else label), pdf


# ---------- auto-detection ----------
def _edge_numbers(page):
    """Candidate printed page numbers found in the top/bottom strip of a PDF page."""
    H = page.rect.height
    found = []
    for b in page.get_text("blocks"):
        x0, y0, x1, y1, text = b[0], b[1], b[2], b[3], b[4]
        if not text or not (y1 < H * 0.11 or y0 > H * 0.89):
            continue
        for line in text.splitlines():
            line = line.strip()
            if DIGITS.match(line):
                found.append(int(line))
            elif len(line) <= 80:
                m = EDGE_NUM.match(line)
                if m:
                    found.append(int(m.group(1) or m.group(2)))
    return found


def detect(path, samples=48):
    """Guess the anchor for a PDF from its own page labels or the numbers in its headers/footers.

    -> {"anchors": [[pdf, printed]] | [], "method": str, "confidence": 0..1, "pages": n}"""
    import pymupdf
    doc = pymupdf.open(path)
    n = len(doc)
    res = {"anchors": [], "method": "none", "confidence": 0.0, "pages": n}
    if not n:
        return res

    # 1. real page labels embedded in the PDF
    try:
        labels = [doc[i].get_label() for i in range(min(n, 400))]
    except Exception:
        labels = []
    numeric = [(i + 1, int(l)) for i, l in enumerate(labels) if l and l.isdigit()]
    if len(numeric) >= 5 and any(p != i for i, p in numeric):
        diffs = Counter(i - p for i, p in numeric)
        off, cnt = diffs.most_common(1)[0]
        if cnt >= 0.6 * len(numeric):
            first = next(i for i, p in numeric if i - p == off)
            res.update(anchors=[[first, first - off]], method="pdf-page-labels", confidence=round(cnt / len(numeric), 2))
            return res

    # 2. numbers printed in the page margins: the most common (pdf - printed) offset wins
    lo, hi = int(n * 0.08), max(int(n * 0.95), 1)
    idxs = sorted({lo + (hi - lo) * k // max(samples - 1, 1) for k in range(samples)} | set(range(lo, min(lo + 6, n))))
    votes, where, tried = Counter(), {}, 0
    for i in idxs:
        if not 0 <= i < n:
            continue
        tried += 1
        for num in set(_edge_numbers(doc[i])):
            off = (i + 1) - num
            if off >= 0:
                votes[off] += 1
                where.setdefault(off, i + 1)
    if votes:
        off, cnt = votes.most_common(1)[0]
        if cnt >= 3 and cnt >= 0.3 * tried:
            pdf = where[off]
            res.update(anchors=[[pdf, pdf - off]], method="page-numbers", confidence=round(min(1.0, cnt / max(tried, 1)), 2))
    return res


# ---------- finding a recipe's PDF page by searching the PDF's text ----------
_TOK = re.compile(r"[^\W_]+", re.U)
_STOP = {"with", "and", "the", "for", "from", "into", "your", "that", "this", "about", "each", "cut", "per"}


def _toks(text, n=3):
    return [t for t in _TOK.findall(text.lower()) if len(t) >= n and not t.isdigit()]


def _page_sets(doc, progress=None):
    sets = []
    for i in range(len(doc)):
        try:
            sets.append(set(_toks(doc[i].get_text())))
        except Exception:
            sets.append(set())
        if progress and i % 25 == 0:
            progress("pages", i, len(doc))
    return sets


def locate(pdf_path, recipes, progress=None):
    """Find the PDF page each recipe starts on by looking for its title words and its ingredient lines in the page text.

    recipes: list of dicts with "title" and "ingredients".  Returns {index_in_list: pdf_page (1-based)}.
    A page only counts when most of the title *and* most of the first ingredient lines are on it, so index
    entries and cross-references ("see Roast Chicken, p. 12") don't match.  Scanned PDFs without a text layer
    yield nothing."""
    import pymupdf
    doc = pymupdf.open(pdf_path)
    sets = _page_sets(doc, progress)
    if sum(1 for s in sets if len(s) > 20) < max(3, len(sets) // 10):
        return {}                                              # no usable text layer
    postings = {}                                              # token -> pages containing it (rarest-token candidate lookup)
    for p, s in enumerate(sets):
        for t in s:
            postings.setdefault(t, []).append(p)
    out = {}
    for ri, r in enumerate(recipes):
        title = [t for t in _toks(r.get("title") or "") if t not in _STOP]
        ings = []
        for line in (r.get("ingredients") or [])[:8]:
            tk = [t for t in _toks(line, 4) if t not in _STOP]
            if tk:
                ings.append(tk)
        if not title or len(ings) < 2:
            continue
        cand = None
        for t in sorted(set(title), key=lambda t: len(postings.get(t, ()))):   # start from the rarest title word
            pages = postings.get(t)
            if pages:
                cand = pages
                break
        if not cand or len(cand) > 400:
            continue
        scored = []
        for p in cand:
            s = sets[p]
            ts = sum(t in s for t in title) / len(title)
            if ts < 0.7:
                continue
            nxt = sets[p + 1] if p + 1 < len(sets) else set()   # ingredient list may spill onto the next page
            ig = sum(1 for tk in ings if sum((t in s or t in nxt) for t in tk) / len(tk) >= 0.6) / len(ings)
            if ig < 0.6:
                continue
            scored.append((p, ts + ig))
        if scored:
            top = max(sc for _, sc in scored)
            # a recipe's method pages repeat its title words; the start page is the earliest one that fits nearly as well
            out[ri] = min(p for p, sc in scored if sc >= top - 0.25) + 1
    return out
