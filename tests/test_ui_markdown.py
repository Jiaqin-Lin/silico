"""Markdown is rendered in Python and sanitized before a window sees it."""

from __future__ import annotations

from app.ui.markdown import render_markdown


def test_plain_markdown_becomes_headings_and_emphasis() -> None:
    html = render_markdown("# 标题\n\n**重点** 和 `code`")

    assert "<h1>标题</h1>" in html
    assert "<strong>重点</strong>" in html
    assert "<code>code</code>" in html


def test_tables_and_strikethrough_are_enabled() -> None:
    html = render_markdown("| a | b |\n| - | - |\n| 1 | 2 |\n\n~~old~~")

    assert "<table>" in html
    assert "<th>a</th>" in html
    assert "<td>1</td>" in html
    assert "<s>old</s>" in html


def test_bare_urls_are_linked_without_opening_the_window_to_raw_html() -> None:
    html = render_markdown("https://example.com/docs")

    assert '<a href="https://example.com/docs"' in html
    assert 'rel="noopener noreferrer"' in html


def test_fenced_code_is_highlighted_and_keeps_its_language() -> None:
    html = render_markdown("```python\nvalue = 1\n```")

    assert '<pre class="code" data-lang="python">' in html
    assert 'class="language-python"' in html
    assert '<span class="n">value</span>' in html


def test_unknown_fence_language_falls_back_to_plain_text() -> None:
    html = render_markdown("```not-a-real-lexer\n<tag>\n```")

    assert 'data-lang="not-a-real-lexer"' in html
    assert "&lt;tag&gt;" in html
    assert "<tag>" not in html


def test_raw_html_is_escaped_and_scripts_never_survive() -> None:
    html = render_markdown('<script>alert("x")</script><img src=x onerror="x">')

    assert "<script" not in html
    assert "<img" not in html
    assert "&lt;script&gt;" in html


def test_javascript_links_are_not_rendered_as_anchors() -> None:
    html = render_markdown("[click](javascript:alert(1))")

    assert "javascript:" in html
    assert "<a " not in html


def test_remote_images_become_labels_instead_of_network_requests() -> None:
    html = render_markdown("![架构图](https://example.com/private.png)")

    assert '<span class="md-image">[图片: 架构图]</span>' in html
    assert "<img" not in html
    assert "private.png" not in html


def test_blank_markdown_stays_blank() -> None:
    assert render_markdown("   \n") == ""
