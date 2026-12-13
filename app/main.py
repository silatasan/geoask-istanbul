import json
import math
import re
import time
from collections import defaultdict, deque
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Literal
from urllib.parse import quote

import duckdb
from fastapi import FastAPI, HTTPException, Query, Request, Response
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field, field_validator, model_validator

from .cache import AnswerCache
from .limits import GunlukSinir, istemci_adresi
from .config import settings
from .db import Database
from .errors import AnalysisError, AnalysisNeedsInput, LocationError, RecoverableError
from .export import ExportError, crs_stem, safe_stem, to_csv, to_geopackage, to_shapefile_zip
from .guard import validate
from . import hotspot
from .ogc import make_router as make_ogc_router
from .sqlinfo import add_poi_category, reference_places
from .llm import (HISTORY_LIMITS, HISTORY_MAX_TURNS, SIMILAR_MIN, AskFailed, LLMProviderError, SqlGenerator,
                  build_system_prompt, create_backend)
from .schema import build_schema_text
from .scorecard import karne
from .places import YerBelirsiz, YerBulunamadi, referans_bul, soruda_geciyor, soruda_yer_var, yer_bul
from .site_selection import (KATEGORILER, VARSAYILAN_AGIRLIK, VARSAYILAN_YARICAP_M, YARICAP_SINIR, AnalizHatasi,
                             BosAlan, HucreVerisi, agirliklar, bulunma_eki, disa_aktarim, katla, soru_uyumu,
                             yaricap_metni)
from .sade import temizle
from .site_selection import score as site_score
from .sohbet import KONUM_ISTE, ORNEK, konum_gerekli, sohbet_yaniti, yol_sorusu

WEB_DIR = Path(__file__).resolve().parents[1] / "web"

# Boş ekrandaki örnek kartlar: tek kaynak. Arayüz /api/ornekler'den çeker; önbellek anahtarları da bu sorulardır.
EXAMPLES = [
    {"etiket": "Yeni yer açma", "soru": "Kadıköy'de yeni eczane nereye açılmalı?"},
    {"etiket": "Yoğun yerler", "soru": "Kadıköy'de kafeler en çok nerede toplanmış?"},
    {"etiket": "Mahalle durumu", "soru": "Caferağa diğer mahallelere göre ne durumda?"},
    {"etiket": "Eksik hizmetler", "soru": "Esenyurt'ta nerelerde park eksik?"},
    {"etiket": "Yakındaki yerler", "soru": "Beşiktaş'ta metroya 500 metreden yakın okullar"},
    {"etiket": "İlçe karşılaştırma", "soru": "İlçelerde nüfusa göre ne kadar eczane var?"},
    {"etiket": "Duraklar", "soru": "Taksim'e yakın metro ve tramvay durakları"},
    {"etiket": "Yol tarifi", "soru": "Kadıköy iskelesine yürüyerek nasıl giderim?"},
]
EXAMPLE_QUESTIONS = [e["soru"] for e in EXAMPLES]

state: dict = {}

# LLM sağlayıcısına ulaşılamayınca (yoğunluk, kota, anahtar, model adı) kullanıcının gördüğü mesaj.
SAGLAYICI_MESAJI = "Şu an cevap veremiyorum, birazdan tekrar dene."


def _ad_degistir(soru: str, ad: str, yeni: str) -> str | None:
    """Sorudaki yer adını benzer gerçek adla değiştirir ("Atlantis Meydanı'na ..." → "Taksim Meydanı'na ...")."""
    yeni_soru = re.sub(re.escape(ad), lambda _: yeni, soru, count=1, flags=re.I)
    return yeni_soru if yeni_soru != soru else None


def referans_coz(db: Database, ref: dict, soru: str) -> dict | None:
    """submit_query.referans_yer → tek kayıt ({id, tablo, ad, ad_veri, tur, ilce}). Yer yoksa "bulunamadı / bunu
    mu demek istediniz", aynı adlı birden çok yer sorudaki ilçeyle ayrılamıyorsa "hangisi?" (AnalysisNeedsInput).
    Bir ilçenin adı alan süzgecidir, referans yer değildir: None (model SQL'ini ilce_norm ile yazar)."""
    ad, tur = ref["ad"], ref.get("tur") or "yer"
    if tur == "yer" and db.query("SELECT count(*) FROM ilceler WHERE norm(ad) = norm(?)", [ad])[1][0][0]:
        return None
    try:
        return referans_bul(db.query, ad, tur, ref.get("ilce"), soru,
                            benzer=lambda adlar: db.similar_places(adlar, min_sim=SIMILAR_MIN))
    except YerBulunamadi as e:
        oneri = _ad_degistir(soru, ad, e.benzer[0]["ad"]) if e.benzer else None
        raise AnalysisNeedsInput(str(e), str(e), oneri, "Yer bulunamadı") from e
    except YerBelirsiz as e:
        s = e.secenekler[0]
        raise AnalysisNeedsInput(str(e), str(e), f"{s['ilce']} ilçesindeki {soru}" if s.get("ilce") else None,
                                 "Hangi yer?") from e


