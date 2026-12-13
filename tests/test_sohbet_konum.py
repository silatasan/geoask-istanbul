"""Selamlaşma mesajları LLM'siz cevaplanır; konum yalnızca soru gerektirdiğinde istenir (cevap metnine bakılmaz)."""
import threading
import time
from types import SimpleNamespace

import pytest

from app import main
from app.config import settings
from app.llm import AnthropicBackend, SqlGenerator
from app.sohbet import KIMLIK, SELAM, TESEKKUR, konum_gerekli, konum_sorusu, sohbet_yaniti, yol_sorusu

from .test_api import KADIKOY, make_client
from .test_export_js import BROWSER

# Modelin cevabında "konum" geçiyor ama soru konum istemiyor: canlıdaki hata (2026-12-13)
KONUMLU_METIN = "Hayır, yatırım tavsiyesi değildir; mahallelerin hizmetlere göre konumunu karşılaştırır."
TAKIP = ["bu bir yatırım tavsiyesi midir", "bu bir yatırım tavsiyesi mi", "neden", "nasıl hesapladın"]
KONUMLU_SORULAR = ["Yakınımdaki eczaneler", "bana en yakın park", "bana yakın kafeler", "bulunduğum yerde okul var mı",
                   "buradan Taksim'e nasıl giderim", "Etrafımda market var mı"]
KONUMSUZ_SORULAR = TAKIP + ["hi", "Kadıköy'deki eczaneler", "Taksim'e yakın metro ve tramvay durakları",
                            "yatırım için en iyi konum neresi", "Kadıköy'de yeni eczane nereye açılmalı?"]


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


def test_question_about_own_position_needs_location():
    c = make_client([("", "Bunun için konumuna ihtiyacım var.")])
    assert c.post("/api/ask", json={"soru": "yakınımdaki eczaneler"}).json()["konum_gerekli"] is True
    c = make_client([("", "Bulunamadı.")])
    assert c.post("/api/ask", json={"soru": "yakınımdaki eczaneler", "konum": KADIKOY}).json()["konum_gerekli"] is False


def test_directions_without_start():
    c = make_client([("", "Bunun için konumuna ihtiyacım var.")])     # hedef de konuma bağlı
    assert c.post("/api/ask", json={"soru": "en yakın eczaneye yol tarifi"}).json()["konum_gerekli"] is True
    c = make_client([("SELECT ad, geom FROM poi", "Rotayı hazırladım.", None, True)])   # hedef belli: rota alanı
    d = c.post("/api/ask", json={"soru": "Kadıköy iskelesine nasıl giderim?"}).json()
    assert d["rota"] is True and d["konum_gerekli"] is False


def test_route_flag_needs_a_route_question():
    sonuc = ("SELECT ad, geom FROM poi", "Eczaneler.", None, True)     # model istenmeden rota = true dedi
    c = make_client([sonuc])
    assert c.post("/api/ask", json={"soru": "Kadıköy'deki eczaneler"}).json()["rota"] is False
    c = make_client([sonuc])                                           # yol tarifi önerisi kabul edildi
    gecmis = [{"soru": "eczaneler", "aciklama": "a", "oneri": "En yakın eczaneye yol tarifi al"}]
    assert c.post("/api/ask", json={"soru": "olur", "gecmis": gecmis}).json()["rota"] is True


def test_location_words():
    assert all(konum_sorusu(q) for q in KONUMLU_SORULAR)
    assert not any(konum_sorusu(q) or konum_gerekli(q, None, False) for q in KONUMSUZ_SORULAR)
    assert yol_sorusu("Kadıköy iskelesine yürüyerek nasıl giderim?") and not yol_sorusu("en yakın ulaşım durağı hangisi")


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


def test_page_and_server_agree_on_location_words(sayfa):
    pg = sayfa.ac()
    sorular = KONUMLU_SORULAR + KONUMSUZ_SORULAR
    assert pg.evaluate("(qs) => qs.map(konumSorusu)", sorular) == [konum_sorusu(q) for q in sorular]
    pg.close()
