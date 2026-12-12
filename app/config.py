import os
from dataclasses import dataclass
from pathlib import Path

from dotenv import load_dotenv

ROOT = Path(__file__).resolve().parents[1]
load_dotenv(ROOT / ".env")

_PROVIDER = os.getenv("LLM_PROVIDER", "gemini").strip().lower()
# Gemini: en hızlı ve güvenilir model önce (scripts/bench_models.py, README). flash-latest ücretsiz katmanda
# günde 20 istekle sınırlı olduğu için yalnızca yedek.
_DEFAULT_MODEL = {"gemini": "gemini-flash-lite-latest,gemini-flash-latest",
                  "anthropic": "claude-sonnet-5-5"}.get(_PROVIDER, "")


def _env_or_none(name: str) -> str | None:
    v = os.getenv(name, "").strip()
    return v or None


def _int_env_or_none(name: str) -> int | None:
    v = _env_or_none(name)
    return int(v) if v else None


@dataclass(frozen=True)
class Settings:
    db_path: str = os.getenv("DB_PATH", str(ROOT / "data" / "istanbul.duckdb"))
    # DuckDB kaynakları: boşsa DuckDB varsayılanı (tüm çekirdekler, RAM'in %80'i, veritabanının yanında geçici
    # klasör). Konteynerde DuckDB ana makinenin çekirdeklerini / belleğini görebilir; küçük bir CPU / bellek payında
    # açıkça verilmeli (Dockerfile; ölçüm: scripts/measure_memory.py).
    duckdb_threads: int | None = _int_env_or_none("DUCKDB_THREADS")
    duckdb_memory_limit: str | None = _env_or_none("DUCKDB_MEMORY_LIMIT")   # ör. 256MB
    duckdb_temp_dir: str | None = _env_or_none("DUCKDB_TEMP_DIR")           # bellek sınırı aşılınca taşma yeri

    # LLM: "gemini" (ücretsiz katman), "anthropic" veya "openai_compat" (Ollama, Groq vb.)
    llm_provider: str = _PROVIDER
    llm_model: str = os.getenv("LLM_MODEL") or _DEFAULT_MODEL
    llm_api_key: str = os.getenv("LLM_API_KEY") or os.getenv("GEMINI_API_KEY", "")
    llm_base_url: str = os.getenv("LLM_BASE_URL", "https://generativelanguage.googleapis.com/v1beta/openai/")
    llm_reasoning_effort: str = os.getenv("LLM_REASONING_EFFORT", "low")
    # Model başına bekleme: aşılırsa sıradaki modele geçilir (yoğun bir model tüm isteği bekletmesin).
    llm_timeout_s: float = float(os.getenv("LLM_TIMEOUT_S", "20"))

    max_rows: int = int(os.getenv("MAX_ROWS", "5000"))
    query_timeout_s: float = float(os.getenv("QUERY_TIMEOUT_S", "15"))
    max_attempts: int = int(os.getenv("MAX_ATTEMPTS", "3"))
    rate_limit_per_hour: int = int(os.getenv("RATE_LIMIT_PER_HOUR", "30"))
    # Tüm kullanıcılar için günlük toplam LLM çağrısı (İstanbul günü); 0 = sınır yok. Önbellekteki cevaplar sayılmaz.
    llm_daily_cap: int = int(os.getenv("LLM_DAILY_CAP", "500"))
    # OGC API – Features (/ogc): CBS yazılımları sayfa sayfa çok istek atar; LLM'siz olduğu için ayrı, geniş sınır.
    ogc_rate_limit_per_hour: int = int(os.getenv("OGC_RATE_LIMIT_PER_HOUR", "3600"))
    # Yer seçimi (/api/yer-secimi): ağırlık kaydırıcıları LLM'siz yeniden hesaplatır.
    analysis_rate_limit_per_hour: int = int(os.getenv("ANALYSIS_RATE_LIMIT_PER_HOUR", "1200"))
    log_path: str = os.getenv("LOG_PATH", str(ROOT / "data" / "query_log.jsonl"))
    # Örnek soruların cevapları diskte saklanır (veritabanı değişince kendiliğinden geçersiz olur).
    answer_cache: bool = os.getenv("ANSWER_CACHE", "1").strip().lower() not in ("0", "false", "no", "off")
    answer_cache_dir: str = os.getenv("ANSWER_CACHE_DIR", str(ROOT / "data" / "cache"))
    # Açılışta önbelleğe kopyalanan örnek cevaplar (konteyner imajı; scripts/build_cache_seed.py). Boş: yok.
    answer_cache_seed_dir: str | None = _env_or_none("ANSWER_CACHE_SEED_DIR")

settings = Settings()
