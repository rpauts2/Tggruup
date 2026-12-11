"""The offline composer must never return the headline as the body.

Measured on the live database (read-only replay of `compose_offline_post` over
the 13,106 newest clusters): of 4,347 VK drafts that pass the length floor,
1,764 (40.6%) are rejected by `gate_copyright`. 778 of those 1,764 are the same
defect — the only "sentence" the cluster offers is its own title, so
`body_parts` stays empty and the fallback writes `hook_title` into the body.
Hook and body then differ by one full stop, so the copyright gate sees 100% of
the headline reproduced with 0% new vocabulary. A post that restates its own
headline is not a draft; it is a rejection the composer can see coming.
"""

from __future__ import annotations

from types import SimpleNamespace

from tgfarm.core.schemas import DraftPost
from tgfarm.llm.client import compose_offline_post
from tgfarm.s5_quality import gate_copyright
from tgfarm.config import Persona

TITLE = (
    "Сильный ветер и дождь: в столице сохраняется неблагоприятная погода "
    "/ Новости города / Сайт Москвы - mos.ru"
)
# The feed sent the headline twice: as the title and as the whole "text".
TEXT = TITLE.replace(" - ", " ")

PERSONA = {
    "id": "vk_misc_ru",
    "title": "VK",
    "niche": "misc",
    "platform": "vk",
    "language": "ru",
    "tone": ["factual"],
    "min_chars": 350,
    "max_chars": 900,
    "cta_policy": "never",
    "cta": "",
}


def _item(title: str = TITLE, text: str = TEXT, url: str = "https://example.com/a"):
    return SimpleNamespace(title=title, text=text, url=url, source_id="feed")


def _plan(*, min_chars: int = 200, max_chars: int = 900, fmt: str = "news"):
    return SimpleNamespace(min_chars=min_chars, max_chars=max_chars, fmt=fmt, outline=[])


def test_a_headline_only_cluster_is_refused_not_echoed():
    """Nothing but the headline: the composer returns an empty draft."""
    post = compose_offline_post([_item()], PERSONA, "news", _plan())

    assert post["hook"] == ""
    assert post["body"] == ""
    assert post["sources"] == []


def test_a_headline_only_cluster_is_refused_even_below_any_length_floor():
    """The refusal is about the missing body, not about the character count."""
    lenient = dict(PERSONA, min_chars=1, max_chars=900)
    post = compose_offline_post([_item()], lenient, "news", _plan(min_chars=1))

    assert post["body"] == ""
    assert post["hook"] == ""


def test_a_draft_that_does_ship_never_repeats_its_own_hook():
    """Whatever the composer returns must survive the copyright gate it feeds."""
    rich = (
        "В столице второй день подряд действует жёлтый уровень погодной опасности. "
        "Порывы ветра достигают восемнадцати метров в секунду, местами идёт сильный дождь. "
        "Коммунальные службы переведены на усиленный режим работы и дежурят круглосуточно. "
        "Городские власти просят водителей отказаться от поездок на личном транспорте. "
        "Синоптики обещают улучшение только к концу недели, когда придёт антициклон. "
        "На время непогоды закрыты парки, набережные и канатные дороги."
    )
    items = [_item(text=rich), _item(title="Уточнение", text=rich)]

    post = compose_offline_post(items, PERSONA, "news", _plan())

    assert post["body"], "a six-sentence cluster must still produce a draft"
    draft = DraftPost(
        hook=post["hook"],
        body=post["body"],
        sources=post["sources"],
        language="ru",
        generation_provider="offline",
    )
    outcome = gate_copyright(draft, Persona.from_dict(PERSONA))
    assert outcome.passed, outcome.reason
