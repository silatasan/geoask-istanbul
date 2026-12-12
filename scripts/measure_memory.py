"""
Bellek ve süre ölçümü (canlıya çıkış boyutlandırması için, Docker'sız, yerelde).

Sunucuyu ayrı bir süreç olarak başlatır (uvicorn, varsayılan port 8001), süreç ağacının RSS'ini 100 ms aralıkla
örnekler ve her senaryo için süreyi, en yüksek RSS'i ve senaryo sonundaki RSS'i kaydeder. Uygulama koduna
dokunmaz; yalnızca ortam değişkenleriyle ayarlanır:

- ANSWER_CACHE_DIR boş bir geçici klasöre, LOG_PATH geçici bir dosyaya yönlenir (ölçüm önbellekten gelmez,
  data/query_log.jsonl'a yazılmaz). Analiz sonuçlarının bellek içi önbelleği (hotspot.SONUC_ONBELLEK) süreçle
  birlikte boş başlar; her senaryo o süreçte daha önce hesaplanmamış bir kategori kullanır.
- İstek sınırları ölçüm boyunca yükseltilir.
- --tek-cekirdek: süreç tek bir mantıksal çekirdeğe sabitlenir (CPU affinity) ve OMP / OpenBLAS / MKL / numexpr
  iş parçacıkları 1'e indirilir. DuckDB'nin kendi iş parçacıkları için DUCKDB_THREADS (ve DUCKDB_MEMORY_LIMIT,
  DUCKDB_TEMP_DIR) ortamdan sunucuya aynen geçer; verilmezse DuckDB varsayılanı (tüm çekirdekler).
- --max-rows N: MAX_ROWS'u N yapar (ör. tüm POI'leri dışa aktarmak için; varsayılan sınır 5000 satır).

Senaryolar (--senaryo ile virgülle seçilir; varsayılan hepsi):
  soguk     süreç başlangıcından ilk başarılı /api yanıtına kadar süre ve o andaki RSS (her zaman çalışır)
  bosta     5 sn boşta RSS (her zaman çalışır)
  sql       basit SQL sorusu, LLM'li (POST /api/ask, önbellekte olmayan soru)
  sicak     İstanbul geneli sıcak nokta (kafe, 9 999 permütasyon); ilk analiz: çalışma alanı belleğe yüklenir
  yer       yer seçimi, eczane, en çok hücreli ilçe (Çatalca; API İstanbul genelini kabul etmez)
  acik      hizmet açığı (çift değişkenli yerel Moran), eczane, İstanbul geneli
  export    tüm POI'ler (SELECT * FROM poi) Shapefile ve GeoPackage, TUREF / TM30 (EPSG:5254)
  ogc       GET /ogc/collections/poi/items?limit=10000
  es        aynı anda 2 İstanbul geneli sıcak nokta isteği (restoran ve market)

Ayrıca --boyut: veritabanı, DuckDB eklenti klasörü ve requirements.txt paketlerinin (bağımlılıklarıyla) kurulu
boyutu; DuckDB'nin memory_limit / threads değerleri (uygulama ayarlamaz: varsayılanlar).

Kullanım:
  python scripts/measure_memory.py --boyut
  python scripts/measure_memory.py --cikti sonuc.json
  python scripts/measure_memory.py --tek-cekirdek --senaryo sicak --cikti tek.json
  python scripts/measure_memory.py --max-rows 60000 --senaryo export --cikti export_tam.json
"""
import argparse
import json
import os
import re
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
from importlib import metadata
from pathlib import Path

import psutil

ROOT = Path(__file__).resolve().parents[1]
MIB = 1024 * 1024
TUM = ["sql", "sicak", "yer", "acik", "export", "ogc", "es"]


