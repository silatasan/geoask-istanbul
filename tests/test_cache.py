"""Örnek soru önbelleği: anahtar, uygunluk, veritabanı değişince geçersizlik ve API davranışı."""
import json
import os
from pathlib import Path

from app import main
from app.cache import AnswerCache, normalize
from tests.test_api import make_client

ESQL = "SELECT ad, mahalle, geom FROM poi WHERE kategori='eczane'"
SORU = "Kadıköy'deki eczaneler"  # önbellek davranışı testleri için anahtar listesine eklenen test sorusu


def make_cache(tmp_path, salt="prompt"):
    db = tmp_path / "istanbul.duckdb"
    if not db.exists():
        db.write_bytes(b"v1")
    return AnswerCache(tmp_path / "cache", db, salt, main.EXAMPLE_QUESTIONS + [SORU]), db


def test_normalize_ignores_case_spacing_and_punctuation():
    assert normalize("  İlçelere GÖRE 10 bin   kişiye düşen eczane sayısı? ") == \
        normalize("ilçelere göre 10 bin kişiye düşen eczane sayısı")
    assert normalize("Kadıköy’deki eczaneler.") == normalize("kadıköy'deki eczaneler")
    assert normalize("ISPARTAKULE") == "ıspartakule"  # Türkçe büyük I → ı


def test_only_examples_without_location_or_history_are_eligible(tmp_path):
    cache, _ = make_cache(tmp_path)
    assert cache.eligible("kadıköy'deki eczaneler")
    assert not cache.eligible("Kadıköy'deki eczaneler", konum={"lon": 29.0, "lat": 41.0})
    assert not cache.eligible("Kadıköy'deki eczaneler", history=[{"soru": "x"}])
    assert not cache.eligible("Üsküdar'daki eczaneler")


def test_round_trip_and_invalidation_when_database_changes(tmp_path):
    cache, db = make_cache(tmp_path)
    cache.put("Kadıköy'deki eczaneler", {"sql": ESQL})
    assert cache.get("KADIKÖY'DEKİ ECZANELER?")["cevap"] == {"sql": ESQL}

    db.write_bytes(b"v2 yeniden uretildi")  # boyut + değişme zamanı değişir
    os.utime(db, ns=(db.stat().st_atime_ns, db.stat().st_mtime_ns + 10**9))
    assert cache.get("Kadıköy'deki eczaneler") is None
    assert not list((tmp_path / "cache").glob("*.json"))  # eski kayıt silindi


def test_prompt_change_invalidates(tmp_path):
    cache, _ = make_cache(tmp_path, salt="eski prompt")
    cache.put("Kadıköy'deki eczaneler", {"sql": ESQL})
    newer, _ = make_cache(tmp_path, salt="yeni prompt")
    assert newer.get("Kadıköy'deki eczaneler") is None


def test_corrupt_file_is_a_miss(tmp_path):
    cache, _ = make_cache(tmp_path)
    cache.put("Kadıköy'deki eczaneler", {"sql": ESQL})
    next((tmp_path / "cache").glob("*.json")).write_text("{bozuk", encoding="utf-8")
    assert cache.get("Kadıköy'deki eczaneler") is None


def test_api_serves_example_from_cache_and_marks_it(tmp_path):
    c = make_client([(ESQL, "Kadıköy'deki eczaneleri listeledim.")])
    main.state["cache"], _ = make_cache(tmp_path)

    first = c.post("/api/ask", json={"soru": "Kadıköy'deki eczaneler"}).json()
    assert first["onbellek"] is False and len(c.fake_llm.calls) == 1

    second = c.post("/api/ask", json={"soru": "kadıköy'deki eczaneler?"}).json()
    assert len(c.fake_llm.calls) == 1  # LLM'e gidilmedi
    assert second["onbellek"] is True and second["onbellek_tarihi"]
    assert second["soru"] == "kadıköy'deki eczaneler?" and second["ilk_sure_ms"] == first["sure_ms"]
    assert second["sql"] == first["sql"] and second["sonuc"] == first["sonuc"]
    rec = json.loads(Path(main.settings.log_path).read_text(encoding="utf-8").splitlines()[-1])
    assert rec["onbellek"] is True


def test_api_never_caches_requests_with_location_or_history(tmp_path):
    c = make_client([(ESQL, "a"), (ESQL, "b"), (ESQL, "c"), (ESQL, "d")])
    main.state["cache"], _ = make_cache(tmp_path)
    konum = {"lon": 29.03, "lat": 40.99}
    gecmis = [{"soru": "önceki", "aciklama": "x"}]
    for body in ({"soru": "Kadıköy'deki eczaneler", "konum": konum},
                 {"soru": "Kadıköy'deki eczaneler", "gecmis": gecmis}):
        assert c.post("/api/ask", json=body).json()["onbellek"] is False
    assert not (tmp_path / "cache").exists()  # hiçbir şey yazılmadı
    # konumlu istek önbellekte bir kayıt olsa bile onu kullanmaz
    c.post("/api/ask", json={"soru": "Kadıköy'deki eczaneler"})
    assert c.post("/api/ask", json={"soru": "Kadıköy'deki eczaneler", "konum": konum}).json()["onbellek"] is False
    assert len(c.fake_llm.calls) == 4


