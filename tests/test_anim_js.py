"""web/anim.js birim testleri (adım satırları, zamanlama): tests/js/anim_test.html headless Edge/Chrome'da
açılır, sonuç JSON'u okunur. Tarayıcı bulunamazsa tarayıcı testleri atlanır (CHROME_PATH ile yol verilebilir)."""
import html
import json
import re
import subprocess
from pathlib import Path

import pytest

from app.site_selection import YARICAP_M
from tests.test_export_js import BROWSER

ROOT = Path(__file__).resolve().parent.parent
PAGE = ROOT / "tests" / "js" / "anim_test.html"
N_TESTS = 18


@pytest.fixture(scope="module")
def results(tmp_path_factory):
    if not BROWSER:
        pytest.skip("headless tarayıcı yok (Edge/Chrome); CHROME_PATH ile verilebilir")
    profile = tmp_path_factory.mktemp("browser-profile")
    out = subprocess.run(
        [BROWSER, "--headless=new", "--disable-gpu", "--no-first-run", "--allow-file-access-from-files",
         f"--user-data-dir={profile}", "--dump-dom", PAGE.as_uri()],
        capture_output=True, timeout=60,
    ).stdout.decode("utf-8", "replace")
    m = re.search(r'<pre id="out">(.*?)</pre>', out, re.S)
    assert m, f"test sayfası okunamadı:\n{out[:500]}"
    return json.loads(html.unescape(m.group(1)))


def test_all_js_tests_ran(results):
    assert len(results) == N_TESTS


@pytest.mark.parametrize("i", range(N_TESTS))
def test_js(results, i):
    r = results[i]
    assert r["ok"], f"{r['name']}: {r.get('error')}"


def test_candidate_spacing_matches_site_selection():
    """'en az 500 m aralıkla' satırı sunucudaki aday aralığıyla aynı sayıyı söylemeli."""
    src = (ROOT / "web" / "anim.js").read_text(encoding="utf-8")
    m = re.search(r"const ADAY_ARALIK_M = (\d+);", src)
    assert m and int(m.group(1)) == YARICAP_M
