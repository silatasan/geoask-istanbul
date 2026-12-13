"""Sade dil: normal modda teknik ifade (app/sade.py YASAKLI) geçmez; ?gelistirici=1'de teknik bilgiler durur.

Sayfa testleri gerçek veritabanı ve gerçek arayüzle çalışır, LLM sahtedir. Playwright, Edge/Chrome, veritabanı ya da
ağ (MapLibre CDN) yoksa atlanır."""
import re
import threading
import time
from types import SimpleNamespace
from urllib.parse import quote

import pytest

from app import hotspot as hs
from app import main
from app import site_selection as ss
from app.config import settings
from app.llm import AnthropicBackend, SqlGenerator, build_system_prompt
from app.sade import sirala, temizle, yasakli_ifadeler
from tests.test_export_js import BROWSER


# ---------------- modelin metni ----------------
@pytest.mark.parametrize("metin,beklenen", [
    ("En yakın eczaneleri sıraladım.", "En yakın eczaneleri sıraladım."),
    ("Moda'ya kuş uçuşu 500 m içindeki eczaneler.", "Moda'ya 500 m içindeki eczaneler."),
    ("Kuş uçuşu mesafeye göre sıraladım.", "Mesafeye göre sıraladım."),
    ("En yakın hastaneye mesafe (kuş uçuşu, m)", "En yakın hastaneye mesafe"),
    ("Kafeler Moda'da toplanmış. Moran's I = 0,42, p-değeri 0,001.", "Kafeler Moda'da toplanmış."),
    ("Gi* z skoru yüksek.", ""),
    ("İstatistiksel olarak anlamlı bir fark var.", "Belirgin bir fark var."),
    ("Güven Eczanesi Kadıköy'de.", "Güven Eczanesi Kadıköy'de."),   # ad, güven düzeyi değil
    ("", ""), (None, None),
])
def test_temizle(metin, beklenen):
    assert temizle(metin) == beklenen
    assert not yasakli_ifadeler(temizle(metin))


def test_yasakli_liste():
    for m in ("Moran's I", "p-değeri", "p değeri", "z skoru", "z-skoru", "Gi*", "%99 güven", "H3", "5 hücre",
              "istatistiksel olarak anlamlı", "kuş uçuşu", "Kuş uçuşu", "FDR", "permütasyon"):
        assert yasakli_ifadeler(m), m
    assert sirala(["A"]) == "A" and sirala(["A", "B", "C"]) == "A, B ve C" and sirala([]) == ""


def test_prompt_is_plain():
    p = build_system_prompt("")
    assert "kuş uçuşu" not in p and "The reader knows nothing about GIS" in p
    assert "en çok nerede toplanmış" in p and "ne durumda" in p and "nerelerde okul eksik" in p


# ---------------- sunucunun metni ----------------
def _adet_cumle(s):
    return len(re.findall(r"[.!?](?:\s|$)", s))


def test_server_texts_are_plain():
    m = [{"mahalle": f"{x} Mahallesi", "ilce": "Kadıköy"} for x in "ABCD"]
    metinler = []
    for kat in hs.KATEGORILER:
        for ilce in ("Kadıköy", None):
            for liste in (m, []):
                metinler += [hs.sade_sicak(kat, o, liste, liste, ilce) for o in hs.OLCULER]
                metinler.append(hs.sade_acik(kat, liste, 18231, ilce))
    for ilce in ("Kadıköy", None):
        metinler += [{"baslik": "x", **ss.sade_cevap(a, ilce)} for a in (m, m[:1], [])]
    for t in metinler:
        cevap = f"{t['cevap']} {t['ek'] or ''}".strip()
        assert not yasakli_ifadeler(f"{t['baslik']} {cevap}"), t
        assert 1 <= _adet_cumle(cevap) <= 3, cevap
    s = hs.sade_sicak("kafe", "yogunluk", m, [], "Kadıköy")
    assert s["cevap"] == "Kadıköy'de kafeler en çok A, B ve C çevresinde toplanmış." and s["ek"] is None
    assert hs.sade_acik("park", m, 18231, "Esenyurt")["ek"] == "Park eksik olan yerlerde yaklaşık 18.000 kişi yaşıyor."
    assert ss.sade_cevap(m, "Kadıköy") == {"cevap": "En uygun yer: A Mahallesi.",
                                           "ek": "Ardından B ve C geliyor. Bu bir öneri, kesin karar değil."}


