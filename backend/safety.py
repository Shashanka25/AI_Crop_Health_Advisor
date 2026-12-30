"""
The model is asked to be safe in the prompt. This file assumes it
sometimes will not be.

Three jobs:
  1. strip anything that reads like a dose,
  2. refuse to pass on a pesticide that is banned in India or classed
     by the WHO as highly hazardous,
  3. force the shape of the response so the phone never renders half
     an object.

A farmer acting on a wrong dose is the worst thing this project can
do. That is why this runs on the server, after the model, every time.
"""

from __future__ import annotations

import re
from typing import Any

# Banned or severely restricted in India, plus WHO Class Ia/Ib actives
# that still turn up in village shops. Not exhaustive — treat it as a
# floor, and refresh it from the CIB&RC list before any real pilot.
BANNED_ACTIVES = {
    "monocrotophos", "phorate", "methyl parathion", "parathion", "phosphamidon",
    "endosulfan", "carbofuran", "aldicarb", "dichlorvos", "ddvp", "triazophos",
    "methomyl", "benfuracarb", "carbosulfan", "thiometon", "trichlorfon",
    "quinalphos", "alachlor", "dicofol", "methyl bromide", "paraquat",
    "sodium cyanide", "captafol", "chlordane", "heptachlor", "lindane",
    "ethyl mercury chloride", "menazon", "nitrofen", "pentachlorophenol",
    "phenyl mercury acetate", "tetradifon", "toxaphene", "chlorfenapyr",
}

# The same names as they are written in Hindi and Telugu. The prompt asks
# for the English name as well; this catches a reply that forgot it.
# Matched as prefixes, because both languages add endings to a noun.
BANNED_LOCAL = {
    "monocrotophos": ("मोनोक्रोटोफ", "మోనోక్రోటోఫ"),
    "phorate": ("फोरेट", "फ़ोरेट", "ఫోరేట్"),
    "endosulfan": ("एंडोसल्फ", "एन्डोसल्फ", "ఎండోసల్ఫ"),
    "carbofuran": ("कार्बोफ्यूर", "कार्बोफुर", "కార్బోఫ్యూర", "కార్బోఫ్యురా"),
    "carbosulfan": ("कार्बोसल्फ", "కార్బోసల్ఫ"),
    "dichlorvos": ("डाइक्लोरव", "डाईक्लोरव", "డైక్లోర్వ", "డైక్లోరోవ"),
    "triazophos": ("ट्रायजोफ", "ट्राइजोफ", "ట్రయజోఫ", "ట్రైజోఫ", "ట్రయాజోఫ"),
    "quinalphos": ("क्विनालफ", "క్వినాల్ఫ"),
    "methomyl": ("मेथोमिल", "मिथोमिल", "మెథోమిల్", "మిథోమిల్"),
    "paraquat": ("पैराक्वाट", "पैराक्वेट", "పారాక్వాట్", "పారాక్వాట", "పారాక్వేట్"),
    "parathion": ("पैराथियान", "पैराथियॉन", "పారాథియాన్"),
}

