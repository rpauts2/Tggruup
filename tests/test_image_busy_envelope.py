"""HTTP-200 image provider envelopes must retry busy backpressure and fail closed."""

from __future__ import annotations

import asyncio
import base64

import httpx
import pytest

import tgfarm.llm.images as images_mod
from tgfarm.core.errors import ProviderBusy, ProviderUnavailable


_PNG = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII="
)


class _FakeHTTP:
    def __init__(self, responses: list[httpx.Response]) -> None:
        self.responses = list(responses)
        self.calls = 0

    def __call__(self, *args, **kwargs):
        return self

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    async def request(self, method, url, **kwargs):
        response = self.responses[min(self.calls, len(self.responses) - 1)]
        self.calls += 1
        return response


def _response(
    status: int,
    payload: object,
    *,
    headers: dict[str, str] | None = None,
) -> httpx.Response:
    request = httpx.Request("POST", "https://image.invalid/generate")
    if isinstance(payload, (dict, list)):
        return httpx.Response(status, json=payload, headers=headers, request=request)
    if isinstance(payload, bytes):
        return httpx.Response(status, content=payload, headers=headers, request=request)
    return httpx.Response(status, text=str(payload), headers=headers, request=request)


def _openai_valid() -> httpx.Response:
    return _response(
        200,
        {"data": [{"b64_json": base64.b64encode(_PNG).decode("ascii")}]},
    )


def _cloudflare_valid() -> httpx.Response:
    return _response(
        200,
        {"success": True, "result": {"image": base64.b64encode(_PNG).decode("ascii")}},
    )


def _openai() -> images_mod.ImageProvider:
    return images_mod.ImageProvider(
        "https://image.invalid/v1", "test-key", "image-model", "256x256", "standard", 5.0
    )


def _cloudflare() -> images_mod.CloudflareImageProvider:
    return images_mod.CloudflareImageProvider(
        "account", "test-key", "flux-model", "256x256", 4, 5.0
    )


def _generate(provider):
    return asyncio.run(provider.generate.__wrapped__(provider, "prompt", "negative"))


def _patch_delays(monkeypatch) -> list[float]:
    delays: list[float] = []

    async def sleep(seconds: float):
        delays.append(seconds)

    async def take(*args, **kwargs):
        return None

    monkeypatch.setattr(images_mod.asyncio, "sleep", sleep)
    monkeypatch.setattr(images_mod.RATE.image, "take", take)
    return delays


def test_openai_structured_busy_200_retries_using_body_delay(monkeypatch, tmp_path):
    fake = _FakeHTTP(
        [
            _response(
                200,
                {
                    "error": {
                        "code": "upstream_busy",
                        "message": "busy",
                        "retry_after_s": 7,
                    }
                },
            ),
            _openai_valid(),
        ]
    )
    monkeypatch.setattr(httpx, "AsyncClient", fake)
    monkeypatch.setattr(images_mod, "settings_root", lambda: tmp_path)
    delays = _patch_delays(monkeypatch)

    generated = _generate(_openai())

    assert fake.calls == 2
    assert delays == [7.0]
    assert generated.path.exists()
    assert generated.width == 1
    assert generated.height == 1


def test_cloudflare_structured_busy_200_retries_using_body_delay(monkeypatch, tmp_path):
    fake = _FakeHTTP(
        [
            _response(
                200,
                {
                    "success": False,
                    "errors": [
                        {"code": "upstream_busy", "message": "busy", "retry_after_s": 6}
                    ],
                },
            ),
            _cloudflare_valid(),
        ]
    )
    monkeypatch.setattr(httpx, "AsyncClient", fake)
    monkeypatch.setattr(images_mod, "settings_root", lambda: tmp_path)
    delays = _patch_delays(monkeypatch)

    generated = _generate(_cloudflare())

    assert fake.calls == 2
    assert delays == [6.0]
    assert generated.path.exists()
    assert generated.model == "flux-model"


def test_plain_busy_200_uses_http_retry_after_before_body_delay(monkeypatch, tmp_path):
    fake = _FakeHTTP(
        [
            _response(
                200,
                {
                    "message": "The service is busy right now. Please try again in a moment.",
                    "retry_after_s": 9,
                },
                headers={"Retry-After": "4"},
            ),
            _openai_valid(),
        ]
    )
    monkeypatch.setattr(httpx, "AsyncClient", fake)
    monkeypatch.setattr(images_mod, "settings_root", lambda: tmp_path)
    delays = _patch_delays(monkeypatch)

    _generate(_openai())

    assert fake.calls == 2
    assert delays == [4.0]