def test_saturation_warning_is_plain():
    d = ss.doygunluk("eczane", 517, 483_000, 5040, 15_750_000, 253, ilce="Kadıköy")
    assert d["sade"] == "Kadıköy'de eczane zaten çok: 10 bin kişiye 10,7 eczane, İstanbul ortalaması 3,2."
    assert "doygun" in d["metin"]   # teknik hali geliştirici modunda
    d = ss.doygunluk("market", 10, 100_000, 3971, 15_750_000, 40, ilce="Şile")
    assert d["sade"].endswith("En uygun yerin bile 40 m yakınında market var.")
    assert ss.doygunluk("market", 1, 988826, 3971, 15_750_000, 1035, ilce="Esenyurt")["sade"] is None


# ---------------- gerçek sayfa ----------------
KARNE = ("SELECT k.ad, k.ilce, k.erisim_skoru AS deger, k.istanbul_sira, k.ilce_sira, k.hastane_m, k.rayli_m, k.geom "
         "FROM mahalle_karnesi k WHERE k.ad_norm = norm('Caferağa') AND k.ilce_norm = norm('Kadıköy')")
OKUL = ("SELECT o.ad, o.kategori, o.mahalle, o.geom FROM poi o WHERE o.kategori = 'okul' AND o.ilce_norm = "
        "norm('Beşiktaş') AND EXISTS (SELECT 1 FROM poi m WHERE m.kategori = 'metro_istasyonu' AND "
        "ST_DWithin(o.geom_m, m.geom_m, 500))")
ILCE = ("SELECT i.ad, ROUND(COUNT(p.id) * 10000.0 / i.nufus, 2) AS deger, COUNT(p.id) AS eczane_sayisi, i.nufus, i.geom "
        "FROM ilceler i LEFT JOIN poi p ON p.ilce_id = i.id AND p.kategori = 'eczane' WHERE i.nufus > 0 "
        "GROUP BY i.id, i.ad, i.nufus, i.geom")
DURAK = ("SELECT p.ad, p.kategori, p.mahalle, ROUND(ST_Distance(p.geom_m, r.geom_m)) AS mesafe_m, p.geom FROM poi p, "
         "poi r WHERE r.id = (SELECT MIN(id) FROM poi WHERE kategori = 'iskele') AND p.kategori = 'eczane' "
         "ORDER BY mesafe_m LIMIT 4")
TEK = DURAK.replace("LIMIT 4", "LIMIT 1")
# Ham kolon adları: karnenin bütün kolonları ve modelin uydurabileceği takma adlar
KARNE_TUM = ("SELECT k.*, k.eczane_m AS en_yakin_eczane_m, k.park_sayisi AS cocuk_parki_sayisi, 'suburb' AS tur, "
             "'metro_istasyonu' AS ulasim_turu FROM mahalle_karnesi k WHERE k.ilce_norm = norm('Kadıköy')")
