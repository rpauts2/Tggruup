"""S1 must keep the article, not the navigation around it.

`to_raw` stored `strip_html(text)[:6000]` — every tag dropped, everything else
kept, in document order. On a real article page that means the menu, the cookie
banner and the "read also" rail arrive ahead of the first paragraph, and the
6000-character cut can land before the body ends. The offline composer then
harvests "sentences" out of that, which is one of the ways a draft reaches the
copyright gate with 0% new vocabulary while still being 100% not ours.

The extractor works on what is already installed (bs4 + lxml). A stronger
library is used when present, never required.
"""

from __future__ import annotations

from tgfarm.s1_sources.extract import extract_article_text, looks_like_html

PAGE = """<!doctype html>
<html><head><title>Заголовок</title></head>
<body>
  <header><nav><a href="/">Главная</a><a href="/tech">Технологии</a><a href="/money">Деньги</a></nav></header>
  <div class="cookie-banner">Мы используем cookie, чтобы сайт работал. Согласитесь, пожалуйста.</div>
  <aside class="rail"><h3>Читайте также</h3>
    <ul><li><a href="/a">Пять способов сэкономить на подписках</a></li>
    <li><a href="/b">Что будет с курсом к концу года</a></li></ul>
  </aside>
  <main>
    <article>
      <h1>Процессор нового поколения вышел на два месяца раньше срока</h1>
      <p>Компания начала поставки процессора на неделю раньше объявленной даты, и первые партии уже ушли партнёрам.</p>
      <p>В основе архитектуры лежит переработанный контроллер памяти: производительность в рабочих задачах выросла примерно на четверть.</p>
      <p>Производитель обещает сохранить совместимость с текущими материнскими платами, но только после обновления прошивки.</p>
      <p>Цены на старте остались прежними, хотя аналитики ждали подорожания из-за дефицита компонентов.</p>
    </article>
  </main>
  <footer><p>© 2026 Издание. Все права защищены.</p><p>Политика конфиденциальности</p></footer>
  <script>window.analytics = {track: function(){}};</script>
</body></html>"""


def test_html_is_recognised_as_html():
    assert looks_like_html(PAGE) is True
    assert looks_like_html("Просто текст без разметки, две фразы. И вторая.") is False
    assert looks_like_html("") is False


def test_the_body_survives_extraction():
    text = extract_article_text(PAGE)

    assert "переработанный контроллер памяти" in text
    assert "совместимость с текущими материнскими платами" in text


def test_navigation_and_boilerplate_are_dropped():
    text = extract_article_text(PAGE)

    for noise in ("Главная", "Мы используем cookie", "Читайте также", "Все права защищены", "track"):
        assert noise not in text, noise


def test_the_article_leads_the_result():
    """The first paragraph must come before any residual chrome."""
    text = extract_article_text(PAGE)
    body_start = text.index("Компания начала поставки")
    assert body_start < len(text) // 4


def test_plain_text_passes_through_unchanged():
    plain = "Первое предложение абзаца. Второе предложение того же абзаца."
    assert extract_article_text(plain) == plain


def test_empty_input_is_empty_output():
    assert extract_article_text("") == ""


def test_a_page_without_paragraphs_still_yields_its_text():
    page = "<html><body><div><header><nav>Меню</nav></header><div>Единственный блок текста без разметки абзацев.</div></div></body></html>"
    text = extract_article_text(page)
    assert "Единственный блок текста" in text


def test_extraction_is_bounded():
    page = "<html><body><article><p>" + ("Длинный абзац текста. " * 5000) + "</p></article></body></html>"
    text = extract_article_text(page, max_chars=2000)
    assert len(text) <= 2000
