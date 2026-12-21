import pytest

from app.services import intents


@pytest.mark.parametrize("text", ["haan bhej do", "Yes, send it.", "हाँ भेज दीजिए", "ठीक है", "ok sure"])
def test_affirmative(text):
    assert intents.is_affirmative(text)


@pytest.mark.parametrize("text", ["nahi", "mat bhejo", "ok but later", "अभी नहीं", "kitna hai?", "ठीक है बाद में"])
def test_not_affirmative(text):
    assert not intents.is_affirmative(text)


@pytest.mark.parametrize(
    "text",
    ["please stop calling me", "Don't call again", "mujhe call mat karo", "कॉल मत करो", "mera number hata do"],
)
def test_opt_out(text):
    assert intents.is_opt_out(text)


@pytest.mark.parametrize("text", ["abhi call mat karo, kal karna", "main busy hoon", "call me tomorrow", "haan boliye"])
def test_not_opt_out(text):
    assert not intents.is_opt_out(text)


@pytest.mark.parametrize("text", ["bahut mehenga hai", "koi discount milega?", "महँगा है", "ज़्यादा है यार"])
def test_price_objection(text):
    assert intents.is_price_objection(text)


def test_voicemail():
    assert intents.is_voicemail("Please leave a message after the tone")
    assert not intents.is_voicemail("haan main bol raha hoon")


# Regression: the patterns once lost their grouping, so any turn containing "call", "phone", "mat"
# or "number" counted as an opt-out, which permanently sets do-not-call.
@pytest.mark.parametrize(
    "text",
    [
        "haan call karo",
        "yes you can call me",
        "haan phone pe bhej do",
        "number bata do",
        "mera number yahi hai",
        "ok call me on this number",
        "हाँ कॉल कर लो",
        "फोन पर बता दीजिए",
        "band hai kya",
        "delete kar do ye message",
        "dont worry, I will renew",
        "I do not mind, please send",
        "phone band hai mera",
        "phone pe mat bhejo link",
        "mat bhejo",
    ],
)
def test_ordinary_phrases_are_not_opt_outs(text):
    assert not intents.is_opt_out(text)


@pytest.mark.parametrize(
    "text",
    [
        "please stop calling me",
        "do not call me",
        "never call me again",
        "call kabhi mat karna",
        "mat call karo",
        "call band karo",
        "फोन बंद करो",
        "remove my number",
        "मेरा नंबर हटा दो",
        "phone mat karna",
    ],
)
def test_more_opt_out_phrasings(text):
    assert intents.is_opt_out(text)