# A dose is a number next to a unit. Percentages and ppm are kept:
# they describe a product's formulation, not how much to mix.
# Python's \d already matches Devanagari and Telugu digits.
_LATIN_UNITS = (
    r"(?:ml|cc|l|litres?|liters?|mg|g|gm|gms|grams?|kg|kgs|kilos?|"
    r"tsp|tbsp|teaspoons?|tablespoons?|spoons?|spoonfuls?|capfuls?)\b"
)
# No word boundary after these: \b does not work next to vowel signs, and
# both languages put endings on the unit ("లీటరుకు", "ग्राम").
_LOCAL_UNITS = (
    r"(?:मि\.?\s?ली|मिली|एम\.?\s?एल|ली\.|लीटर|लिटर|ग्राम|ग्रा\.|कि\.?\s?ग्रा|किलो|"
    r"मिलीग्राम|सीसी|चम्मच|ढक्कन|"
    r"మి\.?\s?లీ|మిల్లీ|మిలీ|ఎం\.?\s?ఎల్|లీ\.|లీటర|గ్రాము|గ్రా\.|గ్రా(?![\u0C00-\u0C7F])|"
    r"కి\.?\s?గ్రా|కిలో|కేజీ|సీసీ|చెంచా|స్పూన్|మూత)"
)
_LATIN_NUMBERS = r"\b(?:one|two|three|four|five|six|seven|eight|nine|ten|half)\s+(?:an?\s+)?"
_LOCAL_NUMBERS = (
    r"(?:आधा|आधी|एक|दो|तीन|चार|पाँच|पांच|छह|सात|आठ|नौ|दस|"
    r"అర|ఒక|రెండు|మూడు|నాలుగు|ఐదు|ఆరు|ఏడు|ఎనిమిది|తొమ్మిది|పది)\s+"
)
DOSE = re.compile(
    rf"(?:\d\s*(?:{_LATIN_UNITS}|{_LOCAL_UNITS})"
    rf"|{_LATIN_NUMBERS}{_LATIN_UNITS}"
    rf"|{_LOCAL_NUMBERS}(?:{_LATIN_UNITS}|{_LOCAL_UNITS}))",
    re.IGNORECASE,
)

# A sentence ends at a full stop, but not at the one in "मि.ली." or "గ్రా.".
SENTENCE_END = re.compile(r"(?<=[.!?।])(?<!ली\.)(?<!లీ\.)(?<!ग्रा\.)(?<!గ్రా\.)\s+")

# Invisible joiners that Telugu and Hindi keyboards add inside words.
JOINERS = re.compile("[\u200b\u200c\u200d]")

BRAND_MARK = re.compile(r"[®™]")

VALID_KINDS = ("field", "organic", "chemical")
KIND_ORDER = {"field": 0, "organic": 1, "chemical": 2}


def strip_dose(text: str) -> str:
    """Drop any sentence that carried a dose.

    Deleting just the number leaves "Use , per pump", which reads like a
    typo and invites the farmer to guess. A sentence with a dose in it
    exists to give a dose, so the whole sentence goes and the rest of
    the advice stands.
    """
    if not text:
        return ""
    text = BRAND_MARK.sub("", text)
    kept = [
        part for part in SENTENCE_END.split(text)
        if part.strip() and not DOSE.search(JOINERS.sub("", part))
    ]
    cleaned = " ".join(kept)
    cleaned = re.sub(r"\s+([.,;])", r"\1", cleaned)
    return re.sub(r"\s{2,}", " ", cleaned).strip(" ,;")


def mentions_banned(text: str) -> str | None:
    low = JOINERS.sub("", text or "").lower()
    for active in BANNED_ACTIVES:
        if re.search(rf"\b{re.escape(active)}\b", low):
            return active
    for active, spellings in BANNED_LOCAL.items():
        if any(spelling in low for spelling in spellings):
            return active
    return None


def _clamp(value: Any, lo: float, hi: float, default: float) -> float:
    try:
        return max(lo, min(hi, float(value)))
    except (TypeError, ValueError):
        return default


def _one_of(value: Any, allowed: tuple[str, ...], default: str) -> str:
    return value if value in allowed else default


def _text(value: Any, limit: int = 1200) -> str:
    return str(value).strip()[:limit] if isinstance(value, str) else ""


def _crop_name(value: Any) -> str:
    """Models sometimes explain their guess here. Keep just the name."""
    return re.split(r"[(,;:.\n]", _text(value))[0].strip()[:40].strip()


def _lines(value: Any, cap: int = 6) -> list[str]:
    if not isinstance(value, list):
        return []
    return [_text(v, 300) for v in value if _text(v, 300)][:cap]