@asynccontextmanager
async def lifespan(app: FastAPI):
    db = Database(settings.db_path, settings.max_rows, settings.query_timeout_s, threads=settings.duckdb_threads,
                  memory_limit=settings.duckdb_memory_limit, temp_dir=settings.duckdb_temp_dir)
    schema_text = build_schema_text(db.con)
    state["db"] = db
    system = build_system_prompt(schema_text)
    backend = create_backend(settings, system)
    state["gen"] = SqlGenerator(backend, settings.max_attempts,
                                similar=lambda names: db.similar_places(names, min_sim=SIMILAR_MIN),
                                resolve_place=lambda ref, soru: referans_coz(db, ref, soru))
    # Prompt (şema dahil) değişirse de eski cevaplar kullanılmasın: özeti parmak izine girer.
    state["cache"] = (AnswerCache(settings.answer_cache_dir, settings.db_path, system, EXAMPLE_QUESTIONS,
                                  seed_dir=settings.answer_cache_seed_dir)
                      if settings.answer_cache else None)
    print(f"LLM: {settings.llm_provider} / {settings.llm_model}")
    yield
    db.con.close()


app = FastAPI(title="GeoAsk İstanbul", lifespan=lifespan)


class RateLimiter:
    def __init__(self, per_hour: int, message: str = "Saatlik soru limitine ulaştın. Biraz sonra tekrar dene."):
        self.per_hour = per_hour
        self.message = message
        self.hits: dict[str, deque] = defaultdict(deque)

    def check(self, key: str):
        if self.per_hour <= 0:
            return
        now = time.time()
        q = self.hits[key]
        while q and now - q[0] > 3600:
            q.popleft()
        if len(q) >= self.per_hour:
            raise HTTPException(429, self.message)
        q.append(now)


limiter = RateLimiter(settings.rate_limit_per_hour)
# Yer seçimi kaydırıcıları LLM'siz ama ağır olmayan istekler atar: soru sınırından ayrı, daha geniş sınır.
analiz_limiter = RateLimiter(settings.analysis_rate_limit_per_hour,
                             "Analiz için saatlik istek sınırına ulaşıldı. Biraz sonra tekrar dene.")
# Güvenlik ağı: tüm kullanıcılar için günlük toplam LLM çağrısı. Önbellekteki örnek cevaplar buna takılmaz.
gunluk_llm = GunlukSinir(settings.llm_daily_cap)


class GecmisTur(BaseModel):
    """Sohbetteki önceki bir tur. Yalnızca LLM'e bağlam olarak gider; alanlar uzunsa kırpılır."""
    soru: str = ""
    aciklama: str | None = None
    sql: str | None = None
    satir_sayisi: int | None = Field(default=None, ge=0)
    oneri: str | None = None

    @field_validator("soru", "aciklama", "sql", "oneri", mode="before")
    @classmethod
    def _kirp(cls, v, info):
        if v is None:
            return v
        limit = HISTORY_LIMITS[info.field_name]
        v = str(v)
        return v if len(v) <= limit else v[:limit]


# İstanbul'u geniş tutan kaba kutu; dışındaki konumlar reddedilir.
KONUM_LON = (27.0, 31.0)
KONUM_LAT = (40.0, 42.0)


class Konum(BaseModel):
    """Kullanıcının seçtiği başlangıç noktası (EPSG:4326). Yalnızca kullanıcı konumu açtıysa gönderilir."""
    lon: float
    lat: float

    @model_validator(mode="after")
    def _istanbul(self):
        ok = (math.isfinite(self.lon) and math.isfinite(self.lat)
              and KONUM_LON[0] <= self.lon <= KONUM_LON[1] and KONUM_LAT[0] <= self.lat <= KONUM_LAT[1])
        if not ok:
            raise ValueError(f"Konum İstanbul çevresi dışında: boylam {KONUM_LON[0]:g}–{KONUM_LON[1]:g}, "
                             f"enlem {KONUM_LAT[0]:g}–{KONUM_LAT[1]:g} aralığında olmalı.")
        return self


class AskIn(BaseModel):
    soru: str = Field(min_length=2, max_length=300)   # "hi": soru değil, sohbet_yaniti karşılar
    gecmis: list[GecmisTur] = Field(default_factory=list)
    konum: Konum | None = None
    # ?gelistirici=1 ile açılan arayüz gönderir: sağlayıcı hatasının ayrıntısı cevaba eklenir (gizli bilgi içermez).
    gelistirici: bool = False

    @field_validator("gecmis", mode="before")
    @classmethod
    def _son_turlar(cls, v):
        # Fazlası reddedilmez; yalnızca en yeni HISTORY_MAX_TURNS tur tutulur.
        return list(v or [])[-HISTORY_MAX_TURNS:]


_NUM = re.compile(r"-?\d+\.\d+")
_POINT = re.compile(r"st_(?:make)?point\s*\(\s*(-?\d+(?:\.\d+)?)\s*,\s*(-?\d+(?:\.\d+)?)", re.I)


def _konum_kontrol(sql: str, konum: dict | None, soru: str):
    """Model kullanıcının konumunu uydurmasın: SQL'deki sabit noktalar <konum> ile ya da kullanıcının soruda
    yazdığı sayılarla eşleşmeli. Eşleşmezse hata LLM'e geri beslenir (self-correction)."""
    for lon_s, lat_s in _POINT.findall(sql):
        lon, lat = float(lon_s), float(lat_s)
        if konum and abs(lon - konum["lon"]) < 1e-3 and abs(lat - konum["lat"]) < 1e-3:
            continue
        if lon_s in soru and lat_s in soru:
            continue  # koordinatı kullanıcı kendisi yazdı
        if konum:
            raise LocationError("The SQL uses a point that is not the user's location. "
                                "Use exactly the coordinates in the <konum> block.")
        raise LocationError("There is no <konum> block, so the user's location is unknown. Do not invent or reuse "
                            "coordinates: return sql = \"\" and only say briefly in Turkish that you need the user's "
                            "location (\"Bunun için konumuna ihtiyacım var.\"); the app asks for it itself.")