def test_cloudflare_plain_busy_200_uses_http_retry_after(monkeypatch, tmp_path):
    fake = _FakeHTTP(
        [
            _response(
                200,
                {"message": "The service is busy right now. Please try again in a moment."},
                headers={"Retry-After": "5"},
            ),
            _cloudflare_valid(),
        ]
    )
    monkeypatch.setattr(httpx, "AsyncClient", fake)
    monkeypatch.setattr(images_mod, "settings_root", lambda: tmp_path)
    delays = _patch_delays(monkeypatch)

    _generate(_cloudflare())

    assert fake.calls == 2
    assert delays == [5.0]


def test_busy_exhaustion_raises_provider_busy_without_fake_image(monkeypatch):
    busy = _response(
        200,
        {"error": {"code": "upstream_busy", "message": "busy", "retry_after_s": 1}},
    )
    fake = _FakeHTTP([busy, busy, busy])
    monkeypatch.setattr(httpx, "AsyncClient", fake)
    delays = _patch_delays(monkeypatch)

    with pytest.raises(ProviderBusy) as caught:
        _generate(_openai())

    assert caught.value.retry_after == 1.0
    assert fake.calls == 3
    assert delays == [1.0, 1.0]


def test_openai_nonbusy_200_error_is_unavailable_without_retry(monkeypatch):
    fake = _FakeHTTP(
        [_response(200, {"error": {"code": "invalid_model", "message": "unknown model"}})]
    )
    monkeypatch.setattr(httpx, "AsyncClient", fake)

    with pytest.raises(ProviderUnavailable, match="invalid_model"):
        _generate(_openai())

    assert fake.calls == 1


def test_cloudflare_nonbusy_200_error_is_unavailable_without_retry(monkeypatch):
    fake = _FakeHTTP(
        [_response(200, {"success": False, "errors": [{"code": "invalid_model", "message": "bad"}]})]
    )
    monkeypatch.setattr(httpx, "AsyncClient", fake)

    with pytest.raises(ProviderUnavailable, match="invalid_model"):
        _generate(_cloudflare())

    assert fake.calls == 1


@pytest.mark.parametrize("provider_factory", [_openai, _cloudflare])
def test_malformed_200_success_is_unavailable(provider_factory, monkeypatch):
    fake = _FakeHTTP([_response(200, {"unexpected": "payload"})])
    monkeypatch.setattr(httpx, "AsyncClient", fake)

    with pytest.raises(ProviderUnavailable):
        _generate(provider_factory())

    assert fake.calls == 1


@pytest.mark.parametrize("provider_factory", [_openai, _cloudflare])
def test_non_object_200_json_is_unavailable(provider_factory, monkeypatch):
    fake = _FakeHTTP([_response(200, [])])
    monkeypatch.setattr(httpx, "AsyncClient", fake)

    with pytest.raises(ProviderUnavailable, match="malformed"):
        _generate(provider_factory())

    assert fake.calls == 1


@pytest.mark.parametrize("provider_factory", [_openai, _cloudflare])
def test_valid_image_response_remains_usable(provider_factory, monkeypatch, tmp_path):
    fake = _FakeHTTP([_openai_valid() if provider_factory is _openai else _cloudflare_valid()])
    monkeypatch.setattr(httpx, "AsyncClient", fake)
    monkeypatch.setattr(images_mod, "settings_root", lambda: tmp_path)

    generated = _generate(provider_factory())

    assert generated.path.exists()
    assert generated.bytes_len == len(_PNG)
    assert (generated.width, generated.height) == (1, 1)


@pytest.mark.parametrize("status", [429, 503])
def test_retryable_http_statuses_keep_bounded_retry_contract(monkeypatch, status):
    fake = _FakeHTTP([_response(status, {"error": "busy"})] * 3)
    monkeypatch.setattr(httpx, "AsyncClient", fake)
    delays = _patch_delays(monkeypatch)

    with pytest.raises(ProviderUnavailable):
        _generate(_openai())

    assert fake.calls == 3
    assert len(delays) == 2
