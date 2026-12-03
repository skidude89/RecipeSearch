"""Optional title repair for ingredient lists whose recipe title was lost in extraction.

Enabled only when OLLAMA_URL is set.  The model must pick the title verbatim from the text printed just before
the ingredient list (it may not invent one); anything it cannot find there is rejected.  Accepted titles become
extra recipes (src='llm').  Runs per book, right after that book is extracted.
"""
import collections, json, re, urllib.request
from typing import NamedTuple
from . import config, db, extract, quality

PROMPT = """You are repairing a cookbook index. Below is text from a book, in reading order, that appears just BEFORE an ingredient list, then the ingredient list, then the text after it.
The recipe's title was lost in extraction. Decide whether this is a real recipe, and if so which line (copy it exactly) is its title.

Rules:
- The title is a short dish/drink name, usually Title Case or ALL CAPS, sometimes followed by a subtitle line ("with ..."). Use only text that appears in BEFORE. Do not invent or rewrite.
- A title can be set over TWO OR MORE consecutive lines (a long title wraps: "Fillet of Beef, Braised Morels, Smoked Bone Marrow" then "& Red Wine Sauce"). Lines are listed in reading order, so when the lines right before the yield or ingredients read as one dish name, return all of them joined with a single space, each copied exactly. Do not stop at the last line, and do not add a line that belongs to a different recipe or is only a headnote.
- Headnote sentences, serving info ("Serves 4"), section labels ("For the sauce", "You will need"), page numbers and method steps are NOT titles.
- If this list is not a standalone recipe (a pantry list, equipment, index, part of the previous recipe), or no line in BEFORE is the title, answer null.

Reply with JSON only: {{"title": "<exact line or null>"}}

BEFORE:
{before}

INGREDIENTS:
{ing}

AFTER:
{after}
"""


CHECK_PROMPT = """You are repairing a cookbook index. The extractor picked CURRENT as the title of a recipe, but it looks wrong: it may be a headnote sentence, a title merged with the start of the method, a title cut off, or a title with a yield or page number stuck on.
Below are the lines BEFORE it, then CURRENT, then the lines that follow it, then the start of the ingredients.

Rules:
- Reply with the recipe's real title, copied EXACTLY from BEFORE and/or CURRENT (for example CURRENT with the text that follows the title cut off, or the last BEFORE line(s) plus the title part of CURRENT). Drop any yield ("SERVES 4", "Makes 10") and anything after a "|". Do not invent, translate or rewrite.
- A title can be set over TWO OR MORE consecutive lines (a long title wraps: "Fillet of Beef, Braised Morels, Smoked Bone Marrow" then "& Red Wine Sauce"). Lines are listed in reading order, so when the lines right before the yield or ingredients read as one dish name, return all of them joined with a single space, each copied exactly. Do not stop at the last line, and do not add a line that belongs to a different recipe or is only a headnote.
- A title is a short dish/drink name, usually Title Case or ALL CAPS, sometimes with a subtitle line ("with ..."). Headnote sentences, serving info, section labels and method steps are NOT titles.
- If CURRENT is already the correct title, reply with it unchanged. If you cannot find the real title, reply null.

Reply with JSON only: {{"title": "<exact text or null>"}}

BEFORE:
{before}

CURRENT:
{cur}

AFTER CURRENT:
{between}

INGREDIENTS:
{ing}
"""


class Result(NamedTuple):
    added: int = 0       # recipes created from untitled ingredient lists
    fixed: int = 0       # existing titles corrected
    checked: int = 0     # suspicious titles examined


class Unavailable(Exception):
    pass


def enabled():
    return bool(config.OLLAMA_URL)