YERLER = "SELECT y.ad, y.tur, y.geom FROM yerler y WHERE y.ilce_norm = norm('Kadıköy')"
KATLAR = "SELECT p.ad, p.kategori, p.geom FROM poi p WHERE p.kategori IN ('metro_istasyonu', 'iskele', 'tramvay_duragi')"
# Sahte model bilerek teknik konuşur: sunucu ve arayüz ayıklamalı
TEKNIK = "Kuş uçuşu 500 m aldım. Gi* z skoru ve p-değeri H3 hücresi başına hesaplandı."
CEVAPLAR = {
    "Kadıköy'de yeni eczane nereye açılmalı?": {"analiz": {"tur": "yer_secimi", "kategori": "eczane", "ilce": "Kadıköy"}},
    "Kadıköy'de kafeler en çok nerede toplanmış?": {"analiz": {"tur": "sicak_nokta", "kategori": "kafe", "ilce": "Kadıköy"}},
    "Esenyurt'ta nerelerde park eksik?": {"analiz": {"tur": "hizmet_acigi", "kategori": "park", "ilce": "Esenyurt"}},
    "İstanbul'da nüfusa göre eczaneler nerede toplanmış?": {
        "analiz": {"tur": "sicak_nokta", "kategori": "eczane", "ilce": "", "olcu": "nufus"}},
    "Caferağa diğer mahallelere göre ne durumda?": {"sql": KARNE, "deger_etiketi": "Erişim skoru (0–100)"},
    "Beşiktaş'ta metroya 500 metreden yakın okullar": {"sql": OKUL},
    "İlçelerde nüfusa göre ne kadar eczane var?": {"sql": ILCE, "deger_etiketi": "10 bin kişiye eczane (kuş uçuşu)"},
    "İskele yakınındaki eczaneler listesi": {"sql": DURAK},
    "İskeleye en yakın tek eczane hangisi": {"sql": TEK},
    "Kadıköy mahallelerinin bütün bilgileri": {"sql": KARNE_TUM, "deger_etiketi": "erisim_skoru"},
    "Kadıköy mahallelerinin erişim sıralaması": {"sql": KARNE_TUM.replace("SELECT ", "SELECT k.erisim_skoru AS deger, "),
                                                  "deger_etiketi": "erisim_skoru"},
    "Kadıköy'deki semt ve meydanlar": {"sql": YERLER},
    "İstanbul'daki iskele ve raylı duraklar": {"sql": KATLAR},
}


class _SahteModel:
    def __init__(self):
        self.messages = SimpleNamespace(create=self._create)

    def _create(self, **kw):
        soru = kw["messages"][0]["content"].split("<yeni_mesaj>")[-1]   # geçmişteki sorular sayılmaz
        c = next(v for k, v in CEVAPLAR.items() if k in soru)
        inp = {"sql": "", "explanation": TEKNIK, "baslik": "Sonuç (kuş uçuşu)", **c}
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
    main.state["gen"] = SqlGenerator(AnthropicBackend("sys", "m", client=_SahteModel()))
    main.state["cache"] = None
    taban = f"http://127.0.0.1:{srv.servers[0].sockets[0].getsockname()[1]}/"
    with pw.sync_playwright() as p:
        b = p.chromium.launch(executable_path=BROWSER, headless=True)
        yield SimpleNamespace(browser=b, taban=taban)
        b.close()
    srv.should_exit = True
    th.join(10)
    main._log = eski_log
    main.state.clear()
    main.state.update(eski)


def _ac(sayfa, soru, gelistirici):
    main.limiter.hits.clear()
    pg = sayfa.browser.new_page(viewport={"width": 1280, "height": 800}, reduced_motion="reduce")
    pg.goto(f"{sayfa.taban}?q={quote(soru)}" + ("&gelistirici=1" if gelistirici else ""))
    if not pg.evaluate("typeof maplibregl !== 'undefined'"):
        pytest.skip("MapLibre yüklenemedi (ağ yok)")
    pg.wait_for_function("turns.length && (turns[0].state || turns[0].ans.classList.contains('err')) && !busy",
                         timeout=60000)
    if pg.evaluate("!!turns[0].state"):   # kart, lejant ve işaretler harita hazır olunca çizilir
        pg.wait_for_selector("#card.show", timeout=60000)
    return pg


