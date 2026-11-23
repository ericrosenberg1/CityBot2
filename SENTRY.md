# Sentry — CityBot2

Project: `rosenberg-digital/citybot2` · platform `python`

Initialised at the top of `main.py` before any other module imports, so
errors during import are captured. Uses `AsyncioIntegration` (async-aware)
and `LoggingIntegration` so `logger.error(...)` calls become Sentry events.

`pip install -r requirements.txt` will pull in `sentry-sdk>=2.18`.

**Telemetry is opt-in: set `SENTRY_DSN` or nothing is sent.** There is no
hardcoded DSN fallback, because this repo is public. When one was in place,
anyone who cloned CityBot2 and ran `main.py` reported their own crashes into
`rosenberg-digital/citybot2` tagged `environment=production`. Two third-party
EC2 repo-sweepers did that on 2026-11-23 and filed CITYBOT2-2. Keep the DSN in
the deployment environment, never in the tree.

Config via env: `SENTRY_DSN` (required to enable), `SENTRY_TRACES_SAMPLE_RATE`,
`SENTRY_PROFILES_SAMPLE_RATE`, `APP_ENV`, `SENTRY_RELEASE`.