def ask(prompt):
    body = json.dumps({"model": config.OLLAMA_MODEL, "prompt": prompt, "stream": False, "think": False, "format": "json",
                       "options": {"temperature": 0, "num_predict": 80, "num_ctx": 3072}}).encode()
    req = urllib.request.Request(config.OLLAMA_URL + "/api/generate", body, {"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=300) as r:
            return json.loads(r.read())["response"]
    except OSError as e:                     # connection refused, DNS, timeout: the server is not there
        raise Unavailable(str(e))


def norm(s):
    return re.sub(r"[^a-z0-9]+", "", s.lower())


def in_context(t, lines, span=4):
    """True when t is a verbatim piece of the text: inside one line, or across up to `span` consecutive lines
    (a title wrapped over several heading lines)."""
    want = norm(t)
    for i in range(len(lines)):
        for j in range(i, min(len(lines), i + span)):
            if want in norm(" ".join(lines[i:j + 1])):
                return True
    return False


def plausible(t):
    b = extract.Block("h", t, None)
    letters = sum(c.isalpha() for c in t)
    return (extract.looks_like_title(b) and letters >= 0.7 * len(t)
            and not re.match(r"(total|prep|cook|yield|serves|makes|note|tip|variation)", t, re.I)
            and not re.search(r"\s\d{1,3}[A-Za-z]?$", t))


def repair(o):
    before = json.loads(o["before_json"])[-12:]
    ing = json.loads(o["ingredients_json"])[:8]
    after = json.loads(o["after_json"])[:2]
    if not before:
        return None, "no-context"
    if not any(plausible(b) for b in before):
        return None, "no-candidate"
    p = PROMPT.format(before="\n".join(f"- {x}" for x in before), ing="\n".join(f"- {x}" for x in ing),
                      after="\n".join(f"- {x}" for x in after))
    try:
        t = json.loads(ask(p)).get("title")
    except Unavailable:
        raise
    except Exception as e:
        return None, f"err:{type(e).__name__}"
    if not t or not isinstance(t, str) or t.strip().lower() == "null":
        return None, "null"
    t = t.strip()
    t = t.split(" | ")[0].strip()
    if len(norm(t)) < 3 or not in_context(t, before):
        return None, "not-in-context"
    if not plausible(t):
        return None, "implausible"
    return t, "ok"


def check(o):
    """Ask the model about one suspicious title. Returns (new_title or None, status)."""
    ctx = json.loads(o["context_json"])
    before = ctx.get("before", [])[-10:]
    cur = o["raw"] or o["title0"]
    ing = json.loads(o["ing_json"] or "[]")[:5]
    lines = lambda xs, none: "\n".join(f"- {x}" for x in xs) or none
    p = CHECK_PROMPT.format(before=lines(before, "(nothing)"), cur=cur,
                            between=lines(ctx.get("between", []), "(nothing)"), ing=lines(ing, "(none)"))
    try:
        t = json.loads(ask(p)).get("title")
    except Unavailable:
        raise
    except Exception as e:
        return None, f"err:{type(e).__name__}"
    if not t or not isinstance(t, str) or t.strip().lower() == "null":
        return None, "null"
    t = extract.clean_title(t.strip())
    if len(norm(t)) < 3:
        return None, "null"
    if not in_context(t, before + [cur.split(" | ")[0]]):
        return None, "not-in-context"
    if norm(t) == norm(o["title0"]):
        return None, "keep"
    if extract.suspect_title(t, loose=True) or not plausible(t):
        return None, "implausible"
    return t, "ok"


def repair_book(book_id, log=print, redo=False):
    """Run the title pass for one book and add accepted titles as recipes. Returns the number added, or None when
    Ollama is unreachable. redo=True forgets earlier answers and replaces the previously added llm recipes
    (they are only removed once the new pass has actually run)."""
    extract.STRICT[0] = False
    extract.VOCAB_PATH[0] = config.vocab_path()
    if redo:
        with db.write_lock():
            w = db.writer()
            w.execute("delete from llm_res where orphan_id in (select id from orphans where book_id=?)", (book_id,))
            w.execute("update title_checks set new_title=null, status=null where book_id=?", (book_id,))
            w.commit()
    c = db.reader()
    todo = c.execute("select * from orphans where book_id=? and id not in (select orphan_id from llm_res)",
                     (book_id,)).fetchall()
    for o in todo:
        try:
            title, status = repair(o)
        except Unavailable as e:
            log(f"title repair skipped, Ollama unreachable at {config.OLLAMA_URL}: {e}")
            return None
        with db.write_lock():
            w = db.writer()
            w.execute("insert or replace into llm_res values(?,?,?)", (o["id"], title, status))
            w.commit()
    checks = c.execute("select t.*, r.ingredients_json as ing_json from title_checks t join recipes r on r.id=t.recipe_id "
                       "where t.book_id=? and t.status is null", (book_id,)).fetchall()
    for o in checks:
        try:
            title, status = check(o)
        except Unavailable as e:
            log(f"title check skipped, Ollama unreachable at {config.OLLAMA_URL}: {e}")
            return None
        with db.write_lock():
            w = db.writer()
            w.execute("update title_checks set new_title=?, status=? where recipe_id=?", (title, status, o["recipe_id"]))
            w.commit()
    added = apply_book(book_id, replace=redo)
    total = c.execute("select count(*) from title_checks where book_id=?", (book_id,)).fetchone()[0]
    return Result(added, apply_checks(book_id), total)


def apply_checks(book_id):
    """Write the accepted title for every checked recipe (the original again when the model kept or rejected).
    Returns how many titles now differ from what the extractor chose."""
    fixed = 0
    with db.write_lock():
        c = db.writer()
        rows = c.execute("select t.recipe_id, t.title0, t.new_title, t.status, r.title as cur, r.ingredients_text as ing "
                         "from title_checks t join recipes r on r.id=t.recipe_id where t.book_id=? and t.status is not null",
                         (book_id,)).fetchall()
        for o in rows:
            want = o["new_title"] if o["status"] == "ok" and o["new_title"] else o["title0"]
            if want != o["cur"]:
                c.execute("insert into recipes_fts(recipes_fts,rowid,title,ingredients) values('delete',?,?,?)",
                          (o["recipe_id"], o["cur"], o["ing"]))
                c.execute("update recipes set title=? where id=?", (want, o["recipe_id"]))
                c.execute("insert into recipes_fts(rowid,title,ingredients) values(?,?,?)", (o["recipe_id"], want, o["ing"]))
            fixed += want != o["title0"]
        c.commit()
    return fixed


def apply_book(book_id, replace=False):
    vocab = extract.vocab()
    with db.write_lock():
        c = db.writer()
        if replace:
            for row in c.execute("select id,title,ingredients_text from recipes where book_id=? and src='llm'",
                                 (book_id,)).fetchall():
                c.execute("insert into recipes_fts(recipes_fts,rowid,title,ingredients) values('delete',?,?,?)",
                          (row["id"], row["title"], row["ingredients_text"]))
            c.execute("delete from recipes where book_id=? and src='llm'", (book_id,))
        rows = c.execute("select o.*, r.title as t from orphans o join llm_res r on r.orphan_id=o.id "
                         "where o.book_id=? and r.status='ok'", (book_id,)).fetchall()
        local = collections.Counter()
        for t, ing, head in c.execute("select title, ingredients_text, headnote from recipes where book_id=?", (book_id,)):
            local.update(set(quality.TOK.findall((t + " " + ing + " " + (head or "")).lower())))
        n = 0
        for o in rows:
            ing = json.loads(o["ingredients_json"])
            method = "\n".join(json.loads(o["after_json"]))
            title = extract.clean_title(o["t"])
            if (c.execute("select 1 from recipes where book_id=? and lower(title)=lower(?) and page is ?",
                          (book_id, title, o["page"])).fetchone()
                    or len(method) < 20 or len(ing) < 3 or not title or len(title.split()) < 2
                    or re.search(r"\d+\s*[-–]\s*\d+$|\s\d{1,3}$", title) or ("/" in title and len(title.split()) < 3)):
                continue
            if vocab and quality.title_score(title, vocab, local) < 0.5:
                continue
            db.insert_recipe(c, book_id, {"title": title, "page": o["page"], "ingredients": ing, "method": method}, src="llm")
            n += 1
        c.execute("update books set n_recipes=(select count(*) from recipes r where r.book_id=books.id) where id=?", (book_id,))
        c.commit()
    return n
