"""Publisher-agnostic recipe extractor for EPUB and text-layer PDF.

Pipeline: book -> linear list of Blocks (kind h|p, text, page) -> detect
ingredient runs -> attach nearest title before and method after -> Recipe dicts.
No LLM involved; purely heuristic so it can run over the whole library.
"""
import re, sys, json, zipfile, sqlite3, warnings, posixpath
from dataclasses import dataclass
from bs4 import BeautifulSoup, XMLParsedAsHTMLWarning

warnings.filterwarnings("ignore", category=XMLParsedAsHTMLWarning)

FRAC = "¼½¾⅓⅔⅛⅜⅝⅞"
UNITS = (r"g|kg|mg|ml|l|dl|cl|oz|lb|lbs|cups?|c|tbsp|tsp|tablespoons?|teaspoons?|T|t|"
         r"cloves?|sticks?|pinch(?:es)?|dash(?:es)?|cans?|bunch(?:es)?|sprigs?|slices?|"
         r"pieces?|heads?|stalks?|quarts?|pints?|gallons?|inch|in|cm|mm|large|medium|small|"
         r"whole|handfuls?|sheets?|packages?|jars?|pounds?|ounces?|grams?|liters?|litres?")
ING_RE = re.compile(rf"^\W{{0,3}}(?:\d+[\d\s/.\-–{FRAC}]*|[{FRAC}][\d\s/.\-–{FRAC}]*)\s*"
                    rf"(?:\(?[\d.,/ ]*\s*)?(?:{UNITS})?\b", re.I)
STEP_RE = re.compile(r"^\s*\d+\s*[.)]\s")             # "1. Mix..."  -> method step
YIELD_RE = re.compile(r"^\W*(enough for|serves|makes|yield|yields|serving|servings|takes|prep(?:aration)? time|"
                      r"cook(?:ing)? time|total time|active time|time:|makes about|serves about)\b"
                      r"|\b\d+\s*(servings|portions)\b", re.I)
EQUIP_RE = re.compile(r"\b(equipment|tools?|pantry|glossary|resources|index|conversions?|"
                      r"shopping|acknowledg\w+|contents|sources)\b", re.I)
VAGUE_ING_RE = re.compile(r"^\W*((a|an|one|two|three|few|some)\s+)?(large |small |good |generous )?"
                          r"(pinch|handful|dash|splash|knob|bunch|sprig|drizzle|glug)\b|"
                          r"^\W*(a|an|one|two|three|few|some)\s+(large |small |good |generous )?(clove|can|bit)\b", re.I)
SECTION_RE = re.compile(r"^(to|for|when|while|once|after|before|if|you|serve|assemble|make|prepare|cook|bake|"
                        r"preheat|notes?|tips?|garnish|finish|plating|presentation)\b(?!-)", re.I)
SENTENCE_RE = re.compile(r"\b(is|are|was|were|you|your|you'll|can|will|it|that|this|adds?|we|my|i|"
                         r"if|should|would|may|then|they|their|there)\b", re.I)
COMPONENT_RE = re.compile(r"^(broth|bowls?|filling|dressing(?:\s+option\s+\d.*)?|sauces?|toppings?|garnish(?:es)?|"
                          r"batter|slaw|assembly|assembling|to serve|to assemble|marinade|glaze|syrup|dough|"
                          r"crust|frosting|icing|base|seasoning|pickles?|beef|chicken|tofu|noodles?|vegetables?|"
                          r"rice|sides?|for serving|for the .*)\W*$", re.I)
TRAIL_ING_RE = re.compile(r"^[A-Za-z][^.;:!?]{2,55}\s(?:a |an )?\d+(?:[.,/]\d+)?\s?"
                          r"(?:g|kg|ml|l|cl|dl|oz|lb|tbsp|tsp|tablespoons?|teaspoons?|cloves?|sprigs?|"
                          r"pieces?|slices?|bunch(?:es)?|cm|sticks?|cans?|handfuls?)?(?:\s(?:piece|slice))?$", re.I)
NOT_ING_RE = re.compile(r"^(page|step|chapter|serves|makes|enough|preheat|oven|cook|bake|heat|mix|add|"
                        r"stir|serve|top|bring|boil|simmer|fry|roast|grill)\b", re.I)
