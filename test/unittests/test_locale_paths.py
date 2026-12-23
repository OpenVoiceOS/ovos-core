"""No two locale paths differ only in case, and Kabyle loads with both spellings.

uv refuses such a wheel on a filesystem that ignores case (macOS, Windows).
"""
from collections import Counter
from pathlib import Path

import pytest
from ovos_utils.fakebus import FakeBus

import ovos_core.intent_services
from ovos_core.intent_services.stop_service import StopService

LOCALE = Path(ovos_core.intent_services.__file__).parent / "locale"


def test_no_two_locale_paths_differ_only_in_case():
    paths = Counter(str(p.relative_to(LOCALE)).lower() for p in LOCALE.rglob("*"))
    assert paths and [p for p, n in paths.items() if n > 1] == []


@pytest.mark.parametrize("lang", ["kab-DZ", "kab-dz"])
def test_kabyle_global_stop_loads_with_both_spellings(lang):
    locale = StopService(bus=FakeBus())._locale
    # two of the 22 lines of kab-DZ/global_stop.voc; "sefsex" is not in the folder kab
    assert len(locale.voc_list("global_stop", lang)) == 22
    assert locale.voc_match("ḥbes akk", "global_stop", lang, exact=True)
    assert locale.voc_match("sefsex kullec", "global_stop", lang, exact=True)
