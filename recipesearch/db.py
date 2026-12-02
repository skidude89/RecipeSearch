"""SQLite schema, migration of the original standalone recipes.db, and FTS helpers.

The schema is a superset of the original one (books / recipes / orphans / recipes_fts), so an existing
recipes.db is adopted in place: nothing is re-extracted.  Legacy books have library_id NULL until the
Calibre library they came from is added, at which point they are matched by Calibre id + title.
"""
import json, os, sqlite3, threading
from . import config

BASE_SCHEMA = """
create table if not exists libraries(
    id integer primary key, path text unique, kind text, added_at real,
    last_scan real, last_error text, enabled integer default 1);
create table if not exists books(
    id integer primary key, title, author, format, source, n_recipes, avg_ing, flag, secs);
create table if not exists recipes(
    id integer primary key, book_id, title, page, yield, headnote,
    ingredients_json, ingredients_text, method, components_json);
create table if not exists orphans(
    id integer primary key, book_id, page, before_json, ingredients_json, after_json);
create virtual table if not exists recipes_fts using fts5(
    title, ingredients, content='recipes', content_rowid='id',
    tokenize='porter unicode61 remove_diacritics 2');
"""   # only title + ingredients are searchable; headnote/method are stored for display, not indexed

BOOK_COLS = {          # added to books if missing
    "library_id": "integer", "key": "text", "rel_path": "text", "pdf_rel": "text", "sig": "text",
    "status": "text", "error": "text", "text_source": "text", "ingested_at": "real", "page_map": "text", "checks_v": "integer",
}
RECIPE_COLS = {"src": "text", "tq": "real", "pdf_page": "integer"}

_write_lock = threading.RLock()
_local = threading.local()


def _connect(path):
    c = sqlite3.connect(path, timeout=30, check_same_thread=False)
    c.row_factory = sqlite3.Row
    return c


def init():
    """Create/upgrade the database. Safe to call on every start; returns True if a legacy db was adopted."""
    os.makedirs(config.DATA_DIR, exist_ok=True)
    os.makedirs(config.ocr_dir(), exist_ok=True)
    os.makedirs(config.tmp_dir(), exist_ok=True)
    c = _connect(config.db_path())
    legacy = (c.execute("select 1 from sqlite_master where name='books'").fetchone() is not None
              and c.execute("select 1 from sqlite_master where name='libraries'").fetchone() is None)
    c.execute("pragma journal_mode=wal")
    fts = c.execute("select sql from sqlite_master where name='recipes_fts'").fetchone()
    stale_fts = fts is not None and "headnote" in fts[0]      # older index also covered the headnote
    if stale_fts:
        c.execute("drop table recipes_fts")
    c.executescript(BASE_SCHEMA)
    if stale_fts:
        c.execute("insert into recipes_fts(rowid,title,ingredients) select id,title,ingredients_text from recipes")
    for table, cols in (("books", BOOK_COLS), ("recipes", RECIPE_COLS)):
        have = {r[1] for r in c.execute(f"pragma table_info({table})")}
        for name, typ in cols.items():
            if name not in have:
                c.execute(f"alter table {table} add column {name} {typ}")
    # legacy rows: key = old Calibre id, so they can be matched when that Calibre library is added
    c.execute("update books set key=cast(id as text) where key is null and library_id is null")
    c.execute("create index if not exists idx_recipes_book on recipes(book_id)")
    c.execute("create index if not exists idx_orphans_book on orphans(book_id)")
    c.execute("create index if not exists idx_books_lib on books(library_id, key)")
    c.execute("create table if not exists llm_res(orphan_id integer primary key, title, status)")
    # recipes whose extracted title looks wrong (merged with text, cut off, ...) + surroundings for the LLM check
    c.execute("create table if not exists title_checks(recipe_id integer primary key, book_id, title0, why, raw,"
              " context_json, new_title, status)")
    c.execute("create index if not exists idx_checks_book on title_checks(book_id)")
    c.commit()
    c.close()
    return legacy


def reader():
    """A read connection private to the calling thread."""
    c = getattr(_local, "conn", None)
    if c is None:
        c = _local.conn = _connect(config.db_path())
        c.execute("pragma query_only=1")
    return c


def writer():
    """The shared write connection; always use inside `with write_lock():`."""
    c = getattr(writer, "conn", None)
    if c is None:
        c = writer.conn = _connect(config.db_path())
    return c


def write_lock():
    return _write_lock


# ---------- recipe rows (external-content FTS must be kept in sync by hand) ----------
def insert_recipe(c, book_id, r, src=None):
    ing_text = "\n".join(r["ingredients"])
    cur = c.execute(
        "insert into recipes(book_id,title,page,yield,headnote,ingredients_json,ingredients_text,method,components_json,src,pdf_page)"
        " values(?,?,?,?,?,?,?,?,?,?,?)",
        (book_id, r["title"], r.get("page"), r.get("yield"), r.get("headnote") or "",
         json.dumps(r["ingredients"], ensure_ascii=False), ing_text, r.get("method") or "",
         json.dumps(r.get("components", []), ensure_ascii=False), src, r.get("pdf_page")))
    c.execute("insert into recipes_fts(rowid,title,ingredients) values(?,?,?)",
              (cur.lastrowid, r["title"], ing_text))
    return cur.lastrowid


def delete_book_recipes(c, book_id):
    for row in c.execute("select id,title,ingredients_text from recipes where book_id=?", (book_id,)).fetchall():
        c.execute("insert into recipes_fts(recipes_fts,rowid,title,ingredients) values('delete',?,?,?)",
                  (row["id"], row["title"], row["ingredients_text"]))
    c.execute("delete from recipes where book_id=?", (book_id,))
    c.execute("delete from title_checks where book_id=?", (book_id,))
    c.execute("delete from llm_res where orphan_id in (select id from orphans where book_id=?)", (book_id,))
    c.execute("delete from orphans where book_id=?", (book_id,))


def delete_book(c, book_id):
    delete_book_recipes(c, book_id)
    c.execute("delete from books where id=?", (book_id,))