def _konumu_gizle(sql: str | None, konum: dict | None) -> str | None:
    """Loga yazılan SQL'deki kullanıcı koordinatlarını (±0.001° içindeki sayıları) <lon>/<lat> ile değiştirir."""
    if not sql or not konum:
        return sql

    def repl(m):
        v = float(m.group(0))
        if abs(v - konum["lon"]) < 1e-3:
            return "<lon>"
        if abs(v - konum["lat"]) < 1e-3:
            return "<lat>"
        return m.group(0)

    return _NUM.sub(repl, sql)


def _log(record: dict):
    try:
        with open(settings.log_path, "a", encoding="utf-8") as f:
            f.write(json.dumps(record, ensure_ascii=False) + "\n")
    except OSError:
        pass


@app.get("/api/ornekler")
def ornekler():
    return EXAMPLES


@app.post("/api/ask")
def ask(body: AskIn, request: Request):
    t0 = time.perf_counter()
    history = [t.model_dump() for t in body.gecmis]
    konum = body.konum.model_dump() if body.konum else None

    # Örnek soru, konumsuz ve geçmişsiz: önbellekte varsa LLM'e gitmeden döner (rate limit'e de sayılmaz).
    cache: AnswerCache | None = state.get("cache")
    cacheable = cache is not None and cache.eligible(body.soru, history, konum)
    if cacheable:
        hit = cache.get(body.soru)
        if hit:
            ms = round((time.perf_counter() - t0) * 1000)
            ans = hit["cevap"]
            _log({"soru": body.soru, "ok": True, "onbellek": True, "ms": ms,
                  "rows": ans["sonuc"]["row_count"] if ans.get("sonuc") else 0, "gecmis": 0, "konum": False})
            return {**ans, "soru": body.soru, "sure_ms": ms, "onbellek": True,
                    "onbellek_tarihi": hit["tarih"], "ilk_sure_ms": ans.get("sure_ms")}

    # LLM'e gidilmeyen iki durum: selamlaşma / teşekkür / "sen kimsin" hazır karşılık alır; kullanıcının konumu
    # olmadan cevaplanamayan soruda arayüz konumu ister ve aynı soruyu konumla yeniden gönderir.
    db: Database = state["db"]
    yanit = sohbet_yaniti(body.soru)
    gerekli = not yanit and konum_gerekli(body.soru, konum, lambda s: soruda_yer_var(db.query, s))
    if yanit or gerekli:
        ms = round((time.perf_counter() - t0) * 1000)
        _log({"soru": body.soru, "ok": True, "sohbet": bool(yanit), "konum_gerekli": gerekli, "ms": ms, "rows": 0,
              "gecmis": len(history), "konum": konum is not None})
        return {"soru": body.soru, "referans": [], "sql": None, "aciklama": yanit or KONUM_ISTE,
                "oneri": ORNEK if yanit and not history else None,
                "rota": False, "konum_gerekli": gerekli, "sohbet": True, "baslik": None, "deger_etiketi": None,
                "deneme": 0, "sure_ms": ms, "sonuc": None, "onbellek": False}

    limiter.check(istemci_adresi(request))

    gen: SqlGenerator = state["gen"]

    def execute(sql: str):
        safe = validate(sql)
        _konum_kontrol(safe, konum, body.soru)
        res = db.run(safe)
        try:  # sonuç poi'den geliyorsa ve kategori kolonu yoksa: ikon ve renk için kategori eklenir
            add_poi_category(res, safe, db.con)
        except Exception as e:  # noqa: BLE001 - kategori eklenemezse sonuç yine döner
            print(f"  ! kategori eklenemedi: {e}")
        return safe, res

    analiz_sonucu: dict = {}

    def analyze(a: dict):
        """Model SQL yerine yer seçimi ya da sıcak nokta analizi istedi. Geçersiz ilçe / kategori modele geri
        beslenir; tablo yoksa 503."""
        kategori, ilce = str(a.get("kategori") or "").strip(), str(a.get("ilce") or "").strip()
        merkez = str(a.get("merkez") or "").strip()
        # İlçe, yer ve kategori kullanıcının yazdıklarından gelmeli (model uydurmasın); "olur" gibi takip
        # mesajlarında önceki turların sorusu / önerisi de sayılır.
        metin = " ".join([body.soru] + [str(t.get(k) or "") for t in history for k in ("soru", "oneri")])
        if a.get("tur") == "sicak_nokta":
            return sicak_nokta_sohbet(kategori, ilce, str(a.get("olcu") or "").strip(), metin)
        if a.get("tur") == "hizmet_acigi":
            return sicak_nokta_sohbet(kategori, ilce, "", metin, acik=True)
        if merkez and not soruda_geciyor(merkez, metin):
            merkez = ""
        if merkez and ilce and katla(ilce) not in katla(metin):
            ilce = ""  # merkezle birlikte ilçe yalnızca aynı adlı yerleri ayırır: uydurulmuşsa atlanır
        r = yaricap(a.get("yaricap_m"))
        uyari = soru_uyumu(kategori, ilce, metin, merkez=merkez)
        # Yeniden denemek işe yaramaz (model ilçeyi bilemez, desteklenmeyen türde ısrar edebilir): sunucu sorar.
        if uyari and uyari[0] == "ilce":
            kad = KATEGORILER[kategori]
            raise AnalysisNeedsInput(uyari[1], f"Yer seçimi analizini bir ilçe içinde ya da bir yerin çevresinde "
                                     f"yapıyorum. Yeni {kad} için hangi ilçeye ya da yere bakayım?",
                                     f"Kadıköy'de yeni {kad} nereye açılmalı?",
                                     f"Yeni {kad} için ilçe seç")
        if uyari:
            yer = bulunma_eki(ilce) if ilce and katla(ilce) in katla(metin) else "Kadıköy'de"
            raise AnalysisNeedsInput(uyari[1], "Yer seçimi analizini şimdilik yalnızca şu türler için yapabiliyorum: "
                                     + ", ".join(KATEGORILER.values()) + ".",
                                     f"{yer} yeni kafe nereye açılmalı?", "Desteklenmeyen yer türü")
        kad = KATEGORILER[kategori]
        try:
            res = yer_secimi_calistir(kategori, ilce, merkez=merkez or None, yaricap_m=r)
        except YerBulunamadi as e:  # diğer sorgulardaki gibi: "bulunamadı / bunu mu demek istediniz"
            oneri = f"{e.benzer[0]['ad']} çevresinde yeni {kad} nereye açılmalı?" if e.benzer else None
            raise AnalysisNeedsInput(str(e), str(e), oneri, "Yer bulunamadı") from e
        except YerBelirsiz as e:
            s = e.secenekler[0]
            raise AnalysisNeedsInput(str(e), str(e), f"{s['ilce']} {s['ad']} çevresinde yeni {kad} nereye açılmalı?",
                                     "Hangi yer?") from e
        except BosAlan as e:
            r2 = min(r * 2, YARICAP_SINIR[1])
            oneri = (f"{e.yer['ad']} çevresinde {yaricap_metni(r2)} içinde yeni {kad} nereye açılmalı?"
                     if r2 > r else None)
            raise AnalysisNeedsInput(str(e), str(e), oneri, "Çevrede uygun alan yok") from e
        except AnalizHatasi as e:
            if e.durum == 503:
                raise HTTPException(503, str(e)) from e
            raise AnalysisError(f"Site-selection analysis failed: {e}. Use one of the categories "
                                f"{', '.join(KATEGORILER)} and an Istanbul district name; if the user gave no valid "
                                "district, return sql = \"\" without analiz and ask for one.") from e
        analiz_sonucu.update(res)
        params = {"tur": "yer_secimi", "kategori": res["kategori"], "ilce": res["ilce"]}
        if res.get("merkez"):
            params.update(merkez=res["merkez"]["ad"], yaricap_m=res["merkez"]["yaricap_m"])
        return params, res["sonuc"]

    def sicak_nokta_sohbet(kategori: str, ilce: str, olcu: str, metin: str, acik: bool = False):
        """Sıcak nokta (acik=False) ya da hizmet açığı (acik=True): ikisi de aynı kategori ve ilçe kurallarıyla."""
        kmetin = katla(metin)
        if kategori not in hotspot.KATEGORILER or not any(k in kmetin for k in hotspot.KATEGORILER[kategori][2]):
            # model kategori uydurmasın: kullanıcının yazdığı türlerden biri olmalı
            secenek = ", ".join(v[1] for v in hotspot.KATEGORILER.values())
            ad, ornek = (("Nerede eksik olduğuna", "İstanbul'da eczane en çok nerelerde eksik?") if acik
                         else ("Nerede toplandığına", "İstanbul'da eczaneler en çok nerede toplanmış?"))
            raise AnalysisNeedsInput(f"{'hizmet_acigi' if acik else 'sicak_nokta'}: kategori {kategori!r} not in "
                                     "the question", f"{ad} şu yer türleri için bakabiliyorum: {secenek}.",
                                     ornek, "Desteklenmeyen yer türü")
        if ilce and katla(ilce) not in kmetin:
            ilce = ""  # ilçe soruda yoksa İstanbul geneli
        if olcu not in hotspot.OLCULER:
            olcu = "yogunluk"
        try:
            if not ilce:  # boş ilçe İstanbul geneli demek: model sorudaki ilçeyi atladıysa sunucu bulur
                adlar = hotspot.sorudaki_ilceler(_sicak_verisi(), body.soru)
                ilce = adlar[0] if len(adlar) == 1 else ""
            res = (hizmet_acigi_calistir(kategori, ilce or None) if acik
                   else sicak_nokta_calistir(kategori, ilce or None, olcu))
        except AnalizHatasi as e:
            if e.durum == 503:
                raise HTTPException(503, str(e)) from e
            raise AnalysisError(f"{'Service gap' if acik else 'Hot spot'} analysis failed: {e}. Use one of the categories "
                                f"{', '.join(hotspot.KATEGORILER)} and an Istanbul district name, or an empty "
                                "ilce for all of Istanbul.") from e
        analiz_sonucu.update(res)
        return dict(res["istek"]), res["sonuc"]

    gunluk_llm.check()
    llm_calls: list[dict] = []  # her LLM denemesi: model, süre (ms), sonuç (ok / timeout / 429 / 503 / 404 ...)
    try:
        out = gen.ask(body.soru, execute, history, konum, llm_calls=llm_calls, analyze=analyze)
    except LLMProviderError as e:
        # Ayrıntı (sağlayıcı, kota, anahtar, .env) sunucu logunda; kullanıcıya sade mesaj.
        print(f"  ! LLM sağlayıcı hatası: {e}")
        _log({"soru": body.soru, "ok": False, "llm_hatasi": True, "hata": str(e),
              "ms": round((time.perf_counter() - t0) * 1000), "konum": konum is not None, "llm": llm_calls})
        detay = {"mesaj": SAGLAYICI_MESAJI}
        if body.gelistirici:
            detay["ayrinti"] = str(e)
        raise HTTPException(503, detay) from e
    except AskFailed as e:
        ms = round((time.perf_counter() - t0) * 1000)
        _log({"soru": body.soru, "ok": False, "sql": _konumu_gizle(e.last_sql, konum), "errors": e.errors, "ms": ms,
              "konum": konum is not None, "llm": llm_calls})
        raise HTTPException(
            422, {"mesaj": str(e), "son_sql": e.last_sql, "hatalar": e.errors[-3:]}
        ) from e
    finally:  # başarısız denemeler de kotadan yer; kaydı tutmayan arka uç için en az bir çağrı sayılır
        gunluk_llm.add(max(len(llm_calls), 1))

    ms = round((time.perf_counter() - t0) * 1000)
    # Arayüz konumu yalnızca konum_gerekli (yukarıda) ve rota'ya göre ister. Rota, yol tarifi istenmeden (ya da
    # yol tarifi önerisi kabul edilmeden) çizilmez: model yanlışlıkla rota = true derse kullanıcıdan durduk yere konum istenmesin.
    rota = out.rota and (yol_sorusu(body.soru) or bool(history and yol_sorusu(history[-1].get("oneri") or "")))
    # Kullanıcının koordinatları loga yazılmaz: SQL'de maskelenir, yalnızca konumun açık olduğu kaydedilir.
    _log({"soru": body.soru, "ok": True, "sql": _konumu_gizle(out.sql, konum), "attempts": out.attempts, "ms": ms,
          "rows": out.result["row_count"] if out.result else 0, "gecmis": len(history), "konum": konum is not None,
          "rota": rota, "llm": llm_calls, **({"analiz": out.analiz} if out.analiz else {})})

    referans = []
    if out.sql and out.result and out.result["row_count"] > 0:
        try:  # sorgunun dayandığı yer (iskele, Moda, Taksim...): haritada ayrı işaretçi + mesafe dairesi
            referans = reference_places(out.sql, db.con)
        except Exception as e:  # noqa: BLE001
            print(f"  ! referans yer okunamadı: {e}")

    answer = {
        "soru": body.soru,
        "referans": referans,
        "sql": out.sql,
        "aciklama": temizle(out.explanation),
        "oneri": temizle(out.oneri) or None,
        "rota": rota,
        "konum_gerekli": False,
        "baslik": temizle(out.baslik) or None,
        "deger_etiketi": temizle(out.deger_etiketi) or None,
        "deneme": out.attempts,
        "sure_ms": ms,
        "sonuc": out.result,
        "onbellek": False,
    }
    if out.analiz:  # yer seçimi: tablo/harita için sonuc (adaylar) + hücre skorları, mevcut POI'ler, ağırlıklar
        answer["analiz"] = {k: v for k, v in analiz_sonucu.items() if k != "sonuc"}
        # Başlık analiz alanını söyler (modelinki değil): "Kadıköy İskelesi çevresinde (1 km) yeni eczane ..."
        # Sade hali (sade) normal modda, teknik hali (analiz.baslik / bulgu / yontem) geliştirici modunda gösterilir.
        sade = analiz_sonucu.get("sade") or {}
        answer["baslik"] = sade.get("baslik") or analiz_sonucu.get("baslik") or out.baslik
        if sade.get("cevap"):  # cevabı sunucu yazar; modelinki sonucu görmeden yazılmıştır
            answer["aciklama"] = " ".join(x for x in (sade["cevap"], sade.get("ek")) if x)
        # Öneri modele bırakılmaz: sunucu analiz alanına ve kategoriye göre üretir (site_selection.takip_onerisi,
        # hotspot.takip_onerisi)
        answer["oneri"] = analiz_sonucu.get("oneri")
        m = analiz_sonucu.get("merkez")
        if m:  # haritada referans yer işaretçisi + kesikli daire (diğer referanslı sorgulardaki gibi)
            answer["referans"] = [{"ad": m["ad"], "tur": m["tur"], "mesafe_m": m["yaricap_m"],
                                   "geometry": {"type": "Point", "coordinates": [m["lon"], m["lat"]]}}]
    # Yalnızca gerçekten sonuç üreten cevaplar saklanır ("cevaplanamıyor" cevabı bir dahakine düzelebilir).
    # Analiz cevaplarında SQL yoktur; sonuçları (adaylar / hücreler) varsa onlar da saklanır.
    if cacheable and (out.sql or out.analiz) and out.result and out.result["row_count"] > 0:
        cache.put(body.soru, answer)
    return answer


