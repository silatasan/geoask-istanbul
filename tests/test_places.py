"""Sunucu tarafı referans yer çözümlemesi (app/places.py): yerler → adlı ulaşım durakları → mahalleler."""
from pathlib import Path

import duckdb
import pytest

from app import places as pl

EXT = (Path(__file__).resolve().parents[1] / "data" / ".duckdb_extensions").as_posix()
TO_M = "'EPSG:4326', 'EPSG:32635', always_xy := true"


@pytest.fixture(scope="module")
def q():
    con = duckdb.connect()
    con.execute(f"SET extension_directory = '{EXT}'")
    try:
        con.execute("LOAD spatial")
    except duckdb.Error as e:
        pytest.skip(f"spatial eklentisi yüklenemedi: {e}")
    con.execute(f"""
        CREATE MACRO norm(s) AS
            trim(strip_accents(lower(replace(replace(replace(s, 'İ', 'i'), 'I', 'i'), 'ı', 'i'))));
        CREATE TABLE ilceler AS SELECT * FROM (VALUES (1, 'Kadıköy'), (2, 'Beyoğlu'), (3, 'Sarıyer'), (4, 'Kartal'), (5, 'Fatih'))
            t(id, ad);
        CREATE TABLE yerler AS SELECT * FROM (VALUES
            (1, 'Taksim', 'quarter', 'Beyoğlu', 'POINT(28.9869 41.0369)'),
            (2, 'Moda', 'quarter', 'Kadıköy', 'POINT(29.0254 40.9830)'),
            (3, 'Cumhuriyet', 'suburb', 'Sarıyer', 'POINT(29.0500 41.1700)'),
            (4, 'Cumhuriyet', 'suburb', 'Kartal', 'POINT(29.2000 40.9000)')
        ) t(id, ad, tur, ilce, wkt);
        CREATE TABLE poi AS SELECT * FROM (VALUES
            (1, 'Kadıköy', 'iskele', 'Kadıköy', 'POINT(29.02226 40.99245)'),
            (2, 'Kadıköy Turyol İskelesi', 'iskele', 'Kadıköy', 'POINT(29.02051 40.99129)'),
            (3, 'Kadıköy ve Üsküdar İskelesi', 'iskele', 'Beyoğlu', 'POINT(28.97339 41.02188)'),
            (4, 'Kadıköy', 'metro_istasyonu', 'Kadıköy', 'POINT(29.02204 40.99059)'),
            (5, 'Taksim', 'metro_istasyonu', 'Beyoğlu', 'POINT(28.98555 41.03805)'),
            (6, 'Bostancı Deniz Otobüsü', 'iskele', 'Kadıköy', 'POINT(29.0950 40.9500)'),
            (7, 'Moda Kafe', 'kafe', 'Kadıköy', 'POINT(29.0300 40.9800)'),
            (8, 'Turyol İskelesi', 'iskele', 'Beyoğlu', 'POINT(28.9760 41.0230)'),
            (9, 'Turyol İskelesi', 'iskele', 'Fatih', 'POINT(28.9690 41.0170)')
        ) t(id, ad, kategori, ilce, wkt);
        CREATE TABLE mahalleler AS SELECT * FROM (VALUES
            (1, 'Caferağa Mahallesi', 'caferaga', 'Kadıköy',
             'POLYGON((29.020 40.985, 29.030 40.985, 29.030 40.990, 29.020 40.990, 29.020 40.985))')
        ) t(id, ad, ad_norm, ilce, wkt);
    """)
    for t in ("yerler", "poi", "mahalleler"):
        if t != "mahalleler":
            con.execute(f"ALTER TABLE {t} ADD COLUMN ad_norm VARCHAR; UPDATE {t} SET ad_norm = norm(ad)")
        con.execute(f"""ALTER TABLE {t} ADD COLUMN ilce_norm VARCHAR; UPDATE {t} SET ilce_norm = norm(ilce);
                        ALTER TABLE {t} ADD COLUMN geom GEOMETRY; UPDATE {t} SET geom = ST_GeomFromText(wkt);
                        ALTER TABLE {t} ADD COLUMN geom_m GEOMETRY; UPDATE {t} SET geom_m = ST_Transform(geom, {TO_M})""")

    def query(sql, params=()):
        cur = con.cursor()
        cur.execute(sql, list(params))
        return [d[0] for d in cur.description], cur.fetchall()
    return query


