import json
import time
from collections import defaultdict, deque
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, HTTPException, Request
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from .config import settings
from .db import Database
from .guard import validate
from .llm import AskFailed, LLMProviderError, SqlGenerator, build_system_prompt, create_backend
from .schema import build_schema_text

WEB_DIR = Path(__file__).resolve().parents[1] / "web"

EXAMPLES = [
    "Kadıköy'deki eczaneler",
    "Beşiktaş'ta metro istasyonuna 500 metreden yakın okullar",
    "İlçelere göre km² başına park sayısı",
    "Üsküdar'da en yakın hastaneye 2 km'den uzak mahalleler",
    "Fatih'te toplanma alanına 300 metreden uzak okullar",
    "En çok kafeye sahip 10 mahalle",
    "Avrupa yakasında itfaiyeye en uzak 20 mahalle",
    "Moda civarında 400 metre içindeki kafeler",
]

state: dict = {}


@asynccontextmanager
async def lifespan(app: FastAPI):
    db = Database(settings.db_path, settings.max_rows, settings.query_timeout_s)
    schema_text = build_schema_text(db.con)
    state["db"] = db
    backend = create_backend(settings, build_system_prompt(schema_text))
    state["gen"] = SqlGenerator(backend, settings.max_attempts)
    print(f"LLM: {settings.llm_provider} / {settings.llm_model}")
    yield
    db.con.close()


app = FastAPI(title="GeoAsk İstanbul", lifespan=lifespan)


class RateLimiter:
    def __init__(self, per_hour: int):
        self.per_hour = per_hour
        self.hits: dict[str, deque] = defaultdict(deque)

    def check(self, key: str):
        if self.per_hour <= 0:
            return
        now = time.time()
        q = self.hits[key]
        while q and now - q[0] > 3600:
            q.popleft()
        if len(q) >= self.per_hour:
            raise HTTPException(429, "Saatlik soru limitine ulaştın. Biraz sonra tekrar dene.")
        q.append(now)


limiter = RateLimiter(settings.rate_limit_per_hour)


class AskIn(BaseModel):
    soru: str = Field(min_length=3, max_length=300)


def _log(record: dict):
    try:
        with open(settings.log_path, "a", encoding="utf-8") as f:
            f.write(json.dumps(record, ensure_ascii=False) + "\n")
    except OSError:
        pass


@app.get("/api/ornekler")
def ornekler():
    return EXAMPLES


@app.post("/api/ask")
def ask(body: AskIn, request: Request):
    client_ip = request.headers.get("x-forwarded-for", request.client.host if request.client else "?")
    limiter.check(client_ip.split(",")[0].strip())

    db: Database = state["db"]
    gen: SqlGenerator = state["gen"]

    def execute(sql: str):
        safe = validate(sql)
        return safe, db.run(safe)

    t0 = time.perf_counter()
    try:
        out = gen.ask(body.soru, execute)
    except LLMProviderError as e:
        raise HTTPException(503, str(e)) from e
    except AskFailed as e:
        ms = round((time.perf_counter() - t0) * 1000)
        _log({"soru": body.soru, "ok": False, "sql": e.last_sql, "errors": e.errors, "ms": ms})
        raise HTTPException(
            422, {"mesaj": str(e), "son_sql": e.last_sql, "hatalar": e.errors[-3:]}
        ) from e

    ms = round((time.perf_counter() - t0) * 1000)
    _log({"soru": body.soru, "ok": True, "sql": out.sql, "attempts": out.attempts, "ms": ms,
          "rows": out.result["row_count"] if out.result else 0})

    return {
        "soru": body.soru,
        "sql": out.sql,
        "aciklama": out.explanation,
        "deneme": out.attempts,
        "sure_ms": ms,
        "sonuc": out.result,
    }


app.mount("/", StaticFiles(directory=WEB_DIR, html=True), name="web")