@app.get("/api/karne/{mahalle_id}")
def karne_api(mahalle_id: int):
    """Tek mahallenin karnesi, ilçe ve İstanbul medyanlarıyla. LLM yok: hazır tablodan okunur."""
    cur = state["db"].cursor()
    try:
        k = karne(cur, mahalle_id)
    except duckdb.CatalogException as e:
        raise HTTPException(503, "Mahalle karnesi tablosu yok; scripts/04_build_scorecard.py ile üret.") from e
    finally:
        cur.close()
    if k is None:
        raise HTTPException(404, "Bu numarada bir mahalle yok.")
    return k


@app.get("/api/karne-bul")
def karne_bul_api(ad: str, ilce: str | None = None):
    """Mahalle adı (+ ilçe) → mahalle_id; sohbetteki karne sonucundan ya da önerisinden karne panelini açmak için.
    Ad, sonuç satırındaki k.ad gibi tam ad ("Caferağa Mahallesi") ya da "Mahallesi"siz ad olabilir.
    Aynı adlı birden çok mahalle varsa ve ilçe verilmediyse 409."""
    sql = ("SELECT mahalle_id, ad, ilce FROM mahalle_karnesi WHERE (ad_norm = norm(?) OR norm(ad) = norm(?))"
           + (" AND ilce_norm = norm(?)" if ilce else ""))
    yalin = re.sub(r"\s+mahallesi$", "", ad.strip(), flags=re.I)
    cur = state["db"].cursor()
    try:
        rows = cur.execute(sql, [yalin, ad.strip()] + ([ilce] if ilce else [])).fetchall()
    except duckdb.CatalogException as e:
        raise HTTPException(503, "Mahalle karnesi tablosu yok; scripts/04_build_scorecard.py ile üret.") from e
    finally:
        cur.close()
    if not rows:
        raise HTTPException(404, "Bu adla bir mahalle yok.")
    if len(rows) > 1:
        raise HTTPException(409, {"mesaj": "Bu adla birden çok mahalle var; ilçeyi de belirt.",
                                  "secenekler": [{"mahalle_id": r[0], "ad": r[1], "ilce": r[2]} for r in rows]})
    return {"mahalle_id": rows[0][0], "ad": rows[0][1], "ilce": rows[0][2]}


