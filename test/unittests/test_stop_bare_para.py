"""The bare "para" stops, and a sentence that contains "para" does not.

In Portuguese, Galician and Spanish "para" is the imperative of "parar" and
also the preposition "for / to". The two stop stages of the default pipeline
are tested: ``match_high`` (exact) and ``match_medium`` (contained words).
"""
import pytest
from ovos_bus_client.message import Message
from ovos_bus_client.session import Session
from ovos_utils.fakebus import FakeBus

from ovos_core.intent_services.stop_service import StopService

BARE = ["para", "Para", "Para."]
SENTENCES = {
    "pt-BR": ["para onde você vai", "para sete da manhã", "para amanhã",
              "para casa", "para mim", "mude para português",
              "toca música para dormir",
              "coloca um alarme para as sete da manhã",
              "como está o tempo para amanhã"],
    "pt-PT": ["para onde vais", "para sete da manhã", "para amanhã",
              "para casa", "para mim", "muda para português",
              "toca música para dormir",
              "põe um alarme para as sete da manhã",
              "qual é o tempo para amanhã"],
    "gl-ES": ["para onde vas", "para as sete da mañá", "para mañá",
              "para casa", "para min", "cambia para galego",
              "pon música para durmir", "pon unha alarma para as sete",
              "que tempo vai facer para mañá"],
    "es-ES": ["para dónde vas", "para las siete de la mañana", "para mañana",
              "para casa", "para mí", "pon música para dormir",
              "pon una alarma para las siete",
              "qué tiempo hará para mañana"],
}
# stop.voc of these locales holds the bare word, and match_medium finds it
# inside a sentence
CONTAINED = pytest.mark.xfail(
    strict=True, reason="the bare word is in stop.voc of this locale; to move "
    "it to stop_exact.voc also loses 'para a música', so the native reviewer "
    "decides")


def stops(utterance, lang, active):
    service = StopService(bus=FakeBus())
    service._collect_stop_skills = lambda message: ["a.skill"] if active else []
    session = Session("stop-para")
    session.lang = lang
    if active:
        session.activate_skill("a.skill")
    message = Message("recognizer_loop:utterance", {},
                      {"session": session.serialize()})
    return [bool(match([utterance], lang, message))
            for match in (service.match_high, service.match_medium)]


@pytest.mark.parametrize("active", [False, True])
@pytest.mark.parametrize("utterance", BARE)
@pytest.mark.parametrize("lang", SENTENCES)
def test_the_bare_word_stops(lang, utterance, active):
    assert stops(utterance, lang, active)[0]


@pytest.mark.parametrize("lang,utterance", [
    (lang, u) for lang, us in SENTENCES.items() for u in us])
def test_a_sentence_is_not_an_exact_stop(lang, utterance):
    assert not stops(utterance, lang, True)[0]


# an active skill lowers the bar of match_medium
@pytest.mark.parametrize("lang,utterance", [
    pytest.param(lang, u, marks=CONTAINED if lang in ("pt-PT", "es-ES") else ())
    for lang, us in SENTENCES.items() for u in us])
def test_a_sentence_is_not_a_fuzzy_stop(lang, utterance):
    assert not stops(utterance, lang, True)[1]
