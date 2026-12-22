from __future__ import annotations

from types import SimpleNamespace

import pytest
from PIL import Image


class FakeResponse:
    def __init__(self, value):
        self.value = value

    def json(self):
        return self.value


class FakeWeChatClient:
    calls = []
    responses = []

    def __init__(self, *args, **kwargs):
        self.options = kwargs

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return False

    async def post(self, url, **kwargs):
        self.calls.append((url, kwargs))
        return self.responses.pop(0)


def _payload(path):
    from tgfarm.core.schemas import CrosspostPayload

    return CrosspostPayload(
        platform='wechat',
        title='A practical guide to automation',
        text='## How it works\n\nA source-grounded explanation with **clear steps**.',
        link=None,
        image_path=str(path),
        hashtags=['automation'],
        meta={},
    )


def _cover(tmp_path):
    path = tmp_path / 'cover.jpg'
    Image.new('RGB', (1280, 720), 'white').save(path, format='JPEG')
    return path


def _install(monkeypatch, responses):
    from tgfarm.s9_growth import wechat

    FakeWeChatClient.calls = []
    FakeWeChatClient.responses = list(responses)
    monkeypatch.setattr(wechat, 'get_settings', lambda: SimpleNamespace(
        wechat_app_id='wx-test-app', wechat_app_secret='test-secret', wechat_author='TgFarm'
    ))
    monkeypatch.setattr(wechat.httpx, 'AsyncClient', FakeWeChatClient)
    return wechat


@pytest.mark.asyncio
async def test_wechat_creates_article_and_confirms_published_status(monkeypatch, tmp_path):
    from tgfarm.s9_growth.wechat import WeChatOfficialAccountAdapter

    wechat = _install(monkeypatch, [
        FakeResponse({'access_token': 'access-token', 'expires_in': 7200}),
        FakeResponse({'media_id': 'cover-media-id'}),
        FakeResponse({'media_id': 'draft-media-id'}),
        FakeResponse({'publish_id': 'publish-job-id'}),
        FakeResponse({'publish_status': 0, 'article_id': 'article-1', 'article_detail': {'item': [
            {'idx': 1, 'article_url': 'https://mp.weixin.qq.com/s/article-1'}
        ]}}),
    ])
    adapter = WeChatOfficialAccountAdapter()
    adapter.poll_delay_seconds = 0

    result = await adapter.publish(_payload(_cover(tmp_path)))

    assert result.status == 'posted'
    assert result.remote_id == 'article-1'
    assert result.url == 'https://mp.weixin.qq.com/s/article-1'
    assert [call[0].split('/cgi-bin/')[-1] for call in FakeWeChatClient.calls] == [
        'stable_token', 'material/add_material', 'draft/add', 'freepublish/submit', 'freepublish/get'
    ]
    upload = FakeWeChatClient.calls[1][1]
    assert upload['params']['type'] == 'image'
    draft = FakeWeChatClient.calls[2][1]['json']['articles'][0]
    assert draft['thumb_media_id'] == 'cover-media-id'
    assert draft['title'] == 'A practical guide to automation'
    assert '<h2>How it works</h2>' in draft['content']
    assert '<strong>clear steps</strong>' in draft['content']
    assert FakeWeChatClient.calls[0][1]['json']['appid'] == 'wx-test-app'


@pytest.mark.asyncio
async def test_wechat_rejects_boolean_publish_status_even_with_valid_article_evidence(
    monkeypatch, tmp_path
):
    from tgfarm.s9_growth.wechat import WeChatOfficialAccountAdapter

    _install(monkeypatch, [
        FakeResponse({'access_token': 'access-token', 'expires_in': 7200}),
        FakeResponse({'media_id': 'cover-media-id'}),
        FakeResponse({'media_id': 'draft-media-id'}),
        FakeResponse({'publish_id': 'publish-job-id'}),
        FakeResponse({'publish_status': False, 'article_id': 'article-1', 'article_detail': {'item': [
            {'idx': 1, 'article_url': 'https://mp.weixin.qq.com/s/article-1'}
        ]}}),
    ])
    adapter = WeChatOfficialAccountAdapter()
    adapter.poll_delay_seconds = 0

    result = await adapter.publish(_payload(_cover(tmp_path)))

    assert result.status == 'unknown'
    assert result.remote_id == 'article-1'
    assert result.url is None


@pytest.mark.asyncio
async def test_wechat_stops_after_draft_when_account_lacks_freepublish_permission(monkeypatch, tmp_path):
    from tgfarm.s9_growth.wechat import WeChatOfficialAccountAdapter

    _install(monkeypatch, [
        FakeResponse({'access_token': 'access-token', 'expires_in': 7200}),
        FakeResponse({'media_id': 'cover-media-id'}),
        FakeResponse({'media_id': 'draft-media-id'}),
        FakeResponse({'errcode': 48001, 'errmsg': 'api unauthorized'}),
    ])
    result = await WeChatOfficialAccountAdapter().publish(_payload(_cover(tmp_path)))

    assert result.status == 'permanent'
    assert result.remote_id == 'draft-media-id'
    assert 'draft' in (result.error or '').lower()
    assert len(FakeWeChatClient.calls) == 4


