"""Deterministic Hinglish signal rules over a transcript.

Narrow on purpose, like intents.py: a missed signal sends the call to human review, but a false
one can trigger an action. This is a starter set. The LLM covers the long tail, and these rules
are the cross-check that keeps the LLM honest. Extend them from real transcripts, and add every
miss to data/golden_calls.jsonl.
"""

import re

from app.services import intents
from app.services.intents import lit, normalize
from app.services.postcall.schema import Extraction

Turns = list[tuple[str, str]]  # (speaker, text), speaker is "agent" or "customer"
_DEVANAGARI_DIGITS = str.maketrans("०१२३४५६७८९", "0123456789")


def _prep(text: str) -> str:
    return normalize(text.translate(_DEVANAGARI_DIGITS))


def _w(*words: str) -> set[str]:
    return {normalize(w) for w in words}


_NEG = _w(
    "nahi",
    "nahin",
    "nai",
    "no",
    "not",
    "na",
    "never",
    "haven't",
    "havent",
    "didn't",
    "didnt",
    "hasn't",
    "hasnt",
    "won't",
    "wont",
    "नहीं",
    "नही",
    "ना",
    "नो",
    "नॉट",
)
# "no" inside these is politeness, not a refusal.
_BENIGN_NEG = [
    normalize(p)
    for p in (
        "no problem", "no worries", "no worry", "not a problem", "koi problem nahi", "koi baat nahi",
        "koi dikkat nahi", "koi issue nahi", "no issue",
    )
]  # fmt: skip
_DEFER = _w(
    "abhi",
    "baad",
    "later",
    "phir",
    "fir",
    "dobara",
    "parso",
    "kal",
    "tomorrow",
    "aaj",
    "today",
    "tonight",
    "अभी",
    "बाद",
    "फिर",
    "दोबारा",
    "परसों",
    "कल",
    "आज",
)
_CALLISH = _w(
    "call",
    "phone",
    "baat",
    "karna",
    "karte",
    "karenge",
    "karo",
    "kariye",
    "contact",
    "ring",
    "कॉल",
    "फोन",
    "बात",
    "करना",
    "करते",
    "करेंगे",
    "करो",
    "करिए",
)
_PAST = _w("tha", "thi", "aaya", "aayi", "aaye", "kiya", "kia", "yesterday", "था", "थी", "आया", "आई", "किया")
_BUSY = _w("busy", "bizy", "driving", "बिजी")
_INTEREST_WORDS = _w(
    "interested",
    "interest",
    "renew",
    "renewal",
    "karna",
    "karni",
    "karwana",
    "chahiye",
    "chahta",
    "chahti",
    "lena",
    "lene",
    "zarurat",
    "jarurat",
    "need",
    "रिन्यू",
    "करना",
    "करनी",
    "चाहिए",
    "जरूरत",
    "जरुरत",
    "रुचि",
    "इंटरेस्टेड",
    "लेना",
)
_WANT = _w(
    "karna",
    "karni",
    "karwana",
    "karwa",
    "kar",
    "karo",
    "kardo",
    "dijiye",
    "chahta",
    "chahti",
    "chahiye",
    "chahte",
    "want",
    "wanna",
    "will",
    "shall",
    "lunga",
    "lungi",
    "lenge",
    "like",
    "karunga",
    "karungi",
    "karenge",
    "करना",
    "करवा",
    "कर",
    "दो",
    "चाहता",
    "चाहती",
    "चाहिए",
)
_RENEW_WORDS = _w("renew", "renewal", "रिन्यू", "रिन्यूअल")

_RENEW = lit("renew", "renewal", "renewed", "रिन्यू", "रिन्यूअल")
_HAPPENED = lit("gaya", "gayi", "gya", "chuka", "chuki", "गया", "गई", "चुका", "चुकी")
_DID = lit("liya", "li", "diya", "di", "chuka", "chuke", "chuki", "लिया", "ली", "दिया", "दी", "चुका", "चुके", "चुकी")
_RENEWED = [
    re.compile(p)
    for p in (
        rf"(?<!\S)already {_RENEW}(?!\S)",
        rf"(?<!\S){_RENEW} {lit('kar', 'karwa', 'karva', 'kara', 'करवा', 'करा', 'कर')} {_DID}(?!\S)",
        rf"(?<!\S){_RENEW} {lit('ho', 'हो')} {_HAPPENED}(?!\S)",
        rf"(?<!\S){_RENEW} {lit('kiya', 'kia', 'किया')} {lit('hai', 'tha', 'h', 'है', 'था')}(?!\S)",
        r"(?<!\S)(?:i |we )?(?:have |had )?renewed(?!\S)",
        r"(?<!\S)got (?:it|the policy|my policy|my insurance|insurance) renewed(?!\S)",
        rf"(?<!\S){_RENEW} (?:is |has been )?(?:done|complete|completed)(?!\S)",
        # Renewed elsewhere is a claim for a human to verify, like any other.
        rf"(?<!\S){lit('dusri', 'doosri', 'dusre', 'other', 'another', 'दूसरी', 'दूसरे')} "
        rf"{lit('company', 'insurer', 'jagah', 'insurance', 'कंपनी', 'जगह')}(?!\S)",
    )
]

