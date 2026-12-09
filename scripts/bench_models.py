"""
LLM modellerini aynı sorularla karşılaştırır: hız, güvenilirlik ve ilk denemede geçerli SQL.

Her soru her model için TEK HTTP isteğidir: yeniden deneme, model değiştirme ve self-correction kapalıdır
(ilk cevabın kalitesi ölçülür). Ücretsiz kotayı zorlamamak için istekler arasında beklenir ve toplam istek
sayısı --max-istek ile sınırlanır (varsayılan 29).

  1. Her model × 5 soru, reasoning_effort = .env'deki ayar (varsayılan "low")
  2. Kalan bütçeyle her model × ilk k soru, reasoning_effort GÖNDERİLMEDEN (karşılaştırma)

Kullanım:
  python scripts/bench_models.py                    # .env'deki LLM_MODEL listesi
  python scripts/bench_models.py --modeller a,b --bekle 6 --zaman-asimi 60

Süre yalnızca LLM cevabının süresidir (SQL çalıştırma hariç).
"""
import argparse
import statistics
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.config import settings  # noqa: E402
from app.db import Database  # noqa: E402
from app.guard import validate  # noqa: E402
from app.llm import AskFailed, LLMProviderError, OpenAICompatBackend, SqlGenerator, build_system_prompt  # noqa: E402
from app.schema import build_schema_text  # noqa: E402

QUESTIONS = [
    "İlçelere göre 10 bin kişiye düşen eczane sayısı",
    "Beşiktaş'ta metro istasyonuna 500 metreden yakın okullar",
    "Kadıköy'deki eczaneler",
    "Taksim'e 1 km içindeki metro ve tramvay durakları",
    "En çok kafeye sahip 10 mahalle",
]


def run_one(system, model, effort, question, db, timeout_s):
    """Tek istek: {ms, sonuc, gecerli}. sonuc: ok / timeout / 429 / 503 / 404 / ..."""
    be = OpenAICompatBackend(system, model, settings.llm_api_key, settings.llm_base_url, effort,
                             retries_per_model=0, timeout_s=timeout_s)
    calls: list[dict] = []
    gecerli = False

    def execute(sql):
        safe = validate(sql)
        return safe, db.run(safe)

    try:
        out = SqlGenerator(be, max_attempts=1).ask(question, execute, llm_calls=calls)
        gecerli = bool(out.sql)  # sql="" ise model cevaplayamadığını söyledi: geçerli SQL sayılmaz
    except (AskFailed, LLMProviderError):
        pass
    finally:
        be.http.close()
    c = calls[0] if calls else {"ms": None, "sonuc": "istek-yok"}
    return {"ms": c["ms"], "sonuc": c["sonuc"], "gecerli": gecerli}


def summarize(rows):
    ok = [r for r in rows if r["sonuc"] == "ok"]
    ms = [r["ms"] for r in ok]
    hatalar = sorted({r["sonuc"] for r in rows if r["sonuc"] != "ok"})
    return {
        "n": len(rows),
        "ortanca": statistics.median(ms) / 1000 if ms else None,
        "en_kotu": max(ms) / 1000 if ms else None,
        "basari": len(ok) / len(rows) if rows else 0,
        "gecerli": sum(r["gecerli"] for r in rows) / len(rows) if rows else 0,
        "hatalar": ", ".join(hatalar) or "—",
    }


def fmt_s(v):
    return "—" if v is None else f"{v:.1f} sn"


def table(title, groups):
    print(f"\n{title}\n")
    print("| Model | reasoning_effort | İstek | Ortanca | En kötü | Başarı | İlk denemede geçerli SQL | Hatalar |")
    print("|---|---|---:|---:|---:|---:|---:|---|")
    for (model, effort), rows in groups.items():
        s = summarize(rows)
        print(f"| {model} | {effort or 'gönderilmedi'} | {s['n']} | {fmt_s(s['ortanca'])} | {fmt_s(s['en_kotu'])} "
              f"| %{s['basari'] * 100:.0f} | %{s['gecerli'] * 100:.0f} | {s['hatalar']} |")


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--modeller", default=settings.llm_model, help="virgülle ayrılmış model listesi")
    ap.add_argument("--effort", default=settings.llm_reasoning_effort or "low")
    ap.add_argument("--bekle", type=float, default=5.0, help="istekler arası bekleme (sn)")
    ap.add_argument("--zaman-asimi", type=float, default=60.0, help="istek başına zaman aşımı (sn)")
    ap.add_argument("--max-istek", type=int, default=29)
    ap.add_argument("--karsilastirma-yok", action="store_true", help="reasoning_effort'suz turu atla")
    args = ap.parse_args()

    if settings.llm_provider not in ("gemini", "openai_compat") or not settings.llm_api_key:
        sys.exit("Bu betik OpenAI uyumlu bir sağlayıcı (Gemini) ve API anahtarı ister (.env).")
    models = [m.strip() for m in args.modeller.split(",") if m.strip()]

    db = Database(settings.db_path, settings.max_rows, settings.query_timeout_s)
    system = build_system_prompt(build_schema_text(db.con))

    plan = [(m, args.effort, q) for q in QUESTIONS for m in models]  # modeller sırayla: dakika başı kota dağılır
    if not args.karsilastirma_yok:
        k = min(len(QUESTIONS), (args.max_istek - len(plan)) // max(1, len(models)))
        plan += [(m, None, q) for q in QUESTIONS[:k] for m in models]
    plan = plan[: args.max_istek]
    print(f"{len(plan)} istek, aralarında {args.bekle:g} sn; modeller: {', '.join(models)}")

    results: dict[tuple, list] = {}
    for i, (model, effort, q) in enumerate(plan, 1):
        if i > 1:
            time.sleep(args.bekle)
        r = run_one(system, model, effort, q, db, args.zaman_asimi)
        r["soru"] = q
        results.setdefault((model, effort), []).append(r)
        sure = "—" if r["ms"] is None else f"{r['ms'] / 1000:.1f} sn"
        print(f"[{i:2}/{len(plan)}] {model:<28} {effort or '-':<4} {r['sonuc']:<8} {sure:>8} "
              f"{'geçerli' if r['gecerli'] else 'GEÇERSİZ'}  {q}")

    table(f"Tüm sorular (reasoning_effort = {args.effort})",
          {k: v for k, v in results.items() if k[1] == args.effort})
    off = {k: v for k, v in results.items() if k[1] is None}
    if off:
        asked = {r["soru"] for v in off.values() for r in v}
        same = {}  # karşılaştırma aynı sorular üzerinden
        for m in models:
            same[(m, args.effort)] = [r for r in results.get((m, args.effort), []) if r["soru"] in asked]
            same[(m, None)] = off.get((m, None), [])
        table(f"reasoning_effort karşılaştırması (aynı {len(asked)} soru)", same)
    db.con.close()


if __name__ == "__main__":
    main()