# The first step when the reading is not confident, in the farmer's language.
REFERRAL = {
    "English": (
        "Show this leaf to an agriculture officer first",
        "The reading is not confident enough to act on. Take this leaf or this photo "
        "to your nearest agriculture officer or the Kisan Call Centre before buying or "
        "spraying anything.",
        "today",
    ),
    "Telugu": (
        "ముందు ఈ ఆకును వ్యవసాయ అధికారికి చూపించండి",
        "ఈ ఫలితం అంత ఖచ్చితంగా లేదు. ఏదైనా కొనే ముందు లేదా పిచికారీ చేసే ముందు ఈ ఆకును "
        "లేదా ఫోటోను దగ్గరలోని వ్యవసాయ అధికారికి చూపించండి, లేదా కిసాన్ కాల్ సెంటర్‌కు ఫోన్ చేయండి.",
        "ఈ రోజే",
    ),
    "Hindi": (
        "पहले यह पत्ती कृषि अधिकारी को दिखाएँ",
        "यह नतीजा पक्का नहीं है। कुछ भी खरीदने या छिड़कने से पहले यह पत्ती या फोटो "
        "नज़दीकी कृषि अधिकारी को दिखाएँ, या किसान कॉल सेंटर पर फोन करें।",
        "आज ही",
    ),
}
# In a live test only the main model suspected late blight on a late blight
# photo. The backups said early blight, at up to 75%. Hold them under 0.6, so
# the farmer is always sent to an officer first.
BACKUP_CONFIDENCE = 0.5
OFFICER = ("officer", "అధికారి", "अधिकारी")


def sanitise(raw: dict, fallback_crop: str = "", language: str = "English",
             max_confidence: float = 1.0) -> dict:
    """Shape-check and safety-check one model reply. Never raises."""
    data = raw if isinstance(raw, dict) else {}
    removed: list[str] = []

    def advice(value: str) -> str:
        """Free text with doses gone, or nothing if it names a banned active."""
        banned = mentions_banned(value)
        if banned:
            removed.append(banned)
            return ""
        return strip_dose(value)

    raw_steps = data.get("steps")
    steps = []
    for step in (raw_steps if isinstance(raw_steps, list) else [])[:6]:
        if not isinstance(step, dict):
            continue
        title = _text(step.get("title"), 160)
        if not title:
            continue
        detail = _text(step.get("detail"), 600)

        banned = mentions_banned(f"{title} {detail}")
        if banned:
            # Do not try to rewrite the step. Drop it and say why.
            removed.append(banned)
            continue

        title = strip_dose(title)
        if not title:
            continue  # the title itself was a dose, so nothing is left to do

        steps.append({
            "kind": _one_of(step.get("kind"), VALID_KINDS, "field"),
            "title": title,
            "detail": strip_dose(detail),
            "when": strip_dose(_text(step.get("when"), 80)),
        })

    steps.sort(key=lambda s: KIND_ORDER[s["kind"]])

    confidence = min(_clamp(data.get("confidence"), 0.0, 1.0, 0.5), max_confidence)

    result = {
        "ok": data.get("ok") is not False,
        "is_plant": data.get("is_plant") is not False,
        "image_quality": _one_of(data.get("image_quality"), ("good", "poor"), "good"),
        "retake_tip": _text(data.get("retake_tip"), 240),
        "crop": _crop_name(data.get("crop")) or fallback_crop,
        "problem": _text(data.get("problem"), 160) or "—",
        "problem_local": _text(data.get("problem_local"), 160),
        "confidence": confidence,
        "severity": _one_of(data.get("severity"), ("low", "moderate", "high"), "moderate"),
        "spread_risk": _one_of(data.get("spread_risk"), ("low", "medium", "high"), "low"),
        "what_i_see": strip_dose(_text(data.get("what_i_see"))),
        "why_it_happens": strip_dose(_text(data.get("why_it_happens"))),
        "steps": steps,
        "prevention": [line for line in map(advice, _lines(data.get("prevention"))) if line],
        "see_expert_if": [line for line in map(strip_dose, _lines(data.get("see_expert_if"))) if line],
        "neighbour_alert": advice(_text(data.get("neighbour_alert"), 240)),
        "filtered": sorted(set(removed)),
    }

    # If the model was unsure, the first thing on screen is a person,
    # not a product. This is enforced here as well as in the prompt.
    if confidence < 0.6:
        title, detail, when = REFERRAL.get(language, REFERRAL["English"])
        referral = {"kind": "field", "title": title, "detail": detail, "when": when}
        first = steps[0]["title"].lower() if steps else ""
        if not any(word in first for word in OFFICER):
            result["steps"] = [referral] + steps

    return result
