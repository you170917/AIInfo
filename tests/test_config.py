import pytest

from pipeline.config import (
    ConfigError,
    SourcesFile,
    validate_source_dict,
    validate_tags_dict,
)
from pipeline.adapters import ADAPTERS


def test_validate_source_ok():
    raw = {"id": "my_rss", "name": "My RSS", "type": "rss", "url": "https://example.com/feed.xml", "tier": 1}
    assert validate_source_dict(raw, set(ADAPTERS)) == []


def test_validate_source_interval_bounds():
    base = {"id": "my_rss", "name": "My RSS", "type": "rss", "url": "https://example.com/feed.xml"}
    assert validate_source_dict({**base, "fetch_interval_min": 10}, set(ADAPTERS)) == []
    assert validate_source_dict({**base, "fetch_interval_min": 60}, set(ADAPTERS)) == []
    assert any("fetch_interval_min" in e for e in validate_source_dict({**base, "fetch_interval_min": 4}, set(ADAPTERS)))


def test_validate_source_errors():
    errors = validate_source_dict({"id": "Bad-ID", "name": "", "type": "nope", "tier": 9}, set(ADAPTERS))
    joined = "\n".join(errors)
    assert "id" in joined
    assert "name" in joined
    assert "未知 type" in joined
    assert "tier" in joined


def test_validate_source_requires_type_fields():
    assert any("url" in e for e in validate_source_dict({"id": "a", "name": "A", "type": "rss"}, set(ADAPTERS)))
    assert any("handle" in e for e in validate_source_dict({"id": "b", "name": "B", "type": "x_account"}, set(ADAPTERS)))
    assert any(
        "endpoint" in e
        for e in validate_source_dict({"id": "c", "name": "C", "type": "huggingface"}, set(ADAPTERS))
    )


def test_validate_source_unknown_field_rejected():
    raw = {"id": "a", "name": "A", "type": "rss", "url": "https://example.com/rss", "typo_field": 1}
    errors = validate_source_dict(raw, set(ADAPTERS))
    assert any("typo_field" in e or "extra" in e for e in errors)


def test_project_sources_yaml_is_valid():
    from pipeline.config import load_sources_file

    sf = load_sources_file()
    assert isinstance(sf, SourcesFile)
    ids = [s.id for s in sf.sources]
    assert len(ids) == len(set(ids))
    for expected in (
        "openai_blog",
        "anthropic_blog",
        "deepseek_news",
        "minimax_news",
        "xai_news",
        "x_dario",
        "hn_front",
        "gh_trending",
        "hf_models",
        "cursor_changelog",
        "ollama_blog",
        "huggingface_blog",
        "producthunt_ai",
        "simonwillison",
        "techcrunch_ai",
        "x_perplexity",
        "x_kimi",
        "meta_ai_blog",
        "mistral_news",
        "claude_code_releases",
        "vercel_changelog",
        "import_ai",
        "ahead_of_ai",
        "kimi_blog",
        "kimi_news",
        "codex_changelog",
        "codex_releases",
        "opencode_changelog",
        "pi_changelog",
        "cohere_blog",
        "seed_blog",
        "bfl_blog",
        "sakana_ai_blog",
        "stepfun_news",
        "ai21_blog",
        "lgresearch_blog",
        "thinkingmachines_blog",
        "thinkingmachines_news",
        "cognition_blog",
        "kyutai_blog",
        "tencent_hunyuan",
        "typesafe_blog",
        "xiaomi_mimo",
        "ultralytics_blog",
        "roboflow_blog",
        "paddleocr_releases",
        "mediapipe_releases",
        "anomalib_releases",
        "docling_releases",
        "mineru_releases",
        "monai_releases",
        "funasr_releases",
        "whispercpp_releases",
        "ai2_blog",
        "liquid_ai_blog",
        "microsoft_research_blog",
        "apple_ml_research",
        "nvidia_dev_blog",
        "openbmb_news",
        "lerobot_releases",
        "nixtla_blog",
        "tabpfn_releases",
        "ollama_releases",
        "llamacpp_releases",
        "tensorflow_blog",
        "tensorflow_releases",
        "pytorch_blog",
        "pytorch_releases",
        "opencv_blog",
        "opencv_releases",
        "langchain_blog",
        "langchain_releases",
        "langgraph_releases",
        "vllm_releases",
        "transformers_releases",
        "anthropic_skills",
        "bair_blog",
        "mit_news_ai",
        "google_research_blog",
        "the_decoder",
        "arstechnica_ai",
        "marktechpost",
        "kdnuggets",
        "machinelearningmastery",
        "x_ultralytics",
        "x_roboflow",
        "x_allen_ai",
        "siliconangle_ai",
        "aws_ml_blog",
        "infoq_ai",
        "databricks_blog",
        "tldr_ai",
        "cloudflare_ai",
        "amazon_science",
        "x_artificial_anlys",
        "x_swyx",
        "x_minchoi",
        "x_simonw",
        "x_akhaliq",
        "x_huggingface",
        "x_arankomatsuzaki",
        "x_jasonwei",
    ):
        assert expected in ids


def _tags_raw(**overrides):
    data = {
        "version": 1,
        "tags": [
            {"key": "模型发布", "enabled": True},
            {"key": "其他", "enabled": True, "fallback": True},
        ],
        "aliases": {},
    }
    data.update(overrides)
    return data


def test_tags_valid():
    assert validate_tags_dict(_tags_raw()) == []


def test_tags_fallback_exactly_one():
    data = _tags_raw()
    data["tags"][0]["fallback"] = True
    errors = validate_tags_dict(data)
    assert any("fallback" in e for e in errors)


def test_tags_duplicate_and_alias():
    data = _tags_raw(aliases={"旧": "不存在"})
    data["tags"].append({"key": "模型发布", "enabled": True})
    errors = validate_tags_dict(data)
    joined = "\n".join(errors)
    assert "重复" in joined
    assert "aliases" in joined


def test_tags_too_long():
    data = _tags_raw()
    data["tags"][0]["key"] = "这是一个超过八个字的标签名字"
    errors = validate_tags_dict(data)
    assert any("8" in e for e in errors)


def test_project_tags_yaml_has_nine_enabled():
    from pipeline.config import load_tags_file

    tags = load_tags_file()
    assert len(tags.enabled_keys()) == 9
    assert tags.fallback_key() == "其他"

def test_sources_doc_lists_all_current_sources():
    from pipeline.config import PROJECT_ROOT, load_sources_file

    sf = load_sources_file()
    doc_path = PROJECT_ROOT / "docs" / "信息源清单.md"
    # docs/ 已在 .gitignore 中，不随仓库分发；本地有该文档时仍校验同步
    if not doc_path.exists():
        pytest.skip("docs/信息源清单.md 不在仓库中，跳过校验")
    doc = doc_path.read_text(encoding="utf-8")
    missing = [s.id for s in sf.sources if f"`{s.id}`" not in doc]
    assert not missing, f"docs/信息源清单.md 未列出这些信源: {missing}"
    enabled = sum(1 for s in sf.sources if s.enabled)
    assert f"| 信源总数 | **{len(sf.sources)}** |" in doc, "docs/信息源清单.md 总览「信源总数」未同步"
    assert f"| 启用中 | **{enabled}** |" in doc, "docs/信息源清单.md 总览「启用中」未同步"
