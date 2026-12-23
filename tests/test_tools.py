import shutil

import pytest

from pipeline.config import SOURCES_PATH, TAGS_PATH, ConfigError, load_sources_file, load_tags_file
from pipeline.sources_tool import add_source, remove_source, set_enabled
from pipeline.tags import add_tag, remove_tag, set_tag_enabled


@pytest.fixture()
def tmp_sources(tmp_path):
    target = tmp_path / "sources.yaml"
    shutil.copy(SOURCES_PATH, target)
    return target


@pytest.fixture()
def tmp_tags(tmp_path):
    target = tmp_path / "tags.yaml"
    shutil.copy(TAGS_PATH, target)
    return target


def test_add_disable_enable_remove_source(tmp_sources):
    add_source(
        {
            "id": "my_new_rss",
            "name": "My New RSS",
            "type": "rss",
            "url": "https://example.com/feed.xml",
            "vendor": "Example",
            "tier": 2,
        },
        path=tmp_sources,
    )
    sf = load_sources_file(tmp_sources)
    src = sf.by_id("my_new_rss")
    assert src is not None
    assert src.enabled is True
    assert src.fetch_interval_min == 10  # 继承 defaults（网站源 10 分钟增量）

    set_enabled("my_new_rss", False, path=tmp_sources)
    assert load_sources_file(tmp_sources).by_id("my_new_rss").enabled is False
    set_enabled("my_new_rss", True, path=tmp_sources)
    assert load_sources_file(tmp_sources).by_id("my_new_rss").enabled is True

    remove_source("my_new_rss", path=tmp_sources)
    assert load_sources_file(tmp_sources).by_id("my_new_rss") is None


def test_add_source_rejects_duplicate_and_invalid(tmp_sources):
    with pytest.raises(ConfigError):
        add_source({"id": "openai_blog", "name": "Dup", "type": "rss", "url": "https://example.com/rss"}, path=tmp_sources)
    with pytest.raises(ConfigError):
        add_source({"id": "bad_rss", "name": "Bad", "type": "rss"}, path=tmp_sources)
    with pytest.raises(ConfigError):
        add_source({"id": "Bad ID", "name": "Bad", "type": "rss", "url": "https://example.com/rss"}, path=tmp_sources)


def test_disable_existing_source_preserves_comments(tmp_sources):
    before = tmp_sources.read_text(encoding="utf-8")
    assert "# 信源注册表" in before
    set_enabled("openai_blog", False, path=tmp_sources)
    after = tmp_sources.read_text(encoding="utf-8")
    assert "# 信源注册表" in after
    assert load_sources_file(tmp_sources).by_id("openai_blog").enabled is False


def test_tags_add_disable_remove(tmp_tags):
    add_tag("行业人事", "招聘与团队动态", path=tmp_tags)
    tags = load_tags_file(tmp_tags)
    assert "行业人事" in tags.enabled_keys()

    set_tag_enabled("行业人事", False, path=tmp_tags)
    assert "行业人事" not in load_tags_file(tmp_tags).enabled_keys()

    set_tag_enabled("行业人事", True, path=tmp_tags)
    assert "行业人事" in load_tags_file(tmp_tags).enabled_keys()

    remove_tag("行业人事", path=tmp_tags)
    assert "行业人事" not in [t.key for t in load_tags_file(tmp_tags).tags]


def test_tags_disable_fallback_rejected(tmp_tags):
    with pytest.raises(ConfigError):
        set_tag_enabled("其他", False, path=tmp_tags)
    # 校验失败不应写坏原文件
    assert load_tags_file(tmp_tags).fallback_key() == "其他"