@pytest.mark.asyncio
async def test_wechat_deleted_after_success_is_terminal_not_scheduled(monkeypatch, tmp_path):
    from tgfarm.s9_growth.wechat import WeChatOfficialAccountAdapter

    _install(monkeypatch, [
        FakeResponse({'access_token': 'access-token', 'expires_in': 7200}),
        FakeResponse({'media_id': 'cover-media-id'}),
        FakeResponse({'media_id': 'draft-media-id'}),
        FakeResponse({'publish_id': 'publish-job-id'}),
        FakeResponse({'publish_status': 5}),
    ])
    adapter = WeChatOfficialAccountAdapter()
    adapter.poll_delay_seconds = 0
    result = await adapter.publish(_payload(_cover(tmp_path)))

    assert result.status == 'permanent'
    assert result.remote_id == 'publish-job-id'


@pytest.mark.asyncio
async def test_wechat_requires_a_cover_and_does_not_call_api_without_one(monkeypatch):
    from tgfarm.core.schemas import CrosspostPayload
    from tgfarm.s9_growth.wechat import WeChatOfficialAccountAdapter

    _install(monkeypatch, [])
    payload = CrosspostPayload(
        platform='wechat', title='An article', text='Article body', link=None, image_path=None, hashtags=[], meta={}
    )
    result = await WeChatOfficialAccountAdapter().publish(payload)
    assert result.status == 'skipped'
    assert FakeWeChatClient.calls == []


@pytest.mark.asyncio
async def test_wechat_publish_status_one_is_still_processing(monkeypatch, tmp_path):
    from tgfarm.s9_growth.wechat import WeChatOfficialAccountAdapter

    _install(monkeypatch, [
        FakeResponse({'access_token': 'access-token', 'expires_in': 7200}),
        FakeResponse({'media_id': 'cover-media-id'}),
        FakeResponse({'media_id': 'draft-media-id'}),
        FakeResponse({'publish_id': 'publish-job-id'}),
        FakeResponse({'publish_status': 1}),
    ])
    adapter = WeChatOfficialAccountAdapter()
    adapter.poll_delay_seconds = 0
    adapter.poll_attempts = 1
    result = await adapter.publish(_payload(_cover(tmp_path)))

    assert result.status == 'scheduled'
    assert result.remote_id == 'publish-job-id'


def test_wechat_html_renderer_escapes_untrusted_text():
    from tgfarm.s9_growth.wechat import WeChatOfficialAccountAdapter

    rendered = WeChatOfficialAccountAdapter._markdown_to_html('Title', '<script>alert(1)</script>')
    assert '<script>' not in rendered
    assert '&lt;script&gt;' in rendered


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ('errcode', 'cooldown'),
    [
        (-1, 300),      # "system busy", and what an unreadable errcode becomes
        (45009, 3600),  # daily call quota
        (45011, 60),    # per-minute call quota
    ],
)
async def test_wechat_transient_errcodes_are_retried_not_suppressed(
    monkeypatch, tmp_path, errcode, cooldown
):
    """`permanent` is a suppression: a busy minute at WeChat ended the delivery.

    WeChat documents -1 as system busy, 45009 as the daily quota and 45011 as the
    per-minute one. All three used to be answered `permanent`, which the journal
    never re-offers, so a delivery that had nothing wrong with it was dropped for
    good. They are `failed` with a cooldown now.
    """
    from tgfarm.s9_growth.wechat import WeChatOfficialAccountAdapter

    _install(monkeypatch, [
        FakeResponse({'access_token': 'access-token', 'expires_in': 7200}),
        FakeResponse({'media_id': 'cover-media-id'}),
        FakeResponse({'media_id': 'draft-media-id'}),
        # The rejection lands on freepublish/submit, after the draft exists.
        FakeResponse({'errcode': errcode, 'errmsg': 'busy'}),
    ])
    adapter = WeChatOfficialAccountAdapter()
    adapter.poll_delay_seconds = 0
    adapter.poll_attempts = 1
    result = await adapter.publish(_payload(_cover(tmp_path)))

    assert result.status == 'failed', f"errcode {errcode} came back {result.status}"
    assert result.retry_after_seconds == cooldown
    assert result.remote_id == 'draft-media-id'


