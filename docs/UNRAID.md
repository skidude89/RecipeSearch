# RecipeSearch on Unraid: install, update, roll back

Run everything below in the Unraid web terminal or over SSH (`ssh root@<server>`).
Image: `ghcr.io/skidude89/recipesearch:latest` (public, no login needed to pull).

## 1. First install

```bash
# 1. Data folder (index, OCR cache). 99:100 = Unraid nobody:users.
mkdir -p /mnt/user/appdata/recipesearch
chown 99:100 /mnt/user/appdata/recipesearch

# 2. Compose file
cd /mnt/user/appdata/recipesearch
curl -fsSLo docker-compose.yml https://raw.githubusercontent.com/skidude89/RecipeSearch/main/docker-compose.yml

# 3. Port check: this must print nothing (8765 free)
ss -tln | grep ':8765 '

# 3b. Point the books mount at your cookbooks folder (edit the /path/to/your/cookbooks line)
nano docker-compose.yml

# 4. Start
docker compose up -d
docker logs -f recipesearch      # Ctrl-C to leave; look for "listening on 8765"
```

### Optional: reuse your existing `recipes.db` (do this before step 4)

This avoids re-extracting and OCR'ing all your books. From your Windows PC (PowerShell):

```powershell
scp C:\path\to\recipes.db root@<server>:/mnt/user/appdata/recipesearch/
scp C:\path\to\vocab.txt root@<server>:/mnt/user/appdata/recipesearch/
```

(Skip `vocab.txt` if it doesn't exist. Or copy the files over the network share to `\\<server>\appdata\recipesearch\`.)
Then on the server:

```bash
chown 99:100 /mnt/user/appdata/recipesearch/*
```

After starting, add the Calibre library in the UI (section 2); books get matched to the existing index.

## 2. First-run setup in the browser

1. Open `http://<server>:8765` (or the server IP).
2. **Libraries** panel > browse to the Calibre library directory under `/books` > **Add**.
   Calibre library = the folder containing `metadata.db`; the folder you set in compose is mounted as `/books`.
3. Watch status: books appear as they finish. A search for a dish should return results that open the PDF at the page.

## 3. Check it is healthy

```bash
docker ps --filter name=recipesearch          # STATUS "Up"
docker logs --tail 50 recipesearch            # no tracebacks
curl -s http://localhost:8765/ | head -c 200  # HTML comes back
```

## 4. Update to a new version

Pushes to `main` build and publish a new image automatically (GitHub Actions `build`). Allow 10-15 min after a
push before the new image is available. Check the Actions tab first.

```bash
cd /mnt/user/appdata/recipesearch
docker compose pull
docker compose up -d          # recreates the container only if the image changed
docker image prune -f         # optional: remove the old image layers
docker logs --tail 30 recipesearch
```

Your index lives in `/mnt/user/appdata/recipesearch`, outside the container, so updates keep it. The app
re-scans the library by itself after restart.

## 5. Roll back

Every build is also tagged with its commit SHA. In `docker-compose.yml` change the image line:

```yaml
image: ghcr.io/skidude89/recipesearch:<commit-sha>
```

then `docker compose up -d`. Change it back to `:latest` to follow new versions again.

## 6. Back up / reset

* Back up: stop the container, copy `/mnt/user/appdata/recipesearch/recipes.db`. (Unraid's appdata backup plugin also covers it.)
* Re-index from scratch: `docker compose down`, delete `recipes.db`, `docker compose up -d`, add the library again.
  OCR results are cached in the same folder, so this is much faster than the first run.

## 7. Troubleshooting

| Symptom | Fix |
|---|---|
| Port 8765 already in use | Change the left side of `"8765:8765"` in compose (e.g. `"8766:8765"`). |
| "permission denied" writing /data | `chown -R 99:100 /mnt/user/appdata/recipesearch` |
| Library lists zero books / warning shown | Share not mounted; nothing is deleted. Check your books share exists. |
| New book not found | Wait for `SCAN_INTERVAL` (15 min) or click Scan. Files younger than 60 s are skipped. |
| Bookmarked book filter points at wrong book | Re-added books get new IDs; refresh bookmarks. |
| Anyone on the LAN can read PDFs | Set `APP_USER` and `APP_PASS` in compose, or put it behind Nginx Proxy Manager with auth. |
| `docker compose pull` says unauthorized | Package went private; set it back to public in GitHub > Packages. |

## 8. Optional: Ollama (LLM title repair)

Without Ollama everything works; this only fixes recipe titles the extractor got wrong. It handles two cases: an
ingredient list whose title was lost entirely, and a title that looks wrong (a headnote sentence, a title merged with
the start of the method, one cut off mid-phrase, one with "SERVES 4" or a page number stuck on, or a long title
wrapped over two or more lines where only the last line was kept). The model can only
pick text that is actually on the page, so it can't invent a title. It runs automatically once per book, when the book
is first indexed.

To redo it for a book you've already indexed (say you spot a bad title), click **Fix titles in this book** on any of its
search results. The button only appears when `OLLAMA_URL` is set. A book indexed by an older version, or adopted from an
old `recipes.db`, has nothing saved to check, so the button offers to re-index it first (its recipes are replaced by a
fresh extraction, then the titles are checked).

**1. Run Ollama.** Install the `ollama` container from Unraid Community Apps (or run it any other way). It listens on
port `11434`. A GPU is optional; the title prompts are tiny, so CPU is fine, just slower.

**2. Pull the model** (default is `qwen3:8b`, about 5 GB):

```bash
docker exec ollama ollama pull qwen3:8b
```

**3. Check it answers.** Use the server's IP or hostname, not `localhost` (RecipeSearch is in a different container):

```bash
curl -s http://<server>:11434/api/tags | head -c 200
```

**4. Turn it on.** In `docker-compose.yml` uncomment the `environment:` block and these two lines:

```yaml
    environment:
      OLLAMA_URL: http://<server>:11434
      OLLAMA_MODEL: qwen3:8b
```

Then `docker compose up -d` and check the startup log line shows `llm=on`:

```bash
docker logs recipesearch 2>&1 | grep llm=
```

**5. Use it on existing books.** Only newly indexed books are repaired. To repair books already indexed, remove the
library in the UI and add it again (this deletes index rows only, never your files; OCR is cached so it is quick).
If Ollama is unreachable, indexing carries on and the log says the title repair was skipped.

A different model works if you set `OLLAMA_MODEL` to it (pull it first). Larger models are slower per book.
