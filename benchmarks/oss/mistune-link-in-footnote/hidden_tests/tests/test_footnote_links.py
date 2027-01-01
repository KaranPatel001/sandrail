"""Added for Sandrail: the whole output, where the project's own tests look for parts of it."""

from mistune import create_markdown

BACK = '<a href="#fnref-1" class="footnote">&#8617;</a>'


def footnote(text):
    html = create_markdown(plugins=["footnotes"])(text)
    return html.split('<li id="fn-1">')[1].split("</li>")[0]


def test_link_defined_between_paragraphs():
    text = "Text[^one].\n\n[^one]: See [link][ref].\n\n    [ref]: /url\n\n    Final paragraph.\n"
    assert footnote(text) == '<p>See <a href="/url">link</a>.</p>\n<p>Final paragraph.' + BACK + "</p>"


def test_link_defined_on_the_last_line():
    text = "Text[^one].\n\n[^one]: See [link][ref].\n\n    [ref]: /url\n"
    assert footnote(text) == '<p>See <a href="/url">link</a>.' + BACK + "</p>"


def test_definition_outside_the_footnote_is_the_one_to_use():
    text = "[ref]: /first\n\nText[^one].\n\n[^one]: See [link][ref].\n\n    [ref]: /second\n"
    assert footnote(text) == '<p>See <a href="/first">link</a>.' + BACK + "</p>"


def test_unknown_label_stays_text():
    text = "Text[^one].\n\n[^one]: See [link][nope].\n\n    More.\n"
    assert footnote(text) == "<p>See [link][nope].</p>\n<p>More." + BACK + "</p>"