SUBTITLE_RE = re.compile(r"^(with|and|in|on|for|over|&|plus|stuffed|served)\b", re.I)
MATTER_RE = re.compile(r"^(copyright|appendix|recipes?|contents|table of contents|index|introduction|"
                       r"acknowledg\w+|bibliography|about the authors?|glossary|foreword|preface|"
                       r"resources|sources|conversion\w*|metric\w*|dedication|title page|"
                       r"also by .*|credits|notes?|(?:first|second|third|fourth|fifth|sixth) course|part(?: \w+)?|chapter(?: \w+)?|cookbook|the importance.*)\W*$", re.I)
INDEX_LINE_RE = re.compile(r",\s*\d+(?:\s*[–-]\s*\d+)?(?:\s*,\s*\d+(?:\s*[–-]\s*\d+)?)*\s*$")
ABOUT_RE = re.compile(r"^(about|approximately|approx\.?|scant|generous|heaping|heaped|rounded)\s+(?=[\d¼½¾⅓⅔⅛])", re.I)
SKIP_TITLE_RE = re.compile(r"^(you will need|you.ll need|to finish|to serve|to garnish|to assemble|to decorate|to plate|to make|to cook|to prepare|to roast|to poach|scaling|quantity|ingredient|example rec\w*|adapted from.*|inspired by.*|ingredients?|procedure|weight|amount|quantity|volume|total|method|directions?|instructions?|preparation|"
                           r"for the .*|notes?|tips?|variations?|equipment)\W*$", re.I)


@dataclass
class Block:
    kind: str   # 'h' heading, 'p' paragraph/line
    text: str
    page: object = None


def norm(s):
    s = s.replace("\xa0", " ").replace(" ", " ").replace(" ", " ")
    return re.sub(r"[ \t]+", " ", s).strip()


# ---------- EPUB ----------
def epub_blocks(path):
    z = zipfile.ZipFile(path)
    opf = [n for n in z.namelist() if n.lower().endswith(".opf")][0]
    base = posixpath.dirname(opf)
    o = BeautifulSoup(z.read(opf), "lxml-xml")
    manifest = {i["id"]: i["href"] for i in o.find_all("item")}
    order = [posixpath.normpath(posixpath.join(base, manifest[r["idref"]]))
             for r in o.find_all("itemref") if r["idref"] in manifest]
    blocks, page = [], None
    for name in order:
        if not name.lower().endswith((".xhtml", ".html", ".htm")):
            continue
        try:
            s = BeautifulSoup(z.read(name), "lxml")
        except KeyError:
            continue
        body = s.body or s
        for el in body.find_all(["h1", "h2", "h3", "h4", "h5", "h6", "p", "li", "div", "span"]):
            if el.name == "span":
                if "pagebreak" in (el.get("epub:type") or "") or el.get("role") == "doc-pagebreak":
                    page = el.get("title") or page
                continue
            if el.name in ("div", "li") and el.find(["p", "li", "div", "h1", "h2", "h3", "h4", "h5", "h6"]):
                continue  # container; children are handled individually
            for sp in el.find_all("span"):
                if "pagebreak" in (sp.get("epub:type") or "") or sp.get("role") == "doc-pagebreak":
                    page = sp.get("title") or page
            sps = el.find_all("span", recursive=False)
            wordy = len(sps) >= 8 and sum(len(sp.get_text().split()) <= 1 for sp in sps) > 0.8 * len(sps)   # word-per-span markup: <br> is just a line wrap
            for br in el.find_all("br"):
                br.replace_with("\u0001" if wordy else "\n")
            txt = el.get_text("")
            if not txt.strip() and el.name[0] == "h":      # title set as an image: use its alt text
                im = el.find("img", alt=True)
                txt = im["alt"] if im and len(im["alt"].strip()) > 2 else ""
            if wordy:
                txt = re.sub(r"\s+", " ", el.get_text(" ")).replace("( ", "(").replace(" )", ")")
                txt = re.sub(r"\s+([,.;:!?])", r"\1", txt).replace("\u0001", "\n")   # keep visual lines
            for piece in txt.split("\n"):
                piece = norm(piece)
                if not piece:
                    continue
                cls = " ".join(el.get("class") or []).lower()
                is_h = el.name[0] == "h" and el.name[1:].isdigit() or \
                    bool(re.search(r"(^|[_\- ])(h\d|head|title|recipe_?name|rt|ct|cst|hd|sidebar\d?_hd)([_\- ]|$)", cls))
                blocks.append(Block("h" if is_h else "p", piece, page))
    return blocks


