"""Untrusted model output is formatted without executable markup or automatic URL requests."""

from html.parser import HTMLParser

from aris.interfaces.members.model_rendering import render_answer


class Tags(HTMLParser):
    def __init__(self):
        super().__init__()
        self.tags = []
        self.attributes = []

    def handle_starttag(self, tag, attrs):
        self.tags.append(tag)
        self.attributes.extend(attrs)


def test_resource_answers_render_tables_bold_and_code_as_readable_structure():
    answer = (
        "**Online, two GPUs busy.**\n\n| GPU | VRAM |\n|---|---:|\n"
        "| 0 | 28 / 48 GB |\n\n```text\nread only\n```"
    )
    html = render_answer(answer)
    assert "<strong>Online, two GPUs busy.</strong>" in html
    assert "<table>" in html and "<th>GPU</th>" in html and "<td>0</td>" in html
    assert "<pre><code" in html and "read only" in html


def test_model_html_urls_images_and_event_handlers_remain_inert_text():
    answer = """<script>alert('private')</script>
<img src="https://example.invalid/steal" onerror="alert(1)">
<iframe src="https://example.invalid/"></iframe>
<form id="login-panel"><input name="password"></form>
![secret](https://example.invalid/image)
[click](javascript:alert(1))
<https://example.invalid/>
```html" onmouseover="alert(1)
<img src=x>
```
"""
    html = render_answer(answer)
    parser = Tags()
    parser.feed(html)
    assert not set(parser.tags) & {
        "script",
        "img",
        "iframe",
        "form",
        "input",
        "a",
        "style",
        "object",
        "svg",
    }
    assert not any(
        name in {"src", "href", "id", "name"} or name.startswith("on")
        for name, _ in parser.attributes
    )
    assert "&lt;script&gt;" in html and "&lt;img" in html