# ---------------------------------------------------------------- örnekleyici
class Ornekleyici:
    """Süreç ağacının (ana süreç + alt süreçler) toplam RSS'ini aralıkla örnekler; pencere başına en yüksek değer."""

    def __init__(self, pid: int, aralik: float = 0.1):
        self.proc = psutil.Process(pid)
        self.aralik = aralik
        self._tepe = 0
        self._son = 0
        self._dur = threading.Event()
        self._kilit = threading.Lock()
        self._t = threading.Thread(target=self._dongu, daemon=True)

    def rss(self) -> int:
        try:
            procs = [self.proc] + self.proc.children(recursive=True)
        except psutil.NoSuchProcess:
            return 0
        top = 0
        for p in procs:
            try:
                top += p.memory_info().rss
            except psutil.NoSuchProcess:
                pass
        return top

    def _dongu(self):
        while not self._dur.is_set():
            r = self.rss()
            with self._kilit:
                self._son = r
                self._tepe = max(self._tepe, r)
            time.sleep(self.aralik)

    def baslat(self):
        self._t.start()

    def durdur(self):
        self._dur.set()

    def pencere(self) -> None:
        with self._kilit:
            self._tepe = self.rss()

    def tepe(self) -> int:
        with self._kilit:
            return max(self._tepe, self.rss())


# ---------------------------------------------------------------- HTTP
def istek(url: str, veri: dict | None = None, zaman_asimi: float = 600) -> tuple[int, bytes, dict]:
    req = urllib.request.Request(url, data=None if veri is None else json.dumps(veri).encode(),
                                 headers={"Content-Type": "application/json"} if veri is not None else {})
    try:
        with urllib.request.urlopen(req, timeout=zaman_asimi) as r:
            return r.status, r.read(), dict(r.headers)
    except urllib.error.HTTPError as e:
        return e.code, e.read(), dict(e.headers)


# ---------------------------------------------------------------- sunucu
def sunucu_baslat(port: int, gecici: Path, tek_cekirdek: bool, max_rows: int | None):
    env = dict(os.environ)
    env.update({
        "ANSWER_CACHE_DIR": str(gecici / "cache"),
        "LOG_PATH": str(gecici / "query_log.jsonl"),
        "RATE_LIMIT_PER_HOUR": "100000", "ANALYSIS_RATE_LIMIT_PER_HOUR": "100000",
        "OGC_RATE_LIMIT_PER_HOUR": "100000", "PYTHONIOENCODING": "utf-8",
    })
    if max_rows:
        env["MAX_ROWS"] = str(max_rows)
    if tek_cekirdek:
        for k in ("OMP_NUM_THREADS", "OPENBLAS_NUM_THREADS", "MKL_NUM_THREADS", "NUMEXPR_NUM_THREADS",
                  "VECLIB_MAXIMUM_THREADS", "NUMBA_NUM_THREADS"):
            env[k] = "1"
    log = open(gecici / "sunucu.log", "wb")
    t0 = time.perf_counter()
    p = subprocess.Popen([sys.executable, "-m", "uvicorn", "app.main:app", "--host", "127.0.0.1",
                          "--port", str(port), "--log-level", "warning"],
                         cwd=ROOT, env=env, stdout=log, stderr=subprocess.STDOUT)
    if tek_cekirdek:
        psutil.Process(p.pid).cpu_affinity([0])
    return p, t0, log


def sunucu_durdur(p):
    try:
        for c in psutil.Process(p.pid).children(recursive=True):
            c.kill()
    except psutil.NoSuchProcess:
        pass
    p.kill()
    p.wait(timeout=30)


# ---------------------------------------------------------------- senaryolar
def olc(ad, ornek, fn, sonuclar):
    ornek.pencere()
    rss0 = ornek.rss()
    t = time.perf_counter()
    try:
        bilgi = fn()
        hata = None
    except Exception as e:  # noqa: BLE001
        bilgi, hata = {}, f"{type(e).__name__}: {e}"
    sure = time.perf_counter() - t
    time.sleep(0.3)   # son örnek
    kayit = {"senaryo": ad, "sure_sn": round(sure, 2), "rss_once_mib": round(rss0 / MIB),
             "tepe_rss_mib": round(ornek.tepe() / MIB), "rss_sonra_mib": round(ornek.rss() / MIB),
             **bilgi, **({"hata": hata} if hata else {})}
    sonuclar.append(kayit)
    print(json.dumps(kayit, ensure_ascii=False), flush=True)


def get_json(base, yol):
    durum, govde, _ = istek(base + yol)
    if durum != 200:
        raise RuntimeError(f"HTTP {durum}: {govde[:200].decode('utf-8', 'replace')}")
    return {"http": durum, "yanit_kb": round(len(govde) / 1024)}


