import json
import time
from collections import defaultdict, deque
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, HTTPException, Request
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field, field_validator

from .config import settings
from .db import Database
from .guard import validate
from .llm import (HISTORY_LIMITS, HISTORY_MAX_TURNS, AskFailed, LLMProviderError, SqlGenerator,
                  build_system_prompt, create_backend)
from .schema import build_schema_text

WEB_DIR = Path(__file__).resolve().parents[1] / "web"

EXAMPLES = [
    "Kadıköy'deki eczaneler",
    "Beşiktaş'ta metro istasyonuna 500 metreden yakın okullar",
    "İlçelere göre km² başına park sayısı",
    "Üsküdar'da en yakın hastaneye 2 km'den uzak mahalleler",
    "Taksim'e 1 km içindeki metro ve tramvay durakları",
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


class GecmisTur(BaseModel):
    """Sohbetteki önceki bir tur. Yalnızca LLM'e bağlam olarak gider; alanlar uzunsa kırpılır."""
    soru: str = ""
    aciklama: str | None = None
    sql: str | None = None
    satir_sayisi: int | None = Field(default=None, ge=0)
    oneri: str | None = None

    @field_validator("soru", "aciklama", "sql", "oneri", mode="before")
    @classmethod
    def _kirp(cls, v, info):
        if v is None:
            return v
        limit = HISTORY_LIMITS[info.field_name]
        v = str(v)
        return v if len(v) <= limit else v[:limit]


class AskIn(BaseModel):
    soru: str = Field(min_length=3, max_length=300)
    gecmis: list[GecmisTur] = Field(default_factory=list)

    @field_validator("gecmis", mode="before")
    @classmethod
    def _son_turlar(cls, v):
        # Fazlası reddedilmez; yalnızca en yeni HISTORY_MAX_TURNS tur tutulur.
        return list(v or [])[-HISTORY_MAX_TURNS:]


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

    history = [t.model_dump() for t in body.gecmis]
    t0 = time.perf_counter()
    try:
        out = gen.ask(body.soru, execute, history)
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
          "rows": out.result["row_count"] if out.result else 0, "gecmis": len(history)})

    return {
        "soru": body.soru,
        "sql": out.sql,
        "aciklama": out.explanation,
        "oneri": out.oneri,
        "deneme": out.attempts,
        "sure_ms": ms,
        "sonuc": out.result,
    }


app.mount("/", StaticFiles(directory=WEB_DIR, html=True), name="web")