def _hucre_verisi() -> HucreVerisi:
    """aday_hucreler'in bellekteki kopyası; veritabanı değişirse (testler) yeniden yüklenir."""
    db = state["db"]
    hv = state.get("hucre_verisi")
    if hv is None or hv[0] is not db:
        try:
            hv = (db, HucreVerisi(db.query))
        except duckdb.CatalogException as e:
            raise AnalizHatasi("Yer seçimi tablosu (aday_hucreler) yok; scripts/06_build_candidates.py ile üret.",
                               503) from e
        state["hucre_verisi"] = hv
    return hv[1]


def yaricap(deger) -> int:
    """Modelin / istemcinin yarıçapı (metre): verilmemişse 1000, YARICAP_SINIR içine kırpılır."""
    try:
        m = float(deger)
    except (TypeError, ValueError):
        m = VARSAYILAN_YARICAP_M
    if not math.isfinite(m) or m <= 0:
        m = VARSAYILAN_YARICAP_M
    return int(round(min(max(m, YARICAP_SINIR[0]), YARICAP_SINIR[1])))


def yer_secimi_calistir(kategori: str, ilce: str | None, n: int = 10, agirlik: dict | None = None,
                        merkez: str | None = None, yaricap_m: float | None = None) -> dict:
    """/api/yer-secimi, sohbetteki analiz cevabı ve dışa aktarma için ortak giriş. AnalizHatasi fırlatabilir.
    merkez (yer adı) verilirse analiz o yerin yaricap_m çevresinde yapılır; ilçe o zaman yalnızca aynı adlı
    yerleri ayırmak için kullanılır."""
    if kategori not in KATEGORILER:
        raise AnalizHatasi(f"Bu kategori için analiz yok: {kategori}. Kategoriler: {', '.join(KATEGORILER)}")
    ilce = (ilce or "").strip() or None
    merkez = (merkez or "").strip() or None
    veri = _hucre_verisi()
    db = state["db"]
    ilce_norm = db.query("SELECT norm(?)", [ilce])[1][0][0] if ilce else None
    if ilce_norm and ilce_norm not in set(veri.ilce_norm):
        raise AnalizHatasi(f"İlçe bulunamadı: {ilce}", 404)
    if merkez:
        merkez_norm = db.query("SELECT norm(?)", [merkez])[1][0][0]
        if merkez_norm in set(veri.ilce_norm):  # "Kadıköy" bir yer değil, ilçenin kendisi: ilçe analizi
            if not ilce_norm:
                ilce, ilce_norm = merkez, merkez_norm
            merkez = None
    if merkez:
        yer = yer_bul(db.query, merkez, ilce_norm,
                      benzer=lambda adlar: db.similar_places(adlar, min_sim=SIMILAR_MIN))
        yer["ilce_filtre"] = ilce
        return site_score(veri, kategori, None, n, agirlik or dict(VARSAYILAN_AGIRLIK),
                          merkez=yer, yaricap_m=yaricap(yaricap_m))
    # İlçe zorunlu: tüm İstanbul 18 bin hücre (~7 MB GeoJSON, ~2 sn); harita ve kaydırıcılar için çok ağır.
    if not ilce:
        raise AnalizHatasi("Yer seçimi bir ilçe ya da bir yerin çevresi içinde yapılır; bir ilçe (ör. Kadıköy) "
                           "ya da yer adı (ör. Kadıköy İskelesi) ver.")
    return site_score(veri, kategori, ilce, n, agirlik or dict(VARSAYILAN_AGIRLIK), ilce_norm)


