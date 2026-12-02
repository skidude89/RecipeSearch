"""Build the reference word list used to tell real words from OCR garbage.

Words (4+ letters) that occur at least 3 times across the EPUBs of your libraries.  EPUB text is born-digital,
so it is a clean sample of the vocabulary your cookbooks actually use.  Built once, then kept in the data dir.
If you have no EPUBs, extraction simply runs without the word check.
"""
import collections, os, re, warnings, zipfile
from multiprocessing import Pool

TOK = re.compile(r"[^\W\d_]{4,}", re.U)
MAX_EPUBS = 500


def epub_words(path):
    from bs4 import BeautifulSoup
    warnings.filterwarnings("ignore")
    c = collections.Counter()
    try:
        z = zipfile.ZipFile(path)
        for n in z.namelist():
            if n.lower().endswith((".xhtml", ".html", ".htm")):
                c.update(TOK.findall(BeautifulSoup(z.read(n), "lxml").get_text(" ").lower()))
    except Exception:
        pass
    return c


def build(epub_paths, out_path, workers=2, log=print):
    paths = sorted(epub_paths)
    if len(paths) > MAX_EPUBS:
        step = len(paths) / MAX_EPUBS
        paths = [paths[int(i * step)] for i in range(MAX_EPUBS)]
    if not paths:
        return 0
    log(f"building reference vocabulary from {len(paths)} EPUBs")
    cnt = collections.Counter()
    with Pool(max(1, workers)) as pool:
        for c in pool.imap_unordered(epub_words, paths):
            cnt.update(c)
    words = sorted(w for w, k in cnt.items() if k >= 3)
    tmp = out_path + ".part"
    with open(tmp, "w", encoding="utf-8") as fh:
        fh.write("\n".join(words))
    os.replace(tmp, out_path)
    log(f"vocabulary: {len(words)} words")
    return len(words)