# Ekrandaki her şey: metin, title / aria-label, açık liste ve bütün kartların (popup) içeriği
TOPLA = """() => {
  const st = turns[0].state, out = [];
  if (!st) return ["CEVAP YOK: " + turns[0].ans.textContent];
  listOpen = true; renderList(st);
  const ekle = (n) => {
    const w = document.createTreeWalker(n, NodeFilter.SHOW_TEXT);
    while (w.nextNode()) if (!["SCRIPT", "STYLE"].includes(w.currentNode.parentNode.nodeName)) out.push(w.currentNode.data);
    [n, ...n.querySelectorAll("[title],[aria-label]")].forEach((e) => out.push(e.title || "", e.getAttribute("aria-label") || ""));
  };
  ekle(document.body);
  st.fc.features.forEach((f) => { ekle(tipFor(f, true)); ekle(tipFor(f, false)); });
  if (st.analiz) st.analiz.hucreler.features.slice(0, 50).forEach((f) => ekle(ysTip(f.properties, false)));
  return [...new Set(out.map((x) => x.trim()).filter(Boolean))];
}"""


# Ham ad: alt çizgili kod, Türkçe harfsiz kolon sözcüğü, küçük harfle başlayan "istanbul" ya da OSM'nin İngilizce türü
HAM_AD = re.compile(r"[a-z0-9]+_[a-z0-9_]+|\b(?:istanbul|sira|sirasi|sayi|sayisi|nufus|ilce|yogunluk|erisim|saglik|yakin|"
                    r"uzaklik|rayli|ulasim|turu|duragi|deger|universite|suburb|quarter|locality|square|neighbourhood)\b")


def test_raw_name_pattern():
    assert all(HAM_AD.search(m) for m in ("istanbul sira", "eczane_m", "Eczane sayisi", "suburb"))
    assert not any(HAM_AD.search(m) for m in ("İstanbul sırası", "Eczane sayısı", "En yakın eczane", "Nüfus", "253 m"))


@pytest.mark.parametrize("soru", CEVAPLAR)
def test_normal_mode_has_no_technical_terms(sayfa, soru):
    pg = _ac(sayfa, soru, False)
    if "Caferağa" in soru:
        pg.wait_for_selector("#kr-body .kr-note")
    metinler = pg.evaluate(TOPLA)
    assert not metinler[0].startswith("CEVAP YOK"), metinler
    kotu = {m: yasakli_ifadeler(m) for m in metinler if yasakli_ifadeler(m)}
    assert not kotu, kotu
    ham = [m for m in metinler if HAM_AD.search(m)]
    assert not ham, ham
    # bilgi kutusu ve lejant etiketleri büyük harfle başlar ("kategori" değil "Kategori")
    kucuk = pg.evaluate("""() => { const st = turns[0].state, d = document.createElement("div");
      st.fc.features.slice(0, 50).forEach((f) => d.appendChild(tipFor(f, true)));
      return [...d.querySelectorAll(".tip-r span:first-child, .tip-m span"), ...document.querySelectorAll("#legend .lg-label, #legend .lg-row span")]
        .map((e) => e.textContent).filter((t) => /^[a-zçğıöşü]/.test(t)); }""")
    assert kucuk == []
    assert pg.locator(".ans-steps, .lg-yontem, .ys-why, .ans-meta").count() == 0
    if "analiz" in CEVAPLAR[soru]:
        assert pg.locator("#res-list .sub").count() == 0
    cevap = " ".join(pg.locator(".ans > .summary, .ans > .prose").all_text_contents())
    assert _adet_cumle(cevap) <= 4, cevap
    pg.close()


