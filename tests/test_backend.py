"""Checks that need no API key and no network. Run: python -m pytest tests -q"""

import importlib.util
import io
import sys
import types
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from PIL import Image

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from backend import main  # noqa: E402
from backend.safety import mentions_banned, sanitise, strip_dose  # noqa: E402


@pytest.fixture
def client(monkeypatch):
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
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
