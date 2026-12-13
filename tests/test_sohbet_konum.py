"""Selamlaşma mesajları LLM'siz cevaplanır; konum yalnızca soru gerektirdiğinde istenir (cevap metnine bakılmaz)."""
import threading
import time
from types import SimpleNamespace

import pytest

from app import main
from app.config import settings
from app.llm import AnthropicBackend, SqlGenerator
from app.places import soruda_yer_var
from app.sohbet import KIMLIK, KONUM_ISTE, SELAM, TESEKKUR, konum_gerekli, sohbet_yaniti, yol_sorusu

from .test_api import KADIKOY, FakeDB, make_client
from .test_export_js import BROWSER
from .test_places import q  # noqa: F401 - küçük yer tabloları (Taksim, Moda, Kadıköy iskelesi, Caferağa...)

# Modelin cevabında "konum" geçiyor ama soru konum istemiyor: canlıdaki hata (2026-12-13)
KONUMLU_METIN = "Hayır, yatırım tavsiyesi değildir; mahallelerin hizmetlere göre konumunu karşılaştırır."
TAKIP = ["bu bir yatırım tavsiyesi midir", "bu bir yatırım tavsiyesi mi", "neden", "nasıl hesapladın"]
# Yakınlık sorulmuş, yer adı yok: konum istenir
KONUMLU_SORULAR = [
    "en yakın eczane", "en yakın eczane nerede", "En yakın 3 kafeyi göster", "Yakınımdaki eczaneler", "bana en yakın park",
    "bana yakın kafeler", "yakındaki parklar", "yakınlarda kafe var mı", "buraya en yakın metro", "evime en yakın market",
    "bulunduğum yerde okul var mı", "Etrafımda market var mı", "en yakın hastane nerede", "en yakın kültür merkezi",
    "acaba en yakın itfaiye nerede", "yine en yakın eczane", "en yakın Migros'un yeri", "en yakın eczaneye yol tarifi",
    "en yakın metroya nasıl giderim", "buradan Taksim'e nasıl giderim",
    # kişisel ifade: yer adı geçse de
    "Kadıköy'de bana en yakın eczane", "bana Kadıköy'de en yakın eczaneyi göster",
    "kadıköyde bana yakın kafeler", "Moda'da yakınımda kafe var mı",
    "Kadıköy'de yakınımdaki eczaneler", "Taksim'de bulunduğum yere en yakın metro", "Kadıköy'de konumuma en yakın park"]
# Yer adı var, dayanak yazılmış ya da soru yakınlık sormuyor: istenmez
KONUMSUZ_SORULAR = TAKIP + [
    "hi", "merhaba", "Kadıköy'de en yakın eczane", "kadıköyde en yakın eczane", "Kadıköy iskelesine en yakın eczane",
    "Taksim'e yakın metro ve tramvay durakları", "taksime en yakın eczane", "modaya en yakın kafe",
    "Moda'da yakındaki kafeler", "caferağada en yakın park", "cumhuriyet mahallesinde en yakın eczane",
    "Atlantis'e en yakın eczane", "Cevahir’de en yakın kafe", "galata kulesine en yakın metro", "metroya en yakın okullar",
    "birbirine en yakın iki okul", "en yakın hastaneye 2 km'den uzak mahalleler", "en yakın zamanda açılacak metro",
    "bana Kadıköy'deki kafeleri göster", "bana Taksim'e en yakın eczaneyi göster",
    "Kadıköy'deki eczaneler", "yatırım için en iyi konum neresi", "Kadıköy'de yeni eczane nereye açılmalı?",
    "Kadıköy iskelesine nasıl giderim?"]


@pytest.fixture
def istemci(q, monkeypatch):  # noqa: F811
    monkeypatch.setattr(FakeDB, "query", staticmethod(q), raising=False)
    return make_client


@pytest.mark.parametrize("metin,beklenen", [
    ("merhaba", SELAM), ("Merhabaaa!", SELAM), ("hi", SELAM), ("HI", SELAM), ("Selam, nasılsın?", SELAM),
    ("günaydın 😊", SELAM), ("İyi akşamlar", SELAM),
    ("teşekkürler", TESEKKUR), ("Çok teşekkür ederim!", TESEKKUR), ("sağ ol", TESEKKUR),
    ("sen kimsin", KIMLIK), ("Merhaba, sen kimsin?", KIMLIK), ("neler yapabiliyorsun?", KIMLIK),
])
def test_small_talk(metin, beklenen):
    assert sohbet_yaniti(metin) == beklenen


