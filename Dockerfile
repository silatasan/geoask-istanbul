# Hugging Face Spaces (Docker) veya herhangi bir container platformu için.
# Önce lokalde data/istanbul.duckdb üretilmiş olmalı (scripts/, requirements-dev.txt ile) ve örnek kartların
# önbellek tohumu hazırlanmalı: python scripts/build_cache_seed.py (data/cache_seed/).
FROM python:3.11-slim

WORKDIR /app
# Yalnızca uygulamanın çalışma zamanı paketleri (export için geopandas / pyogrio / shapely dahil).
# pyogrio ve shapely'nin manylinux wheel'leri GDAL/GEOS'u içinde getirir; sistem paketi gerekmez.
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY app ./app
COPY web ./web
COPY data/istanbul.duckdb ./data/istanbul.duckdb
# Örnek kartların cevapları: açılışta /tmp'deki önbelleğe kopyalanır (konteyner her açılışta boş başlar).
COPY data/cache_seed ./data/cache_seed
RUN python -c "import duckdb; c=duckdb.connect(); c.execute(\"SET extension_directory='/app/data/.duckdb_extensions'\"); c.execute('INSTALL spatial')"

# Yazılabilir yerler /tmp altında (Spaces konteyneri root olmayan kullanıcıyla çalıştırır).
ENV LOG_PATH=/tmp/query_log.jsonl \
    ANSWER_CACHE_DIR=/tmp/geoask-cache \
    ANSWER_CACHE_SEED_DIR=/app/data/cache_seed
# DuckDB kaynakları: konteyner ana makinenin tüm çekirdeklerini / belleğini görebilir; 0.5 vCPU / 1 GiB için
# (scripts/measure_memory.py ölçümü). Daha büyük boyutta ör. DUCKDB_THREADS=2, DUCKDB_MEMORY_LIMIT=512MB.
ENV DUCKDB_THREADS=1 \
    DUCKDB_MEMORY_LIMIT=256MB \
    DUCKDB_TEMP_DIR=/tmp/duckdb
EXPOSE 7860
CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "7860"]