def senaryo_sql(base):
    durum, govde, _ = istek(base + "/api/ask", {"soru": "Kadıköy'deki kütüphaneler"}, 180)
    d = json.loads(govde)
    if durum != 200:
        raise RuntimeError(f"HTTP {durum}: {str(d)[:200]}")
    return {"http": durum, "satir": (d.get("sonuc") or {}).get("row_count"), "deneme": d.get("deneme"),
            "onbellek": d.get("onbellek"), "model": d.get("model")}


def senaryo_export(base):
    bilgi = {}
    for fmt in ("shp", "gpkg"):
        t = time.perf_counter()
        durum, govde, h = istek(base + "/api/export", {"sql": "SELECT * FROM poi", "format": fmt,
                                                        "crs": "EPSG:5254", "ad": "poi"})
        if durum != 200:
            raise RuntimeError(f"{fmt} HTTP {durum}: {govde[:200].decode('utf-8', 'replace')}")
        bilgi[fmt] = {"sure_sn": round(time.perf_counter() - t, 2), "boyut_kb": round(len(govde) / 1024),
                      "satir": int(h.get("X-Satir-Sayisi", h.get("x-satir-sayisi", 0))),
                      "kesildi": h.get("X-Kesildi", h.get("x-kesildi")) == "1"}
    return bilgi


def senaryo_es(base):
    sonuc = {}

    def calis(k):
        t = time.perf_counter()
        durum, govde, _ = istek(base + f"/api/sicak-nokta?kategori={k}")
        sonuc[k] = {"http": durum, "sure_sn": round(time.perf_counter() - t, 2)}

    ts = [threading.Thread(target=calis, args=(k,)) for k in ("restoran", "market")]
    for t in ts:
        t.start()
    for t in ts:
        t.join()
    return sonuc


# ---------------------------------------------------------------- boyutlar
def klasor_boyutu(p: Path) -> int:
    return sum(f.stat().st_size for f in p.rglob("*") if f.is_file()) if p.exists() else 0


def paket_boyutlari() -> dict:
    """requirements.txt'deki paketler ve geçişli bağımlılıkları: kurulu dosyaların toplam boyutu."""
    adlar = []
    for satir in (ROOT / "requirements.txt").read_text(encoding="utf-8").splitlines():
        satir = satir.split("#")[0].strip()
        if satir:
            adlar.append(re.split(r"[<>=!~\[; ]", satir, maxsplit=1)[0])
    norm = lambda s: re.sub(r"[-_.]+", "-", s).lower()  # noqa: E731
    gorulen, kuyruk, boyut = set(), list(adlar), {}
    while kuyruk:
        ad = norm(kuyruk.pop())
        if ad in gorulen:
            continue
        gorulen.add(ad)
        try:
            dist = metadata.distribution(ad)
        except metadata.PackageNotFoundError:
            continue
        top = 0
        for f in dist.files or []:
            try:
                top += Path(dist.locate_file(f)).stat().st_size
            except OSError:
                pass
        boyut[dist.metadata["Name"]] = top
        for req in dist.requires or []:
            if "extra ==" in req:
                continue
            kuyruk.append(re.split(r"[<>=!~\[; (]", req.strip(), maxsplit=1)[0])
    return {"dogrudan": adlar, "paket_sayisi": len(boyut), "toplam_mib": round(sum(boyut.values()) / MIB),
            "en_buyuk_mib": {k: round(v / MIB) for k, v in sorted(boyut.items(), key=lambda x: -x[1])[:10]}}


