from datetime import datetime, timezone

from pipeline.config import PipelineConfig, TagsFile, TagDef
from pipeline.llm_client import LLMClient, _extract_json
from pipeline.models import Event, RawItem
from pipeline.summarize import (
    build_system_prompt,
    build_user_prompt,
    check_numbers,
    fallback_summary,
    validate_summary,
)

TAGS = TagsFile(
    tags=[
        TagDef(key="模型发布", desc="新模型发布", enabled=True),
        TagDef(key="其他", desc="兜底", enabled=True, fallback=True),
    ]
)
ENABLED = TAGS.enabled_keys()


def valid_payload(**over):
    detail = (
        "DeepSeek 发布 V4.1-Flash-1214 进阶更新，网页端、APP 与 API 同步切换。"
        "新版本通过英伟达 GPU 和昇腾 950DT 联合训练，强化了长程复杂任务执行能力与 CUA 自主操作电脑的能力，"
        "可完成多步骤的界面操作任务。官方同时开源了模型权重，开发者可在 HuggingFace 获取并本地部署。"
        "此次更新距离上一版发布约三个月，延续了小尺寸、低成本的路线，面向 Agent 与办公自动化场景。"
    )
    data = {
        "is_ai_related": True,
        "title_zh": "DeepSeek 发布 V4.1 Flash 更新",
        "summary_zh": "DeepSeek 发布 V4.1-Flash-1214 进阶更新，网页端、APP 与 API 同步切换。新版本强化自主操作电脑与长程任务能力，并开源模型权重。",
        "detail_zh": detail,
        "tag": "模型发布",
        "importance": 4,
        "entities": ["DeepSeek", "V4.1 Flash"],
        "highlights": ["DeepSeek", "V4.1-Flash-1214", "昇腾 950DT", "不存在的词"],
        "confidence": 0.92,
    }
    data.update(over)
    return data


def test_validate_summary_ok():
    result, errors = validate_summary(valid_payload(), ENABLED)
    assert errors == []
    assert result is not None
    assert result.tag == "模型发布"
    assert result.importance == 4
    assert result.entities == ["DeepSeek", "V4.1 Flash"]
    assert len(result.summary_zh) >= 60
    assert len(result.detail_zh) >= 200
    assert "DeepSeek" in result.highlights
    assert "昇腾 950DT" in result.highlights
    assert "不存在的词" not in result.highlights


def test_validate_summary_invalid_tag():
    result, errors = validate_summary(valid_payload(tag="不存在的标签"), ENABLED)
    assert result is None
    assert any("tag" in e for e in errors)


def test_validate_summary_missing_or_too_long_detail():
    result, errors = validate_summary(valid_payload(detail_zh=""), ENABLED)
    assert result is None
    assert any("detail_zh" in e for e in errors)
    result, errors = validate_summary(valid_payload(detail_zh="字" * 241), ENABLED)
    assert result is None
    assert any("detail_zh" in e for e in errors)
    result, errors = validate_summary(valid_payload(detail_zh="字" * 900), ENABLED)
    assert result is None
    assert any("detail_zh" in e for e in errors)


def test_validate_summary_too_long_summary():
    result, errors = validate_summary(valid_payload(summary_zh="字" * 320), ENABLED)
    assert result is None
    assert any("summary_zh" in e for e in errors)


def test_validate_summary_accepts_slightly_over_prompt_target():
    result, errors = validate_summary(valid_payload(summary_zh="字" * 125), ENABLED)
    assert errors == []
    assert result is not None
    assert "summary_long" in result.flags


def test_validate_summary_soft_length_flags():
    result, errors = validate_summary(valid_payload(summary_zh="字" * 125, detail_zh="字" * 230), ENABLED)
    assert errors == []
    assert result is not None
    assert "summary_long" in result.flags
    assert "detail_long" in result.flags
    result, errors = validate_summary(valid_payload(title_zh="标题" * 16), ENABLED)
    assert errors == []
    assert "title_long" in result.flags


