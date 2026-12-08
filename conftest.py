"""Testlerin gerçek data/query_log.jsonl dosyasına yazmasını engeller.

app.config.settings, app import edilirken LOG_PATH'i bir kez okur. Kök dizindeki bu conftest.py
test modüllerinden önce yüklendiği için ortam değişkeni burada ayarlanmalıdır.
"""
import atexit
import os
import shutil
import tempfile

_LOG_DIR = tempfile.mkdtemp(prefix="geoask-test-")
os.environ["LOG_PATH"] = os.path.join(_LOG_DIR, "query_log.jsonl")
atexit.register(shutil.rmtree, _LOG_DIR, ignore_errors=True)
