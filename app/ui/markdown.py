"""Render assistant Markdown to HTML a webview can insert without trusting it.

Markdown is rendered here, not in JavaScript, so the sanitized result of every
answer can be asserted by the same test suite as the rest of the app. Raw HTML
is never accepted, remote images are shown as labels instead of being fetched
(the app is offline), and code fences are highlighted with Pygments.
"""

from __future__ import annotations

from functools import lru_cache
from html import escape

import nh3
from markdown_it import MarkdownIt
from markdown_it.token import Token
from pygments import highlight
from pygments.formatters import HtmlFormatter
from pygments.lexers import TextLexer, get_lexer_by_name
from pygments.util import ClassNotFound

_ALLOWED_TAGS = {
    "a",
    "blockquote",
    "br",
    "code",
    "del",
    "em",
    "h1",
    "h2",
    "h3",
    "h4",
    "h5",
    "h6",
    "hr",
    "li",
    "ol",
    "p",
    "pre",
    "s",
    "span",
    "strong",
    "table",
    "tbody",
    "td",
    "th",
    "thead",
    "tr",
    "ul",
}
_ALLOWED_ATTRIBUTES = {
    "*": {"class"},
    "a": {"href", "title"},
    "pre": {"data-lang"},
    "th": {"align"},
    "td": {"align"},
}
_URL_SCHEMES = {"http", "https", "mailto"}

_MARKDOWN = MarkdownIt(
    "commonmark",
    {"html": False, "linkify": True, "typographer": False},
)
_MARKDOWN.enable(["table", "strikethrough", "linkify"])


def _render_image(
    tokens: list[Token],
    index: int,
    _options: object,
    _env: object,
) -> str:
    """Never fetch a remote image: show its alt text as a quiet label."""
    token = tokens[index]
    alt = token.content or "image"
    return f'<span class="md-image">[图片: {escape(alt)}]</span>'


def _highlight(code: str, lang: str, _attrs: str) -> str:
    """A fenced block with Pygments markup; every byte is escaped by Pygments."""
    if not lang:
        return f'<pre class="code"><code>{escape(code)}</code></pre>'
    try:
        lexer = get_lexer_by_name(lang)
    except ClassNotFound:
        lexer = TextLexer()
    body = highlight(code, lexer, HtmlFormatter(nowrap=True))
    return (
        f'<pre class="code" data-lang="{escape(lang)}">'
        f'<code class="language-{escape(lang)}">{body}</code></pre>'
    )


_MARKDOWN.options["highlight"] = _highlight
_MARKDOWN.renderer.rules["image"] = _render_image


@lru_cache(maxsize=1024)
def render_markdown(text: str) -> str:
    """Sanitized HTML for `text`; an empty string stays empty."""
    if not text.strip():
        return ""
    rendered = _MARKDOWN.render(text)
    return nh3.clean(
        rendered,
        tags=_ALLOWED_TAGS,
        attributes=_ALLOWED_ATTRIBUTES,
        url_schemes=_URL_SCHEMES,
        link_rel="noopener noreferrer",
    )


__all__ = ["render_markdown"]
