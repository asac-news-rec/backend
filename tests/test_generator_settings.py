"""CLI의 모델·temperature가 실제 기사 생성 요청까지 전달되는지 검증합니다."""

import json
import sys
from unittest.mock import MagicMock

import pytest

from generate import generate as generator


@pytest.mark.parametrize("temperature", [None, 0.0, 0.4, 1.2, 2.0])
def test_cli_passes_settings_to_openrouter_and_saves_article(monkeypatch, tmp_path, temperature):
    draft = {
        "title": "새로운 교통 정책 시행 결과 공개",
        "subtitle": "지역 주민들의 이동 편의 개선 현황을 살펴봤습니다",
        "summary": "새로운 교통 정책의 시행 결과와 지역 주민들에게 미치는 영향을 정리한 기사입니다.",
        "paragraphs": ["지역 교통 정책을 설명하는 테스트 문단입니다."] * 5,
        "tags": ["교통", "정책", "지역"],
        "image_prompt": "A fictional city street without text or logos",
    }
    session = MagicMock()
    session.__enter__.return_value = session
    session.post.return_value.json.return_value = {
        "choices": [{"message": {"content": json.dumps(draft, ensure_ascii=False)}}]
    }
    monkeypatch.setattr(generator.requests, "Session", lambda: session)
    monkeypatch.setenv("OPENROUTER_API_KEY", "unit-test-only")
    for name in ("OPENROUTER_API_KEY_SECRET", "THUMBNAIL_BUCKET", "IMAGE_BASE_URL"):
        monkeypatch.delenv(name, raising=False)
    argv = [
        "generate", "--text-model", "test-provider/text-model",
        "--image-model", "test-provider/image-model", "--output-root", str(tmp_path),
    ]
    if temperature is not None:
        argv.extend(["--temperature", str(temperature)])
    monkeypatch.setattr(sys, "argv", argv)

    generator.main()

    session.post.assert_called_once()
    request = session.post.call_args
    assert request.args[0] == f"{generator.OPENROUTER_URL}/chat/completions"
    assert request.kwargs["json"]["model"] == "test-provider/text-model"
    assert request.kwargs["json"]["temperature"] == (1.2 if temperature is None else temperature)
    backup, = tmp_path.glob("*/articles-*.jsonl")
    articles = [json.loads(line) for line in backup.read_text(encoding="utf-8").splitlines()]
    assert len(articles) == 1
    assert articles[0]["title"] == draft["title"]


@pytest.mark.parametrize("temperature", ["-0.1", "2.1", "nan", "inf", "-inf", "invalid"])
def test_cli_rejects_invalid_temperature_before_api_call(monkeypatch, tmp_path, capsys, temperature):
    session_factory = MagicMock()
    monkeypatch.setattr(generator.requests, "Session", session_factory)
    monkeypatch.setattr(sys, "argv", [
        "generate", "--text-model", "test-text", "--image-model", "test-image",
        "--output-root", str(tmp_path), f"--temperature={temperature}",
    ])

    with pytest.raises(SystemExit) as error:
        generator.main()

    assert error.value.code == 2
    assert "--temperature" in capsys.readouterr().err
    session_factory.assert_not_called()
