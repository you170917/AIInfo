from pipeline.clean import (
    canonicalize_url,
    clean_item,
    clean_title,
    detect_language,
    html_to_text,
    truncate_content,
)
from pipeline.models import RawItem


def test_canonicalize_url_strips_tracking():
    url = "http://Example.com:80/news/post/?utm_source=x&utm_medium=y&id=3&fbclid=abc#frag"
    assert canonicalize_url(url) == "https://example.com/news/post?id=3"


def test_canonicalize_url_keeps_non_tracking_query():
    url = "https://example.com/item?id=123&ref=hn"
    assert canonicalize_url(url) == "https://example.com/item?id=123"


def test_html_to_text_removes_scripts():
    html = "<html><body><script>alert(1)</script><nav>menu</nav><p>Hello <b>world</b></p><p>Second</p></body></html>"
    text = html_to_text(html)
    assert "alert" not in text
    assert "menu" not in text
    assert "Hello world" in text
    assert "Second" in text


def test_clean_title_suffix():
    assert clean_title("DeepSeek V4.1 Flash 更新 | DeepSeek API Docs") == "DeepSeek V4.1 Flash 更新"
    assert clean_title("MiniMax Speech 2.8 - MiniMax News | MiniMax") == "MiniMax Speech 2.8"
    assert clean_title("A normal title - Part 2") == "A normal title - Part 2"


def test_detect_language():
    assert detect_language("DeepSeek 发布新一代推理模型，参数翻倍") == "zh"
    assert detect_language("OpenAI releases a new model today") == "en"


def test_truncate_content_keeps_head_and_tail():
    text = "A" * 1500 + "B" * 500 + "C" * 1000
    out = truncate_content(text, 1000)
    assert len(out) <= 1010
    assert out.startswith("A")
    assert out.endswith("C")


def test_clean_item_sets_defaults():
    item = RawItem(
        source_id="hn_front",
        source_type="hn",
        external_id="1",
        url="https://Example.com/x/?utm_source=hn",
        title="Test",
        content_text="<p>Hello</p>",
    )
    cleaned = clean_item(item)
    assert cleaned.canonical_url == "https://example.com/x"
    assert cleaned.content_text == "Hello"
    assert cleaned.raw_id
    assert cleaned.time_estimated is True
    assert cleaned.published_at is not None