@pytest.mark.parametrize("metin", TAKIP + [
    "merhaba, Kadıköy'deki eczaneler", "olur", "evet", "tamam", "en yakın hastane", "Selamiçeşme'deki kafeler",
    "Kadıköy'de yeni eczane nereye açılmalı?", "Merhaba Mahallesi nerede", "çok", "Hey Cafe nerede"])
def test_questions_are_not_small_talk(metin):
    assert sohbet_yaniti(metin) is None


def test_greeting_text_is_the_requested_one():
    assert SELAM == ("Merhaba! İstanbul hakkında bir soru sorabilirsin, örneğin: "
                     "Kadıköy'de yeni eczane nereye açılmalı?")


@pytest.mark.parametrize("soru", ["hi", "merhaba", "teşekkürler", "sen kimsin"])
def test_small_talk_api_makes_no_llm_call(soru):
    c = make_client([])
    d = c.post("/api/ask", json={"soru": soru}).json()
    assert c.fake_llm.calls == []
    assert d["sohbet"] is True and d["konum_gerekli"] is False and d["rota"] is False and d["sonuc"] is None
    assert d["aciklama"] == sohbet_yaniti(soru)


@pytest.mark.parametrize("soru", TAKIP)
def test_follow_up_does_not_need_location(soru):
    c = make_client([("", KONUMLU_METIN)])
    gecmis = [{"soru": "nereden ev almak mantıklı istanbulda", "aciklama": "Mahalleleri sıraladım.", "sql": "SELECT 1",
               "satir_sayisi": 10}]
    d = c.post("/api/ask", json={"soru": soru, "gecmis": gecmis}).json()
    assert "konum" in d["aciklama"] and d["konum_gerekli"] is False and d["rota"] is False


@pytest.mark.parametrize("soru", KONUMLU_SORULAR)
def test_nearest_without_a_place_needs_location(q, soru):  # noqa: F811
    assert konum_gerekli(soru, None, lambda s: soruda_yer_var(q, s)) is True
    assert konum_gerekli(soru, KADIKOY, lambda s: soruda_yer_var(q, s)) is False


@pytest.mark.parametrize("soru", KONUMSUZ_SORULAR)
def test_named_place_or_no_proximity_needs_no_location(q, soru):  # noqa: F811
    assert konum_gerekli(soru, None, lambda s: soruda_yer_var(q, s)) is False


def test_places_are_looked_up_only_for_proximity_questions():
    def sorma(_):
        raise AssertionError("yer çözümlemesi çağrılmamalıydı")
    assert konum_gerekli("Kadıköy'deki eczaneler", None, sorma) is False


@pytest.mark.parametrize("soru", ["en yakın eczane", "yakınımdaki eczaneler", "en yakın eczaneye yol tarifi",
                                  "Kadıköy'de bana en yakın eczane"])
def test_api_asks_for_location_without_llm_call(istemci, soru):
    c = istemci([])
    d = c.post("/api/ask", json={"soru": soru}).json()
    assert c.fake_llm.calls == [] and d["konum_gerekli"] is True and d["sonuc"] is None and d["aciklama"] == KONUM_ISTE
    c = istemci([("SELECT ad, geom FROM poi", "Eczaneler.")])           # konum gelince soru modele gider
    d = c.post("/api/ask", json={"soru": soru, "konum": KADIKOY}).json()
    assert len(c.fake_llm.calls) == 1 and d["konum_gerekli"] is False and d["sonuc"]["row_count"] == 1


def test_api_named_place_goes_to_the_model(istemci):
    c = istemci([("SELECT ad, geom FROM poi", "Eczaneler.")])
    d = c.post("/api/ask", json={"soru": "Kadıköy'de en yakın eczane"}).json()
    assert len(c.fake_llm.calls) == 1 and d["konum_gerekli"] is False


def test_directions_without_start():
    c = make_client([("SELECT ad, geom FROM poi", "Rotayı hazırladım.", None, True)])   # hedef belli: rota alanı
    d = c.post("/api/ask", json={"soru": "Kadıköy iskelesine nasıl giderim?"}).json()
    assert d["rota"] is True and d["konum_gerekli"] is False
    assert yol_sorusu("Kadıköy iskelesine yürüyerek nasıl giderim?") and not yol_sorusu("en yakın ulaşım durağı hangisi")


