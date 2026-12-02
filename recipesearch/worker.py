"""Extract one book.  Runs as its own process:  python -m recipesearch.worker job.json

The extractor keeps per-book state in module globals, so every book gets a fresh interpreter.
Progress is reported on stdout as `PROGRESS <stage> <i> <n>`; the result is written to job["out"].
"""
import json, os, re, sys, time, zipfile

TOK = re.compile(r"[^\W\d_]{4,}", re.U)


def progress(stage, i=0, n=0):
    print(f"PROGRESS {stage} {i} {n}", flush=True)


def load_vocab(path):
    if path and os.path.exists(path):
        with open(path, encoding="utf-8") as fh:
            return set(fh.read().split())
    return set()


def good(recs, vocab):
    """How many recipes look sane (real-word title, plausible ingredient count). Used to pick native vs OCR text."""
    n = 0
    for r in recs:
        ws = re.findall(r"[^\W\d_]{3,}", r["title"].lower())
        ok = bool(ws) and (not vocab or sum(w in vocab for w in ws) / len(ws) >= 0.7)
        if ok and 3 <= len(r["ingredients"]) <= 40:
            n += 1
    return n


def pdf_text_quality(path, vocab, pages=40):
    """Fraction of sampled words that are real words, or None if there is (almost) no text layer."""
    import pymupdf
    d = pymupdf.open(path)
    n = len(d)
    start = min(20, n // 4)
    toks = TOK.findall(" ".join(d[i].get_text() for i in range(start, min(n, start + pages))).lower())
    if len(toks) < 150:
        return None
    return sum(t in vocab for t in toks) / len(toks)


def needs_ocr(path, nblocks, vocab):
    if nblocks < 200:                       # scanned images, or a near-empty text layer
        return True
    if vocab:
        q = pdf_text_quality(path, vocab)
        return q is None or q < 0.7         # garbled embedded OCR
    return False


def read_meta(path, fmt):
    """(title, author) from file metadata; '' when absent or junk."""
    title = author = ""
    try:
        if fmt == "epub":
            from bs4 import BeautifulSoup
            z = zipfile.ZipFile(path)
            opf = [n for n in z.namelist() if n.lower().endswith(".opf")][0]
            o = BeautifulSoup(z.read(opf), "lxml-xml")
            t, a = o.find("dc:title") or o.find("title"), o.find("dc:creator") or o.find("creator")
            title, author = (t.get_text(" ", strip=True) if t else ""), (a.get_text(" ", strip=True) if a else "")
        else:
            import pymupdf
            m = pymupdf.open(path).metadata or {}
            title, author = (m.get("title") or "").strip(), (m.get("author") or "").strip()
    except Exception:
        pass
    if len(title) < 3 or re.match(r"(microsoft word|untitled|unknown|\w+\.(indd|doc|docx|pdf|qxd))", title, re.I):
        title = ""
    return title, author


def run(job):
    from . import extract, ocr
    t0 = time.time()
    extract.VOCAB_PATH[0] = job.get("vocab_path")
    vocab = load_vocab(job.get("vocab_path"))
    path, fmt = job["path"], job["fmt"]

    progress("extract")
    recs, nblocks = extract.extract(path)
    orphans = list(extract.ORPHAN_REC)
    source = "native"

    if fmt == "pdf" and job.get("ocr") and needs_ocr(path, nblocks, vocab):
        pages = ocr.ocr_pages(path, job["ocr_cache"], job.get("ocr_lang", "eng"), progress)
        progress("extract-ocr")
        recs2, nblocks2 = extract.extract(path, ocr_pages=pages)
        orphans2 = list(extract.ORPHAN_REC)
        if good(recs2, vocab) > good(recs, vocab):
            recs, nblocks, orphans, source = recs2, nblocks2, orphans2, "ocr"

    if fmt == "epub" and job.get("pdf_path"):
        progress("pages")
        try:
            from . import pagemap
            for i, pg in pagemap.locate(job["pdf_path"], recs, progress).items():
                recs[i]["pdf_page"] = pg
        except Exception as e:                      # page lookup is a nicety; never fail the book over it
            print(f"page lookup failed: {e}", file=sys.stderr, flush=True)

    meta = read_meta(path, fmt) if job.get("read_meta") else ("", "")
    return {"title": meta[0], "author": meta[1], "text_source": source, "nblocks": nblocks,
            "n_orphans": len(orphans), "recipes": recs, "orphans": orphans, "secs": time.time() - t0}


def main():
    with open(sys.argv[1], encoding="utf-8") as fh:
        job = json.load(fh)
    res = run(job)
    tmp = job["out"] + ".part"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(res, fh, ensure_ascii=False)
    os.replace(tmp, job["out"])
    progress("done")


if __name__ == "__main__":
    main()