def test_pier_named_with_transport_word(q):
    y = pl.yer_bul(q, "Kadıköy İskelesi")
    assert (y["ad_veri"], y["tur"], y["ilce"]) == ("Kadıköy", "iskele", "Kadıköy")
    assert y["ad"] == "Kadıköy İskelesi" and y["sorgu"] == "Kadıköy İskelesi"   # başlıkta tür eklenir
    assert abs(y["lon"] - 29.02226) < 1e-5 and y["x"] > 600000                   # metre (UTM 35N)
    # "Kadıköy ve Üsküdar İskelesi" (Eminönü, varış yerini anar) ve metro istasyonu seçilmez
    assert pl.yer_bul(q, "kadıköy iskelesi")["tur"] == "iskele"


def test_quarter_before_stops_without_transport_word(q):
    y = pl.yer_bul(q, "Taksim")
    assert (y["ad"], y["tur"], y["ilce"]) == ("Taksim", "yer", "Beyoğlu")
    assert pl.yer_bul(q, "Taksim metro")["tur"] == "metro_istasyonu"


def test_prefix_fallback_and_mahalle(q):
    # tam ad yok: "Bostancı" ile başlayan iskele
    assert pl.yer_bul(q, "Bostancı iskelesi")["ad_veri"] == "Bostancı Deniz Otobüsü"
    m = pl.yer_bul(q, "Caferağa Mahallesi")
    assert m["tur"] == "mahalle" and m["ilce"] == "Kadıköy"
    # kafe adları yer bulmak için kullanılmaz
    with pytest.raises(pl.YerBulunamadi):
        pl.yer_bul(q, "Moda Kafe")


def test_ambiguous_name_needs_district(q):
    with pytest.raises(pl.YerBelirsiz) as e:
        pl.yer_bul(q, "Cumhuriyet")
    assert {s["ilce"] for s in e.value.secenekler} == {"Sarıyer", "Kartal"}
    assert "birden çok yer" in str(e.value) and "Cumhuriyet (Sarıyer)" in str(e.value)
    assert pl.yer_bul(q, "Cumhuriyet", ilce_norm="kartal")["ilce"] == "Kartal"
    # ilçede yoksa ilçesiz aranır (sınırdaki duraklar komşu ilçeye düşebilir)
    assert pl.yer_bul(q, "Taksim", ilce_norm="kadikoy")["ilce"] == "Beyoğlu"


def test_not_found_with_and_without_similar(q):
    with pytest.raises(pl.YerBulunamadi) as e:
        pl.yer_bul(q, "Atlantis Meydanı", benzer=lambda adlar: [])
    assert str(e.value) == "'Atlantis Meydanı' veride bulunamadı." and e.value.durum == 404
    aday = [{"ad": "Taksim", "tur": "yer", "ilce": "Beyoğlu", "benzerlik": 0.93}]
    seen = []
    with pytest.raises(pl.YerBulunamadi) as e:
        pl.yer_bul(q, "Taksimm", benzer=lambda adlar: seen.append(adlar) or aday)
    assert seen == [["Taksimm"]]
    assert str(e.value) == "'Taksimm' bulunamadı. Bunlardan birini mi demek istediniz: Taksim (Beyoğlu)?"


def test_result_carries_record_id_and_table(q):
    y = pl.yer_bul(q, "Kadıköy İskelesi")
    assert (y["id"], y["tablo"]) == (1, "poi")
    assert (pl.yer_bul(q, "Moda")["id"], pl.yer_bul(q, "Moda")["tablo"]) == (2, "yerler")
    assert pl.yer_bul(q, "Caferağa Mahallesi")["tablo"] == "mahalleler"