def test_route_flag_needs_a_route_question():
    sonuc = ("SELECT ad, geom FROM poi", "Eczaneler.", None, True)     # model istenmeden rota = true dedi
    c = make_client([sonuc])
    assert c.post("/api/ask", json={"soru": "Kadıköy'deki eczaneler"}).json()["rota"] is False
    c = make_client([sonuc])                                           # yol tarifi önerisi kabul edildi
    gecmis = [{"soru": "eczaneler", "aciklama": "a", "oneri": "En yakın eczaneye yol tarifi al"}]
    assert c.post("/api/ask", json={"soru": "olur", "gecmis": gecmis}).json()["rota"] is True


# ---------------- gerçek sayfa ----------------
ISKELE = "SELECT p.ad, p.kategori, p.mahalle, p.geom FROM poi p WHERE p.kategori = 'iskele' LIMIT 1"
BEKLENEN_NOT = "Konum alınamadı. Haritaya dokunarak konumunu işaretleyebilirsin."


class _SahteModel:
    def __init__(self):
        self.sorular = []
        self.messages = SimpleNamespace(create=self._create)

    def _create(self, **kw):
        soru = kw["messages"][0]["content"].split("<yeni_mesaj>")[-1]
        self.sorular.append(soru)
        rota = "nasıl giderim" in soru
        inp = {"sql": ISKELE if rota else "", "explanation": KONUMLU_METIN, "baslik": "x", "rota": rota}
        return SimpleNamespace(content=[SimpleNamespace(type="tool_use", id="t", input=inp)])


@pytest.fixture(scope="module")
def sayfa():
    pw = pytest.importorskip("playwright.sync_api")
    from pathlib import Path
    if not BROWSER or not Path(settings.db_path).exists():
        pytest.skip("tarayıcı ya da veritabanı yok")
    import uvicorn
    eski, eski_log = dict(main.state), main._log
    main._log = lambda *_a, **_k: None
    srv = uvicorn.Server(uvicorn.Config(main.app, host="127.0.0.1", port=0, log_level="error"))
    th = threading.Thread(target=srv.run, daemon=True)
    th.start()
    for _ in range(600):
        if srv.started or not th.is_alive():
            break
        time.sleep(0.1)
    assert srv.started
    model = _SahteModel()
    main.state["gen"] = SqlGenerator(AnthropicBackend("sys", "m", client=model))
    main.state["cache"] = None
    taban = f"http://127.0.0.1:{srv.servers[0].sockets[0].getsockname()[1]}/"
    with pw.sync_playwright() as p:
        b = p.chromium.launch(executable_path=BROWSER, headless=True)

        def ac():
            main.limiter.hits.clear()
            model.sorular.clear()
            pg = b.new_page(viewport={"width": 1280, "height": 800}, reduced_motion="reduce")
            # Tarayıcı konumu: istekler sayılır, konumBitir() ile "alınamadı" hatası verilir
            pg.add_init_script("""window.konumIstek = []; Object.defineProperty(navigator, 'geolocation', { value: {
              getCurrentPosition: (ok, hata) => window.konumIstek.push(hata) } });
              window.konumBitir = () => window.konumIstek[0]({ code: 2 });""")
            pg.goto(taban)
            if not pg.evaluate("typeof maplibregl !== 'undefined'"):
                pytest.skip("MapLibre yüklenemedi (ağ yok)")
            return pg
        yield SimpleNamespace(ac=ac, model=model)
        b.close()
    srv.should_exit = True
    th.join(10)
    main._log = eski_log
    main.state.clear()
    main.state.update(eski)


def _yaz(pg, soru):
    pg.fill("#q", soru)
    pg.press("#q", "Enter")


def _cevap_bekle(pg, n):
    pg.wait_for_function(f"turns.length === {n} && turns[{n - 1}].data && !busy", timeout=60000)
    pg.wait_for_timeout(200)


DURUM = "[konumIstek.length, picking, $('loc-note').textContent]"


def test_page_chat_and_follow_up_never_ask_for_location(sayfa):
    pg = sayfa.ac()
    for i, soru in enumerate(TAKIP + ["hi", "sen kimsin", "teşekkürler"], 1):
        _yaz(pg, soru)
        _cevap_bekle(pg, i)
        assert pg.evaluate(DURUM) == [0, False, ""], soru
    assert len(sayfa.model.sorular) == len(TAKIP)          # sohbet mesajları modele gitmedi
    assert pg.locator(".ans").nth(4).inner_text().strip().endswith(SELAM)
    assert pg.evaluate("historyPayload().some((t) => t.soru === 'hi')") is False
    pg.close()