@app.get("/api/yer-secimi")
def yer_secimi_api(request: Request, kategori: str, ilce: str | None = None,
                   merkez: str | None = Query(None, max_length=120),
                   yaricap_m: int | None = Query(None, ge=YARICAP_SINIR[0], le=YARICAP_SINIR[1]),
                   n: int = Query(10, ge=1, le=50),
                   w_talep: float | None = None, w_rekabet: float | None = None, w_erisim: float | None = None):
    """Yer seçimi (uygunluk analizi): kategoriye göre H3 hücre skorları ve en iyi n aday. LLM yok.
    Alan: ilce, ya da merkez (yer adı) çevresinde yaricap_m (varsayılan 1000 m)."""
    analiz_limiter.check(istemci_adresi(request))
    try:
        w = agirliklar(w_talep, w_rekabet, w_erisim)
        return yer_secimi_calistir(kategori, ilce, n, w, merkez=merkez, yaricap_m=yaricap_m)
    except AnalizHatasi as e:
        raise HTTPException(e.durum, str(e)) from e


def _sicak_verisi() -> hotspot.SicakVeri:
    """Sıcak nokta çalışma alanının bellekteki kopyası; veritabanı değişirse (testler) yeniden yüklenir."""
    db = state["db"]
    sv = state.get("sicak_verisi")
    if sv is None or sv[0] is not db:
        try:
            sv = (db, hotspot.SicakVeri(db.query))
        except (duckdb.CatalogException, ValueError) as e:
            raise AnalizHatasi("Sıcak nokta analizi için aday_hucreler tablosu yok ya da boş; "
                               "scripts/06_build_candidates.py ile üret.", 503) from e
        state["sicak_verisi"] = sv
    return sv[1]