def boyutlar() -> dict:
    import duckdb
    db = ROOT / "data" / "istanbul.duckdb"
    con = duckdb.connect(str(db), read_only=True)
    ayar = dict(con.execute("SELECT name, value FROM duckdb_settings() "
                            "WHERE name IN ('memory_limit', 'threads', 'max_memory', 'temp_directory')").fetchall())
    con.close()
    return {"duckdb_mib": round(db.stat().st_size / MIB),
            "duckdb_extensions_mib": round(klasor_boyutu(ROOT / "data" / ".duckdb_extensions") / MIB),
            "duckdb_varsayilan_ayarlar": ayar,
            "makine": {"mantiksal_cekirdek": os.cpu_count(), "ram_mib": psutil.virtual_memory().total // MIB},
            "paketler": paket_boyutlari()}


# ---------------------------------------------------------------- ana akış
def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--port", type=int, default=8001)
    ap.add_argument("--senaryo", default=",".join(TUM), help=f"virgülle: {','.join(TUM)}")
    ap.add_argument("--tek-cekirdek", action="store_true", help="tek çekirdek ve tek iş parçacıklı numpy")
    ap.add_argument("--max-rows", type=int, default=None, help="MAX_ROWS (varsayılan: uygulamanınki, 5000)")
    ap.add_argument("--boyut", action="store_true", help="yalnızca disk / paket boyutları ve DuckDB ayarları")
    ap.add_argument("--cikti", default=None, help="sonuçların yazılacağı JSON dosyası")
    args = ap.parse_args()
    sys.stdout.reconfigure(encoding="utf-8")

    if args.boyut:
        b = boyutlar()
        print(json.dumps(b, ensure_ascii=False, indent=1))
        if args.cikti:
            Path(args.cikti).write_text(json.dumps(b, ensure_ascii=False, indent=1), encoding="utf-8")
        return

    secim = [s.strip() for s in args.senaryo.split(",") if s.strip()]
    if any(c.laddr and c.laddr.port == args.port and c.status == psutil.CONN_LISTEN
           for c in psutil.net_connections("tcp")):
        sys.exit(f"Port {args.port} kullanımda; başka bir --port ver.")
    base = f"http://127.0.0.1:{args.port}"
    sonuclar = []
    with tempfile.TemporaryDirectory(prefix="geoask_olcum_") as g:
        gecici = Path(g)
        p, t0, log = sunucu_baslat(args.port, gecici, args.tek_cekirdek, args.max_rows)
        ornek = Ornekleyici(p.pid)
        ornek.baslat()
        try:
            # 1. soğuk açılış: ilk başarılı /api yanıtı
            while True:
                if p.poll() is not None:
                    sys.exit("Sunucu açılmadı: " + (gecici / "sunucu.log").read_text("utf-8", "replace")[-2000:])
                try:
                    if istek(base + "/api/ornekler", zaman_asimi=2)[0] == 200:
                        break
                except (urllib.error.URLError, ConnectionError, TimeoutError):
                    pass
                time.sleep(0.05)
            sonuclar.append({"senaryo": "soguk", "sure_sn": round(time.perf_counter() - t0, 2),
                             "rss_mib": round(ornek.rss() / MIB), "tepe_rss_mib": round(ornek.tepe() / MIB)})
            print(json.dumps(sonuclar[-1], ensure_ascii=False), flush=True)
            # 2. boşta
            ornek.pencere()
            time.sleep(5)
            sonuclar.append({"senaryo": "bosta", "rss_mib": round(ornek.rss() / MIB),
                             "tepe_rss_mib": round(ornek.tepe() / MIB)})
            print(json.dumps(sonuclar[-1], ensure_ascii=False), flush=True)

            calis = {
                "sql": lambda: senaryo_sql(base),
                "sicak": lambda: get_json(base, "/api/sicak-nokta?kategori=kafe"),
                "yer": lambda: get_json(base, "/api/yer-secimi?kategori=eczane&ilce=%C3%87atalca"),
                "acik": lambda: get_json(base, "/api/hizmet-acigi?kategori=eczane"),
                "export": lambda: senaryo_export(base),
                "ogc": lambda: get_json(base, "/ogc/collections/poi/items?limit=10000&f=json"),
                "es": lambda: senaryo_es(base),
            }
            for ad in secim:
                if ad in calis:
                    olc(ad, ornek, calis[ad], sonuclar)
            time.sleep(2)
            sonuclar.append({"senaryo": "bosta_sonda", "rss_mib": round(ornek.rss() / MIB)})
            print(json.dumps(sonuclar[-1], ensure_ascii=False), flush=True)
            try:
                cpu = psutil.Process(p.pid).cpu_times()
                sonuclar.append({"senaryo": "cpu_zamani", "user_sn": round(cpu.user, 1),
                                 "system_sn": round(cpu.system, 1)})
            except psutil.NoSuchProcess:
                pass
        finally:
            ornek.durdur()
            sunucu_durdur(p)
            log.close()
    sonuc = {"ayar": {"tek_cekirdek": args.tek_cekirdek, "max_rows": args.max_rows, "port": args.port,
                      "ornekleme_ms": 100}, "senaryolar": sonuclar}
    if args.cikti:
        Path(args.cikti).write_text(json.dumps(sonuc, ensure_ascii=False, indent=1), encoding="utf-8")


if __name__ == "__main__":
    main()
