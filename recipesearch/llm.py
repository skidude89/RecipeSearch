"""Optional title repair for ingredient lists whose recipe title was lost in extraction.

Enabled only when OLLAMA_URL is set.  The model must pick the title verbatim from the text printed just before
the ingredient list (it may not invent one); anything it cannot find there is rejected.  Accepted titles become
extra recipes (src='llm').  Runs per book, right after that book is extracted.
"""
import collections, json, re, urllib.request
from . import config, db, extract, quality

PROMPT = """You are repairing a cookbook index. Below is text from a book, in reading order, that appears just BEFORE an ingredient list, then the ingredient list, then the text after it.
The recipe's title was lost in extraction. Decide whether this is a real recipe, and if so which line (copy it exactly) is its title.

Rules:
- The title is a short dish/drink name, usually Title Case or ALL CAPS, sometimes followed by a subtitle line ("with ..."). Use only a line that appears in BEFORE. Do not invent or rewrite.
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
    if len(norm(t)) < 3 or not any(norm(t) in norm(b) for b in before):
        return None, "not-in-context"
    if not plausible(t):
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
    return apply_book(book_id, replace=redo)


def apply_book(book_id, replace=False):
    vocab = extract.vocab()
    with db.write_lock():
        c = db.writer()
        if replace:
            for row in c.execute("select id,title,ingredients_text,headnote from recipes where book_id=? and src='llm'",
                                 (book_id,)).fetchall():
                c.execute("insert into recipes_fts(recipes_fts,rowid,title,ingredients,headnote) values('delete',?,?,?,?)",
                          (row["id"], row["title"], row["ingredients_text"], row["headnote"] or ""))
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