# ---------- PDF ----------
def _page_lines(page, textpage=None):
    """Lines of one page in reading order, handling 1- and 2-column layouts."""
    d = page.get_text("dict", textpage=textpage) if textpage else page.get_text("dict")
    W = page.rect.width
    mid = W / 2
    blks = []
    for b in d["blocks"]:
        if b.get("type") != 0 or not b.get("lines"):
            continue
        x0, y0, x1, y1 = b["bbox"]
        lines = []
        for ln in b["lines"]:
            txt = norm("".join(sp["text"] for sp in ln["spans"]))
            if not txt:
                continue
            size = max(sp["size"] for sp in ln["spans"])
            bold = any("bold" in sp["font"].lower() or sp["flags"] & 16 for sp in ln["spans"])
            lines.append((txt, size, bold))
        if lines:
            blks.append((x0, y0, x1, y1, lines))
    left = [b for b in blks if b[2] <= mid + 0.02 * W]
    right = [b for b in blks if b[0] >= mid - 0.02 * W and b not in left]
    two_col = len(left) >= 3 and len(right) >= 3
    if not two_col:
        blks.sort(key=lambda b: (round(b[1] / 4), b[0]))
        return [ln for b in blks for ln in b[4]]
    # two columns: full-width blocks split the page into bands; within a band emit left then right
    full = sorted([b for b in blks if b not in left and b not in right], key=lambda b: b[1])
    out, band_top = [], -1.0
    bands = [(f[1], f) for f in full] + [(1e9, None)]
    for ybound, f in bands:
        for col in (left, right):
            for b in sorted([c for c in col if band_top <= c[1] < ybound], key=lambda c: c[1]):
                out.extend(b[4])
        if f:
            out.extend(f[4])
        band_top = ybound
    return out


