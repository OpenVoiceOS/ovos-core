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
              "qual é o tempo para amanhã",
              "põe um alarme por favor para as sete",
              "põe um temporizador para a música"],
    "gl-ES": ["para onde vas", "para as sete da mañá", "para mañá",
              "para casa", "para min", "cambia para galego",
              "pon música para durmir", "pon unha alarma para as sete",
              "que tempo vai facer para mañá"],
    "es-ES": ["para dónde vas", "para las siete de la mañana", "para mañana",
              "para casa", "para mí", "pon música para dormir",
              "pon una alarma para las siete",
              "qué tiempo hará para mañana",
              "pon una alarma por favor para las siete",
              "pon un temporizador para la música"],
}
# stop phrases that the bare word starts, for match_medium
PHRASES = {
    "pt-PT": ["para para", "não, para", "para por favor", "para já",
              "para agora", "para isso", "para a música", "pára a música",
              "para a música por favor", "por favor para a música",
              "para o som", "para o vídeo", "para o alarme",
              "para o temporizador", "para a rádio", "para de falar",
              "para de tocar"],
    "es-ES": ["para para", "no, para", "para por favor", "para ya",
              "para ahora", "para eso", "para la música",
              "para la música por favor", "por favor para la música",
              "para el sonido", "para el vídeo", "para la alarma",
              "para el temporizador", "para la radio", "para de hablar",
              "para de tocar"],
}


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
    (lang, u) for lang, us in SENTENCES.items() for u in us])
def test_a_sentence_is_not_a_fuzzy_stop(lang, utterance):
    assert not stops(utterance, lang, True)[1]


@pytest.mark.parametrize("active", [False, True])
@pytest.mark.parametrize("lang,utterance", [
    (lang, u) for lang, us in PHRASES.items() for u in us])
def test_a_stop_phrase_stops_at_the_medium_stage_only(lang, utterance, active):
    # the media and skill intents come between the two stages
    assert stops(utterance, lang, active) == [False, True]


@pytest.mark.parametrize("utterance,lang", [
    ("por favor para", "pt-PT"), ("por favor pára", "pt-PT"),
    ("pára", "pt-PT"), ("por favor para", "es-ES")])
def test_the_polite_word_stops(utterance, lang):
    assert stops(utterance, lang, False)[0]