def test_validate_summary_not_ai_related():
    result, errors = validate_summary(valid_payload(is_ai_related=False), ENABLED)
    assert errors == []
    assert result is not None
    assert result.is_ai_related is False


def test_validate_summary_importance_clamped():
    result, errors = validate_summary(valid_payload(importance=99), ENABLED)
    assert errors == []
    assert result.importance == 5
    result, _ = validate_summary(valid_payload(importance=0), ENABLED)
    assert result.importance == 1


def test_check_numbers():
    assert check_numbers("支持 100 万上下文，价格下降 40%", "上下文 1,000,000，价格下降 40%") is True
    assert check_numbers("支持 200 万上下文", "上下文 1,000,000") is False


def test_fallback_summary_uses_fallback_tag():
    item = RawItem(
        source_id="s",
        source_type="rss",
        external_id="1",
        url="https://example.com/1",
        title="A very long english headline that exceeds twenty eight characters for sure",
        content_text="Some content body " * 20,
        published_at=datetime(2026, 12, 15, tzinfo=timezone.utc),
    )
    ev = Event(primary=item, source_name="Test", tier=0)
    fb = fallback_summary(ev, TAGS)
    assert fb.status == "fallback"
    assert fb.tag == "其他"
    assert len(fb.title_zh) <= 29
    assert 100 <= len(fb.summary_zh) <= 141
    assert 100 <= len(fb.detail_zh) <= 200


def test_fallback_summary_strips_html():
    item = RawItem(
        source_id="s",
        source_type="github_trending",
        external_id="pingdotgg/t3code",
        url="https://github.com/pingdotgg/t3code",
        title="pingdotgg/t3code",
        content_text=(
            'Repository: pingdotgg/t3code README: <p align="center">'
            '<a href="https://t3.codes"><img src="./logo.png" alt="logo" /></a></p>'
            '<h1 align="center">T3 Code</h1>'
            '<p align="center">The open-source control plane for coding agents. '
            '<a href="https://t3.codes/download"><strong>Download</strong></a></p>'
            + " Additional details about the project. " * 8
        ),
        published_at=datetime(2026, 12, 15, tzinfo=timezone.utc),
    )
    ev = Event(primary=item, source_name="Test", tier=0)
    fb = fallback_summary(ev, TAGS)
    assert "<p" not in fb.detail_zh
    assert "<img" not in fb.detail_zh
    assert "T3 Code" in fb.detail_zh
    assert "Download" in fb.detail_zh


def test_prompts_include_enabled_tags_and_content():
    system = build_system_prompt(TAGS)
    assert "模型发布" in system
    assert "其他" in system
    assert "160-220" in system
    assert "240" in system
    assert "70-100" in system
    item = RawItem(
        source_id="s",
        source_type="rss",
        external_id="1",
        url="https://example.com/1",
        title="原始标题",
        content_text="原始正文内容",
        published_at=datetime(2026, 12, 15, tzinfo=timezone.utc),
        metrics={"points": 120},
    )
    user = build_user_prompt(Event(primary=item, source_name="Vendor", tier=0))
    assert "原始标题" in user
    assert "原始正文内容" in user
    assert "points=120" in user


def test_extract_json_variants():
    assert _extract_json('{"a": 1}') == {"a": 1}
    assert _extract_json('```json\n{"a": 2}\n```') == {"a": 2}
    assert _extract_json('好的：{"a": 3, "b": [1, 2,],}') == {"a": 3, "b": [1, 2]}


def test_extract_json_handles_braces_in_strings():
    assert _extract_json('{"name": "x {y} z", "v": 1}') == {"name": "x {y} z", "v": 1}


def test_llm_client_requires_key():
    from pipeline.config import ResolvedLLM

    client = LLMClient(ResolvedLLM(base_url="https://example.com", api_key="", model="m"))
    try:
        client.chat_json("s", "u")
        assert False, "should raise"
    except Exception as exc:
        assert "缺少" in str(exc)