def pdf_blocks(path, max_pages=None, ocr_pages=None):
    """ocr_pages: optional list (one per page) of (text, size, bold) lines from OCR, used instead of the PDF's own text."""
    import pymupdf
    pages, sizes = [], []
    use_cache = ocr_pages is not None
    if use_cache:
        for pno, lines in enumerate(ocr_pages):
            lines = [tuple(x) for x in lines]
            sizes += [ln[1] for ln in lines]
            pages.append((pno + 1, lines))
    else:
        doc = pymupdf.open(path)
        for pno in range(len(doc) if not max_pages else min(max_pages, len(doc))):
            lines = _page_lines(doc[pno])
            sizes += [ln[1] for ln in lines]
            pages.append((pno + 1, lines))
    if not sizes:
        return []
    body = sorted(sizes)[len(sizes) // 2]
    STRICT[0] = use_cache
    ratio = 1.45 if use_cache else 1.25      # OCR line heights are noisier than real font sizes
    blocks = []
    for pno, lines in pages:
        for txt, size, bold in lines:
            letters = sum(c.isalpha() for c in txt)
            is_h = (size >= body * ratio or (bold and len(txt) < 60 and size >= body * 1.05))                 and len(txt) < 90 and not txt.isdigit() and letters >= 3 and letters >= 0.6 * len(txt)
            blocks.append(Block("h" if is_h else "p", txt, pno))
    return blocks


# ---------- recipe detection ----------
def is_ing(t):
    if len(t) > 220 or STEP_RE.match(t) or YIELD_RE.search(t) \
            or (len(t) > 50 and t.endswith(".") and re.match(r"\d{1,2}\s+(?:Preheat|Pour|Combine|Add|Place|Stir|Mix|Heat|Transfer|Fill|Whisk|Bring|Cook|Remove|"
                                                         r"Immediately|Sift|Turn|Brush|Scrape|Blend|Put|Bake|Serve|Let|Make|Using|Set|Drain|"
                                                         r"Fold|Divide|Season|Toss|Spread|Roll|Cover|Reduce|Meanwhile|Take|Pulse|Combine)\s", t)):   # "3 Pour the milk ... ."
        return False
    if VAGUE_ING_RE.match(t):
        return True
    t = ABOUT_RE.sub("", t)
    m = ING_RE.match(t)
    if m and m.group(0).strip():
        return True
    # "butter 30g", "garlic 1 clove", "ginger a 15g piece": quantity trails the name
    return bool(len(t) < 70 and TRAIL_ING_RE.match(t) and not NOT_ING_RE.match(t))


def looks_like_title(b):
    t = b.text.split(" | ")[0].strip()            # "SALSA ROJA | Makes 250g"
    if len(t) > 90 or len(t) < 3 or is_ing(t) or SKIP_TITLE_RE.match(t) or YIELD_RE.search(t):
        return False
    if EQUIP_RE.search(t) and b.kind == "h":
        return False
    if MATTER_RE.match(t) or t.endswith(":") or t[0] in "()[]{}•-":
        return False
    if re.match(r"^[\d@®©•*]+\s*[A-Za-z]", t) and len(t.split()) > 3:   # "0 Bring juice to boil", "® Season"
        return False
    if SECTION_RE.match(t) and len(t.split()) <= 7:                      # "To finish & serve", "For the sauce"
        return False
    if STRICT[0]:
        ws = re.findall(r"[^\W\d_]{3,}", t.lower())
        v = vocab()
        if v and (not ws or sum(w in v for w in ws) / len(ws) < 0.7 or not has_real_word(t)):
            return False
    if re.search(r"[a-z]\. [A-Z]", t) and len(t) > 25:                   # two sentences, not a title
        return False
    if t[0].islower() and (STRICT[0] or (b.kind == "h" and CAPS_BOOK[0])):                   # fragment, unless this book titles in lowercase
        return False
    if CAPS_BOOK[0] and b.kind == "h" and not t.isupper() and (len(t.split()) > 6 or "�" in t or t[-1] in ".,"):              # sentence fragment in an ALL-CAPS-title book
        return False
    if t.endswith(("”", '"', "’")) and not t.startswith(("“", '"', "‘")) and len(t.split()) > 3:
        return False
    if SENTENCE_RE.search(t) and len(t.split()) > 3:                      # prose fragment picked up as a heading
        return False
    if t.count("(") != t.count(")") or sum(not (c.isalnum() or c in " '’-&,.:()") for c in t) > 0.2 * len(t):
        return False
    if b.kind != "h":
        if t.endswith((".", ",", ";", ")")) or not t[0].isalpha() or t[0].islower():
            return False
        words = [w for w in re.findall(r"[A-Za-z][A-Za-z'’-]*", t) if len(w) > 3]
        if t.isupper():
            return True
        if len(words) < 1 or sum(w[0].isupper() for w in words) / len(words) < 0.6:
            return False
        if len(t.split()) < 2:            # a lone capitalised word in body text is an ingredient, not a title
            return False
    return True


def clean_title(t):
    t = t.split(" | ")[0].rstrip(" |")
    if re.fullmatch(r"(?:\S ){3,}\S(?: (?:\S ){2,}\S)*", t.strip()):      # "S M O K E D  M U S S E L S"
        t = re.sub(r"(?<=\S) (?=\S)", "", re.sub(r"\s{2,}", "\u0000", t)).replace("\u0000", " ")
    t = re.sub(r"\s+(ADAPTED FROM|INSPIRED BY|ADAPTED|BASED ON).*$", "", t, flags=re.I)
    t = re.sub(r"^[\d@®©•*\W]+(?=[A-Za-z])", "", t) if re.match(r"^[@®©•*]", t) else t
    return norm(t).rstrip(" .,;:-")


ALLOW_LOWER = [False]
CAPS_BOOK = [False]
CAPS_STAT = [0, 0]
ORPHANS = [0]
ORPHAN_LOG = []
ORPHAN_REC = []           # untitled ingredient lists with surrounding text, for the LLM title pass
EPUB = [False]            # True while processing an EPUB (index pages there list "name 156")
STRICT = [False]          # True while processing OCR'd text: titles must contain a real word
_VOCAB = []
VOCAB_PATH = [None]       # set by the app: file of real words (one per line/space) used to reject OCR garbage


def vocab():
    if not _VOCAB:
        import os
        path = VOCAB_PATH[0]
        _VOCAB.append(set(open(path, encoding="utf-8").read().split()) if path and os.path.exists(path) else set())
    return _VOCAB[0]


def has_real_word(t):
    v = vocab()
    return not v or any(w in v for w in re.findall(r"[^\W\d_]{4,}", t.lower()))



def _plain_title(b, ing_flag):
    t = b.text
    return (not ing_flag and 3 <= len(t) < 90 and not t.endswith((".", ",", ";", ":", "!", "?")) and t[0].isalnum()
            and len(t.split()) <= 12 and not STEP_RE.match(t) and not YIELD_RE.search(t)
            and not SKIP_TITLE_RE.match(t) and not MATTER_RE.match(t) and not SECTION_RE.match(t))


def headnote_title(blocks, a, lo, ing):
    """Title set as a plain paragraph above a headnote and/or yield line:
         Title / [subtitle] / headnote paragraph / Serves 4 / [You will need] / ingredients"""
    t, hn, saw_yield = a - 1, None, False
    while t > lo:
        b = blocks[t]
        if YIELD_RE.search(b.text) and len(b.text) < 80:
            saw_yield = True
        elif len(b.text) >= 100 and not ing[t] and not STEP_RE.match(b.text):
            hn = t
            break
        elif ing[t] or b.kind == "h" or len(b.text) < 70:
            pass
        else:
            return None
        t -= 1
    if hn is None:
        if not saw_yield:
            return None
        while t > lo and (YIELD_RE.search(blocks[t].text) or ing[t] or blocks[t].text in ("•", "-")):
            t -= 1
        hn = t + 1
    t = hn - 1
    while t > lo and (YIELD_RE.search(blocks[t].text) or SECTION_RE.match(blocks[t].text)
                      or (len(blocks[t].text) >= 100 and not ing[t] and not STEP_RE.match(blocks[t].text))):
        t -= 1                                # more headnote paragraphs / yield lines above
    if t <= lo or not _plain_title(blocks[t], ing[t]):
        return None
    if t - 1 > lo and _plain_title(blocks[t - 1], ing[t - 1]) and blocks[t].text[0].islower() \
            and blocks[t - 1].kind == blocks[t].kind:
        return t - 1                      # subtitle ("stuffed with ...") sits under the real title
    return t


DANGLING = {"and", "or", "of", "with", "the", "a", "an", "in", "to", "for", "on", "at", "by", "from", "plus", "&"}


def suspect_title(t, loose=False):
    """Why a chosen title looks wrong, or None. Used to send a recipe's surroundings to the LLM title check.
    Deliberately about *shape* (merged with body text, cut off, yield or page number glued on), not about
    vocabulary or case, so books with unusual title styles are not flagged wholesale.
    loose=True is for judging an answer (a long title wrapped over several lines is fine there)."""
    w = t.split()
    if not w:
        return "empty"
    if len(w) > (14 if loose else 9) or len(t) > (110 if loose else 70):
        return "long"
    if w[-1].lower() in DANGLING:
        return "cut-off"
    if re.search(r"(serves|makes|yields?|servings?)\W*\d", t, re.I):
        return "yield-glued"
    if re.search(r"[,;:]$", t) or re.search(r"\s\d{1,4}(\s*[–—-]\s*\d{1,4})?$", t):
        return "trailing-junk"
    if re.search(r"[a-z][.!?] [A-Z]", t):
        return "sentence"
    if t[0].islower() and not ALLOW_LOWER[0]:
        return "lowercase"
    return None


def _title_continues(blocks, ti, ing):
    """True when blocks[ti] is the second line of a recipe title set over two heading lines:
         'Fillet of Beef, Braised Morels, Smoked Bone Marrow' / '& Red Wine Sauce | SERVES 6'
    The line above must be a plain title-ish heading on the same page, and either end like an unfinished phrase or
    be long enough to be a full-width first line while this line carries the yield."""
    cur = blocks[ti]
    if ti == 0:
        return False
    prev = blocks[ti - 1]
    if prev.kind != "h" or cur.kind != "h" or prev.page != cur.page or ing[ti - 1] or " | " in prev.text:
        return False
    if SKIP_TITLE_RE.match(prev.text) or SECTION_RE.match(prev.text) or YIELD_RE.search(prev.text) or not looks_like_title(prev):
        return False
    tail = cur.text.split(" | ", 1)[1] if " | " in cur.text else ""
    unfinished = bool(re.search(r"(,|&|(and|with|in|on|of|the|a|wild|fresh))$", prev.text.strip(), re.I))
    return unfinished or (len(prev.text) >= 38 and bool(YIELD_RE.search(tail)))


def _wrapped_yield(blocks, i):
    """True when blocks[i] is the tail of a heading that wrapped: the line above is 'Title | Makes 10' and this
    short lowercase line ('cornets') just finishes the yield."""
    b = blocks[i]
    if i == 0 or b.kind != "h" or not b.text[:1].islower() or len(b.text.split()) > 3:
        return False
    p = blocks[i - 1]
    if p.kind != "h" or p.page != b.page or " | " not in p.text:
        return False
    title, tail = p.text.split(" | ", 1)
    return bool(YIELD_RE.search(tail)) and len(tail) < 40 and looks_like_title(type(p)("h", title, p.page))


def find_recipes(blocks):
    n = len(blocks)
    heads = [b.text for b in blocks if b.kind == "h" and b.text[:1].isalpha()]
    # books that set recipe titles in lowercase (e.g. Grist) have a large share of lowercase headings
    low = sorted(len(h.split()) for h in heads if h[0].islower())
    ORPHANS[0] = 0
    ALLOW_LOWER[0] = len(heads) > 20 and len(low) / len(heads) > 0.3 and low[len(low) // 2] <= 5
    ing = [is_ing(b.text) and not (b.kind == "h" and re.fullmatch(r"\d{1,3}", b.text)) for b in blocks]   # "03" step headings
    runs, i = [], 0
    while i < n:
        if not ing[i]:
            i += 1
            continue
        j, last, gap = i, i, 0
        while j < n and gap <= 2:
            if ing[j]:
                last, gap = j, 0
            elif len(blocks[j].text) < 70 and blocks[j].kind != "h" or \
                    (blocks[j].kind == "h" and SKIP_TITLE_RE.match(blocks[j].text)):
                gap += 1
            else:
                break
            j += 1
        run = [blocks[x].text for x in range(i, last + 1) if ing[x]]
        is_index = sum(bool(INDEX_LINE_RE.search(x) or (EPUB[0] and re.search(r"[^\d\s]\s+\d{1,3}(?:\s*[–-]\s*\d{1,3})?(?:,\s*\d{1,3})*$", x)))
                       for x in run) > 0.4 * len(run)
        if len(run) >= 3 and not is_index:
            runs.append((i, last))
        i = last + 1
    # a book that sets titles in ALL CAPS: most ingredient lists have an ALL-CAPS heading a few lines above, and its
    # lowercase headings are pull-quotes / headnote fragments rather than titles
    near = sum(any(blocks[t].kind == "h" and blocks[t].text.isupper() and looks_like_title(blocks[t])
                   for t in range(a - 1, max(runs[k - 1][1] if k else -1, a - 12), -1)) for k, (a, z) in enumerate(runs))
    CAPS_STAT[:] = [near, len(runs)]
    CAPS_BOOK[0] = len(runs) >= 15 and near >= 0.2 * len(runs) and len(low) >= 0.5 * max(1, len(heads))
    recipes, wrapped = [], set()
    for k, (a, z) in enumerate(runs):
        prev_end = runs[k - 1][1] if k else -1
        title_i = None
        for t in range(a - 1, max(prev_end, a - 60), -1):   # wide window: method may precede ingredients
            if blocks[t].kind == "h" and looks_like_title(blocks[t]):
                title_i = t
                break
        if title_i is not None and CAPS_BOOK[0] and blocks[title_i].text[:1].islower():
            for t in range(a - 1, max(prev_end, a - 12), -1):      # ALL-CAPS title further up beats a lowercase fragment
                if blocks[t].kind == "h" and blocks[t].text.isupper() and looks_like_title(blocks[t]):
                    title_i = t
                    break
        if title_i is None:
            for t in range(a - 1, max(prev_end, a - 6), -1):
                if looks_like_title(blocks[t]):
                    title_i = t
                    break
        if title_i is None:
            for t in range(a - 1, max(prev_end, a - 6), -1):      # "w/spinach + pecans": variation of the previous recipe
                if recipes and blocks[t].kind == "p" and re.match(r"(w/|with )\S", blocks[t].text) and len(blocks[t].text) < 90:
                    title_i = t
                    break
        if title_i is None:
            title_i = headnote_title(blocks, a, max(prev_end, a - 30), ing)
            if title_i is not None and recipes and sum(len(blocks[x].text) for x in range(prev_end + 1, title_i)) < 40:
                title_i = None       # would cut the previous recipe's method short
        if title_i is not None and _wrapped_yield(blocks, title_i):
            wrapped.add(title_i - 1)          # "Title | Makes 10" / "cornets": the real title is the line above
            title_i -= 1
        strong = title_i is not None and blocks[title_i].kind == "h"
        # quantity tables (Modernist Cuisine): most "ingredient" lines are bare quantities like "800g" / "2%"
        texts = [blocks[x].text for x in range(a, z + 1) if ing[x]]
        table_like = sum(sum(c.isalpha() for c in x) < 3 or bool(re.fullmatch(r"[\d.,/%\s]*[a-zA-Z]{0,2}", x))
                         for x in texts) > 0.5 * len(texts)
        if table_like and not strong and recipes and a - prev_end < 40:
            t0, a0, _ = recipes[-1]            # same recipe: extend its ingredient span
            recipes[-1] = (t0, a0, z)
            continue
        if title_i is None and recipes and a - prev_end < 40 and any(
                SECTION_RE.match(blocks[x].text) or re.fullmatch(r"\d{1,2}", blocks[x].text) or COMPONENT_RE.match(blocks[x].text)
                for x in range(max(prev_end + 1, a - 4), a)):
            t0, a0, _ = recipes[-1]            # "03 / TO FINISH": another component of the previous recipe
            recipes[-1] = (t0, a0, z)
            continue
        if title_i is None:
            ORPHANS[0] += 1
            ORPHAN_LOG.append((a, blocks[max(0, a - 8):a + 3]))
            ORPHAN_REC.append({"page": blocks[a].page,
                               "before": [b.text[:160] for b in blocks[max(prev_end + 1, a - 14, 0):a]],
                               "ingredients": [blocks[x].text for x in range(a, z + 1) if ing[x]][:40],
                               "after": [b.text[:160] for b in blocks[z + 1:z + 4]]})
            continue
        recipes.append((title_i, a, z))
    out = []
    for k, (ti, a, z) in enumerate(recipes):
        limit = recipes[k + 1][0] if k + 1 < len(recipes) else min(n, z + 40)
        # join split titles: "Grilled Sardines" / "with Pickled Onions"
        title, lo = blocks[ti].text, ti
        if (SUBTITLE_RE.match(title) or _title_continues(blocks, ti, ing)) and ti > 0 and blocks[ti - 1].kind == "h"                 and looks_like_title(blocks[ti - 1]) and ing[ti - 1] is False:
            title, lo = blocks[ti - 1].text + " " + title, ti - 1
        hi = ti + 1
        wrap_yield = None
        if ti in wrapped and hi < a:
            wrap_yield = blocks[ti].text.split(" | ", 1)[1] + " " + blocks[hi].text
            hi += 1
        while hi < a and blocks[hi].kind == "h" and (SUBTITLE_RE.match(blocks[hi].text) or
                                                      blocks[hi - 1].text.endswith(("&", ",")))                 and len(blocks[hi].text) < 80:
            title += " " + blocks[hi].text
            hi += 1
        ctx_before = [b.text[:160] for b in blocks[max(0, lo - 10):lo]]
        method, m = [], z + 1
        while m < limit and len(method) < 60:
            if blocks[m].kind == "h" and not SKIP_TITLE_RE.match(blocks[m].text):
                break
            method.append(blocks[m].text)
            m += 1
        pre = [b.text for b in blocks[hi:a] if STEP_RE.match(b.text) or len(b.text) > 160]
        if len([b for b in blocks[hi:a] if STEP_RE.match(b.text)]) >= 2:
            pre = [b.text for b in blocks[hi:a] if not YIELD_RE.search(b.text) and len(b.text) < 400]
        else:
            pre = []
        mtext = "\n".join(pre + method)
        if len(mtext) < 20:       # ingredient-ish list with no instructions: equipment, pantry...
            continue
        head = [b.text for b in blocks[hi:a]]
        yld = wrap_yield or next((h for h in head if YIELD_RE.search(h) and len(h) < 80), None)
        rec = {
            "title": clean_title(title if not re.match(r"(w/|with )\S", title) or not out
                                 else out[-1]["title"].split(" w/")[0].split(" with ")[0] + " " + title),
            "page": blocks[ti].page,
            "yield": yld,
            "headnote": " ".join(h for h in head if h != yld)[:600],
            "ingredients": [b.text for b in blocks[a:z + 1] if len(b.text) < 220],
            "method": mtext,
        }
        why = suspect_title(rec["title"]) or suspect_title(blocks[ti].text.split(" | ")[0])
        if not why and lo == ti and ti > 0 and blocks[ti].kind == "h" and blocks[ti - 1].kind == "h"                 and blocks[ti - 1].page == blocks[ti].page and not ing[ti - 1] and len(blocks[ti - 1].text) >= 25                 and not SKIP_TITLE_RE.match(blocks[ti - 1].text):
            why = "two-lines"                 # a heading line sits right above the title: maybe half of it
        if why:
            rec["ctx"] = {"why": why, "raw": blocks[ti].text[:200], "before": ctx_before,
                          "between": [b.text[:160] for b in blocks[hi:a]][:4],
                          "after": [b.text[:160] for b in blocks[z + 1:z + 3]]}
        if COMPONENT_RE.match(rec["title"]):
            chained = out and out[-1].get("_z") is not None and 0 <= ti - out[-1]["_z"] <= 25                 and out[-1].get("_parent")
            if chained:                       # another component of the same multi-part recipe
                par = out[-1]
            else:
                pi = None
                for t in range(ti - 1, max(ti - 60, -1), -1):
                    if blocks[t].kind == "h" and looks_like_title(blocks[t])                             and not COMPONENT_RE.match(blocks[t].text) and len(blocks[t].text) >= 4                             and not YIELD_RE.search(blocks[t].text):
                        pi = t
                        break
                if pi is None:
                    out.append(rec)
                    continue
                par = {"title": norm(blocks[pi].text), "page": blocks[pi].page, "yield": yld,
                       "headnote": "", "ingredients": [], "method": "", "_parent": True, "_z": z}
                out.append(par)
            par["ingredients"] += [f"[{rec['title']}]"] + rec["ingredients"]
            sep = "\n" if par["method"] else ""
            par["method"] += sep + "[" + rec["title"] + "]" + "\n" + rec["method"]
            par["yield"] = par["yield"] or yld
            par["_z"] = z
            continue
        if len(re.findall(r"[^\W\d_]", rec["title"])) < 3:     # "C", "llii", "45"
            continue
        out.append(rec)
    for r in out:
        r.pop("_z", None)
        r.pop("_parent", None)
    return dedupe(out)


def dedupe(recs):
    seen, out = set(), []
    for r in recs:
        key = (r["title"].lower(), r["ingredients"][0].lower() if r["ingredients"] else "")
        if key in seen:
            continue
        seen.add(key)
        out.append(r)
    return out


def link_components(recs):
    """Mark which other recipes in the same book appear in each recipe's ingredient list."""
    titles = {r["title"].lower(): r["title"] for r in recs if len(r["title"]) >= 5}
    for r in recs:
        blob = " | ".join(r["ingredients"]).lower()
        r["components"] = sorted({orig for low, orig in titles.items()
                                  if low != r["title"].lower() and low in blob})
    return recs


def extract(path, ocr_pages=None):
    ext = path.lower().rsplit(".", 1)[-1]
    EPUB[0] = ext == "epub"
    STRICT[0] = False
    ORPHAN_REC.clear()
    ORPHAN_LOG.clear()
    blocks = epub_blocks(path) if ext == "epub" else pdf_blocks(path, ocr_pages=ocr_pages)
    return link_components(find_recipes(blocks)), len(blocks)
