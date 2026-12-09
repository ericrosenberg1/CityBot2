"""What leaves for Sentry on sentry-sdk 3, with the options sentry_setup.py ships.

sentry-sdk 3 removed ``send_default_pii`` for ``data_collection``, whose
defaults send the signed-in user, request bodies, cookies, more headers, and
query strings. It also stopped making events from ``logger.error`` unless
``LoggingIntegration`` gets ``event_level``. These tests run the real
``init_sentry`` with a transport that records envelopes (no network), push a
failing FastAPI request through it, and read what the SDK hands the transport.
"""

import json
import logging

import pytest
import sentry_sdk
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sentry_sdk.transport import Transport

import sentry_setup

BODY_MARKER = "body-marker-7f3a"
COOKIE_MARKER = "cookie-marker-91bc"
QUERY_MARKER = "query-marker-55de"
HEADER_MARKER = "header-marker-88aa"
LOCAL_MARKER = "local-marker-c40e"

log = logging.getLogger("tests.sentry_data_collection")
log.setLevel(logging.INFO)


class Capture(Transport):
    def __init__(self):
        super().__init__({"dsn": None})
        self.envelopes = []

    def capture_envelope(self, envelope):
        self.envelopes.append(envelope)

    def items(self, *types):
        return [i for e in self.envelopes for i in e.items if i.type in types]

    def payloads(self):
        out = []
        for envelope in self.envelopes:
            for item in envelope.items:
                payload = item.payload.json
                if payload is None:
                    payload = json.loads(item.payload.get_bytes())
                out.append(payload)
        return out

    def text(self):
        """Every payload except frame locals, which tests hold in their own variables."""
        return json.dumps(_drop_vars(self.payloads()), default=str)


def _drop_vars(node):
    if isinstance(node, dict):
        return {k: _drop_vars(v) for k, v in node.items() if k != "vars"}
    if isinstance(node, list):
        return [_drop_vars(v) for v in node]
    return node


@pytest.fixture
def capture():
    transport = Capture()
    sentry_setup.init_sentry(
        "https://public@o0.ingest.sentry.io/0",
        transport=transport,
        traces_sample_rate=1.0,
    )
    yield transport
    sentry_sdk.get_client().close()
    sentry_sdk.get_global_scope().set_client(None)


@pytest.fixture
def app():
    api = FastAPI()

    @api.post("/boom")
    async def boom():
        # Frame locals the scrubber must drop: a sensitive name, and a `request` local with the query string.
        password = LOCAL_MARKER  # noqa: F841  # pylint: disable=unused-variable
        request = f"POST /boom?token={QUERY_MARKER}"  # noqa: F841  # pylint: disable=unused-variable
        log.info("an info line for the breadcrumb trail")
        raise RuntimeError("boom")

    return api


def _post_boom(app):
    client = TestClient(app, raise_server_exceptions=False)
    response = client.post(
        f"/boom?token={QUERY_MARKER}&q=hello",
        content=json.dumps({"note": BODY_MARKER}),
        headers={
            "Content-Type": "application/json",
            "Cookie": f"sessionid={COOKIE_MARKER}",
            "X-Custom-Header": HEADER_MARKER,
            "X-Forwarded-For": "203.0.113.77",
        },
    )
    assert response.status_code == 500


def test_init_options_use_sentry_3_names():
    """The option names the guide lists for 3.x, and none of the removed ones."""
    assert "send_default_pii" not in sentry_setup.init_sentry.__code__.co_consts
    dc = sentry_setup.DATA_COLLECTION
    assert dc["user_info"] is False
    assert dc["http_bodies"] == []
    assert dc["cookies"] == {"mode": "off"}
    assert dc["http_headers"] == {"request": {"mode": "off"}}
    assert dc["url_query_params"] == {"mode": "off"}


def test_request_event_has_no_cookies_headers_query_or_body(capture, app):
    _post_boom(app)
    sentry_sdk.flush()
    events = capture.items("event")
    assert events, "the failing request made no error event"
    request = events[0].payload.json["request"]
    assert not request.get("cookies")
    assert not request.get("headers")
    assert not request.get("data")
    assert not request.get("query_string")
    text = capture.text()
    for marker in (
        BODY_MARKER,
        COOKIE_MARKER,
        QUERY_MARKER,
        HEADER_MARKER,
        "203.0.113.77",
    ):
        assert marker not in text, marker


def test_no_user_identity_on_the_event(capture, app):
    _post_boom(app)
    sentry_sdk.flush()
    event = capture.items("event")[0].payload.json
    assert not event.get("user")


def test_frame_locals_are_filtered_by_name(capture, app):
    _post_boom(app)
    sentry_sdk.flush()
    wire = json.dumps(capture.payloads(), default=str)
    assert LOCAL_MARKER not in wire


def test_frame_locals_hold_no_request_data(capture, app):
    """Frame locals are in the wire here, unlike text(). Starlette's ASGI
    `scope` and `conn` locals carry the query string, every header, and the
    cookies, and a `request` local carries its path and query string. The
    SDK's default denylist has no term for any of the three."""
    _post_boom(app)
    sentry_sdk.flush()
    wire = json.dumps(capture.payloads(), default=str)
    for marker in (
        QUERY_MARKER,
        COOKIE_MARKER,
        HEADER_MARKER,
        BODY_MARKER,
        "203.0.113.77",
    ):
        assert marker not in wire, marker


def test_logger_error_and_exception_make_events(capture):
    """3.x makes none of these unless LoggingIntegration gets event_level."""
    log.error("plain error line")
    try:
        raise ValueError("kaboom")
    except ValueError:
        log.exception("exception line")
    sentry_sdk.flush()
    messages = json.dumps(capture.payloads(), default=str)
    assert "plain error line" in messages
    assert "exception line" in messages


def test_info_logs_become_breadcrumbs_not_events_or_sentry_logs(capture):
    log.info("only an info line")
    log.error("then an error")
    sentry_sdk.flush()
    assert capture.items("log") == []
    event = capture.items("event")[0].payload.json
    crumbs = [c.get("message") for c in event["breadcrumbs"]["values"]]
    assert "only an info line" in crumbs
