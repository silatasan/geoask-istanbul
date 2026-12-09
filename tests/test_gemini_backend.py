"""Gemini / OpenAI uyumlu backend'i sahte HTTP transport ile test eder."""
import json

import httpx
import pytest

from app.errors import QueryError
from app.llm import LLMProviderError, OpenAICompatBackend, SqlGenerator


def tool_msg(sql, expl, call_id):
    return {"choices": [{"message": {"role": "assistant", "content": None, "tool_calls": [
        {"id": call_id, "type": "function",
         "function": {"name": "submit_query", "arguments": json.dumps({"sql": sql, "explanation": expl})}}]}}]}


def make_backend(responses, seen):
    def handler(request: httpx.Request):
        seen.append(json.loads(request.content))
        status, body = responses.pop(0)
        return httpx.Response(status, json=body)
    # Tekrar deneme kapalı: her sahte yanıt tek bir HTTP isteğine karşılık gelir ve test beklemez.
    return OpenAICompatBackend("sys", "gemini-test", "KEY", "https://x.test/v1beta/openai",
                               "low", transport=httpx.MockTransport(handler), retries_per_model=0)


def test_tool_call_and_self_correction():
    seen = []
    be = make_backend([(200, tool_msg("SELECT bozuk", "ilk", "c1")),
                       (200, tool_msg("SELECT 1 AS x", "tamam", "c2"))], seen)

    def execute(sql):
        if "bozuk" in sql:
            raise QueryError("Binder Error")
        return sql, {"row_count": 1}

    out = SqlGenerator(be).ask("soru", execute)
    assert out.sql == "SELECT 1 AS x" and out.attempts == 2
    assert seen[0]["tool_choice"] == "required" and seen[0]["reasoning_effort"] == "low"
    assert seen[0]["messages"][0]["role"] == "system"
    last = seen[1]["messages"]
    assert last[-1]["role"] == "tool" and last[-1]["tool_call_id"] == "c1" and "Binder" in last[-1]["content"]


def test_json_in_content_fallback():
    seen = []
    body = {"choices": [{"message": {"role": "assistant",
            "content": '```json\n{"sql": "SELECT 2", "explanation": "x"}\n```'}}]}
    be = make_backend([(200, body)], seen)
    out = SqlGenerator(be).ask("q", lambda s: (s, {"row_count": 0}))
    assert out.sql == "SELECT 2"


def tool_msg_oneri(sql, expl, oneri, call_id):
    body = tool_msg(sql, expl, call_id)
    body["choices"][0]["message"]["tool_calls"][0]["function"]["arguments"] = json.dumps(
        {"sql": sql, "explanation": expl, "oneri": oneri})
    return body


def test_history_reaches_openai_compat_and_oneri_is_parsed():
    seen = []
    be = make_backend([(200, tool_msg_oneri("SELECT 3", "Şişli'deki eczaneler.", "Beşiktaş ile karşılaştır", "c1"))], seen)
    history = [{"soru": "Beşiktaş'taki eczaneler", "aciklama": "Beşiktaş'taki eczaneler listelendi.",
                "sql": "SELECT p.ad FROM poi p WHERE p.kategori = 'eczane' AND p.ilce_norm = norm('Beşiktaş')",
                "satir_sayisi": 120}]
    out = SqlGenerator(be).ask("aynısını Şişli için yap", lambda s: (s, {"row_count": 1}), history)
    user = seen[0]["messages"][1]
    assert user["role"] == "user" and "<gecmis>" in user["content"]
    assert "norm('Beşiktaş')" in user["content"] and "Satır sayısı: 120" in user["content"]
    assert user["content"].endswith("<yeni_mesaj>aynısını Şişli için yap</yeni_mesaj>")
    assert "oneri" in seen[0]["tools"][0]["function"]["parameters"]["properties"]
    assert out.oneri == "Beşiktaş ile karşılaştır"


def test_konum_and_rota_with_openai_compat():
    seen = []
    body = tool_msg("SELECT 4", "En yakın eczane.", "c1")
    body["choices"][0]["message"]["tool_calls"][0]["function"]["arguments"] = json.dumps(
        {"sql": "SELECT 4", "explanation": "En yakın eczane.", "rota": True})
    be = make_backend([(200, body)], seen)
    out = SqlGenerator(be).ask("en yakın eczaneye yol tarifi", lambda s: (s, {"row_count": 1}),
                               konum={"lon": 29.0, "lat": 41.0})
    user = seen[0]["messages"][1]["content"]
    assert "<konum>Kullanıcının konumu: lon 29.00000, lat 41.00000</konum>" in user
    props = seen[0]["tools"][0]["function"]["parameters"]["properties"]
    assert props["rota"]["type"] == "boolean"
    assert out.rota is True