def test_page_asks_for_location_when_question_needs_it(sayfa):
    pg = sayfa.ac()
    _yaz(pg, "yakınımdaki eczaneler")
    pg.wait_for_function("konumIstek.length === 1")
    pg.evaluate("konumBitir()")
    pg.wait_for_function("bekleyenSoru === 'yakınımdaki eczaneler'")
    assert pg.evaluate(DURUM) == [1, True, BEKLENEN_NOT]
    assert sayfa.model.sorular == []                       # konum gelmeden soru gönderilmez
    _yaz(pg, "merhaba")                                    # vazgeçildi: bekleyen istek düşer
    _cevap_bekle(pg, 1)
    assert pg.evaluate("[picking, bekleyenSoru, $('loc-note').textContent]") == [False, None, ""]
    pg.close()


def test_page_late_location_error_does_not_interrupt_new_message(sayfa):
    pg = sayfa.ac()
    _yaz(pg, "yakınımdaki eczaneler")
    pg.wait_for_function("konumIstek.length === 1")
    _yaz(pg, "hi")
    _cevap_bekle(pg, 1)
    pg.evaluate("konumBitir()")                            # 10 sn sonra gelen zaman aşımı
    pg.wait_for_timeout(200)
    assert pg.evaluate("[picking, bekleyenSoru, $('loc-note').textContent]") == [False, None, ""]
    pg.close()


def test_page_directions_without_start_ask_for_location(sayfa):
    pg = sayfa.ac()
    _yaz(pg, "Kadıköy iskelesine nasıl giderim?")
    pg.wait_for_function("konumIstek.length === 1", timeout=60000)
    pg.close()


def test_page_resends_question_with_location(sayfa):
    pg = sayfa.ac()
    govde = []
    pg.on("request", lambda r: govde.append(r.post_data_json) if r.url.endswith("/api/ask") else None)
    _yaz(pg, "en yakın eczane")
    pg.wait_for_function("konumIstek.length === 1")
    assert pg.evaluate("[turns.length, $('intro').style.display]") == [0, ""]      # cevapsız tur akışta kalmaz
    pg.evaluate("konumBitir()")
    pg.wait_for_function("picking && bekleyenSoru === 'en yakın eczane'")
    pg.evaluate("setLocation(29.024, 40.9915)")
    _cevap_bekle(pg, 1)
    assert [bool(g.get("konum")) for g in govde] == [False, True] and len(sayfa.model.sorular) == 1
    pg.close()


def test_page_does_not_loop_when_location_is_outside_istanbul(sayfa):
    pg = sayfa.ac()
    pg.evaluate("setLocation(32.85, 39.93)")
    _yaz(pg, "en yakın eczane")
    pg.wait_for_function("picking && bekleyenSoru === 'en yakın eczane'")
    pg.wait_for_timeout(400)
    assert pg.evaluate("[turns.length, busy, konumIstek.length]") == [0, False, 0] and sayfa.model.sorular == []
    pg.close()


@pytest.mark.parametrize("w,h", [(390, 844), (360, 780)])
@pytest.mark.parametrize("sayfa_acik", [True, False])
def test_mobile_info_box_is_not_covered(sayfa, w, h, sayfa_acik):
    """Sonuç noktasının bilgi kutusu, nokta kartın hemen altında ya da sohbet sayfasının hemen üstündeyken de görünür."""
    pg = sayfa.ac()
    pg.set_viewport_size({"width": w, "height": h})
    _yaz(pg, "Kadıköy iskelesine nasıl giderim?")
    pg.wait_for_function("mapReady && current && current.fc.features.length === 1 && !akis", timeout=60000)
    pg.evaluate(f"setPicking(false); setSheet({str(sayfa_acik).lower()})")
    for kenar in ("top", "bottom"):
        for x in (20, w - 20):
            pg.evaluate("""([kenar, x]) => {
              pinPopup.remove();
              const a = gorunenAlan(), f = current.fc.features[0], c = f.geometry.coordinates;
              const p = map.project(c), h = map.getContainer().getBoundingClientRect();
              map.panBy([p.x + h.left - x, p.y + h.top - (kenar === "top" ? a.top + 5 : a.bottom - 5)], { duration: 0 });
              pin(f, c); }""", [kenar, x])
            pg.wait_for_timeout(500)
            assert pg.evaluate("""() => {
              const r = document.querySelector(".maplibregl-popup-content").getBoundingClientRect();
              return [[r.left + 5, r.top + 5], [r.right - 5, r.top + 5], [r.left + 5, r.bottom - 5], [r.right - 5, r.bottom - 5]]
                .every(([x, y]) => { const e = document.elementFromPoint(x, y); return !!e && !!e.closest(".maplibregl-popup"); });
            }"""), (kenar, x)
    pg.close()
