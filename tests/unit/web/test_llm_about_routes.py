from pathlib import Path
from unittest.mock import MagicMock

import pytest

fastapi = pytest.importorskip("fastapi")
HTTPException = fastapi.HTTPException

from quickquip.app.web.routes import llm_about  # noqa: E402


def _mock_request():
    req = MagicMock()
    req.client.host = "127.0.0.1"
    return req


def _patch_base(monkeypatch, tmp_path: Path) -> Path:
    base = tmp_path / "llm_about"
    monkeypatch.setattr(llm_about, "_LLM_ABOUT_DIR", base)
    return base


def test_list_llm_about_ignores_examples_and_invalid_dirs(monkeypatch, tmp_path):
    base = _patch_base(monkeypatch, tmp_path)
    (base / "_example").mkdir(parents=True)
    (base / "abc").mkdir()
    (base / "1000000001").mkdir()
    (base / "1000000001" / "vocab.yaml").write_text(
        "部分黑话解析:\n  暴论: 激进观点\n", encoding="utf-8"
    )

    result = llm_about.list_llm_about()

    scopes = [item["scope"] for item in result["scopes"]]
    assert scopes == ["global", "1000000001"]
    assert [k["kind"] for k in result["kinds"]] == ["vocab"]
    assert result["kinds"][0]["label"] == "群黑话词表"
    assert result["kinds"][0]["description"] == "群内黑话、缩写和梗的释义"
    assert result["scopes"][1]["files"][0]["exists"] is True
    assert result["scopes"][1]["total_files"] == 1


def test_put_llm_about_rejects_invalid_scope(monkeypatch, tmp_path):
    _patch_base(monkeypatch, tmp_path)

    with pytest.raises(HTTPException) as exc:
        llm_about.put_llm_about_file(
            "../config", "vocab", llm_about.LLMAboutContent(content=""), _mock_request()
        )

    assert exc.value.status_code == 422


def test_put_llm_about_rejects_unknown_kind_and_retired_identities(monkeypatch, tmp_path):
    _patch_base(monkeypatch, tmp_path)

    for kind in ("secret", "identities"):
        with pytest.raises(HTTPException) as exc:
            llm_about.put_llm_about_file(
                "global", kind, llm_about.LLMAboutContent(content=""), _mock_request()
            )
        assert exc.value.status_code == 404

        with pytest.raises(HTTPException) as exc_get:
            llm_about.get_llm_about_file("global", kind)
        assert exc_get.value.status_code == 404


def test_put_llm_about_validates_vocab_shape(monkeypatch, tmp_path):
    _patch_base(monkeypatch, tmp_path)

    for bad in ("foo: bar\n", "- list_not_mapping\n", "部分黑话解析: [unclosed\n"):
        with pytest.raises(HTTPException) as exc:
            llm_about.put_llm_about_file(
                "global", "vocab", llm_about.LLMAboutContent(content=bad), _mock_request()
            )
        assert exc.value.status_code == 400


@pytest.mark.parametrize(
    "content",
    [
        "",
        "   \n\n",
        "# 仅注释行\n# 尚无群黑话\n",
        "{}\n",
        "部分黑话解析:\n  暴论: 激进观点\n",
        "核心成员:\n  Alice: [阿丽]\n部分黑话解析:\n  摸鱼: 上班划水\n",
    ],
)
def test_put_llm_about_vocab_lenient_in_saves_cleanly(monkeypatch, tmp_path, content):
    base = _patch_base(monkeypatch, tmp_path)

    result = llm_about.put_llm_about_file(
        "1000000001",
        "vocab",
        llm_about.LLMAboutContent(content=content),
        _mock_request(),
    )

    assert result == {"ok": True}
    saved = base / "1000000001" / "vocab.yaml"
    assert saved.exists()
    assert saved.read_text(encoding="utf-8") == content


def test_create_llm_about_group_copies_vocab_example_only(monkeypatch, tmp_path):
    base = _patch_base(monkeypatch, tmp_path)
    (base / "_example").mkdir(parents=True)
    (base / "_example" / "vocab.yaml").write_text("部分黑话解析:\n", encoding="utf-8")
    (base / "_example" / "identities.yaml").write_text("people:\n", encoding="utf-8")

    result = llm_about.create_llm_about_group(
        llm_about.LLMAboutGroupCreate(group_id="1000000001", copy_example=True),
        _mock_request(),
    )

    assert result["scope"] == "1000000001"
    assert [f["kind"] for f in result["files"]] == ["vocab"]
    assert (base / "1000000001" / "vocab.yaml").read_text(encoding="utf-8") == "部分黑话解析:\n"
    assert not (base / "1000000001" / "identities.yaml").exists()
