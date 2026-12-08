# Hugging Face Spaces (Docker) veya herhangi bir container platformu için.
# Önce lokalde data/istanbul.duckdb üretilmiş olmalı.
FROM python:3.11-slim

WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir duckdb fastapi "uvicorn[standard]" anthropic sqlglot python-dotenv

COPY app ./app
COPY web ./web
COPY data/istanbul.duckdb ./data/istanbul.duckdb
RUN python -c "import duckdb; c=duckdb.connect(); c.execute(\"SET extension_directory='/app/data/.duckdb_extensions'\"); c.execute('INSTALL spatial')"

ENV LOG_PATH=/tmp/query_log.jsonl
EXPOSE 7860
CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "7860"]
