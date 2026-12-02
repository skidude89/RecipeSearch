import json, os, sqlite3, sys, time, zipfile

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from recipesearch import config, db, library, server, worker
from recipesearch.engine import Engine


def _reset_connections():
    db._local.__dict__.clear()
    if hasattr(db.writer, "conn"):
        db.writer.conn.close()
        del db.writer.conn


@pytest.fixture
def env(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setattr(config, "BOOKS_DIR", str(tmp_path / "books"))
    monkeypatch.setattr(config, "SETTLE_SECONDS", 0)
    (tmp_path / "books").mkdir()
    _reset_connections()
    yield tmp_path
    _reset_connections()


def make_calibre(root, books):
    """books: [(id, title, author, {fmt: size})] -> a minimal Calibre library on disk."""
    os.makedirs(root, exist_ok=True)
    m = sqlite3.connect(os.path.join(root, "metadata.db"))
    m.executescript("create table books(id integer primary key, title, author_sort, path);"
                    "create table data(id integer primary key, book, format, name);")
    for bid, title, author, fmts in books:
        path = f"{author}/{title} ({bid})"
        os.makedirs(os.path.join(root, path), exist_ok=True)
        m.execute("insert into books values(?,?,?,?)", (bid, title, author, path))
        for fmt, size in fmts.items():
            m.execute("insert into data(book,format,name) values(?,?,?)", (bid, fmt, title))
            with open(os.path.join(root, path, f"{title}.{fmt.lower()}"), "wb") as fh:
                fh.write(b"x" * size)
    m.commit()
    m.close()


def books(status=None):
    return {r["key"]: r for r in db.reader().execute("select * from books")}


# ---------- library discovery ----------
def test_folder_scan_pairs_formats_and_skips_junk(tmp_path):
    for rel in ["Soups/Broth.epub", "Soups/Broth.pdf", "Soups/Stew_Book.pdf", ".hidden/x.pdf", "@eaDir/y.pdf", "notes.txt"]:
        p = tmp_path / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(b"abc")
    refs = {r.key: r for r in library.scan_folder(str(tmp_path))}
    assert set(refs) == {"Soups/Broth", "Soups/Stew_Book"}
    assert refs["Soups/Broth"].fmt == "epub" and refs["Soups/Broth"].pdf_rel == "Soups/Broth.pdf"
    assert refs["Soups/Stew_Book"].fmt == "pdf" and refs["Soups/Stew_Book"].title == "Stew Book"


# ---------- database migration ----------
def test_legacy_db_is_adopted_in_place(env):
    os.makedirs(config.DATA_DIR)
    c = sqlite3.connect(config.db_path())
    c.executescript("""
    create table books(id integer primary key, title, author, format, source, n_recipes, avg_ing, flag, secs);
    create table recipes(id integer primary key, book_id, title, page, yield, headnote, ingredients_json, ingredients_text, method, components_json);
    create table orphans(id integer primary key, book_id, page, before_json, ingredients_json, after_json);
    create virtual table recipes_fts using fts5(title, ingredients, headnote, content='recipes', content_rowid='id');
    insert into books values(7,'Soup','Cook, Ann','epub','Cookbooks/Cook/Soup (7)/Soup.epub',1,3,'',1);
    insert into recipes values(1,7,'Leek Soup',5,null,'','["3 leeks"]','3 leeks','', '[]');
    insert into recipes_fts(rowid,title,ingredients,headnote) values(1,'Leek Soup','3 leeks','');
    """)
    c.commit()
    c.close()
    assert db.init() is True
    assert db.init() is False                      # second start: already migrated
    b = db.reader().execute("select * from books where id=7").fetchone()
    assert b["key"] == "7" and b["library_id"] is None
    assert server.search({"q": ["leek"]})["total"] == 1      # legacy recipes still searchable


# ---------- scanning ----------
def test_scan_adopts_legacy_queues_new_and_flags_missing(env):
    lib = str(env / "books" / "cal")
    make_calibre(lib, [(7, "Soup", "Cook", {"EPUB": 10, "PDF": 20}), (8, "Stew", "Cook", {"PDF": 30})])
    db.init()
    with db.write_lock():
        c = db.writer()
        c.execute("insert into books(id,title,author,format,source,n_recipes,key) values(7,'Soup','Cook','epub',"
                  "'Cookbooks/Cook/Soup (7)/Soup.epub',12,'7')")
        c.commit()
    eng = Engine()
    eng.add_library(lib)
    eng.scan_library(db.reader().execute("select * from libraries").fetchone())
    b = books()
    assert b["7"]["status"] == "ok" and b["7"]["n_recipes"] == 12 and b["7"]["library_id"] and b["7"]["pdf_rel"]   # adopted, not re-queued
    assert b["8"]["status"] == "queued" and b["8"]["format"] == "pdf"                                              # new

    os.remove(os.path.join(lib, "Cook", "Stew (8)", "Stew.pdf"))              # file vanishes
    eng.scan_library(db.reader().execute("select * from libraries").fetchone())
    assert books()["8"]["status"] == "missing"

    with open(os.path.join(lib, "Cook", "Soup (7)", "Soup.epub"), "wb") as fh:   # file replaced with a different one
        fh.write(b"y" * 99)
    eng.scan_library(db.reader().execute("select * from libraries").fetchone())
    assert books()["7"]["status"] == "queued"


def test_empty_listing_never_removes_books(env):
    lib = str(env / "books" / "cal")
    make_calibre(lib, [(1, "Soup", "Cook", {"EPUB": 10})])
    db.init()
    eng = Engine()
    eng.add_library(lib)
    row = db.reader().execute("select * from libraries").fetchone()
    eng.scan_library(row)
    with db.write_lock():
        db.writer().execute("update books set status='ok'")
        db.writer().commit()
    os.remove(os.path.join(lib, "Cook", "Soup (1)", "Soup.epub"))               # e.g. share unmounted: nothing listed
    eng.scan_library(row)
    assert books()["1"]["status"] == "ok"
    assert "empty" in db.reader().execute("select last_error from libraries").fetchone()[0]


def test_add_library_rules(env):
    db.init()
    eng = Engine()
    (env / "books" / "a").mkdir()
    eng.add_library(str(env / "books" / "a"))
    with pytest.raises(ValueError):
        eng.add_library(str(env))                                              # outside BOOKS_DIR
    with pytest.raises(ValueError):
        eng.add_library(str(env / "books"))                                    # overlaps an existing library


# ---------- extraction + search ----------
def make_epub(path):
    html = ("<html><body><h2>Lemon Drizzle Cake</h2><p>Serves 8</p>"
            "<p>200g self-raising flour</p><p>200g caster sugar</p><p>3 large eggs</p><p>1 lemon, zested</p>"
            "<p>100ml whole milk</p><p>Preheat the oven to 180C. Mix everything together and bake for 40 minutes "
            "until golden, then pour over the syrup.</p></body></html>")
    opf = ('<?xml version="1.0"?><package xmlns="http://www.idpf.org/2007/opf" version="3.0"><manifest>'
           '<item id="c1" href="c1.xhtml" media-type="application/xhtml+xml"/></manifest><spine><itemref idref="c1"/></spine></package>')
    with zipfile.ZipFile(path, "w") as z:
        z.writestr("content.opf", opf)
        z.writestr("c1.xhtml", html)


def test_epub_extracts_and_is_searchable_and_hidden_when_missing(env):
    epub = str(env / "cake.epub")
    make_epub(epub)
    res = worker.run({"path": epub, "fmt": "epub", "ocr": False, "vocab_path": None})
    assert [r["title"] for r in res["recipes"]] == ["Lemon Drizzle Cake"]
    assert len(res["recipes"][0]["ingredients"]) >= 4

    db.init()
    with db.write_lock():
        c = db.writer()
        cur = c.execute("insert into books(title,author,format,n_recipes,status) values('Cakes','A','epub',1,'ok')")
        db.insert_recipe(c, cur.lastrowid, res["recipes"][0])
        c.commit()
    assert server.search({"q": ["lemon"], "inc": ["eggs"]})["total"] == 1
    assert server.search({"q": ["lemon"], "exc": ["milk"]})["total"] == 0          # exclusion works
    with db.write_lock():
        db.writer().execute("update books set status='missing'")
        db.writer().commit()
    assert server.search({"q": ["lemon"]})["total"] == 0                            # hidden while the file is gone

    with db.write_lock():                                                           # re-ingest replaces, not duplicates
        c = db.writer()
        bid = c.execute("select id from books").fetchone()[0]
        db.delete_book_recipes(c, bid)
        db.insert_recipe(c, bid, res["recipes"][0])
        c.execute("update books set status='ok'")
        c.commit()
    assert server.search({"q": ["lemon"]})["total"] == 1
    with db.write_lock():
        db.writer().execute("insert into recipes_fts(recipes_fts) values('integrity-check')")   # raises if the index drifted
