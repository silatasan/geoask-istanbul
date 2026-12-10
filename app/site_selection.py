"""
Yer seçimi (uygunluk analizi): "X ilçesinde yeni bir eczane nereye açılmalı?"

Analiz birimi H3 çözünürlük 9 altıgenleridir (~0,105 km², kenar ~174 m). İki aşama:

  1. build_candidate_cells(): build sırasında bir kez. aday_hucreler tablosu: her hücrenin nüfusu (mahalle
     nüfusu, su / OSB / park dışında kalan alana oranla dağıtılır), 500 m çevresindeki nüfus (talep) ve
     raylı / otobüs durağına kuş uçuşu uzaklık (erişim). DuckDB h3 (community) eklentisi yalnızca burada
     gerekir; sunucu hazır tabloyu okur.
  2. score(): istek anında, kategoriye göre. Rekabet (en yakın aynı kategori POI'ye uzaklık ve 500 m içindeki
     sayısı) burada hesaplanır; üç kriter seçilen alan içinde yüzdelik dilime çevrilir (mahalle karnesiyle
     aynı: eşit değerler orta sırayı alır), ağırlıklı toplam 0–100 uygunluk skorudur. En iyi N aday,
     aralarında en az 500 m olacak şekilde açgözlü seçilir.

Mesafeler EPSG:32635 (UTM 35N) metre, kuş uçuşu. Bir göstergedir, yatırım tavsiyesi değildir.
"""
import math
import time

from .scorecard import METRIKLER

H3_RES = 9
YARICAP_M = 500          # talep ve rekabet yarıçapı, adaylar arası en kısa uzaklık
MASKE_ESIK = 0.5         # hücrenin yarısından fazlası su / OSB / park ise aday değildir
MIN_TALEP = 100          # 500 m içinde bundan az kişi yaşayan hücre aday olamaz ("nüfus ≈ 0")
RAYLI = next(m for m in METRIKLER if m.kod == "rayli_m").kategoriler  # karnedeki raylı / hızlı ulaşım
OTOBUS = ("otobus_duragi",)

# Analiz edilebilen kategoriler: poi.kategori → okunur ad (cevap ve gerekçe metinleri)
KATEGORILER = {
    "eczane": "eczane",
    "market": "market",
    "kafe": "kafe",
    "restoran": "restoran",
    "saglik_merkezi": "sağlık merkezi",
    "kutuphane": "kütüphane",
    "anaokulu": "anaokulu",
}
VARSAYILAN_AGIRLIK = {"talep": 0.4, "rekabet": 0.4, "erisim": 0.2}
ERISIM_PAYI = {"rayli": 0.6, "otobus": 0.4}   # erişim kriterinin içindeki pay (yüzdelikler üzerinden)
REKABET_PAYI = {"uzaklik": 0.5, "sayi": 0.5}   # rekabet: en yakın rakip uzaklığı ve 500 m içindeki sayı
TO_M = "'EPSG:4326', 'EPSG:32635', always_xy := true"


# ======================================================================================
# 1. build: aday_hucreler
# ======================================================================================
def _yukle_h3(con):
    con.execute("INSTALL h3 FROM community; LOAD h3;")


def _maskeler(con, maske_dosyasi, log):
    """Aday dışı alanlar (EPSG:32635): su + OSB (maskeler.geojson) ve leisure=park poligonları (poi)."""
    import shapely
    geoms = []
    if maske_dosyasi is not None and maske_dosyasi.exists():
        rows = con.execute(f"SELECT ST_AsWKB(ST_Transform(geom, {TO_M})) FROM ST_Read(?)",
                           [str(maske_dosyasi)]).fetchall()
        geoms += [shapely.from_wkb(bytes(r[0])) for r in rows]
    else:
        log(f"  ! {maske_dosyasi} yok: su ve OSB maskesiz (scripts/05_extract_masks.py)")
    parks = con.execute("SELECT ST_AsWKB(geom_m) FROM poi WHERE kategori = 'park' "
                        "AND ST_GeometryType(geom_m) IN ('POLYGON', 'MULTIPOLYGON')").fetchall()
    geoms += [shapely.from_wkb(bytes(r[0])) for r in parks]
    geoms = shapely.make_valid(shapely.buffer(shapely.make_valid(geoms), 0))
    birlesik = shapely.union_all(geoms, grid_size=0.01)
    parcalar = shapely.get_parts(birlesik)
    return parcalar[shapely.area(parcalar) > 1]


