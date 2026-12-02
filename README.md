# RecipeSearch

Index a directory of cookbooks (EPUB and PDF) and search every recipe in them at once, by dish name or by
ingredient, with include/exclude filters. Results link straight to the page in the book's PDF.

It ships as **one Docker container**: web UI, indexer, OCR, and a background scanner that notices new books.

* Search: type a dish, press Enter to add "have" ingredients, prefix with `-` to exclude (`-dairy`), filter by book.
* **Add a directory** in the UI (Calibre libraries and plain folders of EPUB/PDF are both supported). The first run
  indexes everything in the background; recipes become searchable as each book finishes.
* **Automatic scan** (default every 15 min) picks up new, changed and removed books and updates the index.
* Scanned or garbled PDFs are OCR'd automatically (Tesseract, cached so it happens once).
* Optional LLM pass (Ollama) to recover recipe titles the extractor lost.

> Your books and the generated index never leave your machine and are **not** part of this repository. The index
> (`recipes.db`) contains text from your books, so don't publish it.

## Install (Unraid / any Docker host)

```yaml
services:
  recipesearch:
    image: ghcr.io/skidude89/recipesearch:latest
    container_name: recipesearch
    restart: unless-stopped
    ports: ["8765:8765"]
    volumes:
      - /mnt/user/appdata/recipesearch:/data     # index, OCR cache (writable)
      - /path/to/your/cookbooks:/books:ro        # your books, read-only (change this)
```

```bash
mkdir -p /mnt/user/appdata/recipesearch && chown 99:100 /mnt/user/appdata/recipesearch
docker compose up -d
```

Open `http://<server>:8765`. On first run the **Libraries** panel opens: browse to a directory under `/books` and
click **Add**. Mount the *parent* of everything you want indexed at `/books`; you choose directories in the UI.

(`99:100` is Unraid's `nobody:users`. On another host run the container as a user that can write `/data`, via
`user:` in compose.)

### Moving over an existing standalone `recipes.db`

If you built an index with the earlier standalone scripts, keep it: copy `recipes.db` (and `vocab.txt` if you have
it) into the `/data` volume **before** the first start, then add your Calibre library in the UI. Books are matched
by Calibre id and title and attached to their files, so nothing is re-extracted and PDF links start working.

## How books are discovered

| Directory type | Detected by | Titles / authors |
|---|---|---|
| Calibre library | `metadata.db` at the root | from Calibre |
| Plain folder | anything else | EPUB/PDF metadata, falling back to the file name |

* In a plain folder, `Book.epub` and `Book.pdf` in the same folder are treated as one book (EPUB is parsed, the PDF is what the viewer links to).
* A book is re-indexed when its file size or modification time changes. Files modified in the last minute are skipped until they settle (copy in progress).
* If a file disappears the book is hidden from search (status *missing*) and comes back if the file returns. If a
  library suddenly lists **no** books (an unmounted share) nothing is touched and a warning is shown.
* Removing a library in the UI deletes its recipes from the index only; your files are never modified (the books mount can be read-only).

## Configuration

All optional, set as environment variables.

| Variable | Default | |
|---|---|---|
| `INGEST_WORKERS` | half the CPUs, max 4 | books extracted in parallel |
| `SCAN_INTERVAL` | `900` | seconds between automatic scans; `0` = only when you click Scan |
| `SETTLE_SECONDS` | `60` | ignore files modified more recently than this |
| `OCR` | `true` | OCR PDFs with a missing or garbled text layer (slow on big scans; one-time) |
| `OCR_LANG` | `eng` | Tesseract languages, e.g. `eng+spa` (the image includes English and Spanish) |
| `OLLAMA_URL` | *(off)* | e.g. `http://192.168.1.50:11434`, enables the title-repair pass for newly indexed books |
| `OLLAMA_MODEL` | `qwen3:8b` | |
| `APP_USER` / `APP_PASS` | *(off)* | set both to require a login (HTTP basic auth) |
| `PORT` / `BIND` | `8765` / `0.0.0.0` | |
| `DATA_DIR` / `BOOKS_DIR` | `/data` / `/books` | |

The app has no login unless you set `APP_USER`/`APP_PASS`. It serves your PDFs, so if it is reachable beyond your
LAN, set them or put it behind a reverse proxy that authenticates.

## Notes and limits

* Extraction is heuristic and tuned on English cookbooks; expect some missed or oddly titled recipes, especially in
  heavily designed books. The Libraries panel flags books that need attention.
* OCR of a long scanned PDF can take hours on a small CPU; progress is shown in the UI. Lower `INGEST_WORKERS`
  if it starves other containers.
* A reference word list (`vocab.txt`) used to reject OCR garbage is built automatically from your EPUBs. With only
  PDFs it is skipped and scanned books may produce a few more junk titles.

## Development

```bash
pip install -r requirements.txt pytest
pytest
DATA_DIR=./data BOOKS_DIR=/path/to/books python -m recipesearch      # http://localhost:8765
docker build -t recipesearch .
```

Layout: `recipesearch/engine.py` (scanner + ingest queue), `worker.py` (per-book extraction subprocess),
`extract.py` (EPUB/PDF recipe detection), `ocr.py`, `llm.py`, `server.py` (HTTP API), `static/index.html` (UI).

## License

MIT, see [LICENSE](LICENSE). This covers the software only, not any books you index.

The container image is published to `ghcr.io/skidude89/recipesearch` by GitHub Actions on every push to `main`.