@pytest.mark.asyncio
async def test_wechat_a_real_rejection_stays_permanent(monkeypatch, tmp_path):
    """The control: an unauthorized API is not a transient condition."""
    from tgfarm.s9_growth.wechat import WeChatOfficialAccountAdapter

    _install(monkeypatch, [
        FakeResponse({'access_token': 'access-token', 'expires_in': 7200}),
        FakeResponse({'errcode': 48001, 'errmsg': 'api unauthorized'}),
    ])
    result = await WeChatOfficialAccountAdapter().publish(_payload(_cover(tmp_path)))

    assert result.status == 'permanent'

@pytest.mark.asyncio
@pytest.mark.parametrize(
    ('status_payload', 'expected_remote_id'),
    [
        (
            {'publish_status': 0, 'article_detail': {'item': [{}]}},
            'publish-job-id',
        ),
        (
            {'publish_status': 0, 'article_id': 'article-1', 'article_detail': {'item': [
                {'idx': 1, 'article_url': ''},
            ]}},
            'article-1',
        ),
        (
            {'publish_status': 0, 'article_id': 'article-1', 'article_detail': {'item': [
                {'idx': 1, 'article_url': 'http://mp.weixin.qq.com/s/article-1'},
            ]}},
            'article-1',
        ),
        (
            {'publish_status': 0, 'article_id': 'article-1', 'article_detail': {'item': [
                {'idx': 1, 'article_url': 'https://mp.weixin.qq.com'},
            ]}},
            'article-1',
        ),
        (
            {'publish_status': 0, 'article_detail': {'item': [
                {'article_id': 'nested-id', 'article_url': 'https://mp.weixin.qq.com/s/article-1'},
            ]}},
            'publish-job-id',
        ),
    ],
)
async def test_wechat_does_not_confirm_published_without_article_identity_and_url(
    monkeypatch, tmp_path, status_payload, expected_remote_id
):
    from tgfarm.s9_growth.wechat import WeChatOfficialAccountAdapter

    _install(monkeypatch, [
        FakeResponse({'access_token': 'access-token', 'expires_in': 7200}),
        FakeResponse({'media_id': 'cover-media-id'}),
        FakeResponse({'media_id': 'draft-media-id'}),
        FakeResponse({'publish_id': 'publish-job-id'}),
        FakeResponse(status_payload),
    ])
    adapter = WeChatOfficialAccountAdapter()
    adapter.poll_delay_seconds = 0

    result = await adapter.publish(_payload(_cover(tmp_path)))

    assert result.status == 'unknown'
    assert result.remote_id == expected_remote_id
    assert result.url is None


@pytest.mark.asyncio
async def test_wechat_requires_canonical_https_article_url_for_posted(monkeypatch, tmp_path):
    from tgfarm.s9_growth.wechat import WeChatOfficialAccountAdapter

    wechat = _install(monkeypatch, [
        FakeResponse({'access_token': 'access-token', 'expires_in': 7200}),
        FakeResponse({'media_id': 'cover-media-id'}),
        FakeResponse({'media_id': 'draft-media-id'}),
        FakeResponse({'publish_id': 'publish-job-id'}),
        FakeResponse({'publish_status': 0, 'article_id': 'article-1', 'article_detail': {'item': [
            {'idx': 1, 'article_url': 'https://mp.weixin.qq.com/s/article-1'},
        ]}}),
    ])
    adapter = WeChatOfficialAccountAdapter()
    adapter.poll_delay_seconds = 0

    result = await adapter.publish(_payload(_cover(tmp_path)))

    assert result.status == 'posted'
    assert result.remote_id == 'article-1'
    assert result.url == 'https://mp.weixin.qq.com/s/article-1'

@pytest.mark.asyncio
@pytest.mark.parametrize(
    'article_url',
    [
        'https://evil.example/s/article-1',
        'https://mp.weixin.qq.com.evil.example/s/article-1',
        'https://mp.weixin.qq.com@evil.example/s/article-1',
        'https://user@mp.weixin.qq.com/s/article-1',
        'https://mp.weixin.qq.com:8443/s/article-1',
        'https://mp.weixin.qq.com/cgi-bin/fake/article-1',
    ],
)
async def test_wechat_rejects_noncanonical_article_hosts_and_paths(
    monkeypatch, tmp_path, article_url
):
    from tgfarm.s9_growth.wechat import WeChatOfficialAccountAdapter

    _install(monkeypatch, [
        FakeResponse({'access_token': 'access-token', 'expires_in': 7200}),
        FakeResponse({'media_id': 'cover-media-id'}),
        FakeResponse({'media_id': 'draft-media-id'}),
        FakeResponse({'publish_id': 'publish-job-id'}),
        FakeResponse({'publish_status': 0, 'article_id': 'article-1', 'article_detail': {'item': [
            {'idx': 1, 'article_url': article_url},
        ]}}),
    ])
    adapter = WeChatOfficialAccountAdapter()
    adapter.poll_delay_seconds = 0

    result = await adapter.publish(_payload(_cover(tmp_path)))

    assert result.status == 'unknown'
    assert result.remote_id == 'article-1'
    assert result.url is None


