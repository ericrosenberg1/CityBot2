"""sentry-sdk 3 setup for CityBot2.

sentry-sdk 3 removed ``send_default_pii`` for ``data_collection``, and its
defaults send more than ``send_default_pii=False`` did: the signed-in user,
request bodies, cookies, more headers, query strings, and SQL parameters.
``DATA_COLLECTION`` holds each of those off. ``tests/test_sentry_data_collection.py``
sends real events through ``init_sentry`` and reads the envelopes.
"""

import logging
import os

DATA_COLLECTION = {
    "user_info": False,
    "http_bodies": [],
    "graphql": {"document": False, "variables": False},
    "gen_ai": {"inputs": False, "outputs": False},
    "mcp": {"inputs": False, "outputs": False},
    "database_query_data": False,
    "queues": False,
    "http_headers": {"request": {"mode": "off"}},
    "cookies": {"mode": "off"},
    "url_query_params": {"mode": "off"},
    # The SDK's denylist filters locals named like password, token, key and
    # session. A `request` local still serialises with its path and query
    # string, and Starlette's ASGI `scope` and `conn` locals carry the query
    # string, every header, and the cookies, so filter those and the other
    # names that hold user input too.
    "stack_frame_variables": {
        "mode": "denylist",
        "terms": ["request", "scope", "conn", "email", "cookie", "header", "body"],
    },
}


def init_sentry(dsn, **overrides):
    """Start the SDK. ``overrides`` replace init keywords (the tests pass a transport)."""
    import sentry_sdk
    from sentry_sdk.integrations.asyncio import AsyncioIntegration
    from sentry_sdk.integrations.logging import LoggingIntegration

    kwargs = {
        "dsn": dsn,
        "environment": os.getenv("APP_ENV", "production"),
        "integrations": [
            AsyncioIntegration(),
            # sentry-sdk 3 no longer enables this by itself. Without it,
            # logger.error and logger.exception make no events. `level` now
            # means Sentry Logs, which we leave off, and `breadcrumb_level`
            # is the old `level`.
            LoggingIntegration(
                level=None,
                breadcrumb_level=logging.INFO,
                event_level=logging.ERROR,
            ),
        ],
        "traces_sample_rate": float(os.getenv("SENTRY_TRACES_SAMPLE_RATE", "0.2")),
        # Continuous profiling replaced profiles_sample_rate in 3.x.
        "profile_session_sample_rate": float(
            os.getenv("SENTRY_PROFILES_SAMPLE_RATE", "0.2")
        ),
        "profile_lifecycle": "trace",
        "data_collection": DATA_COLLECTION,
        # Still valid in 3.x. http_bodies=[] already drops bodies, this keeps
        # the integrations from reading them at all.
        "max_request_body_size": "never",
        "release": os.getenv("SENTRY_RELEASE"),
    }
    kwargs.update(overrides)
    sentry_sdk.init(**kwargs)
