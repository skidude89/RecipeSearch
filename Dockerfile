FROM python:3.12-slim-bookworm

# Tesseract language data for OCR (PyMuPDF bundles the OCR engine itself and only needs the .traineddata files).
# Add more languages with e.g. tesseract-ocr-fra, and set OCR_LANG=eng+fra.
RUN apt-get update \
    && apt-get install -y --no-install-recommends tesseract-ocr-eng tesseract-ocr-spa \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY recipesearch ./recipesearch

ENV PYTHONUNBUFFERED=1 \
    DATA_DIR=/data \
    BOOKS_DIR=/books \
    PORT=8765 \
    TESSDATA_PREFIX=/usr/share/tesseract-ocr/5/tessdata

# 99:100 is Unraid's nobody:users. Override with `user:` in compose if your host uses other ids.
RUN mkdir -p /data /books && chown 99:100 /data
USER 99:100
VOLUME /data
EXPOSE 8765

HEALTHCHECK --interval=30s --timeout=5s --start-period=20s \
    CMD python -c "import os,urllib.request; urllib.request.urlopen('http://127.0.0.1:%s/api/health' % os.environ.get('PORT','8765'), timeout=4)"

CMD ["python", "-m", "recipesearch"]