@pytest.mark.asyncio
@pytest.mark.parametrize(
    'article_detail',
    [
        [],
        {'item': {'article_id': 'article-1', 'article_url': 'https://mp.weixin.qq.com/s/article-1'}},
        {'item': 'malformed'},
        {'item': [None]},
    ],
)
async def test_wechat_malformed_article_detail_shapes_return_unknown(
    monkeypatch, tmp_path, article_detail
):
    from tgfarm.s9_growth.wechat import WeChatOfficialAccountAdapter

    _install(monkeypatch, [
        FakeResponse({'access_token': 'access-token', 'expires_in': 7200}),
        FakeResponse({'media_id': 'cover-media-id'}),
        FakeResponse({'media_id': 'draft-media-id'}),
        FakeResponse({'publish_id': 'publish-job-id'}),
        FakeResponse({'publish_status': 0, 'article_id': 'article-1', 'article_detail': article_detail}),
    ])
    adapter = WeChatOfficialAccountAdapter()
    adapter.poll_delay_seconds = 0

    result = await adapter.publish(_payload(_cover(tmp_path)))

    assert result.status == 'unknown'
    assert result.remote_id == 'article-1'
    assert result.url is None


@pytest.mark.asyncio
async def test_wechat_accepts_canonical_short_article_url_with_query(monkeypatch, tmp_path):
    from tgfarm.s9_growth.wechat import WeChatOfficialAccountAdapter

    article_url = 'https://mp.weixin.qq.com/s?__biz=account&mid=123&idx=1&sn=abc'
    _install(monkeypatch, [
        FakeResponse({'access_token': 'access-token', 'expires_in': 7200}),
        FakeResponse({'media_id': 'cover-media-id'}),
        FakeResponse({'media_id': 'draft-media-id'}),
        FakeResponse({'publish_id': 'publish-job-id'}),
        FakeResponse({'publish_status': 0, 'article_id': 'article-1', 'article_detail': {'item': [
            {'idx': 1, 'article_url': article_url},
        ]}}),
    ])
    adapter = WeChatOfficialAccountAdapter()
    adapter.poll_delay_seconds = 0

    result = await adapter.publish(_payload(_cover(tmp_path)))

    assert result.status == 'posted'
    assert result.remote_id == 'article-1'
    assert result.url == article_url


@pytest.mark.asyncio
async def test_wechat_reads_article_id_from_freepublish_get_root(monkeypatch, tmp_path):
    from tgfarm.s9_growth.wechat import WeChatOfficialAccountAdapter

    _install(monkeypatch, [
        FakeResponse({'access_token': 'access-token', 'expires_in': 7200}),
        FakeResponse({'media_id': 'cover-media-id'}),
        FakeResponse({'media_id': 'draft-media-id'}),
        FakeResponse({'publish_id': 'publish-job-id'}),
        FakeResponse({'publish_status': 0, 'article_id': 'article-root', 'article_detail': {'item': [
            {'idx': 1, 'article_url': 'https://mp.weixin.qq.com/s/article-root'}
        ]}}),
    ])
    adapter = WeChatOfficialAccountAdapter()
    adapter.poll_delay_seconds = 0

    result = await adapter.publish(_payload(_cover(tmp_path)))

    assert result.status == 'posted'
    assert result.remote_id == 'article-root'
    assert result.url == 'https://mp.weixin.qq.com/s/article-root'


@pytest.mark.asyncio
@pytest.mark.parametrize(
    'article_url',
    [
        'https://mp.weixin.qq.com/s/article-1/extra',
        'https://mp.weixin.qq.com/s/article-1#fragment',
    ],
)
async def test_wechat_rejects_article_url_with_extra_path_or_fragment(
    monkeypatch, tmp_path, article_url
):
    from tgfarm.s9_growth.wechat import WeChatOfficialAccountAdapter

    _install(monkeypatch, [
        FakeResponse({'access_token': 'access-token', 'expires_in': 7200}),
        FakeResponse({'media_id': 'cover-media-id'}),
        FakeResponse({'media_id': 'draft-media-id'}),
        FakeResponse({'publish_id': 'publish-job-id'}),
        FakeResponse({'publish_status': 0, 'article_id': 'article-root', 'article_detail': {'item': [
            {'idx': 1, 'article_url': article_url},
        ]}}),
    ])
    adapter = WeChatOfficialAccountAdapter()
    adapter.poll_delay_seconds = 0

    result = await adapter.publish(_payload(_cover(tmp_path)))

    assert result.status == 'unknown'
    assert result.remote_id == 'article-root'
    assert result.url is None
