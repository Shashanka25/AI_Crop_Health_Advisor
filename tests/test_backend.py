"""Checks that need no API key and no network. Run: python -m pytest tests -q"""

import importlib.util
import io
import sys
import types
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient
from PIL import Image

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from backend import main, readers  # noqa: E402
from backend.safety import mentions_banned, sanitise, strip_dose  # noqa: E402


@pytest.fixture
def client(monkeypatch):
    for name in ("ANTHROPIC_API_KEY", "GEMINI_API_KEY", "PATTA_PROVIDER"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(readers.time, "sleep", lambda _: None)
    main._hits.clear()
    return TestClient(main.app)


def leaf() -> dict:
    out = io.BytesIO()
    Image.new("RGB", (64, 64), (60, 140, 50)).save(out, "JPEG")
    return {"photo": ("leaf.jpg", out.getvalue(), "image/jpeg")}


def reply(monkeypatch, text: str, stop_reason: str = "end_turn") -> dict:
    """Stand in for the Anthropic client and record what it was sent."""
    sent = {}

    class Fake:
        def __init__(self):
            self.messages = self

        def create(self, **kwargs):
            sent.update(kwargs)
            block = types.SimpleNamespace(type="text", text=text)
            thinking = types.SimpleNamespace(type="thinking", thinking="")
            return types.SimpleNamespace(content=[thinking, block], stop_reason=stop_reason)

    monkeypatch.setenv("ANTHROPIC_API_KEY", "test")
    monkeypatch.setattr("anthropic.Anthropic", Fake)
    return sent


def test_loads_as_a_lone_file_like_vercel_does():
    spec = importlib.util.spec_from_file_location("lone_main", ROOT / "backend" / "main.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    assert module.app.title == "Patta API"


def test_vercel_entry_point_serves_the_app():
    from backend.vercel_app import app
    assert TestClient(app).get("/api/health").json()["ok"] is True


def test_no_key_is_an_error_and_never_a_made_up_disease(client):
    assert client.get("/api/health").json()["key_present"] is False
    res = client.post("/api/diagnose", files=leaf())
    assert res.status_code == 503
    assert "problem" not in res.json()


def test_reads_a_model_reply(client, monkeypatch):
    sent = reply(monkeypatch, '```json\n{"problem": "Leaf spot", "confidence": 0.9, '
                              '"steps": [{"kind": "field", "title": "Remove bad leaves"}]}\n```')
    res = client.post("/api/diagnose", files=leaf(), data={"language": "Hindi", "crop": "Rice"})
    assert res.status_code == 200
    assert res.json()["problem"] == "Leaf spot"
    assert "Answer in: Hindi" in sent["messages"][0]["content"][1]["text"]


@pytest.mark.parametrize("text,stop", [("sorry", "end_turn"), ('{"problem": "x"}', "max_tokens"), ("", "refusal")])
def test_unusable_replies_are_errors(client, monkeypatch, text, stop):
    reply(monkeypatch, text, stop)
    assert client.post("/api/diagnose", files=leaf()).status_code == 502


def gemini(monkeypatch, *replies) -> list:
    """Stand in for Google's API. Each reply is (status code, body)."""
    calls, queue = [], list(replies)

    def post(url, **kwargs):
        calls.append(kwargs)
        status, body = queue.pop(0) if len(queue) > 1 else queue[0]
        return httpx.Response(status, json=body)

    monkeypatch.setattr("time.sleep", lambda seconds: None)
    monkeypatch.setenv("GEMINI_API_KEY", " test-key\n")
    monkeypatch.setattr("httpx.post", post)
    return calls


def said(text: str, status: str = "completed") -> tuple:
    return 200, {"status": status, "steps": [
        {"type": "thought", "signature": "x"},
        {"type": "model_output", "content": [{"type": "text", "text": text}]},
    ]}


def test_gemini_reads_the_photo(client, monkeypatch):
    calls = gemini(monkeypatch, said('{"problem": "Leaf spot", "confidence": 0.9}'))
    res = client.post("/api/diagnose", files=leaf(), data={"language": "Telugu"})
    assert res.status_code == 200
    assert res.json()["problem"] == "Leaf spot"
    assert calls[0]["headers"]["x-goog-api-key"] == "test-key"
    assert calls[0]["json"]["store"] is False
    photo, prompt = calls[0]["json"]["input"]
    assert photo["mime_type"] == "image/jpeg" and "Answer in: Telugu" in prompt["text"]


def test_which_service_answers(client, monkeypatch):
    def health():
        return client.get("/api/health").json()

    assert health()["provider"] is None
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test")
    assert (health()["provider"], health()["model"]) == ("claude", readers.CLAUDE_MODEL)
    monkeypatch.setenv("GEMINI_API_KEY", "test")
    assert (health()["provider"], health()["model"]) == ("gemini", readers.GEMINI_MODELS[0])
    monkeypatch.setenv("PATTA_PROVIDER", "claude")
    assert health()["provider"] == "claude"
    monkeypatch.setenv("GEMINI_API_KEY", "  ")
    monkeypatch.setenv("PATTA_PROVIDER", "gemini")
    assert health()["key_present"] is False


@pytest.mark.parametrize("answer,status,detail", [
    ((429, {"error": {"code": "quota_exceeded", "message": "m"}}), 429, "daily_limit"),
    ((429, {"error": {"code": "rate_limit_exceeded", "message": "m"}}), 429, "Too many requests. Wait a minute."),
    ((401, {"error": {"code": "authentication", "message": "m"}}), 502, "The model could not be reached."),
    ((400, [{"error": {"code": 400, "message": "API key not valid.", "status": "INVALID_ARGUMENT"}}]),
     502, "The model could not be reached."),
    ((429, [{"error": {"code": 429, "details": [{"quotaId": "GenerateRequestsPerDayPerProjectPerModel-FreeTier"}]}}]),
     429, "daily_limit"),
    ((429, [{"error": {"code": 429, "details": [{"quotaId": "GenerateRequestsPerMinutePerProjectPerModel-FreeTier"}]}}]),
     429, "Too many requests. Wait a minute."),
    ((200, ["not", "an", "object"]), 502, "The model did not finish its answer."),
    (said("", "incomplete"), 502, "The model did not finish its answer."),
    (said("sorry"), 502, "Model did not return usable JSON."),
])
def test_gemini_problems_are_errors(client, monkeypatch, answer, status, detail):
    gemini(monkeypatch, answer)
    res = client.post("/api/diagnose", files=leaf())
    assert (res.status_code, res.json()["detail"]) == (status, detail)


# Copied from real replies.
DAY_USED_UP = (429, {"error": {"code": "too_many_requests", "message":
    "Rate limit exceeded for model gemini-helium (limit: 20 requests per day on Free Tier). "
    "Please retry in 16h42m51s or upgrade your tier at https://aistudio.google.com/rate-limit."}})
MINUTE_USED_UP = (429, {"error": {"code": "too_many_requests", "message":
    "Rate limit exceeded for model gemini-3.8-flash (limit: 5 requests per minute on Free Tier). "
    "Please retry in 40s or upgrade your tier at https://aistudio.google.com/rate-limit."}})
OVERLOADED = (503, {"error": {"code": "service_unavailable", "message":
    "gemini-helium is currently experiencing high demand, spikes in demand are usually temporary."}})


@pytest.mark.parametrize("first", [OVERLOADED, DAY_USED_UP, MINUTE_USED_UP, said("", "incomplete")])
def test_next_model_steps_in(client, monkeypatch, first):
    calls = gemini(monkeypatch, first, said('{"problem": "Leaf spot"}'))
    assert client.post("/api/diagnose", files=leaf()).status_code == 200
    assert [c["json"]["model"] for c in calls] == readers.GEMINI_MODELS[:2]


def test_goes_round_once_more_when_every_model_is_busy(client, monkeypatch):
    calls = gemini(monkeypatch, OVERLOADED)
    assert client.post("/api/diagnose", files=leaf()).status_code == 502
    assert [c["json"]["model"] for c in calls] == readers.GEMINI_MODELS * 2


@pytest.mark.parametrize("replies,detail", [
    ([DAY_USED_UP], "daily_limit"),
    ([MINUTE_USED_UP], "Too many requests. Wait a minute."),
    ([DAY_USED_UP, OVERLOADED], "Too many requests. Wait a minute."),
])
def test_daily_limit_is_only_claimed_when_every_model_hit_it(client, monkeypatch, replies, detail):
    gemini(monkeypatch, *replies)
    res = client.post("/api/diagnose", files=leaf())
    assert (res.status_code, res.json()["detail"]) == (429, detail)


def test_gives_up_before_the_time_runs_out(client, monkeypatch):
    clock = [0.0]
    calls = gemini(monkeypatch, (503, {}))
    refuse = httpx.post

    def slow_refusal(url, **kwargs):
        clock[0] += 14
        return refuse(url, **kwargs)

    monkeypatch.setattr("httpx.post", slow_refusal)
    monkeypatch.setattr("time.sleep", lambda seconds: clock.__setitem__(0, clock[0] + seconds))
    monkeypatch.setattr("backend.readers.time.monotonic", lambda: clock[0])
    assert readers.time.monotonic() == 0
    with pytest.raises(readers.ReaderError) as err:
        readers._ask_gemini("photo", "prompt")
    assert err.value.reason == "unavailable"
    assert 1 < len(calls) < 5
    assert all(readers.SHORTEST_TRY <= c["timeout"] <= readers.LONGEST_TRY for c in calls)


def test_a_bad_key_is_not_tried_over_and_over(client, monkeypatch):
    calls = gemini(monkeypatch, (401, {}))
    assert client.post("/api/diagnose", files=leaf()).status_code == 502
    assert len(calls) == len(readers.GEMINI_MODELS)


def test_next_model_steps_in_after_a_timeout(client, monkeypatch):
    calls = gemini(monkeypatch, said('{"problem": "Leaf spot"}'))
    answer = httpx.post

    def slow_once(url, **kwargs):
        if kwargs["json"]["model"] == readers.GEMINI_MODELS[0]:
            raise httpx.ReadTimeout("slow")
        return answer(url, **kwargs)

    monkeypatch.setattr("httpx.post", slow_once)
    assert client.post("/api/diagnose", files=leaf()).status_code == 200
    assert len(calls) == 1


def test_daily_limit_is_only_claimed_when_both_models_hit_it(client, monkeypatch):
    gemini(monkeypatch, DAY_USED_UP, (503, {}))
    res = client.post("/api/diagnose", files=leaf())
    assert (res.status_code, res.json()["detail"]) == (429, "Too many requests. Wait a minute.")


@pytest.mark.parametrize("country,status", [("DE", 451), ("GB", 451), ("IN", 200)])
def test_free_tier_is_not_offered_where_google_forbids_it(client, monkeypatch, country, status):
    gemini(monkeypatch, said('{"problem": "Leaf spot"}'))
    res = client.post("/api/diagnose", files=leaf(), headers={"x-vercel-ip-country": country})
    assert res.status_code == status


def test_not_an_image(client):
    res = client.post("/api/diagnose", files={"photo": ("a.jpg", b"hello", "image/jpeg")})
    assert res.status_code == 400


@pytest.mark.parametrize("line", [
    "Mix 2 ml per litre.", "Use 2.5g in a tank.", "Add two teaspoons.", "Use half a litre.",
    "2 मिली प्रति लीटर पानी में मिलाएँ।", "५ ग्राम डालें।", "दो चम्मच डालें।", "10 मि.ली. दवा लें।",
    "2 మి.లీ మందు కలపండి.", "౫ గ్రాములు వేయండి.", "రెండు చెంచాలు వేయండి.", "ఒక లీటరు నీటిలో కలపండి.",
])
def test_doses_are_removed(line):
    assert strip_dose(line) == ""


@pytest.mark.parametrize("line", [
    "Remove the 3 lowest leaves today.", "Leave 2 feet between plants.", "Check again in 7 days.",
    "3 दिन बाद फिर देखें।", "नीचे की 4 पत्तियाँ हटाएँ।", "5 గ్రామాలలో ఈ తెగులు ఉంది.", "7 రోజుల తర్వాత మళ్ళీ చూడండి.",
])
def test_ordinary_numbers_stay(line):
    assert strip_dose(line) == line


@pytest.mark.parametrize("text", [
    "Spray monocrotophos", "मोनोक्रोटोफॉस छिड़कें", "మోనోక్రోటోఫాస్ పిచికారీ చేయండి", "एंडोसल्फान", "ఫోరేట్ గుళికలు",
])
def test_banned_names_are_caught(text):
    assert mentions_banned(text)


def test_sanitise_drops_unsafe_lines_everywhere():
    out = sanitise({
        "confidence": 0.9,
        "steps": [{"kind": "chemical", "title": "Mix 2 ml per litre"},
                  {"kind": "chemical", "title": "Spray phorate"},
                  {"kind": "field", "title": "Clear old leaves", "when": "today"}],
        "prevention": ["Use paraquat on weeds", "Rotate crops"],
        "neighbour_alert": "Tell them to use 5 ml.",
    })
    assert [s["title"] for s in out["steps"]] == ["Clear old leaves"]
    assert out["prevention"] == ["Rotate crops"]
    assert out["neighbour_alert"] == ""
    assert out["filtered"] == ["paraquat", "phorate"]


@pytest.mark.parametrize("language,word", [("English", "officer"), ("Telugu", "అధికారి"), ("Hindi", "अधिकारी")])
def test_low_confidence_sends_people_to_an_officer(language, word):
    out = sanitise({"confidence": 0.4, "steps": [{"kind": "field", "title": "x"}]}, language=language)
    assert word in out["steps"][0]["title"]


@pytest.mark.parametrize("junk", [None, [], "text", {"steps": "no"}, {"steps": [None, {"title": 3}]}])
def test_junk_never_crashes(junk):
    assert sanitise(junk)["confidence"] == 0.5


@pytest.mark.parametrize("said_crop,shown", [
    ("Tomato (likely Potato family crop also possible, leaf looks like tomato with ser", "Tomato"),
    ("टमाटर", "टमाटर"),
    ("మొక్కజొన్న (Maize)", "మొక్కజొన్న"),
    ("", "Rice"),
    ("(not sure)", "Rice"),
])
def test_crop_is_just_a_name(said_crop, shown):
    assert sanitise({"crop": said_crop}, fallback_crop="Rice")["crop"] == shown


def test_both_prompts_say_the_same():
    root = Path(__file__).resolve().parent.parent
    server = (root / "backend/prompt.txt").read_text(encoding="utf-8").strip()
    page = (root / "frontend/js/prompt.js").read_text(encoding="utf-8")
    rules = server[server.index("HOW TO JUDGE"):].replace("{{LANGUAGE}}", "${language}")
    assert rules in page


@pytest.mark.parametrize("model,confidence,officer_first", [
    ("gemini-helium", 0.9, False),
    ("gemini-3.5-flash-lite", 0.5, True),
])
def test_lite_models_are_never_trusted_on_their_own(client, monkeypatch, model, confidence, officer_first):
    monkeypatch.setattr(readers, "GEMINI_MODELS", [model])
    gemini(monkeypatch, said('{"problem": "Early blight", "confidence": 0.9, '
                             '"steps": [{"kind": "field", "title": "Remove leaves", "detail": "d", "when": "today"}]}'))
    body = client.post("/api/diagnose", files=leaf()).json()
    assert body["confidence"] == confidence
    assert ("officer" in body["steps"][0]["title"]) is officer_first
