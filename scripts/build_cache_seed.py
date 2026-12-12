"""
Konteyner imajı için önbellek tohumu: boş ekrandaki örnek kartların (app.main.EXAMPLES) geçerli önbellek
kayıtlarını data/cache_seed/ klasörüne kopyalar. Dockerfile bu klasörü imaja koyar; uygulama açılışta kayıtları
/tmp'deki önbelleğe kopyalar (ANSWER_CACHE_SEED_DIR). Yerelde sorulan diğer soruların kayıtları alınmaz.

Kayıtlar, uygulamanın kullandığı parmak iziyle (veritabanı içeriği + sistem prompt'u) denetlenir. Eksik ya da
eski bir kayıt varsa betik hata verir: o soruyu önce yerel sunucuda sorup önbelleğe girmesini sağla.

    python scripts/build_cache_seed.py            # data/cache → data/cache_seed
"""
import argparse
import shutil
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from app.cache import AnswerCache  # noqa: E402
from app.config import settings  # noqa: E402
from app.db import Database  # noqa: E402
from app.llm import build_system_prompt  # noqa: E402
from app.main import EXAMPLE_QUESTIONS  # noqa: E402
from app.schema import build_schema_text  # noqa: E402


def main():
    sys.stdout.reconfigure(encoding="utf-8")
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--hedef", default=str(ROOT / "data" / "cache_seed"), help="tohum klasörü")
    args = ap.parse_args()

    db = Database(settings.db_path)
    system = build_system_prompt(build_schema_text(db.con))  # uygulamanın açılışta kurduğu prompt
    db.con.close()
    cache = AnswerCache(settings.answer_cache_dir, settings.db_path, system, EXAMPLE_QUESTIONS)

    eksik = [q for q in EXAMPLE_QUESTIONS if cache.get(q) is None]
    if eksik:
        print("Önbellekte geçerli kaydı olmayan örnek sorular (önce yerel sunucuda sor):")
        for q in eksik:
            print(f"  - {q}")
        sys.exit(1)

    hedef = Path(args.hedef)
    hedef.mkdir(parents=True, exist_ok=True)
    for eski in hedef.glob("*.json"):
        eski.unlink()
    toplam = 0
    for q in EXAMPLE_QUESTIONS:
        src = cache._path(q)
        shutil.copyfile(src, hedef / src.name)
        toplam += src.stat().st_size
        print(f"  {src.name}  {src.stat().st_size / 1024:7.0f} KB  {q}")
    print(f"{len(EXAMPLE_QUESTIONS)} kayıt, {toplam / 1024 / 1024:.1f} MB → {hedef}")


if __name__ == "__main__":
    main()
