"""scripts/run_eval.py davranış puanlaması (LLM çağırmadan)."""
import importlib.util
import os
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture(scope="module")
def ev():
    eski = os.environ.get("ANSWER_CACHE")
    spec = importlib.util.spec_from_file_location("run_eval", ROOT / "scripts" / "run_eval.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)  # modül ANSWER_CACHE=0 yazar: diğer testleri etkilemesin
    if eski is None:
        os.environ.pop("ANSWER_CACHE", None)
    else:
        os.environ["ANSWER_CACHE"] = eski
    return mod


def test_unanswerable(ev):
    ok, _ = ev.davranis_puani("cevaplanamaz", 200, {"sql": None, "aciklama": "Veride puan yok."})
    assert ok
    ok, neden = ev.davranis_puani("cevaplanamaz", 200, {"sql": "SELECT 1", "aciklama": "liste",
                                                        "sonuc": {"row_count": 9}})
    assert not ok and "9 satır" in neden
    # model yer seçimi analizi istedi, sunucu "hangi ilçe?" diye sordu: SQL boş ama doğru sayılmaz
    ok, neden = ev.davranis_puani("cevaplanamaz", 200, {"sql": None, "aciklama": "Hangi ilçeye bakayım?"},
                                  ["analiz istendi (yer_secimi): ilce yok"])
    assert not ok and "analiz istedi" in neden


def test_ambiguous_place(ev):
    acik = "'Turyol İskelesi' adında birden çok yer var: ... Hangisine bakayım?"
    assert ev.davranis_puani("belirsiz", 200, {"sql": None, "aciklama": acik})[0]
    assert not ev.davranis_puani("belirsiz", 200, {"sql": "SELECT 1", "aciklama": acik})[0]
    assert not ev.davranis_puani("belirsiz", 200, {"sql": None, "aciklama": "Kafeleri listeledim."})[0]


def test_control_set_is_separate_and_valid(ev):
    import yaml
    kontrol = yaml.safe_load((ROOT / "eval" / "kontrol.yaml").read_text(encoding="utf-8"))
    eval_ = yaml.safe_load((ROOT / "eval" / "sorular.yaml").read_text(encoding="utf-8"))
    assert len(kontrol) == 10
    assert not {s["soru"] for s in kontrol} & {s["soru"] for s in eval_}
    assert not {s["id"] for s in kontrol} & {s["id"] for s in eval_}
    for s in kontrol:
        assert s["kategori"] in ev.KATEGORI_AD and (s.get("altin") or s.get("beklenen"))
