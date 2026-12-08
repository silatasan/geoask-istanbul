"""API katmanını sahte DB + sahte LLM ile uçtan uca test eder (spatial eklenti gerektirmez)."""
from fastapi.testclient import TestClient

from app import main
from app.errors import QueryError
from app.llm import AnthropicBackend, SqlGenerator
from tests.test_llm_loop import FakeClient

FC = {"type": "FeatureCollection", "features": [
    {"type": "Feature", "geometry": {"type": "Point", "coordinates": [29.03, 40.99]},
     "properties": {"ad": "Moda Eczanesi", "mahalle": "Caferağa"}}]}


class FakeDB:
    def run(self, sql):
        if "olmayan_kolon" in sql:
            raise QueryError('Binder Error: Referenced column "olmayan_kolon" not found')
        return {"columns": ["ad", "mahalle"], "rows": [FC["features"][0]["properties"]],
                "row_count": 1, "truncated": False, "geojson": FC}


def make_client(answers):
    main.state["db"] = FakeDB()
    main.state["gen"] = SqlGenerator(AnthropicBackend("sys", "m", client=FakeClient(answers)), max_attempts=3)
    main.limiter.hits.clear()
    return TestClient(main.app)


def test_ask_happy_path_with_self_correction():
    c = make_client([
        ("SELECT olmayan_kolon, geom FROM poi", "ilk"),
        ("SELECT ad, mahalle, geom FROM poi WHERE kategori='eczane'", "Kadıköy'deki eczaneler."),
    ])
    r = c.post("/api/ask", json={"soru": "Kadıköy'deki eczaneler"})
    assert r.status_code == 200, r.text
    d = r.json()
    assert d["deneme"] == 2 and d["sonuc"]["row_count"] == 1
    assert d["sonuc"]["geojson"]["features"][0]["properties"]["ad"] == "Moda Eczanesi"


def test_unsafe_sql_is_never_executed():
    c = make_client([("DROP TABLE poi", "x")] * 3)
    r = c.post("/api/ask", json={"soru": "her şeyi sil"})
    assert r.status_code == 422
    assert "SELECT" in r.json()["detail"]["hatalar"][0]


def test_static_and_examples():
    c = make_client([])
    assert c.get("/api/ornekler").status_code == 200
    assert "GeoAsk" in c.get("/").text


def test_rate_limit():
    c = make_client([("SELECT ad, geom FROM poi", "ok")] * 3)
    main.limiter.per_hour = 2
    try:
        codes = [c.post("/api/ask", json={"soru": "test sorusu"}).status_code for _ in range(3)]
    finally:
        main.limiter.per_hour = 30
    assert codes[-1] == 429
