"""HTTP-200 embedding envelopes must retry busy backpressure and fail closed."""

from __future__ import annotations

import httpx
import pytest

import tgfarm.llm.embedding as embedding_mod
from tgfarm.core.errors import ProviderBusy, ProviderUnavailable
from tgfarm.llm.embedding import OpenAIEmbedder


class _FakeHTTP:
    def __init__(self, responses: list[httpx.Response]) -> None:
        self.responses = list(responses)
        self.calls = 0

    def __call__(self, *args, **kwargs):
        self.calls += 1
        response = self.responses[min(self.calls - 1, len(self.responses) - 1)]
        return response


def _response(status: int, payload: dict, *, headers: dict[str, str] | None = None) -> httpx.Response:
    return httpx.Response(
        status,
        json=payload,
        headers=headers,
        request=httpx.Request("POST", "https://api.openai.com/v1/embeddings"),
    )


def _valid_response() -> httpx.Response:
    return _response(200, {"data": [{"index": 0, "embedding": [0.1, 0.2, 0.3]}]})


def _embedder() -> OpenAIEmbedder:
    return OpenAIEmbedder("test-key", "text-embedding-3-small", 3)


def test_structured_busy_200_retries_using_body_retry_after(monkeypatch):
    fake = _FakeHTTP(
        [
            _response(
                200,
                {
                    "error": {
                        "code": "upstream_busy",
                        "message": "The service is busy right now.",
                        "retry_after_s": 7,
                    }
                },
            ),
            _valid_response(),
        ]
    )
    delays: list[float] = []
    monkeypatch.setattr(httpx, "post", fake)
    monkeypatch.setattr(embedding_mod, "time", type("Clock", (), {"sleep": staticmethod(delays.append)})())

    vectors = _embedder().embed_many(["some text"])

    assert fake.calls == 2
    assert delays == [7.0]
    assert vectors.shape == (1, 3)
    assert vectors[0].tolist() == pytest.approx([0.1, 0.2, 0.3])


def test_plain_busy_200_retries_using_http_retry_after(monkeypatch):
    fake = _FakeHTTP(
        [
            _response(
                200,
                {"message": "The service is busy right now. Please try again in a moment."},
                headers={"Retry-After": "4"},
            ),
            _valid_response(),
        ]
    )
    delays: list[float] = []
    monkeypatch.setattr(httpx, "post", fake)
    monkeypatch.setattr(embedding_mod, "time", type("Clock", (), {"sleep": staticmethod(delays.append)})())

    vectors = _embedder().embed_many(["some text"])

    assert fake.calls == 2
    assert delays == [4.0]
    assert vectors.shape == (1, 3)


def test_nonbusy_error_envelope_200_is_unavailable_without_retry(monkeypatch):
    fake = _FakeHTTP(
        [_response(200, {"error": {"code": "invalid_request", "message": "bad input"}})]
    )
    delays: list[float] = []
    monkeypatch.setattr(httpx, "post", fake)
    monkeypatch.setattr(embedding_mod, "time", type("Clock", (), {"sleep": staticmethod(delays.append)})())

    with pytest.raises(ProviderUnavailable, match="invalid_request"):
        _embedder().embed_many(["some text"])

    assert fake.calls == 1
    assert delays == []


def test_busy_envelope_exhaustion_raises_and_never_returns_vectors(monkeypatch):
    busy = _response(
        200,
        {"error": {"code": "upstream_busy", "message": "busy", "retry_after_s": 1}},
    )
    fake = _FakeHTTP([busy, busy, busy])
    delays: list[float] = []
    monkeypatch.setattr(httpx, "post", fake)
    monkeypatch.setattr(embedding_mod, "time", type("Clock", (), {"sleep": staticmethod(delays.append)})())

    with pytest.raises(ProviderBusy) as caught:
        _embedder().embed_many(["some text"])

    assert caught.value.retry_after == 1.0
    assert fake.calls == 3
    assert delays == [1.0, 1.0]


def test_malformed_success_200_is_unavailable_without_fabricating_vectors(monkeypatch):
    fake = _FakeHTTP([_response(200, {"unexpected": "payload"})])
    delays: list[float] = []
    monkeypatch.setattr(httpx, "post", fake)
    monkeypatch.setattr(embedding_mod, "time", type("Clock", (), {"sleep": staticmethod(delays.append)})())

    with pytest.raises(ProviderUnavailable, match="without data"):
        _embedder().embed_many(["some text"])

    assert fake.calls == 1
    assert delays == []

def test_busy_retry_after_is_capped(monkeypatch):
    fake = _FakeHTTP(
        [
            _response(
                200,
                {
                    "error": {
                        "code": "upstream_busy",
                        "message": "busy",
                        "retry_after_s": 3600,
                    }
                },
            ),
            _valid_response(),
        ]
    )
    delays: list[float] = []
    monkeypatch.setattr(httpx, "post", fake)
    monkeypatch.setattr(embedding_mod, "time", type("Clock", (), {"sleep": staticmethod(delays.append)})())

    _embedder().embed_many(["some text"])

    assert delays == [embedding_mod._RETRY_AFTER_CAP_S]