def sicak_nokta_calistir(kategori: str, ilce: str | None, olcu: str = "yogunluk") -> dict:
    """/api/sicak-nokta, sohbetteki analiz cevabı ve dışa aktarma için ortak giriş. ilce yoksa İstanbul geneli.
    AnalizHatasi fırlatabilir."""
    ilce = (ilce or "").strip() or None
    ilce_norm = state["db"].query("SELECT norm(?)", [ilce])[1][0][0] if ilce else None
    return hotspot.sicak_nokta(_sicak_verisi(), kategori, olcu, ilce, ilce_norm)


@app.get("/api/sicak-nokta")
def sicak_nokta_api(request: Request, kategori: str = Query(max_length=40),
                    ilce: str | None = Query(None, max_length=80),
                    olcu: Literal["yogunluk", "nufus"] = "yogunluk"):
    """Sıcak nokta analizi (Getis-Ord Gi*, FDR, Moran's I): H3 hücre sınıfları ve z-skorları, en güçlü sıcak /
    soğuk noktalar, özet ve öneri. ilce verilmezse İstanbul geneli (çözünürlük 8). LLM yok."""
    analiz_limiter.check(istemci_adresi(request))
    try:
        return sicak_nokta_calistir(kategori, ilce, olcu)
    except AnalizHatasi as e:
        raise HTTPException(e.durum, str(e)) from e


@app.get("/api/hizmet-acigi")
def hizmet_acigi_api(request: Request, kategori: str = Query(max_length=40),
                     ilce: str | None = Query(None, max_length=80),
                     arz: Literal["oran", "sayi"] = "oran"):
    """Hizmet açığı (çift değişkenli yerel Moran): yerleşik H3 hücrelerinde talep (halkadaki nüfus) ile arzın
    (halkadaki yer; varsayılan 10 bin kişiye oran) ilişkisi; "yüksek talep – düşük arz" hücreleri. LLM yok."""
    analiz_limiter.check(istemci_adresi(request))
    try:
        return hizmet_acigi_calistir(kategori, ilce, arz)
    except AnalizHatasi as e:
        raise HTTPException(e.durum, str(e)) from e


def hizmet_acigi_calistir(kategori: str, ilce: str | None, arz: str = "oran") -> dict:
    """/api/hizmet-acigi, sohbet ve dışa aktarma için ortak giriş. AnalizHatasi fırlatabilir."""
    ilce = (ilce or "").strip() or None
    ilce_norm = state["db"].query("SELECT norm(?)", [ilce])[1][0][0] if ilce else None
    return hotspot.hizmet_acigi(_sicak_verisi(), kategori, ilce, ilce_norm, arz)


def _round_coords(c, nd=5):
    return [_round_coords(x, nd) for x in c] if isinstance(c[0], list) else [round(c[0], nd), round(c[1], nd)]