def _hucre_idleri(con):
    """İlçe poligonlarını hücre çapından biraz fazla büyütüp merkez kuralıyla doldurur: mahalle alanına değen
    her hücre kapsanır (kenar hücreleri dahil)."""
    import shapely
    ids = set()
    for (wkb,) in con.execute("SELECT ST_AsWKB(geom) FROM ilceler").fetchall():
        g = shapely.buffer(shapely.from_wkb(bytes(wkb)), 0.005)
        for part in shapely.get_parts(g):
            ids.update(con.execute("SELECT h3_polygon_wkt_to_cells_string(?, ?)", [part.wkt, H3_RES]).fetchone()[0])
    return sorted(ids)


def build_candidate_cells(con, maske_dosyasi=None, log=print) -> dict:
    """aday_hucreler tablosunu (yeniden) üretir. con: yazılabilir, spatial yüklü bağlantı. Özet döner."""
    import numpy as np
    import pandas as pd
    import shapely
    from pyproj import Transformer

    t0 = time.time()
    _yukle_h3(con)
    to_m = Transformer.from_crs("EPSG:4326", "EPSG:32635", always_xy=True)

    def utm(g):
        return shapely.transform(g, lambda xy: np.column_stack(to_m.transform(xy[:, 0], xy[:, 1])))

    mah = con.execute("SELECT id, ad, ilce_id, ilce, COALESCE(nufus, 0), ST_AsWKB(geom_m) FROM mahalleler "
                      "ORDER BY id").fetchall()
    m_id = np.array([r[0] for r in mah])
    m_nufus = np.array([float(r[4]) for r in mah])
    m_geom = shapely.make_valid(np.array([shapely.from_wkb(bytes(r[5])) for r in mah], dtype=object))
    m_alan = shapely.area(m_geom)

    log("→ maskeler (su, OSB, park)")
    maske = _maskeler(con, maske_dosyasi, log)
    maske_agac = shapely.STRtree(maske)

    # Yaşanabilir alan: mahalle − maske. Neredeyse tamamı maskeli mahallede (göl kıyısı köy vb.) tüm alan.
    oturulan = m_geom.copy()
    mi, pj = maske_agac.query(m_geom, predicate="intersects")
    for i in np.unique(mi):
        oturulan[i] = shapely.difference(m_geom[i], shapely.union_all(maske[pj[mi == i]]), grid_size=0.01)
    o_alan = shapely.area(oturulan)
    tum_alan = o_alan < 0.05 * m_alan
    oturulan[tum_alan] = m_geom[tum_alan]
    o_alan = shapely.area(oturulan)
    yogunluk = np.where(o_alan > 0, m_nufus / np.maximum(o_alan, 1), 0)

    log("→ H3 hücreleri")
    ids = _hucre_idleri(con)
    rows = con.execute("SELECT c, h3_cell_to_boundary_wkt(c), h3_cell_to_latlng(c) FROM unnest(?) t(c)",
                       [ids]).fetchall()
    h3 = np.array([r[0] for r in rows])
    hucre = shapely.from_wkt([r[1] for r in rows])
    lat = np.array([r[2][0] for r in rows])
    lon = np.array([r[2][1] for r in rows])
    hucre_m = utm(hucre)
    x, y = to_m.transform(lon, lat)
    merkez = shapely.points(x, y)

    # hücre × mahalle kesişimleri: nüfus (yaşanabilir alan oranıyla) ve hücrenin bağlı olduğu mahalle
    m_agac = shapely.STRtree(m_geom)
    ci, mj = m_agac.query(hucre_m, predicate="intersects")
    kes_alan = shapely.area(shapely.intersection(hucre_m[ci], m_geom[mj], grid_size=0.01))
    kes_otur = shapely.area(shapely.intersection(hucre_m[ci], oturulan[mj], grid_size=0.01))
    nufus = np.bincount(ci, weights=yogunluk[mj] * kes_otur, minlength=len(h3))
    # hücrenin mahallesi: merkezi hangi mahalledeyse o; merkez denizdeyse en çok örtüştüğü mahalle
    sahip = np.full(len(h3), -1)
    pi, pm = m_agac.query(merkez, predicate="within")
    sahip[pi[::-1]] = pm[::-1]  # aynı noktaya birden çok mahalle düşerse ilki kalır
    merkez_karada = sahip >= 0
    sira = np.lexsort((-kes_alan, ci))
    ilk = sira[np.r_[True, ci[sira][1:] != ci[sira][:-1]]]
    eksik = sahip < 0
    en_cok = np.full(len(h3), -1)
    en_cok[ci[ilk]] = mj[ilk]
    sahip[eksik] = en_cok[eksik]
    var = sahip >= 0  # hiçbir mahalleye değmeyen hücreler (tampondan gelen deniz hücreleri) atılır

    # maske oranı
    hi, kj = maske_agac.query(hucre_m, predicate="intersects")
    maske_alan = np.bincount(hi, weights=shapely.area(shapely.intersection(hucre_m[hi], maske[kj], grid_size=0.01)),
                             minlength=len(h3))
    maske_orani = maske_alan / shapely.area(hucre_m)

    # talep: merkezi 500 m içinde olan hücrelerin nüfusu (kendisi dahil)
    log("→ talep (500 m) ve erişim")
    nokta_agac = shapely.STRtree(merkez)
    a, b = nokta_agac.query(merkez, predicate="dwithin", distance=YARICAP_M)
    talep = np.bincount(a, weights=nufus[b], minlength=len(h3))

    def en_yakin(kategoriler):
        q = ", ".join("'" + k + "'" for k in kategoriler)
        g = [shapely.from_wkb(bytes(r[0])) for r in
             con.execute(f"SELECT ST_AsWKB(geom_m) FROM poi WHERE kategori IN ({q})").fetchall()]
        if not g:
            return np.full(len(h3), np.nan)
        (i, _), d = shapely.STRtree(np.array(g, dtype=object)).query_nearest(merkez, return_distance=True,
                                                                             all_matches=False)
        out = np.empty(len(h3))
        out[i] = d
        return out

    rayli = en_yakin(RAYLI)
    otobus = en_yakin(OTOBUS)

    aday = var & merkez_karada & (maske_orani <= MASKE_ESIK) & (talep >= MIN_TALEP)
    s = sahip[var]
    df = pd.DataFrame({
        "h3": h3[var],
        "mahalle_id": m_id[s].astype("int32"),
        "nufus": np.round(nufus[var], 1),
        "talep_500": np.round(talep[var]).astype("int64"),
        "rayli_m": np.round(rayli[var]).astype("int32"),
        "otobus_m": np.round(otobus[var]).astype("int32"),
        "maske_orani": np.round(maske_orani[var], 3),
        "merkez_karada": merkez_karada[var],
        "aday": aday[var],
        "lon": np.round(lon[var], 6), "lat": np.round(lat[var], 6),
        "x": np.round(np.asarray(x)[var], 1), "y": np.round(np.asarray(y)[var], 1),
        "wkb": shapely.to_wkb(hucre[var]),
    })
    con.register("_hucre_df", df)
    con.execute("""
        CREATE OR REPLACE TABLE aday_hucreler AS
        SELECT d.h3, d.mahalle_id, m.ad AS mahalle, m.ilce_id, m.ilce, m.ilce_norm,
               d.nufus, d.talep_500, d.rayli_m, d.otobus_m, d.maske_orani, d.merkez_karada, d.aday,
               d.lon, d.lat, d.x, d.y, ST_GeomFromWKB(d.wkb) AS geom
        FROM _hucre_df d JOIN mahalleler m ON m.id = d.mahalle_id
        ORDER BY m.ilce_id, d.h3
    """)
    con.unregister("_hucre_df")

    toplam = float(m_nufus.sum())
    hucre_toplam = float(nufus.sum())
    ozet = {
        "hucre": int(var.sum()), "aday": int(aday.sum()),
        "maskeli": int((var & (maske_orani > MASKE_ESIK)).sum()),
        "dusuk_talep": int((var & merkez_karada & (maske_orani <= MASKE_ESIK) & (talep < MIN_TALEP)).sum()),
        "mahalle_nufus": toplam, "hucre_nufus": hucre_toplam,
        "fark": hucre_toplam - toplam, "maske_km2": float(shapely.area(maske).sum() / 1e6),
        "sure_sn": round(time.time() - t0, 1),
    }
    log(f"  {ozet['hucre']:,} hücre, {ozet['aday']:,} aday ({ozet['maskeli']:,} maskeli, "
        f"{ozet['dusuk_talep']:,} düşük talep); nüfus {hucre_toplam:,.0f} / mahalle toplamı {toplam:,.0f} "
        f"(fark {ozet['fark']:+.1f}); {ozet['sure_sn']} sn")
    return ozet
