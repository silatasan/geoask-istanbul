"""
Örnek soruların cevapları için disk önbelleği.

- Yalnızca arayüzdeki örnek sorular önbelleğe girer; anahtar normalize edilmiş soru metnidir.
- Konumlu veya sohbet geçmişli istekler hiçbir zaman önbellekten cevaplanmaz ve önbelleğe yazılmaz.
- Her kayıt bir parmak izi taşır: veritabanı dosyasının boyutu + içeriğinin özeti + sistem prompt'unun özeti.
  Veritabanı yeniden üretilince (ya da prompt/şema değişince) eski kayıtlar kendiliğinden geçersiz olur. Değişme
  zamanı kullanılmaz: dosya imaja kopyalanınca değişir, aynı veritabanının kayıtları konteynerde de geçerli kalmalı.
- Tohum (seed_dir): konteyner imajına konan örnek cevaplar açılışta önbellek klasörüne kopyalanır
  (scripts/build_cache_seed.py). Yalnızca örnek sorulara ait dosyalar alınır; parmak izi okunurken denetlenir.
"""
import hashlib
import json
import os
import re
import shutil
import time
from pathlib import Path
from typing import Iterable


def normalize(question: str) -> str:
    """Büyük/küçük harf (Türkçe İ/I dahil), boşluk ve sondaki noktalama farklarını yok sayar."""
    q = question.replace("İ", "i").replace("I", "ı").lower()
    q = re.sub(r"[’`´]", "'", q)
    q = re.sub(r"\s+", " ", q).strip()
    return q.rstrip(" ?.!")


class AnswerCache:
    def __init__(self, directory: str | Path, db_path: str | Path, salt: str, questions: Iterable[str],
                 seed_dir: str | Path | None = None):
        self.dir = Path(directory)
        self.db_path = Path(db_path)
        self.salt = hashlib.sha256(salt.encode("utf-8")).hexdigest()[:16]
        questions = list(questions)
        self.keys = {normalize(q) for q in questions}
        self._ozet: tuple[tuple[int, int], str] | None = None  # ((boyut, mtime_ns), içerik özeti)
        if seed_dir:
            self.seed(seed_dir, questions)

    def seed(self, seed_dir: str | Path, questions: Iterable[str]) -> int:
        """Tohum klasöründeki örnek soru kayıtlarını, önbellekte yoksa kopyalar. Kopyalanan dosya sayısı."""
        n = 0
        for q in questions:
            src, dst = Path(seed_dir) / self._path(q).name, self._path(q)
            if src.is_file() and not dst.exists():
                try:
                    self.dir.mkdir(parents=True, exist_ok=True)
                    shutil.copyfile(src, dst)
                    n += 1
                except OSError:
                    pass  # tohum kopyalanamazsa soru LLM'e gider
        return n

    def eligible(self, question: str, history=None, konum=None) -> bool:
        return not history and not konum and normalize(question) in self.keys

    def _fingerprint(self) -> str | None:
        try:
            st = self.db_path.stat()
            durum = (st.st_size, st.st_mtime_ns)
            if self._ozet is None or self._ozet[0] != durum:  # içerik özeti dosya değişmedikçe bir kez hesaplanır
                h = hashlib.sha256()
                with self.db_path.open("rb") as f:
                    for parca in iter(lambda: f.read(1 << 20), b""):
                        h.update(parca)
                self._ozet = (durum, h.hexdigest()[:16])
        except OSError:
            return None
        return f"{st.st_size}:{self._ozet[1]}:{self.salt}"

    def _path(self, question: str) -> Path:
        return self.dir / (hashlib.sha256(normalize(question).encode("utf-8")).hexdigest()[:24] + ".json")

    def get(self, question: str) -> dict | None:
        """{"cevap": {...}, "tarih": ISO} ya da None (yok / bozuk / veritabanı değişmiş)."""
        fp = self._fingerprint()
        path = self._path(question)
        try:
            rec = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        if fp is None or rec.get("parmak_izi") != fp or not isinstance(rec.get("cevap"), dict):
            try:
                path.unlink()  # eski veritabanına ait: bir daha okunmasın
            except OSError:
                pass
            return None
        return rec

    def put(self, question: str, answer: dict):
        fp = self._fingerprint()
        if fp is None:
            return
        rec = {"soru": normalize(question), "parmak_izi": fp,
               "tarih": time.strftime("%Y-%m-%dT%H:%M:%S%z"), "cevap": answer}
        try:
            self.dir.mkdir(parents=True, exist_ok=True)
            path = self._path(question)
            tmp = path.with_suffix(f".{os.getpid()}.tmp")
            tmp.write_text(json.dumps(rec, ensure_ascii=False), encoding="utf-8")
            os.replace(tmp, path)  # yarım yazılmış dosya okunmasın
        except OSError:
            pass  # önbellek yazılamazsa cevap yine döner
