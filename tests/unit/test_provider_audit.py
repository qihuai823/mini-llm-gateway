"""A mislabelled vendor splits usage analytics; the audit must make that loud."""

from __future__ import annotations

from app.services.provider_audit import CredentialLabel, audit

DASHSCOPE = "https://dashscope.aliyuncs.com/compatible-mode/v1"


def kinds(warnings: list) -> set[str]:
    return {warning.kind for warning in warnings}


def test_two_labels_on_one_base_url_are_flagged() -> None:
    # This is the real incident: the same vendor recorded as `dashscope` and `qwen`.
    warnings = audit(
        [
            CredentialLabel(provider="qwen", base_url=DASHSCOPE),
            CredentialLabel(provider="dashscope", base_url=DASHSCOPE),
        ]
    )

    shared = [warning for warning in warnings if warning.kind == "shared_base_url"]
    assert shared, kinds(warnings)
    assert "dashscope" in shared[0].detail and "qwen" in shared[0].detail


def test_a_trailing_slash_does_not_hide_the_duplicate() -> None:
    warnings = audit(
        [
            CredentialLabel(provider="qwen", base_url=DASHSCOPE),
            CredentialLabel(provider="qwen-mirror", base_url=DASHSCOPE + "/"),
        ]
    )
    assert "shared_base_url" in kinds(warnings)


def test_a_clean_setup_produces_no_warnings() -> None:
    warnings = audit(
        [
            CredentialLabel(provider="deepseek", base_url="https://api.deepseek.com"),
            CredentialLabel(provider="qwen", base_url=DASHSCOPE),
            CredentialLabel(provider="mock", base_url="mock://upstream"),
        ]
    )
    assert warnings == []


def test_an_unknown_provider_is_reported_but_not_rejected() -> None:
    warnings = audit([CredentialLabel(provider="moonshot", base_url="https://api.moonshot.cn/v1")])

    assert kinds(warnings) == {"generic_adapter"}
    assert "moonshot" in warnings[0].detail


def test_the_same_label_twice_is_not_a_duplicate() -> None:
    warnings = audit(
        [
            CredentialLabel(provider="deepseek", base_url="https://api.deepseek.com"),
            CredentialLabel(provider="deepseek", base_url="https://api.deepseek.com"),
        ]
    )
    assert warnings == []
