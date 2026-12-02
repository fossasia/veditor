# Logging & Redaction Policy

VEditor emits single-line JSON logs to `stderr` from [`app/log.py`](../app/log.py) (`LOG_LEVEL`, default `INFO`).

## Log Levels

- `DEBUG`: `/health`, `/static/*`, and `auth_succeeded` checks.
- `INFO`: Request start/finish, logins/token issuance, talk state/review/bounds/handoff events, job start/finish, email sent, webhook delivered.
- `WARNING`: `auth_failed`, `auth_denied`, `5xx` responses, media download failures, webhook retry/abandon, cleanup warnings.
- `ERROR`: Unhandled `request_failed`, `job_failed`, `storage_op_failed`, `email_failed`, rejected SMTP config.

## Correlation IDs

- **HTTP (`request_id`)**: `request_logging_middleware` ([`app/main.py`](../app/main.py)) accepts safe `X-Request-ID` headers (`[A-Za-z0-9._-]{1,64}`) or generates a 16-char hex ID, binds it via `log_context`, and returns `X-Request-ID`.
- **HTTP -> RQ (`rq_job_id`)**: `CorrelatedQueue` ([`app/queue.py`](../app/queue.py)) copies `request_id` into RQ `job.meta`; `_logged_job` ([`app/tasks.py`](../app/tasks.py)) restores it and binds `rq_job_id`, `job_kind`, `talk_id`/`event_id`/`user_id`, and `job_id`.

## Redaction Rules

- **Never log**: emails, names, phone/postal/payment data, raw tokens/cookies/JWTs/passwords/API keys, webhook secrets, signed/cloud URL paths or queries, or raw request/response bodies.
- **Always use**: opaque IDs (`user_id`, `client_id`, `event_id`, `talk_id`, `job_id`), `reason`/`error_type`/`status_code`/`errno`, and `redact_url()` (`scheme://host[:port]` only).
- **Defense in depth**: `RedactingJSONFormatter` runs `redact_text()` on strings and masks sensitive `extra` keys with `[REDACTED]`. Stored job failure logs (`{talk_id}/logs/job_{job_id}.log`) are also passed through `redact_text()`.

## Sample Production-Safe Logs

```json
{"ts":"2026-11-30T03:15:01.102Z","level":"INFO","logger":"app.main","message":"Request finished","request_id":"a1b2c3d4e5f60718","user_id":42,"event":"request_finished","method":"POST","route":"/talks/{talk_id}/cut","status_code":200,"duration_ms":34.12}
{"ts":"2026-11-30T03:15:01.110Z","level":"WARNING","logger":"app.auth","message":"Authentication failed","request_id":"9f8e7d6c5b4a3210","event":"auth_failed","auth_source":"jwt","reason":"invalid_or_expired_token","status_code":401}
{"ts":"2026-11-30T03:15:03.425Z","level":"INFO","logger":"app.tasks","message":"Job finished","request_id":"a1b2c3d4e5f60718","rq_job_id":"84d1a0b2","job_kind":"cut","talk_id":105,"job_id":88,"event":"job_finished","outcome":"ok","duration_ms":2220.4}
{"ts":"2026-11-30T03:15:04.012Z","level":"ERROR","logger":"app.storage","message":"Storage operation failed","request_id":"a1b2c3d4e5f60718","job_kind":"transcode","talk_id":105,"job_id":91,"event":"storage_op_failed","op":"put","stage":"final","error_type":"OSError","errno":28}
{"ts":"2026-11-30T03:15:05.331Z","level":"WARNING","logger":"app.tasks","message":"Webhook delivery to https://hooks.example.com returned HTTP 503 on attempt 1","request_id":"a1b2c3d4e5f60718","rq_job_id":"77c2e110","job_kind":"deliver_webhook","talk_id":105,"event":"webhook_attempt_failed","target":"https://hooks.example.com","attempt":1,"status_code":503,"duration_ms":112.6}
```
