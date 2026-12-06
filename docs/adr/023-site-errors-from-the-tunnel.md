# ADR-023: Count prod's user-side errors at the Cloudflare Tunnel

**Status**: accepted.

## Context

`BackendHighErrorRate` reads `flask_http_request_total`, which counts only the responses Flask finished. What a visitor gets when the backend never answers is not in it (#192):

- **A hung request.** Gunicorn runs `gthread` workers (4 x 8 threads). The worker's main loop notifies the arbiter on every pass, so the 120 s `timeout` never kills a request thread that hangs; it only replaces a worker whose main loop stalls, crashes or runs out of memory. A thread waiting on a Postgres lock or a slow query waits as long as they take: every other wait the backend makes is bounded (the pool 5 s, a silent database peer 10 s or about 40 s, Redis 0.5 s, SMTP and webhooks 10 s, a hash slot 2 s).
- **ingress-nginx's own answers.** Nothing overrides its defaults: `proxy-read-timeout` 60 s and `proxy-next-upstream: error timeout` with 3 tries. nginx retries only idempotent methods, so a hung POST or PATCH gets a 504 after 60 s, while a hung GET, PUT or DELETE is tried again on another pod: a slow 2xx when that one answers, and when it hangs too, Cloudflare's 100 s cutoff ends the request first. A 502 from a pod that died mid-request and a 503 with no ready pod are nginx's too.
- **An unreachable ingress.** `cloudflared` can't hand the request on at all.

`TargetDown` and the pod alerts catch the backend gone entirely, but not a share of requests failing while the pods look healthy. The ingress-nginx controller exports metrics, but its project was retired upstream in March 2026, and turning them on means a manual Helm re-run on every cluster.

`cloudflared` (2026.10.7) already serves Prometheus metrics on its `metrics` port: `cloudflared_tunnel_total_requests` (every request, counted when it starts), `cloudflared_tunnel_response_by_code{status_code}` (every response from the origin; a code's series appears only after its first response) and `cloudflared_tunnel_request_errors` (every request it couldn't complete, including one the visitor cancelled). Every request to `fmicodes.com` passes through it ([ADR-017](017-prod-through-cloudflare-tunnel.md)).

## Decision

- **Prometheus scrapes `cloudflared`.** A `PodMonitor` in `monitoring` (`base/observability/monitors/cloudflared-podmonitor.yaml`, applied by Flux's `fmi-codes-monitors`) selects prod's `cloudflared` pods in `fmi-codes` every 30 s. A cluster that doesn't serve the tunnel has pods waiting for their Secret, with no address, so it gets no target and no `TargetDown`.
- **`SiteHighErrorRate`** (critical, after 5 minutes) fires when over 5% of prod's tunnel requests over 5 minutes are a 5xx from the origin or a request error, and those failures are at least 0.05 a second (about 15 in 5 minutes). The floor is there because the request errors also count visitors who closed the page and Cloudflare's 100 s cutoffs, which on a quiet night can be a large share of a trickle. The two failure counts share one `sum` joined with `or`: the 5xx series don't exist until the first 5xx, and `+` would drop the whole result whenever one side has no series. The rule names `fmi-codes`, so a `cloudflared` anywhere else never counts.
- **Prod only.** Staging has no tunnel; it keeps `BackendHighErrorRate` and its gap.
- **One incident, one message.** `SiteHighErrorRate` inhibits `BackendHighErrorRate` in the same namespace: a Flask outage shows up in both, and the critical one usually fires first. Alertmanager mutes an inhibited alert's 12-hour reminders and its Resolved too, so a `BackendHighErrorRate` that posted before `SiteHighErrorRate` fired (static files can hold the site's share under 5% while the API's is over) goes quiet while the site alert fires, and if it clears meanwhile it never posts its Resolved: the site alert's Resolved closes the incident. That rare dangling post costs less than two posts for every Flask outage. `CloudflareTunnelDown` inhibits `TargetDown` for the new `monitoring/cloudflared` job, since a tunnel down with crashing pods would otherwise post both.
- **The dashboard shows what pages.** **FMI Production** gets a **Site 5xx Share (at the tunnel)** panel with the same ratio, next to Flask's **5xx Share**.

Considered and turned down:

- **ingress-nginx's controller metrics.** They see the same answers, but the project is retired upstream and the metrics need a Helm re-run on every cluster. The tunnel stays in front if ingress-nginx is ever replaced.
- **A blackbox probe from inside the cluster.** One request every few seconds says whether the site answers, not what share of visitors fail. An outside check is [#282](https://github.com/fss-fmi/fmi-codes-website-2026/issues/282)'s job.
- **More backend-side signals.** Whatever the backend reports, it can't count a request it never finished.
- **Accepting the gap.** The registration rush is exactly when a lock pileup turns into 504s that Flask never sees.

## Consequences

- **Easier**: when a share of prod's visitor requests fails, on-call is paged within about 5 minutes, whatever the cause behind the tunnel: hung requests, a dead pod, nginx with no upstream, an unreachable ingress.
- **Limit**: staging is not covered. Its visitors come over the tailnet, past no tunnel.
- **Limit**: a hung GET that nginx retries onto a healthy pod reaches the visitor as a slow 2xx and counts as a success. The retry answers fast, so Flask's latency shows the stuck request only once it finishes on the first pod.
- **Limit**: the share is of every request through the tunnel, static files included, so a busy SPA dilutes an API-only failure.
- **Limit**: visitors who give up and Cloudflare's cutoffs count as failures. A slow but working site can come near the threshold; the floor keeps a quiet hour from firing on a handful.
- **Limit**: the rule and its tests rest on `cloudflared`'s metric names. A `cloudflared` bump that renames them leaves the rule silent; the runbook's scrape-targets check after an upgrade lists `cloudflared`'s series.
