"""web/export.js birim testleri: tests/js/export_test.html headless Edge/Chrome'da açılır, sonuç JSON'u okunur.
Tarayıcı bulunamazsa testler atlanır (CI'da CHROME_PATH ile yol verilebilir)."""
import html
import json
import os
import re
import shutil
import subprocess
from pathlib import Path

import pytest

PAGE = Path(__file__).resolve().parent / "js" / "export_test.html"
CANDIDATES = [
    os.getenv("CHROME_PATH", ""),
    r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
    r"C:\Program Files\Microsoft\Edge\Application\msedge.exe",
    r"C:\Program Files\Google\Chrome\Application\chrome.exe",
    shutil.which("chromium") or "", shutil.which("chromium-browser") or "",
    shutil.which("google-chrome") or "", shutil.which("microsoft-edge") or "",
]
BROWSER = next((p for p in CANDIDATES if p and Path(p).exists()), None)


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
    assert len(results) >= 12


@pytest.mark.parametrize("i", range(12))
def test_js(results, i):
    r = results[i]
    assert r["ok"], f"{r['name']}: {r.get('error')}"