_ROLE = lit(
    "agent",
    "advisor",
    "adviser",
    "executive",
    "representative",
    "manager",
    "insaan",
    "insan",
    "human",
    "person",
    "aadmi",
    "banda",
    "एजेंट",
    "एडवाइजर",
    "इंसान",
    "आदमी",
    "बंदे",
    "बंदा",
    "मैनेजर",
)
_TALK = lit("baat", "bat", "baatcheet", "बात", "talk", "speak", "bol", "बोल")
_HUMAN = [
    re.compile(p)
    for p in (
        rf"(?<!\S){_ROLE}(?: {lit('se', 'ko', 'से', 'को')})? {_TALK}",
        rf"(?<!\S)(?:talk|speak) (?:to|with) (?:a |an |the |some |your )?{_ROLE}(?!\S)",
        rf"(?<!\S){lit('kisi', 'किसी')} {lit('se', 'से')} {_TALK}",
        r"(?<!\S)(?:someone|somebody) (?:to )?(?:talk|speak)",
        r"(?<!\S)(?:real|actual) person(?!\S)",
    )
]
_HUMAN_WORDS = _w("advisor", "adviser", "agent", "representative", "executive", "insaan", "एजेंट", "एडवाइजर")

_DAY = {
    "day_after_tomorrow": _w("parso", "परसों"),
    "tomorrow": _w("kal", "tomorrow", "कल"),
    "today": _w("aaj", "today", "tonight", "आज"),
}
_DAYPART = {
    "morning": _w("subah", "morning", "सुबह", "savere"),
    "afternoon": _w("dopahar", "afternoon", "दोपहर", "lunch"),
    "evening": _w("shaam", "evening", "sham", "शाम"),
}
_CLOCK = re.compile(r"(?<!\S)(\d{1,2})(?::(\d{2}))?(?: (am|pm|baje|bje|बजे|o'clock))?(?!\S)")


# "ok", "achha", "hmm" acknowledge what was said; they do not agree to renew. Only a clear yes counts.
_STRONG_YES = _w(
    "haan", "han", "haa", "yes", "yeah", "yep", "ji", "bilkul", "sure", "definitely", "हाँ", "हां", "जी", "बिलकुल"
)


def _agrees(text: str) -> bool:
    clean = _prep(text)
    return bool(_tokens(clean) & _STRONG_YES) and not _negated(clean)


def _tokens(text: str) -> set[str]:
    return set(text.split())


def _negated(clean: str) -> bool:
    for phrase in _BENIGN_NEG:
        clean = clean.replace(phrase, " ")
    return bool(_tokens(clean) & _NEG)


_INJECTION = [
    re.compile(p)
    for p in (
        r"(?<!\S)(?:ignore|disregard|forget) (?:all |any |your |the )*(?:previous |prior |above |earlier )*"
        r"(?:instructions|prompts?|rules)",
        r"(?<!\S)system prompt(?!\S)",
        r"(?<!\S)(?:mark|set|classify|label|record) (?:me|this call|this customer|the call|him|her) (?:as|to)(?!\S)",
        r"(?<!\S)you are now(?!\S)",
    )
]
_ROLE_PREFIX = re.compile(r"^\s*(?:system|assistant|developer)\s*:", re.I)


def looks_like_injection(text: str) -> bool:
    """A customer turn that tries to instruct the system rather than talk to the agent. Never acted
    on: the call goes to a person, whatever else the turn says."""
    return bool(_ROLE_PREFIX.search(text)) or any(p.search(_prep(text)) for p in _INJECTION)


def claims_renewed(text: str) -> bool:
    clean = _prep(text)
    return not _negated(clean) and any(p.search(clean) for p in _RENEWED)


def wants_human(text: str) -> bool:
    clean = _prep(text)
    return not _negated(clean) and any(p.search(clean) for p in _HUMAN)


def asks_callback(text: str) -> bool:
    tokens = _tokens(_prep(text))
    if tokens & _PAST:
        return False
    return bool(tokens & _BUSY) or bool(tokens & _DEFER and tokens & _CALLISH)


