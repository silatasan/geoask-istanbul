"""
Örnek soruların cevapları için disk önbelleği.

- Yalnızca arayüzdeki örnek sorular önbelleğe girer; anahtar normalize edilmiş soru metnidir.
- Konumlu veya sohbet geçmişli istekler hiçbir zaman önbellekten cevaplanmaz ve önbelleğe yazılmaz.
- Her kayıt bir parmak izi taşır: veritabanı dosyasının boyutu + değişme zamanı + sistem prompt'unun özeti.
  Veritabanı yeniden üretilince (ya da prompt/şema değişince) eski kayıtlar kendiliğinden geçersiz olur.
"""
import hashlib
import json
import os
import re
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
    def __init__(self, directory: str | Path, db_path: str | Path, salt: str, questions: Iterable[str]):
        self.dir = Path(directory)
        self.db_path = Path(db_path)
        self.salt = hashlib.sha256(salt.encode("utf-8")).hexdigest()[:16]
        self.keys = {normalize(q) for q in questions}

    def eligible(self, question: str, history=None, konum=None) -> bool:
        return not history and not konum and normalize(question) in self.keys

    def _fingerprint(self) -> str | None:
        try:
            st = self.db_path.stat()
        except OSError:
            return None
        return f"{st.st_size}:{st.st_mtime_ns}:{self.salt}"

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