@app.get("/api/mahalleler")
def mahalle_sinirlari():
    """Haritadaki ince mahalle sınırları (sadeleştirilmiş, ~1 m hassasiyet). Bir kez üretilip bellekte tutulur."""
    if "mahalle_geojson" not in state:
        cur = state["db"].cursor()
        try:
            tables = {r[0] for r in cur.execute("SELECT table_name FROM information_schema.tables").fetchall()}
            skor = ("k.erisim_skoru", "LEFT JOIN mahalle_karnesi k ON k.mahalle_id = m.id") \
                if "mahalle_karnesi" in tables else ("NULL", "")
            rows = cur.execute(f"""
                SELECT m.id, m.ad, m.ilce, {skor[0]},
                       ST_AsGeoJSON(ST_Transform(ST_SimplifyPreserveTopology(m.geom_m, 8),
                                                 'EPSG:32635', 'EPSG:4326', always_xy := true))
                FROM mahalleler m {skor[1]} ORDER BY m.id""").fetchall()
        finally:
            cur.close()
        features = []
        for mid, ad, ilce, puan, gj in rows:
            g = json.loads(gj)
            g["coordinates"] = _round_coords(g["coordinates"])
            features.append({"type": "Feature", "id": mid, "geometry": g,
                             "properties": {"id": mid, "ad": ad, "ilce": ilce,
                                            "skor": None if puan is None else float(puan)}})
        state["mahalle_geojson"] = json.dumps({"type": "FeatureCollection", "features": features},
                                              ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    return Response(state["mahalle_geojson"], media_type="application/geo+json",
                     headers={"Cache-Control": "public, max-age=3600"})


class AnalizExportIn(BaseModel):
    """Analiz sonucunu dışa aktarmak için parametreler (sunucu analizi yeniden çalıştırır).
    tur = yer_secimi (adaylar + hücreler), sicak_nokta (tüm hücreler, olcu ile) ya da hizmet_acigi (tüm
    hücreler, arz ile)."""
    tur: Literal["yer_secimi", "sicak_nokta", "hizmet_acigi"] = "yer_secimi"
    olcu: Literal["yogunluk", "nufus"] = "yogunluk"
    arz: Literal["oran", "sayi"] = "oran"
    kategori: str = Field(max_length=40)
    ilce: str | None = Field(default=None, max_length=80)
    merkez: str | None = Field(default=None, max_length=120)
    yaricap_m: int | None = Field(default=None, ge=YARICAP_SINIR[0], le=YARICAP_SINIR[1])
    n: int = Field(10, ge=1, le=50)
    w_talep: float | None = None
    w_rekabet: float | None = None
    w_erisim: float | None = None


class ExportIn(BaseModel):
    sql: str | None = Field(default=None, min_length=1, max_length=20000)
    analiz: AnalizExportIn | None = None  # sql yerine: yer seçimi (adaylar + hücreler, iki katman)
    format: Literal["shp", "gpkg", "csv"]
    ad: str | None = Field(default=None, max_length=200)  # dosya adı kökü; sunucuda yeniden temizlenir
    crs: Literal["EPSG:4326", "EPSG:32635", "EPSG:5254", "EPSG:5253"] = "EPSG:4326"

    @model_validator(mode="after")
    def _tek_kaynak(self):
        if (self.sql is None) == (self.analiz is None):
            raise ValueError("sql ya da analiz alanlarından tam olarak biri verilmeli")
        return self


EXPORT_TYPES = {"shp": ("application/zip", "zip"), "gpkg": ("application/geopackage+sqlite3", "gpkg"),
                "csv": ("text/csv; charset=utf-8", "csv")}


@app.post("/api/export")
def export(body: ExportIn, request: Request):
    """Sonucu Shapefile (zip), GeoPackage ya da CSV olarak, seçilen koordinat sisteminde döndürür. SQL istemciden
    gelir: güvenilmez, guard'dan geçer ve /api/ask ile aynı satır limiti, zaman aşımı ve rate limit uygulanır.
    sql yerine analiz verilirse yer seçimi /api/yer-secimi ile aynı kurallarla yeniden çalıştırılır; Shapefile ve
    GeoPackage'da adaylar ve hücreler ayrı katmandır."""
    client_ip = istemci_adresi(request)

    t0 = time.perf_counter()
    if body.analiz is not None:
        analiz_limiter.check(client_ip)
        a = body.analiz
        try:
            if a.tur == "sicak_nokta":
                res = hotspot.disa_aktarim(sicak_nokta_calistir(a.kategori, a.ilce, a.olcu))
            elif a.tur == "hizmet_acigi":
                res = hotspot.acik_disa_aktarim(hizmet_acigi_calistir(a.kategori, a.ilce, a.arz))
            else:
                res = disa_aktarim(yer_secimi_calistir(a.kategori, a.ilce, a.n,
                                                        agirliklar(a.w_talep, a.w_rekabet, a.w_erisim),
                                                        merkez=a.merkez, yaricap_m=a.yaricap_m))
        except AnalizHatasi as e:
            raise HTTPException(e.durum, {"mesaj": str(e)}) from e
    else:
        limiter.check(client_ip)
        try:
            res = state["db"].run(validate(body.sql))
        except RecoverableError as e:
            raise HTTPException(422, {"mesaj": f"Sorgu dışa aktarılamadı: {e}"}) from e

    stem = crs_stem(safe_stem(body.ad), body.crs)
    try:
        if body.format == "csv":
            data = to_csv(res, body.crs)
        else:
            fn = to_shapefile_zip if body.format == "shp" else to_geopackage
            data = fn(res["geojson"], res["columns"], stem, body.crs, layers=res.get("layers"))
    except ExportError as e:
        raise HTTPException(422, {"mesaj": str(e)}) from e

    # Loga SQL yazılmaz: kullanıcı konumunun koordinatlarını içerebilir.
    _log({"export": body.format, "crs": body.crs, "rows": res["row_count"], "truncated": res["truncated"],
          **({"analiz": body.analiz.kategori, "analiz_tur": body.analiz.tur} if body.analiz else {}),
          "ms": round((time.perf_counter() - t0) * 1000)})
    media, ext = EXPORT_TYPES[body.format]
    filename = f"{stem}.{ext}"
    return Response(data, media_type=media, headers={
        "Content-Disposition": f"attachment; filename=\"{filename}\"; filename*=UTF-8''{quote(filename)}",
        "X-Satir-Sayisi": str(res["row_count"]),
        "X-Kesildi": "1" if res["truncated"] else "0",
    })


# OGC API – Features (salt okunur; QGIS / ArcGIS Pro bağlanır). LLM kullanmaz: ayrı ve daha geniş istek sınırı.
ogc_limiter = RateLimiter(settings.ogc_rate_limit_per_hour,
                          "OGC servisi için saatlik istek sınırına ulaşıldı. Biraz sonra tekrar dene.")
app.include_router(make_ogc_router(lambda: state["db"], ogc_limiter))

app.mount("/", StaticFiles(directory=WEB_DIR, html=True), name="web")