@pytest.mark.parametrize("soru,beklenen", [
    (list(CEVAPLAR)[0], ["H3 hücresi puanlandı", "Doygunluk uyarısı", "kuş uçuşu", "kişi · en yakın eczane", "Aday hücre"]),
    (list(CEVAPLAR)[1], ["Moran's I", "Gi* z-skoru", "%99 güven", "permütasyon", "FDR", "hücrelere dağıtıldı",
                         "Sıcak nokta analizi: kafeler"]),
    (list(CEVAPLAR)[2], ["açık hücre", "yerel Moran I", "Hizmet açığı: park", "Yöntem ve sınırlamalar"]),
    (list(CEVAPLAR)[4], ["kuş uçuşu", "ampirik Bayes", "medyan"]),
])
def test_developer_mode_keeps_technical_details(sayfa, soru, beklenen):
    pg = _ac(sayfa, soru, True)
    if "Caferağa" in soru:
        pg.wait_for_selector("#kr-body .kr-note")
    hepsi = "\n".join(pg.evaluate(TOPLA))
    assert [b for b in beklenen if b not in hepsi] == []
    assert pg.locator(".ans-steps li").count() > 0 and pg.locator(".ans-meta").count() == 1
    pg.close()


def test_scorecard_panel_closes_with_new_question(sayfa):
    sorular = list(CEVAPLAR)
    pg = _ac(sayfa, sorular[4], False)
    pg.wait_for_selector("#kr-body .kr-note")
    assert "arasında" in pg.locator(".ans > .summary").text_content()
    pg.evaluate("(q) => { ask(q); }", sorular[5])
    assert pg.evaluate("[karneId, mahSelId, $('karne').classList.contains('show')]") == [None, None, False]
    pg.wait_for_function("turns.length === 2 && turns[1].state && !busy", timeout=60000)
    pg.wait_for_timeout(500)
    assert pg.evaluate("[karneId, $('karne').classList.contains('show')]") == [None, False]
    # yanıt beklenirken haritadan açılan karne de yeni cevapla kapanır
    pg.evaluate("(q) => { ask(q); openKarne(1); }", sorular[7])
    pg.wait_for_function("turns.length === 3 && turns[2].state && !busy", timeout=60000)
    assert pg.evaluate("karneId") is None
    pg.close()


def test_scorecard_info_box_is_a_sentence(sayfa):
    pg = _ac(sayfa, list(CEVAPLAR)[4], False)
    assert pg.evaluate("[...tipFor(current.fc.features[0], true).querySelectorAll('.tip-r')].map((e) => e.textContent)") == [
        "İstanbul'daki 961 mahalle içinde 37. sırada", "Kadıköy ilçesindeki mahalleler içinde 7. sırada"]
    # karne tablosunun bütün kolonları okunur etikete çevrilir
    etiket = pg.evaluate("(cs) => cs.filter((c) => !gizliKolon(c)).map((c) => colLabel(c))", _karne_kolonlari())
    assert [e for e in etiket if HAM_AD.search(e) or e[0].islower()] == []
    assert {"En yakın eczane", "En yakın raylı ulaşım", "10 bin kişiye sağlık kurumu", "Okul sayısı"} <= set(etiket)
    pg.close()


def _karne_kolonlari():
    import duckdb
    con = duckdb.connect(str(settings.db_path), read_only=True)
    ad = [r[0] for r in con.execute("SELECT column_name FROM information_schema.columns WHERE table_name IN "
                                    "('mahalle_karnesi', 'mahalleler', 'ilceler', 'poi', 'yerler')").fetchall()]
    con.close()
    return [a for a in dict.fromkeys(ad) if not a.startswith("geom")]


def test_neighbourhood_count_matches_page():
    import duckdb
    from pathlib import Path
    if not Path(settings.db_path).exists():
        pytest.skip("veritabanı yok")
    html = (main.WEB_DIR / "index.html").read_text(encoding="utf-8")
    con = duckdb.connect(str(settings.db_path), read_only=True)
    n = con.execute("SELECT COUNT(erisim_skoru) FROM mahalle_karnesi").fetchone()[0]
    con.close()
    assert f"const MAHALLE_SAYISI = {n};" in html
