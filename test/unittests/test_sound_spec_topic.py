from ovos_bus_client import Message
from ovos_spec_tools.messages import SpecMessage
from ovos_utils.fakebus import FakeBus


def test_play_sound_reaches_both_spellings():
    bus = FakeBus()
    legacy, spec = [], []
    bus.on("mycroft.audio.play_sound", legacy.append)
    bus.on("ovos.audio.play_sound", spec.append)

    bus.emit(Message(SpecMessage.AUDIO_PLAY_SOUND, {"uri": "snd/error.mp3"}))

    assert [m.data for m in legacy] == [{"uri": "snd/error.mp3"}]
    assert [m.data for m in spec] == [{"uri": "snd/error.mp3"}]
