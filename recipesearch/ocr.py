"""OCR a PDF page by page (PyMuPDF + Tesseract), caching the result so it is only ever done once.
The original PDF is never modified."""
import json, os


def ocr_pages(path, cache_file, lang="eng", progress=None):
    """Return one list of (text, size, bold) lines per page."""
    if os.path.exists(cache_file):
        with open(cache_file, encoding="utf-8") as fh:
            return json.load(fh)["pages"]
    import pymupdf
    from . import extract
    doc = pymupdf.open(path)
    n = len(doc)
    pages, failures = [], 0
    for i in range(n):
        page = doc[i]
        try:
            tp = page.get_textpage_ocr(language=lang, dpi=300, full=True)
            pages.append(extract._page_lines(page, tp))
        except Exception:
            failures += 1
            pages.append([])
        if progress:
            progress("ocr", i + 1, n)
    if n and failures == n:
        raise RuntimeError("OCR failed on every page (is Tesseract language data installed for '%s'?)" % lang)
    tmp = cache_file + ".part"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump({"pages": pages}, fh, ensure_ascii=False)
    os.replace(tmp, cache_file)
    return pages