def test_non_example_and_empty_results_are_not_cached(tmp_path):
    c = make_client([(ESQL, "a"), ("", "Bu veriyle cevaplanamıyor.")])
    main.state["cache"], _ = make_cache(tmp_path)
    c.post("/api/ask", json={"soru": "Üsküdar'daki eczaneler"})
    c.post("/api/ask", json={"soru": "Kadıköy'deki eczaneler"})  # sql="" → saklanmaz
    assert not (tmp_path / "cache").exists()


def test_examples_come_from_one_list():
    # Kartlar yalnızca app/main.py'de: endpoint onları döndürür, arayüzde ikinci bir liste yok.
    c = make_client([])
    assert c.get("/api/ornekler").json() == main.EXAMPLES
    assert len(main.EXAMPLES) == 8 and all(e["etiket"] and e["soru"] for e in main.EXAMPLES)
    html = (Path(main.WEB_DIR) / "index.html").read_text(encoding="utf-8")
    assert 'fetch("api/ornekler")' in html
    assert not any(e["soru"] in html for e in main.EXAMPLES)


def test_every_ui_example_is_cacheable(tmp_path):
    # Önbellek ısıtılınca boş ekrandaki her örnek kartın cevabı saklanabilmeli.
    cache, _ = make_cache(tmp_path)
    assert all(cache.eligible(q) for q in main.EXAMPLE_QUESTIONS)
    assert len({normalize(q) for q in main.EXAMPLE_QUESTIONS}) == len(main.EXAMPLE_QUESTIONS)


def test_fingerprint_survives_copying_the_database(tmp_path):
    """İmaja kopyalanan veritabanının değişme zamanı farklıdır; içerik aynıysa kayıtlar geçerli kalır."""
    cache, db = make_cache(tmp_path)
    cache.put("Kadıköy'deki eczaneler", {"sql": ESQL})
    kopya = tmp_path / "imaj"
    kopya.mkdir()
    (kopya / "istanbul.duckdb").write_bytes(db.read_bytes())
    os.utime(kopya / "istanbul.duckdb", ns=(0, 10**18))
    yeni = AnswerCache(tmp_path / "cache", kopya / "istanbul.duckdb", "prompt", [SORU])
    assert yeni.get("Kadıköy'deki eczaneler")["cevap"] == {"sql": ESQL}


def test_seed_copies_only_example_records_and_keeps_existing_ones(tmp_path):
    kaynak, _ = make_cache(tmp_path)
    ornek = main.EXAMPLE_QUESTIONS[0]
    kaynak.put(ornek, {"sql": "tohum"})
    kaynak.put(SORU, {"sql": ESQL})  # örnek olmayan soru: tohuma girse de kopyalanmamalı
    seed = tmp_path / "cache"

    hedef = tmp_path / "tmp-cache"
    c = AnswerCache(hedef, tmp_path / "istanbul.duckdb", "prompt", main.EXAMPLE_QUESTIONS, seed_dir=seed)
    assert [p.name for p in hedef.glob("*.json")] == [c._path(ornek).name]
    assert c.get(ornek)["cevap"] == {"sql": "tohum"}

    c.put(ornek, {"sql": "daha yeni"})  # açılışta var olan kayıt tohumla ezilmez
    c2 = AnswerCache(hedef, tmp_path / "istanbul.duckdb", "prompt", main.EXAMPLE_QUESTIONS, seed_dir=seed)
    assert c2.get(ornek)["cevap"] == {"sql": "daha yeni"}
    # tohum klasörü yoksa sessizce geçilir
    AnswerCache(tmp_path / "bos", tmp_path / "istanbul.duckdb", "prompt", main.EXAMPLE_QUESTIONS,
                seed_dir=tmp_path / "olmayan")


def test_seeded_example_is_served_without_llm(tmp_path):
    kaynak, _ = make_cache(tmp_path)
    ornek = main.EXAMPLE_QUESTIONS[1]
    kaynak.put(ornek, {"sql": ESQL, "sonuc": {"row_count": 1}, "sure_ms": 1234})
    c = make_client([])
    main.state["cache"] = AnswerCache(tmp_path / "tmp-cache", tmp_path / "istanbul.duckdb", "prompt",
                                      main.EXAMPLE_QUESTIONS, seed_dir=tmp_path / "cache")
    r = c.post("/api/ask", json={"soru": ornek})
    assert r.status_code == 200 and r.json()["onbellek"] is True
    assert c.fake_llm.calls == []