def test_baslik_with_openai_compat():
    seen = []
    body = tool_msg("SELECT 5", "Kağıthane'deki eczaneleri buldum.", "c1")
    body["choices"][0]["message"]["tool_calls"][0]["function"]["arguments"] = json.dumps(
        {"sql": "SELECT 5", "explanation": "Kağıthane'deki eczaneleri buldum.", "baslik": "Kağıthane'deki eczaneler"})
    be = make_backend([(200, body)], seen)
    out = SqlGenerator(be).ask("Kağıthanedeki eczaneleri sorgula bi bakayım", lambda s: (s, {"row_count": 1}))
    params = seen[0]["tools"][0]["function"]["parameters"]
    assert params["properties"]["baslik"]["type"] == "string" and "baslik" in params["required"]
    assert out.baslik == "Kağıthane'deki eczaneler"


def test_deger_etiketi_with_openai_compat():
    seen = []
    body = tool_msg("SELECT 6", "x", "c1")
    body["choices"][0]["message"]["tool_calls"][0]["function"]["arguments"] = json.dumps(
        {"sql": "SELECT 6", "explanation": "x", "baslik": "10 bin kişiye düşen eczane",
         "deger_etiketi": "10 bin kişiye eczane"})
    be = make_backend([(200, body)], seen)
    out = SqlGenerator(be).ask("İlçelere göre 10 bin kişiye düşen eczane sayısı", lambda s: (s, {"row_count": 1}))
    params = seen[0]["tools"][0]["function"]["parameters"]
    assert params["properties"]["deger_etiketi"]["type"] == "string" and "deger_etiketi" not in params["required"]
    assert out.deger_etiketi == "10 bin kişiye eczane"


def test_deger_etiketi_missing_with_openai_compat():
    be = make_backend([(200, tool_msg("SELECT 7", "x", "c1"))], [])
    assert SqlGenerator(be).ask("q", lambda s: (s, {"row_count": 1})).deger_etiketi is None


@pytest.mark.parametrize("status,needle", [(429, "kota"), (401, "anahtar"), (500, "500")])
def test_provider_errors(status, needle):
    be = make_backend([(status, {"error": "x"})], [])
    with pytest.raises(LLMProviderError, match=needle):
        SqlGenerator(be).ask("q", lambda s: (s, {}))


# ---- LLM deneme kaydı (query_log'a model, süre ve sonuç olarak yazılır) ----
def _backend(handler, model="a,b,c"):
    return OpenAICompatBackend("sys", model, "KEY", "https://x.test/v1beta/openai", "low",
                               transport=httpx.MockTransport(handler), retries_per_model=0)


def test_llm_calls_record_model_duration_and_outcome():
    # a: zaman aşımı → b: model adı yok (404) → c: meşgul (503); hepsi başarısız → hata
    def handler(request):
        model = json.loads(request.content)["model"]
        if model == "a":
            raise httpx.ReadTimeout("yavaş", request=request)
        return httpx.Response({"b": 404, "c": 503}[model], json={"error": "x"})

    calls = []
    with pytest.raises(LLMProviderError):
        SqlGenerator(_backend(handler)).ask("q", lambda s: (s, {}), llm_calls=calls)
    assert [(c["model"], c["sonuc"]) for c in calls] == [("a", "timeout"), ("b", "404"), ("c", "503")]
    assert all(isinstance(c["ms"], int) and c["ms"] >= 0 for c in calls)


def test_llm_calls_record_fallback_and_self_correction():
    answers = [(429, {"error": "kota"}), (200, tool_msg("SELECT bozuk", "x", "c1")),
               (200, tool_msg("SELECT 1", "x", "c2"))]

    def handler(request):
        status, body = answers.pop(0)
        return httpx.Response(status, json=body)

    def execute(sql):
        if "bozuk" in sql:
            raise QueryError("Binder Error")
        return sql, {"row_count": 1}

    calls = []
    out = SqlGenerator(_backend(handler, "a,b")).ask("q", execute, llm_calls=calls)
    assert out.attempts == 2
    # her LLM çağrısı listenin başından başlar: düzeltme denemesi yine önce a'ya gider
    assert [(c["model"], c["sonuc"]) for c in calls] == [("a", "429"), ("b", "ok"), ("a", "ok")]


def test_llm_calls_are_optional():
    be = _backend(lambda r: httpx.Response(200, json=tool_msg("SELECT 1", "x", "c1")), "a")
    assert SqlGenerator(be).ask("q", lambda s: (s, {"row_count": 1})).sql == "SELECT 1"