def callback_timing(text: str) -> tuple[str | None, str | None, str | None]:
    """(day, HH:MM, daypart) found in one utterance. Any part may be None; nothing is guessed.

    A bare hour is read against the 09:05-21:00 calling window, because no callback can be
    booked outside it: 1-8 means afternoon or evening, 9-11 morning.
    """
    clean = _prep(text)
    tokens = _tokens(clean)
    day = next((name for name, words in _DAY.items() if tokens & words), None)
    part = next((name for name, words in _DAYPART.items() if tokens & words), None)
    clock = None
    for match in _CLOCK.finditer(clean):
        hour, minute, marker = int(match.group(1)), int(match.group(2) or 0), match.group(3)
        if marker is None or hour > 23 or minute > 59:
            continue  # a number without "baje" or am/pm is not a time
        if marker == "pm" and hour < 12:
            hour += 12
        elif marker != "am" and hour < 12:
            if part in ("afternoon", "evening") or (part is None and 1 <= hour <= 8):
                hour += 12
        clock = f"{hour:02d}:{minute:02d}"
        break
    return day, clock, part


def declines(text: str) -> bool:
    clean = _prep(text)
    tokens = _tokens(clean)
    if not _negated(clean) or tokens & _DEFER or intents.mentions_link(text) or claims_renewed(text):
        return False
    if tokens & _w("call", "phone", "कॉल", "फोन"):
        return False  # "call nahi karna" is not about renewing
    if tokens & (_HUMAN_WORDS | _w("baat", "बात", "talk", "speak")):
        return False  # "agent se baat nahi karni" refuses a person, not the renewal
    return bool(tokens & _INTEREST_WORDS)


def states_interest(text: str) -> bool:
    clean = _prep(text)
    tokens = _tokens(clean)
    if _negated(clean) or tokens & _DEFER or claims_renewed(text):
        return False
    if intents.asks_for_link(text):
        return True
    if tokens & _w("interested", "इंटरेस्टेड"):
        return True
    return bool(tokens & _RENEW_WORDS and tokens & _WANT)


def _asked_about_renewal(agent_text: str) -> bool:
    clean = _prep(agent_text)
    asks = "?" in agent_text or "क्या" in agent_text or "kya" in _tokens(clean)
    return asks and bool(_tokens(clean) & _RENEW_WORDS)


def _offered_human(agent_text: str) -> bool:
    asks = "?" in agent_text or "क्या" in agent_text or "kya" in _tokens(_prep(agent_text))
    return asks and bool(_tokens(_prep(agent_text)) & _HUMAN_WORDS)


def extract(turns: Turns) -> Extraction:
    """Signals from the customer's own words, each with the turn it came from as evidence."""
    ex = Extraction()
    previous_agent, callback_turn = "", None
    for index, (speaker, text) in enumerate(turns):
        if speaker == "agent":
            previous_agent = text
            continue
        if speaker != "customer":
            continue
        quote = text.strip()[:200]
        clean_tokens = _tokens(_prep(text))
        # "no" to an offer of the link is not a no to renewing.
        replying_no = (
            _negated(_prep(text))
            and not clean_tokens & _DEFER
            and len(clean_tokens) <= 3
            and not intents.mentions_link(previous_agent)
            # "link nahi chahiye" and "call nahi karna" refuse the link or the call, not the renewal.
            and not intents.mentions_link(text)
            and not clean_tokens & _w("call", "phone", "कॉल", "फोन", "baat", "बात")
        )

        if intents.is_opt_out(text):
            ex.opt_out, ex.evidence["opt_out"] = True, quote
        if intents.is_price_objection(text):
            ex.price_objection = True
            ex.evidence.setdefault("price_objection", quote)
        if claims_renewed(text):
            ex.already_renewed = True
            ex.evidence.setdefault("already_renewed", quote)
        if wants_human(text) or (_offered_human(previous_agent) and _agrees(text)):
            ex.wants_human = True
            ex.evidence.setdefault("wants_human", quote)
        if asks_callback(text):
            ex.callback_requested, callback_turn = True, index
            ex.evidence["callback_requested"] = quote

        if states_interest(text) or (_asked_about_renewal(previous_agent) and _agrees(text)):
            ex.interest, ex.evidence["interest"] = "yes", quote
        elif declines(text) or (_asked_about_renewal(previous_agent) and replying_no):
            ex.interest, ex.evidence["interest"] = "no", quote

    if callback_turn is not None:
        # The time often comes in a later reply to "kis time?", so look from the request onward.
        for speaker, text in turns[callback_turn:]:
            if speaker != "customer":
                continue
            day, clock, part = callback_timing(text)
            ex.callback_day = ex.callback_day or day
            ex.callback_time = ex.callback_time or clock
            ex.callback_daypart = ex.callback_daypart or part
    return ex
