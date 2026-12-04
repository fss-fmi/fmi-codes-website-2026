# ADR-002: JWT in an httpOnly cookie with layered revocation

**Status**: accepted

## Context

The SPA and API are served from the same origin. The platform has three flat roles (participant, mentor, admin) and no need for third-party login. Stateless JWTs avoid a session table, but they cannot be withdrawn once issued, and storing them where JavaScript can read them exposes them to XSS.

## Decision

The API issues an HS256 JWT (3-day expiry) carrying `user_id`, `role` and a unique `jti`, and sets it as an httpOnly `token` cookie with `SameSite=Lax` (`Secure` in production). `Authorization: Bearer` is accepted as a fallback for tooling and tests. Role checks are decorators on every protected route.

Revocation has two layers:

1. **Per token**: logout and password change store the `jti` in Redis with a TTL equal to the token's remaining life.
2. **Per user**: password change and reset set `tokens_valid_from`; any token with an earlier `iat` is rejected. The value is cached in Redis for about 45 seconds. A password change or reset stores the new value in the cache once it has committed, and a request that finds no cached value reads Postgres and fills the cache only with `SET NX`, so a request that read the old value before the commit can't replace the new one (#340). Two password writes for the same user close together (a change and a reset, or two changes) can still leave the older value cached for up to 60 seconds: their cache writes land in Redis in their own order, not in commit order, so a pause or a slow Redis reply between one's commit and its write is enough. That edge is accepted.

When Redis is unavailable the per-token check fails open: a logged-out token is accepted while the outage lasts. The per-user check reads Postgres on every request instead and still holds. In a partial outage it can lag: when the password write can't reach Redis (it is down for that process only, or its breaker is open) but an older value is still cached, other processes keep accepting older sessions until that value expires, up to 60 seconds. The write logs a warning when that happens.

## Consequences

- **Easier**: no session storage; tokens are unreadable from JavaScript; a password reset evicts an attacker's existing sessions.
- **Harder**: logout (per-token) revocation depends on Redis; without it, logout only clears the cookie and a stolen token stays valid until expiry. Every protected request makes up to two Redis calls on a cache hit; a miss makes three (`EXISTS`, `GET`, `SET NX`) and one DB read.
- **Technical debt**: the role is taken on trust from the token payload, so `JWT_SECRET_KEY` must stay secret and strong (production refuses to boot with known weak values). Optional-auth endpoints (`/api/bug-report`, `GET /api/teams/registered`) must go through `get_optional_user()`, which applies every check `token_required` does and treats a missing or rejected token as anonymous.
