"""Title-quality scoring. A word is 'real' if it appears in the titles/ingredients of >= MIN_BOOKS
different books -- garbled OCR and fragments rarely repeat across books."""
import re, sqlite3, collections

TOK = re.compile(r"[^\W\d_]{3,}", re.U)
MIN_BOOKS = 6


def build_vocab(db):
    seen = collections.defaultdict(set)
    for bid, title, ing in db.execute("select book_id, title, ingredients_text from recipes"):
        for w in TOK.findall((title + " " + ing).lower()):
            s = seen[w]
            if len(s) < MIN_BOOKS:
                s.add(bid)
    return {w for w, s in seen.items() if len(s) >= MIN_BOOKS}


def title_score(title, vocab, local=None):
    """local: word -> number of recipes in the same book that use it (title/ingredients/headnote)."""
    words = TOK.findall(title.lower())
    if not words:
        return 0.0
    local = local or {}
    ok = sum((w in vocab) or local.get(w, 0) >= 3 for w in words) / len(words)
    if len(title) < 4:
        ok = min(ok, 0.3)
    if len(title.split()) > 12:
        ok *= 0.5
    return round(ok, 2)


def score_db(path="recipes.db"):
    db = sqlite3.connect(path)
    cols = [r[1] for r in db.execute("pragma table_info(recipes)")]
    if "tq" not in cols:
        db.execute("alter table recipes add column tq real")
    vocab = build_vocab(db)
    by_book = collections.defaultdict(list)
    for i, bid, t, ing, head in db.execute("select id, book_id, title, ingredients_text, headnote from recipes"):
        by_book[bid].append((i, t, ing, head))
    upd = []
    for bid, rs in by_book.items():
        local = collections.Counter()
        for i, t, ing, head in rs:
            local.update(set(TOK.findall((t + " " + ing + " " + (head or "")).lower())))
        upd += [(title_score(t, vocab, local), i) for i, t, ing, head in rs]
    db.executemany("update recipes set tq=? where id=?", upd)
    db.commit()
    # per-book: mean title score; very low means a garbled text layer
    db.execute("create table if not exists book_quality(book_id integer primary key, tq real)")
    db.execute("delete from book_quality")
    db.execute("insert into book_quality select book_id, avg(tq) from recipes group by book_id")
    db.commit()
    return len(vocab)


if __name__ == "__main__":
    print("vocab size", score_db())
