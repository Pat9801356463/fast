"""Deterministic Hinglish text rules for the safety gates. They handle Latin and Devanagari.

They are deliberately narrow: a missed "yes" costs one more question, while a false
"yes" sends a link nobody asked for. Extend them from real transcripts.
"""

import re
import unicodedata


def normalize(text: str) -> str:
    text = unicodedata.normalize("NFD", text.casefold()).replace("\u093c", "").replace("\u0901", "\u0902")
    return " ".join(re.sub(r"[.,!?;:।\"()\-]", " ", text).replace("’", "'").split())


def _words(*items: str) -> set[str]:
    return {normalize(i) for i in items}


_NEGATION = _words(
    "nahi",
    "nahin",
    "nai",
    "mat",
    "no",
    "not",
    "never",
    "don't",
    "dont",
    "baad",
    "later",
    "नहीं",
    "मत",
    "बाद",
    "नो",
    "नॉट",
)
_AFFIRM = _words(
    "haan",
    "han",
    "haa",
    "ha",
    "yes",
    "yeah",
    "ok",
    "okay",
    "sure",
    "theek",
    "thik",
    "bhej",
    "bhejo",
    "bhejiye",
    "send",
    "हां",
    "हाँ",
    "हा",
    "जी",
    "ठीक",
    "भेज",
    "भेजो",
    "भेजिए",
    "येस",
    "ओके",
)
_PRICE = re.compile(
    "|".join(
        normalize(p)
        for p in (
            "mehenga",
            "mehnga",
            "mahanga",
            "expensive",
            "costly",
            "discount",
            "sasta",
            "zyada hai",
            "kam karo",
            "kam kar do",
            "महंगा",
            "महंगी",
            "डिस्काउंट",
            "सस्ता",
            "ज्यादा है",
            "कम करो",
            "कम कर दो",
        )
    )
)


def lit(*words: str) -> str:
    """A regex alternation of literal words. normalize() is applied to the words only, never to
    regex syntax: normalizing a pattern deletes its parentheses and turns it into a bare alternation."""
    return "(?:" + "|".join(re.escape(normalize(w)) for w in words) + ")"


# Patterns see normalized text split on single spaces, so token edges are (?<!\S) and (?!\S).
_CALL = lit("call", "phone", "कॉल", "फोन")
_MAT = lit("mat", "मत")
_DO = lit("kar", "karo", "kardo", "karna", "kijiye", "kariye", "कर", "करो", "करना", "कीजिए", "करिए")
_OPT_OUT = [
    re.compile(p)
    for p in (
        r"(?<!\S)stop calling(?!\S)",
        rf"(?<!\S)(?:don't|dont|do not) {_CALL}(?!\S)",
        rf"(?<!\S)never {_CALL}(?: me)? (?:again|back)(?!\S)",
        r"(?<!\S)remove my number(?!\S)",
        # "call mat karo", "call kabhi mat karna"; not "phone pe mat bhejo" (don't send it by phone).
        rf"(?<!\S){_CALL}(?: {lit('kabhi', 'dobara', 'phir', 'again', 'कभी', 'दोबारा', 'फिर')})? {_MAT}(?!\S)",
        rf"(?<!\S){_MAT} {_CALL} {_DO}(?!\S)",
        # "call band karo", not "phone band hai" (my phone is off).
        rf"(?<!\S){_CALL} {lit('band', 'बंद')} {_DO}(?!\S)",
        rf"(?<!\S){lit('number', 'नंबर')} {lit('hata', 'delete', 'हटा')}(?!\S)",
    )
]
# "Don't call now, call later" is a callback request, not an opt-out.
_DEFERRAL = _words("abhi", "baad", "later", "now", "kal", "tomorrow", "busy", "अभी", "बाद", "कल", "बिजी")
_VOICEMAIL = re.compile(
    "|".join(
        normalize(p)
        for p in (
            "leave a message",
            "leave your message",
            "record your message",
            "after the tone",
            "after the beep",
            "voicemail",
            "voice mail",
            "the number you are calling",
            "the person you are calling",
            "currently switched off",
            "not reachable at the moment",
            "डायल किया गया नंबर",
            "आप जिस व्यक्ति को कॉल",
            "आप जिस नंबर",
            "संदेश रिकॉर्ड",
        )
    )
)


def _tokens(text: str) -> set[str]:
    return set(normalize(text).split())


def is_affirmative(text: str) -> bool:
    tokens = _tokens(text)
    return bool(tokens & _AFFIRM) and not tokens & _NEGATION


def mentions_link(text: str) -> bool:
    clean = normalize(text)
    return "link" in clean or normalize("लिंक") in clean


def asks_for_link(text: str) -> bool:
    return mentions_link(text) and is_affirmative(text)


def is_price_objection(text: str) -> bool:
    return bool(_PRICE.search(normalize(text)))


def is_opt_out(text: str) -> bool:
    clean = normalize(text)
    return any(p.search(clean) for p in _OPT_OUT) and not set(clean.split()) & _DEFERRAL


def is_voicemail(text: str) -> bool:
    return bool(_VOICEMAIL.search(normalize(text)))
