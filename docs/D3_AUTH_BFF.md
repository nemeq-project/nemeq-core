# D3 — auth/BFF contract (UI MVP)

## Boundary
- UI never holds Kalam token or TLS client key. Only BFF calls Kalam.
- One BFF is bound to one Kalam URL per connection; no arbitrary URL from browser.
- Token is per Kalam, stored in BFF secret store; rotated/revoked independently.

## Transport
- HTTPS only; verify CA and hostname; no redirects to a different host; reject `http://`.
- Optional canary token for staged rollout, never returned in responses/logs.
- Timeouts; no retry on 401/403; retry only transient 5xx with backoff.

## Auth
- BFF -> Kalam: `Authorization: Bearer <token>`.
- Kalam -> core: actor from verified BFF identity (`X-Nemeq-Actor`), never from browser body.
- Missing/invalid token → 401; valid token but actor/scope denied → 403.
- Token of Kalam A presented to Kalam B → 401/403; no cross-Kalam reuse.

## UI/BFF session
- BFF login/session is opaque cookie (HttpOnly/Secure/SameSite), CSRF token for mutations.
- Actor is fixed at BFF session; UI cannot override.
- Logs redact Authorization, cookie, token, URL query secrets.

## Acceptance
- bad token, expired/revoked token, wrong CA/hostname, redirect to other host → reject.
- token A on Kalam B → reject; two Kalam isolation.
- no token in browser storage/URL/API response/log.
- actor spoof from browser ignored.