def test_referans_same_name_in_two_districts_asks_user(q):
    with pytest.raises(pl.YerBelirsiz) as e:
        pl.referans_bul(q, "Turyol İskelesi", "iskele", None, "Turyol iskelesi çevresindeki kafeler")
    assert {s["ilce"] for s in e.value.secenekler} == {"Beyoğlu", "Fatih"}
    assert "Hangisine bakayım" in str(e.value)


def test_referans_district_from_model_or_question(q):
    soru = "Beyoğlu'ndaki Turyol iskelesine 300 m içindeki restoranlar"
    y = pl.referans_bul(q, "Turyol İskelesi", "iskele", "Beyoğlu", soru)
    assert (y["id"], y["tablo"], y["ilce"]) == (8, "poi", "Beyoğlu")
    # model ilçeyi yazmadı: sorudaki ilçe adaylardan biriyse o seçilir
    assert pl.referans_bul(q, "Turyol", "iskele", None, "Fatih'teki Turyol iskelesine yakın kafeler")["id"] == 9
    # modelin uydurduğu ilçe (soruda yok) kullanılmaz → belirsiz kalır
    with pytest.raises(pl.YerBelirsiz):
        pl.referans_bul(q, "Turyol İskelesi", "iskele", "Beyoğlu", "Turyol iskelesine yakın kafeler")
    # aynı adlı iki kayıt farklı ilçede ama soruda başka bir ilçe geçiyor: yine sorulur
    with pytest.raises(pl.YerBelirsiz):
        pl.referans_bul(q, "Turyol İskelesi", "iskele", None, "Kadıköy'den Turyol iskelesine yakın kafeler")


def test_referans_exact_full_name_wins(q):
    y = pl.referans_bul(q, "Kadıköy Turyol İskelesi", "iskele", None, "Kadıköy Turyol iskelesi yakınındaki eczaneler")
    assert (y["id"], y["ad_veri"]) == (2, "Kadıköy Turyol İskelesi")
    # tür ulaşım ise ilçe noktası değil durak aranır
    assert pl.referans_bul(q, "Kadıköy", "iskele", None, "Kadıköy iskelesindeki eczaneler")["id"] == 1
    assert pl.referans_bul(q, "Cumhuriyet", "yer", None, "Kartal'daki Cumhuriyet semtine yakın kafeler")["id"] == 4


def test_referans_not_found_offers_similar(q):
    aday = [{"ad": "Taksim", "tur": "yer", "ilce": "Beyoğlu", "benzerlik": 0.93}]
    with pytest.raises(pl.YerBulunamadi) as e:
        pl.referans_bul(q, "Taksimm", "yer", None, "Taksimm çevresi", benzer=lambda adlar: aday)
    assert str(e.value) == "'Taksimm' bulunamadı. Bunlardan birini mi demek istediniz: Taksim (Beyoğlu)?"
    with pytest.raises(pl.YerBulunamadi) as e:
        pl.referans_bul(q, "Atlantis Meydanı", "yer", None, "x", benzer=lambda adlar: [])
    assert str(e.value) == "'Atlantis Meydanı' veride bulunamadı."


def test_soruda_geciyor_and_display_name():
    assert pl.soruda_geciyor("Kadıköy İskelesi", "kadıköy iskelede en iyi nereye eczane açabilirim")
    assert pl.soruda_geciyor("Taksim", "Taksim'e 500 m içinde kafe açmak için en iyi yer")
    assert pl.soruda_geciyor("Atlantis Meydanı", "Atlantis meydanında market açmak")
    assert not pl.soruda_geciyor("Moda", "Kadıköy'de yeni eczane nereye açılmalı")
    assert not pl.soruda_geciyor("Kadıköy İskelesi", "Beşiktaş iskelesinde kafe")   # genel sözcük sayılmaz
    assert pl.gorunen_ad("Kadıköy", "iskele") == "Kadıköy İskelesi"
    assert pl.gorunen_ad("Kadıköy Turyol İskelesi", "iskele") == "Kadıköy Turyol İskelesi"
    assert pl.gorunen_ad("Taksim", "yer") == "Taksim"
