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
    insert into recipes values(1,7,'Leek Soup',5,null,'A silky winter classic.','["3 leeks"]','3 leeks','', '[]');
    insert into recipes_fts(rowid,title,ingredients,headnote) values(1,'Leek Soup','3 leeks','A silky winter classic.');
    """)
    c.commit()
    c.close()
    assert db.init() is True
    assert db.init() is False                      # second start: already migrated
    b = db.reader().execute("select * from books where id=7").fetchone()
    assert b["key"] == "7" and b["library_id"] is None
    res = server.search({"q": ["leek"]})
    assert res["total"] == 1                                  # legacy recipes still searchable
    assert res["results"][0]["description"] == "A silky winter classic."   # shown on the card...
    assert server.search({"q": ["silky"]})["total"] == 0      # ...but not searchable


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


# ---------- printed page <-> PDF page ----------
from recipesearch import pagemap


def test_pagemap_math_single_and_multiple_anchors():
    a = [(14, 1)]                                   # PDF page 14 is printed page 1
    assert pagemap.pdf_to_printed(20, a) == 7 and pagemap.printed_to_pdf(7, a) == 20
    assert pagemap.pdf_to_printed(5, a) is None     # front matter has no arabic number
    assert pagemap.pdf_to_printed(20, []) is None and pagemap.printed_to_pdf(7, []) is None
    b = [(14, 1), (200, 150)]                       # numbering jumps (plates inserted): 200 -> 150
    assert pagemap.pdf_to_printed(199, b) == 186 and pagemap.pdf_to_printed(201, b) == 151
    assert pagemap.printed_to_pdf(149, b) == 162 and pagemap.printed_to_pdf(151, b) == 201


def test_pagemap_resolve_depends_on_source_format():
    a = [(14, 1)]
    assert pagemap.resolve("pdf", 20, a) == (7, 20)          # pdf-sourced: stored page IS the pdf page
    assert pagemap.resolve("epub", "7", a) == (7, 20)        # epub-sourced: stored page is the printed label
    assert pagemap.resolve("epub", "xii", a) == ("xii", None)
    assert pagemap.resolve("pdf", 20, []) == (None, 20)      # unmapped pdf book: still linkable, printed unknown
    assert pagemap.resolve("epub", 7, []) == (7, None)       # unmapped epub: never guess a pdf page


def test_pagemap_clean_validates():
    assert pagemap.clean([[14, 1], [14, 1]]) == [(14, 1)]
    for bad in ([[0, 1]], [["x", 1]], [[300, 1]], [[5, 1], [5, 2]]):
        with pytest.raises(ValueError):
            pagemap.clean(bad, n_pages=100)


def make_numbered_pdf(path, n=30, offset=6):
    import pymupdf
    d = pymupdf.open()
    for i in range(n):
        pg = d.new_page()
        pg.insert_text((72, 300), f"Body text of PDF page {i + 1}", fontsize=11)
        if i >= offset:                              # first `offset` pages are cover / front matter: no number
            pg.insert_text((300, pg.rect.height - 30), str(i + 1 - offset), fontsize=10)
    d.save(path)


def test_pagemap_detect_finds_offset_from_footers(tmp_path):
    pdf = str(tmp_path / "b.pdf")
    make_numbered_pdf(pdf, n=60, offset=6)
    r = pagemap.detect(pdf)
    assert r["method"] == "page-numbers" and r["pages"] == 60
    (p, printed), = r["anchors"]
    assert p - printed == 6
    blank = str(tmp_path / "blank.pdf")
    make_numbered_pdf(blank, n=10, offset=99)        # no numbers anywhere
    assert pagemap.detect(blank)["anchors"] == []


def test_search_shows_both_numbers_and_only_pdf_is_linkable(env):
    lib = env / "books" / "lib"
    make_calibre(str(lib), [(1, "Epub Book", "A", {"EPUB": 10, "PDF": 10}), (2, "Pdf Book", "B", {"PDF": 10})])
    make_numbered_pdf(str(lib / "A" / "Epub Book (1)" / "Epub Book.pdf"), n=40, offset=6)
    make_numbered_pdf(str(lib / "B" / "Pdf Book (2)" / "Pdf Book.pdf"), n=40, offset=6)
    db.init()
    e = Engine()
    lib_id = e.add_library(str(lib))["id"]
    e.scan_library(dict(db.reader().execute("select * from libraries where id=?", (lib_id,)).fetchone()))
    with db.write_lock():
        c = db.writer()
        ids = {r["key"]: r["id"] for r in c.execute("select id,key from books")}
        c.execute("update books set status='ok', format=? where key='1'", ("epub",))
        c.execute("update books set status='ok', format=? where key='2'", ("pdf",))
        db.insert_recipe(c, ids["1"], {"title": "Epub Soup", "ingredients": ["1 leek"], "page": "10"})
        db.insert_recipe(c, ids["2"], {"title": "Pdf Soup", "ingredients": ["1 leek"], "page": 16})
        c.commit()

    def hit(title):
        return next(r for r in server.search({"q": ["soup"]})["results"] if r["title"] == title)
    assert (hit("Epub Soup")["printed_page"], hit("Epub Soup")["pdf_page"]) == ("10", None) or \
           (hit("Epub Soup")["printed_page"], hit("Epub Soup")["pdf_page"]) == (10, None)   # unmapped: no guessed link
    assert (hit("Pdf Soup")["printed_page"], hit("Pdf Soup")["pdf_page"]) == (None, 16)

    server.pagemap_save(ids["1"], [[16, 10]])        # PDF p16 = printed p10
    server.pagemap_save(ids["2"], [[7, 1]])
    assert (hit("Epub Soup")["printed_page"], hit("Epub Soup")["pdf_page"]) == (10, 16)
    assert (hit("Pdf Soup")["printed_page"], hit("Pdf Soup")["pdf_page"]) == (10, 16)
    with pytest.raises(ValueError):
        server.pagemap_save(ids["1"], [[999, 1]])    # past the end of the file
    server.pagemap_save(ids["1"], [])                # clearing works
    assert hit("Epub Soup")["pdf_page"] is None
    # the mapping survives a re-index (the books row is kept; only recipes are replaced)
    with db.write_lock():
        c = db.writer()
        db.delete_book_recipes(c, ids["2"])
        db.insert_recipe(c, ids["2"], {"title": "Pdf Soup", "ingredients": ["1 leek"], "page": 16})
        c.commit()
    assert hit("Pdf Soup")["printed_page"] == 10


def test_locate_finds_recipe_pages_and_ignores_index_entries(tmp_path):
    import pymupdf
    recipes = [
        {"title": "Roasted Sunchokes with Salmon", "ingredients": ["10 sunchokes cut into pieces", "4 salmon fillets", "olive oil", "chili flakes"]},
        {"title": "Lemon Drizzle Cake", "ingredients": ["200g butter softened", "200g caster sugar", "4 eggs", "zest of lemons"]},
        {"title": "Mystery Stew", "ingredients": ["1 unicorn", "2 dragons"]},       # not in the book
    ]
    d = pymupdf.open()
    filler = " ".join(f"word{chr(97 + i % 26)}{chr(97 + i // 26)}x" for i in range(80))
    for i in range(12):
        pg = d.new_page()
        if i == 2:       # index page: titles only, no ingredients
            pg.insert_textbox(pymupdf.Rect(50, 50, 550, 700), "Index\n" + "\n".join(r["title"] for r in recipes) + "\n" + filler, fontsize=10)
        elif i == 5:
            pg.insert_textbox(pymupdf.Rect(50, 50, 550, 700), recipes[0]["title"] + "\n" + "\n".join(recipes[0]["ingredients"]) + "\n" + filler, fontsize=10)
        elif i == 8:
            pg.insert_textbox(pymupdf.Rect(50, 50, 550, 700), recipes[1]["title"] + "\n" + "\n".join(recipes[1]["ingredients"]) + "\n" + filler, fontsize=10)
        else:
            pg.insert_textbox(pymupdf.Rect(50, 50, 550, 700), f"Chapter text {i}\n" + filler, fontsize=10)
    path = str(tmp_path / "b.pdf")
    d.save(path)
    assert pagemap.locate(path, recipes) == {0: 6, 1: 9}          # 1-based; index page 3 and the absent recipe are skipped


def test_located_page_wins_over_offset_and_derives_printed():
    a = [(7, 1)]
    assert pagemap.resolve("epub", "10", a, located=17) == (10, 17)
    assert pagemap.resolve("epub", None, a, located=17) == (11, 17)      # EPUB had no label: derived from the mapping
    assert pagemap.resolve("epub", None, [], located=17) == (None, 17)


def test_spot_fix_locates_pages_for_epub_books_via_engine(env):
    import pymupdf
    lib = env / "books" / "lib"
    make_calibre(str(lib), [(1, "Cakes", "A", {"EPUB": 10, "PDF": 10}), (2, "Only Pdf", "B", {"PDF": 10})])
    rec = {"title": "Lemon Drizzle Cake", "ingredients": ["200g butter softened", "200g caster sugar", "4 eggs", "zest of lemons"]}
    d = pymupdf.open()
    filler = " ".join(f"word{chr(97 + i % 26)}{chr(97 + i // 26)}x" for i in range(80))
    for i in range(6):
        d.new_page().insert_textbox(pymupdf.Rect(50, 50, 550, 700),
                                    (rec["title"] + "\n" + "\n".join(rec["ingredients"]) + "\n" if i == 3 else "") + filler, fontsize=10)
    d.save(str(lib / "A" / "Cakes (1)" / "Cakes.pdf"))
    db.init()
    e = Engine()
    lid = e.add_library(str(lib))["id"]
    e.scan_library(dict(db.reader().execute("select * from libraries where id=?", (lid,)).fetchone()))
    with db.write_lock():
        c = db.writer()
        ids = {r["key"]: r["id"] for r in c.execute("select id,key from books")}
        c.execute("update books set status='ok', format='epub' where key='1'")
        c.execute("update books set status='ok', format='pdf' where key='2'")
        db.insert_recipe(c, ids["1"], dict(rec, page=None))
        c.commit()
    with pytest.raises(ValueError):
        e.locate_pages(ids["2"])                       # pdf-indexed books already have PDF pages
    assert server.search({"q": ["lemon"]})["results"][0]["pdf_page"] is None
    e.locate_pages(ids["1"])
    for _ in range(100):
        if ids["1"] in e.page_results:
            break
        time.sleep(0.1)
    assert e.page_results[ids["1"]] == {"found": 1, "total": 1}
    hit = server.search({"q": ["lemon"]})["results"][0]
    assert hit["pdf_page"] == 4 and hit["format"] == "epub"


def test_wrapped_yield_heading_keeps_the_real_title():
    """'Title | Makes 10' wrapping onto a lowercase 'cornets' line must not turn 'cornets' into the title."""
    from recipesearch import extract
    B = extract.Block
    blocks = [B("h", "Cornets of Smoked Salmon Moscovite | Makes 10", 5), B("h", "cornets", 5),
              B("p", "Smoked salmon is always a wonderful way to start the party, and serving it as a creamy filling "
                     "in savoury cornets makes finger food a real talking point.", 5),
              B("h", "Ingredients", 5),
              B("p", "250g (9oz) smoked salmon", 5), B("p", "50ml (2fl oz) double cream", 5),
              B("p", "40g (1oz) grated fresh horseradish", 5), B("p", "1 small lemon, juiced", 5),
              B("p", "Mix the salmon with the cream and horseradish until smooth, then season with lemon juice and pipe "
                     "into the cooled cornets just before serving.", 5)]
    recs = extract.find_recipes(blocks)
    assert [r["title"] for r in recs] == ["Cornets of Smoked Salmon Moscovite"]
    assert recs[0]["yield"] == "Makes 10 cornets"


def test_suspect_title_flags_shapes_not_styles():
    from recipesearch import extract
    for bad in ["AN INTOXICATING VARIATION ON A FAMILIAR PAIRING. Use ripe cantaloupe or",
                "IMPERFECT FRUIT WITH VINEGARED HONEY AND", "Fabes con almejas SERVES 4-6", "Edible Rose Bush 306-11",
                "Roast the potatoes. Then add the thyme"]:
        assert extract.suspect_title(bad), bad
    for good in ["Cornets of Smoked Salmon Moscovite", "Mayonnaise", "SALSA ROJA", "Crème Brûlée with Raspberries",
                 "Pasta all'Amatriciana"]:
        assert not extract.suspect_title(good), good


def test_title_check_replaces_suspect_titles_and_keeps_good_ones(env, monkeypatch):
    from recipesearch import extract, llm
    db.init()
    long_title = "HELADO DE FRESA with a single dessert and lots of little spoons. Any good-quality"
    recs = [{"title": long_title, "page": 3, "ingredients": ["200g strawberries", "100g sugar", "1 lemon"],
             "method": "Blend and freeze until firm.",
             "ctx": {"why": "long", "raw": long_title, "before": ["Postres"], "between": [], "after": []}},
            {"title": "Fabes con almejas SERVES 4", "page": 4, "ingredients": ["1 onion", "2 cloves garlic", "400g beans"],
             "method": "Soak the beans overnight, then cook.",
             "ctx": {"why": "yield-glued", "raw": "Fabes con almejas SERVES 4", "before": [], "between": [], "after": []}},
            {"title": "AN INTOXICATING VARIATION ON A FAMILIAR PAIRING. Use ripe cantaloupe or", "page": 5,
             "ingredients": ["1 cantaloupe", "mint", "lime"], "method": "Slice and serve cold.",
             "ctx": {"why": "long", "raw": "AN INTOXICATING VARIATION ON A FAMILIAR PAIRING. Use ripe cantaloupe or",
                     "before": ["Melon and Mint Salad"], "between": [], "after": []}}]
    with db.write_lock():
        c = db.writer()
        c.execute("insert into books(id,title,format,status) values(1,'T','pdf','ok')")
        for r in recs:
            rid = db.insert_recipe(c, 1, r)
            c.execute("insert into title_checks(recipe_id,book_id,title0,why,raw,context_json) values(?,?,?,?,?,?)",
                      (rid, 1, r["title"], r["ctx"]["why"], r["ctx"]["raw"], json.dumps(r["ctx"])))
        c.commit()
    answers = iter(['{"title": "HELADO DE FRESA"}', '{"title": "Fabes con almejas"}',
                    '{"title": "A Totally Invented Name"}'])         # third is not on the page: rejected
    monkeypatch.setattr(llm, "ask", lambda prompt: next(answers))
    out = llm.repair_book(1, log=lambda *a: None, redo=True)
    assert (out.fixed, out.checked) == (2, 3)
    titles = [r["title"] for r in db.reader().execute("select title from recipes order by id")]
    assert titles[0] == "HELADO DE FRESA" and titles[1] == "Fabes con almejas"
    assert titles[2].startswith("AN INTOXICATING")                     # rejected answer leaves the original
    hit = db.reader().execute("select count(*) from recipes_fts where recipes_fts match 'helado'").fetchone()[0]
    assert hit == 1                                                    # search index follows the new title
    # redoing is idempotent and can undo an earlier change
    answers2 = iter(['{"title": null}', '{"title": "Fabes con almejas"}', '{"title": null}'])
    monkeypatch.setattr(llm, "ask", lambda prompt: next(answers2))
    out = llm.repair_book(1, log=lambda *a: None, redo=True)
    assert out.fixed == 1
    assert db.reader().execute("select title from recipes where id=1").fetchone()[0].startswith("HELADO DE FRESA with")


def _recipe_blocks(*heads):
    from recipesearch.extract import Block as B
    return [*[B("h", h, 63) for h in heads],
            B("p", "A fabulous main course that suits dinner parties and is easy to make ahead of time for friends.", 63),
            B("h", "Ingredients", 63), B("p", "200g (7oz) butter", 63), B("p", "4 shallots, chopped", 63),
            B("p", "2 tbsp olive oil", 63), B("p", "sea salt flakes and pepper", 63),
            B("p", "Melt the butter in a pan, add the shallots and cook gently until soft and golden, about ten minutes.", 63)]


def test_title_set_over_two_heading_lines_is_joined():
    from recipesearch import extract
    cases = [("Fillet of Beef, Braised Morels, Smoked Bone Marrow", "& Red Wine Sauce | SERVES 6",
              "Fillet of Beef, Braised Morels, Smoked Bone Marrow & Red Wine Sauce"),
             ("Sautéed Veal Sweetbreads, Almond Crumb, Wild", "Garlic with Madeira Sauce | SERVES 6",
              "Sautéed Veal Sweetbreads, Almond Crumb, Wild Garlic with Madeira Sauce"),
             ("Carpaccio of Scallops, Avocado, Crisp Crudités &", "Citrus | SERVES 4",
              "Carpaccio of Scallops, Avocado, Crisp Crudités & Citrus")]
    for first, second, want in cases:
        recs = extract.find_recipes(_recipe_blocks(first, second))
        assert [r["title"] for r in recs] == [want], (first, [r["title"] for r in recs])
    # a different recipe's title on the line above (short, complete) is not part of this title
    recs = extract.find_recipes(_recipe_blocks("Gin Fizz with Crab Rolls", "Gin Fizz | Serves 1"))
    assert [r["title"] for r in recs] == ["Gin Fizz"]
    # a trailing pipe with the yield on the next line is not part of the title
    assert extract.clean_title("Roasted Monkfish, White Asparagus, Green Olives |") == "Roasted Monkfish, White Asparagus, Green Olives"


def test_title_check_accepts_a_title_wrapped_over_two_lines(env, monkeypatch):
    from recipesearch import llm
    db.init()
    first, second = "Sautéed Veal Sweetbreads, Almond Crumb, Wild", "Garlic with Madeira Sauce | SERVES 6"
    ctx = {"why": "two-lines", "raw": second, "before": ["Starters", first], "between": [], "after": []}
    with db.write_lock():
        c = db.writer()
        c.execute("insert into books(id,title,format,status) values(1,'T','pdf','ok')")
        rid = db.insert_recipe(c, 1, {"title": "Garlic with Madeira Sauce", "page": 72, "method": "Cook.",
                                      "ingredients": ["600g veal sweetbreads", "120g butter", "18 wild garlic leaves"]})
        c.execute("insert into title_checks(recipe_id,book_id,title0,why,raw,context_json) values(?,?,?,?,?,?)",
                  (rid, 1, "Garlic with Madeira Sauce", "two-lines", second, json.dumps(ctx)))
        c.commit()
    seen = []
    monkeypatch.setattr(llm, "ask", lambda prompt: seen.append(prompt) or
                        '{"title": "Sautéed Veal Sweetbreads, Almond Crumb, Wild Garlic with Madeira Sauce"}')
    out = llm.repair_book(1, log=lambda *a: None, redo=True)
    assert out.fixed == 1
    assert db.reader().execute("select title from recipes where id=1").fetchone()[0] == \
        "Sautéed Veal Sweetbreads, Almond Crumb, Wild Garlic with Madeira Sauce"
    assert "TWO OR MORE consecutive lines" in seen[0]                     # the general rule is in the prompt
    # joining a line that is not there is still rejected
    monkeypatch.setattr(llm, "ask", lambda prompt: '{"title": "Veal Sweetbreads with Truffle Garlic with Madeira Sauce"}')
    assert llm.repair_book(1, log=lambda *a: None, redo=True).fixed == 0
