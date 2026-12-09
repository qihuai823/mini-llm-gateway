from __future__ import annotations

import pytest

from app.security import UnsafeURLError, validate_base_url


@pytest.mark.parametrize(
    "url",
    [
        "https://api.deepseek.com",
        "https://api.deepseek.com/v1",
        "https://dashscope.aliyuncs.com/compatible-mode/v1",
        "https://8.8.8.8/v1",
    ],
)
def test_public_https_upstreams_are_allowed(url: str) -> None:
    assert validate_base_url(url) == url


@pytest.mark.parametrize(
    "url",
    [
        "http://api.deepseek.com",
        "ftp://api.deepseek.com",
        "https://169.254.169.254/latest/meta-data",
        "https://10.0.0.5/v1",
        "https://192.168.1.10/v1",
        "https://127.0.0.1/v1",
        "https://[::1]/v1",
        "https://metadata.google.internal/computeMetadata",
        "https://db.internal/v1",
        "https://user:pass@api.deepseek.com",
        "https:///nohost",
    ],
)
def test_ssrf_shapes_are_rejected(url: str) -> None:
    with pytest.raises(UnsafeURLError):
        validate_base_url(url)


def test_loopback_allowed_only_when_explicitly_enabled() -> None:
    assert validate_base_url("http://localhost:11434", allow_loopback=True) == "http://localhost:11434"
    assert validate_base_url("http://127.0.0.1:11434", allow_loopback=True) == "http://127.0.0.1:11434"
    with pytest.raises(UnsafeURLError):
        validate_base_url("http://169.254.169.254", allow_loopback=True)
