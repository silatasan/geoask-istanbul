"""İstemci adresi (X-Forwarded-For'un en sağı) ve tüm kullanıcılar için günlük LLM çağrısı sınırı."""
from datetime import timedelta

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from starlette.requests import Request

from app import main
from app.limits import GUNLUK_SINIR_MESAJI, GunlukSinir, istemci_adresi
from app.ogc import make_router
from tests.test_api import make_client
from tests.test_cache import ESQL, SORU, make_cache


def istek(xff: str | None = None, client=("198.51.100.9", 1234)) -> Request:
    headers = [(b"x-forwarded-for", xff.encode())] if xff is not None else []
    return Request({"type": "http", "headers": headers, "client": client})


def test_client_address_is_the_rightmost_forwarded_value():
    assert istemci_adresi(istek("203.0.113.7")) == "203.0.113.7"
    # Soldakiler istemcinin kendi yazdığı değerler; ingress gerçek adresi sona ekler
    assert istemci_adresi(istek("1.1.1.1, 2.2.2.2,203.0.113.7 ")) == "203.0.113.7"


def test_client_address_falls_back_to_the_connection():
    assert istemci_adresi(istek()) == "198.51.100.9"
    assert istemci_adresi(istek("")) == "198.51.100.9"
    assert istemci_adresi(istek(" , ")) == "198.51.100.9"
    assert istemci_adresi(istek(client=None)) == "?"


@pytest.fixture
def sinirsiz_gun(monkeypatch):
    monkeypatch.setattr(main, "gunluk_llm", GunlukSinir(0))


def test_spoofed_forwarded_for_cannot_bypass_the_hourly_limit(monkeypatch, sinirsiz_gun):
    c = make_client([("SELECT ad, geom FROM poi", "ok")] * 4)
    monkeypatch.setattr(main.limiter, "per_hour", 2)
    codes = [c.post("/api/ask", json={"soru": "test sorusu"},
                    headers={"x-forwarded-for": f"10.0.0.{i}, 203.0.113.7"}).status_code for i in range(3)]
    assert codes == [200, 200, 429]
    # başka bir gerçek adres kendi sınırına sahip
    r = c.post("/api/ask", json={"soru": "test sorusu"}, headers={"x-forwarded-for": "10.0.0.1, 203.0.113.8"})
    assert r.status_code == 200


def test_analysis_and_ogc_limits_use_the_same_address():
    app = FastAPI()
    app.include_router(make_router(lambda: None, main.RateLimiter(2, "sınır")))
    c = TestClient(app)
    codes = [c.get("/ogc/conformance", headers={"x-forwarded-for": f"10.0.0.{i}, 203.0.113.7"}).status_code
             for i in range(3)]
    assert codes == [200, 200, 429]


def test_daily_cap_counts_and_resets_on_a_new_day(monkeypatch):
    s = GunlukSinir(3)
    s.check()
    s.add(2)
    s.check()
    s.add(1)
    with pytest.raises(Exception) as e:
        s.check()
    assert e.value.status_code == 429 and e.value.detail == GUNLUK_SINIR_MESAJI
    s.gun = s.gun - timedelta(days=1)  # gece yarısı geçti
    s.check()
    assert s.sayi == 0
    GunlukSinir(0).add(10**6)  # 0 = sınır yok
    GunlukSinir(0).check()


def test_daily_cap_blocks_new_questions_but_cached_answers_still_work(monkeypatch, tmp_path):
    c = make_client([(ESQL, "Kadıköy'deki eczaneler."), ("SELECT ad, geom FROM poi", "ok")])
    monkeypatch.setattr(main, "gunluk_llm", GunlukSinir(2))
    main.state["cache"], _ = make_cache(tmp_path)

    assert c.post("/api/ask", json={"soru": SORU}).json()["onbellek"] is False  # 1. LLM çağrısı, önbelleğe girdi
    assert c.post("/api/ask", json={"soru": "test sorusu"}).status_code == 200  # 2. çağrı: sınır doldu
    r = c.post("/api/ask", json={"soru": "başka bir soru"})
    assert r.status_code == 429 and r.json()["detail"] == GUNLUK_SINIR_MESAJI
    assert len(c.fake_llm.calls) == 2  # sınır dolunca LLM'e gidilmedi

    cached = c.post("/api/ask", json={"soru": SORU})
    assert cached.status_code == 200 and cached.json()["onbellek"] is True


def test_failed_questions_count_toward_the_daily_cap(monkeypatch):
    c = make_client([("DROP TABLE poi", "x")] * 3)
    monkeypatch.setattr(main, "gunluk_llm", GunlukSinir(100))
    assert c.post("/api/ask", json={"soru": "her şeyi sil"}).status_code == 422
    assert main.gunluk_llm.sayi >= 1
