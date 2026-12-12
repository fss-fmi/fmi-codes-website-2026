# Event day

The registration opening is the one moment the whole site is busy at once: the design target is
500 people registering and forming teams in the first minute
([#219](https://github.com/fss-fmi/fmi-codes-website-2026/issues/219), load test in
[Testing](../testing.md#load-test)). This page is the checklist for prod around it and for the
event itself: what to check in the days before, who watches what while it runs and what to do
when a number goes wrong. The thresholds and levers below were agreed in advance (#223), so
nobody has to invent them under pressure.

Commands run on the cluster machine from the repo root, on an up-to-date `main`. The Postgres
ones use `db`, the same wrapper as the load test, pointed at prod:

```bash
NS=fmi-codes
# Reads the current password from the Secret and sends it as stdin's first line, never in an
# argument (see Testing, "Run it on staging"). Arguments pass through: db -c '...'.
db() {
  { kubectl -n $NS get secret fmi-codes-db -o jsonpath='{.data.password}' | base64 -d; echo; [ -t 0 ] || cat; } |
    kubectl -n $NS exec -i postgres-0 -- sh -c 'IFS= read -r PGPASSWORD; export PGPASSWORD; exec psql -h 127.0.0.1 -U fmi_app -d fmi_hackathon_2026 -v ON_ERROR_STOP=1 "$@"' sh "$@"
}
```

## Days before

Anything here that restarts something is done now, not on the day.

- **Prod runs the sized release.** Prod is bootstrapped and promoted with a release carrying
  #220 and #221, #267's zero-downtime rollouts ([Rollouts](../deployment.md#rollouts)) and #223's
  mail counter: Flux delivers the dashboards to Grafana and the alerts to Prometheus on its own, but the
  **Emails** panel and `MailSendFailing` stay empty until prod's backend image exports
  `mail_sent_total`. The backend is 4 pods at a 1-CPU request and a 3-CPU limit:

  ```bash
  kubectl -n $NS get deploy backend -o jsonpath='{.spec.replicas} {.spec.template.spec.containers[?(@.name=="backend")].resources}{"\n"}'
  # 4 {"limits":{"cpu":"3","memory":"512Mi"},"requests":{"cpu":"1","memory":"256Mi"}}
  ```

- **CPU time per password hash on the prod machine.** The sizing assumes about 0.42 CPU s a
  hash (`infra/k8s/overlays/prod/backend-capacity-patch.yaml`,
  [ADR-016](../adr/016-shed-password-hashes.md)); staging measured 0.39 s at a 3-core limit in
  the load test (#222). On the prod machine:

  ```bash
  kubectl -n $NS exec deploy/backend -c backend -- python -c \
    'import time, bcrypt; t = time.process_time(); bcrypt.hashpw(b"x" * 12, bcrypt.gensalt(12)); print(time.process_time() - t)'
  ```

  Run it three times. If it is more than 20% above the 0.42 s the sizing assumes (over 0.50 s),
  the machine hashes slower than the sizing allows for: rerun the
  [load test](../testing.md#load-test) on that machine's staging before trusting it.

- **The load test passed on the prod machine.** Its staging, in the test window that
  [Run it on staging](../testing.md#run-it-on-staging) describes, then the revert.
- **Prod Postgres allows 250 connections.** `deploy-stateful.sh` applies it and restarts
  Postgres when it changed, which is why it happens days before
  ([Stateful tier](index.md#2--stateful-tier-postgres--redis-sentinel)):

  ```bash
  db -tAc 'SHOW max_connections'                  # 250
  ```

- **The prod ingress controller requests 500m CPU** (`deploy-ingress.sh`):

  ```bash
  kubectl -n ingress-nginx get deploy ingress-nginx-controller -o jsonpath='{.spec.template.spec.containers[0].resources.requests.cpu}{"\n"}'   # 500m
  ```

- **Prod outranks staging, and staging is capped**
  ([ADR-006](../adr/006-self-hosted-k3s-pull-based-gitops.md)). Flux gives the backend,
  frontend and `cloudflared` the `fmi-codes-prod` PriorityClass; Postgres, Redis and the
  ingress controller get it only from a re-run, which restarts them, so run both now:
  `ENV=prod bash infra/k8s/scripts/deploy-stateful.sh` (restarts `postgres-0` and rolls Redis)
  and `ENV=prod bash infra/k8s/scripts/deploy-ingress.sh` (rolls the controller). Then every
  prod pod runs at 1000000 and staging's quota is at its everyday values (the load test
  window's revert is merged):

  ```bash
  for ns in fmi-codes ingress-nginx; do kubectl -n $ns get pods -o custom-columns=NAME:.metadata.name,PRIORITY:.spec.priority; done   # every PRIORITY 1000000
  kubectl -n fmi-codes-staging get resourcequota staging-quota -o jsonpath='{.spec.hard}{"\n"}'
  # {"limits.cpu":"10","limits.memory":"6Gi","requests.cpu":"2","requests.memory":"3Gi"}
  ```

- **Mail works.** Set prod's `MAIL_PASSWORD` (a Gmail app password for the account the backend
  sends from) with `ENV=prod bash infra/k8s/scripts/rotate-secret.sh MAIL_PASSWORD`, which
  restarts the backend. Registration is still closed, so send a test verification email from a
  backend pod to an address you can read, with the pod's own mail settings:

  ```bash
  kubectl -n $NS exec deploy/backend -c backend -- python -c \
    'import sys, config; from app.services.email_service import send_verification_email; c = config.ProductionConfig; print(send_verification_email({k: getattr(c, k) for k in dir(c) if k.isupper()}, sys.argv[1], "https://fmicodes.com/"))' \
    you@example.com
  ```

  It prints `True` and the email arrives (check spam too). That process isn't a Gunicorn
  worker, so the **Emails** panel doesn't count it; the first real registration does.
  `REQUIRE_EMAIL_VERIFICATION` stays off for the rush ([Mail](#mail)).
  Staging sends from the same account unless its ConfigMap sets another `MAIL_USERNAME`, so
  keep staging's `MAIL_PASSWORD` empty (it is today), or every staging registration and load
  test spends prod's quota.

- **Grafana and the alerts reach the right people.** Everyone watching has a tailnet device and
  a Grafana login ([Access Grafana and staging](tailscale.md#access-grafana-and-staging)), and
  cluster alerts post to `#cluster-alerts-prod` ([Adding prod to a staging-only box](alerts.md#adding-prod-to-a-staging-only-box)
  when the prod cluster started as a staging box).

## Day before

- **The live backend is what was sized:** 4 pods ready (the command above), the probes give a
  busy pod time (readiness drops it after 12 misses at 10 s, liveness restarts it after 30, see
  [ADR-016](../adr/016-shed-password-hashes.md)) and each worker's pool holds 8:

  ```bash
  kubectl -n $NS get deploy backend -o jsonpath='{range .spec.template.spec.containers[?(@.name=="backend")]}{.readinessProbe.failureThreshold} {.livenessProbe.failureThreshold} {.readinessProbe.timeoutSeconds}{"\n"}{end}'   # 12 30 10
  kubectl -n $NS get configmap fmi-codes-backend-config -o jsonpath='{.data.DB_POOL_MAX}{"\n"}'   # 8
  kubectl -n $NS get pods -l app.kubernetes.io/name=fmi-codes-backend   # 4 Running, 1/1, RESTARTS 0
  ```

- **The opening is scheduled.** In Mission Control (**SITE** tab), **PARTICIPANT
  REGISTRATION** shows the schedule at the right time in your time zone, and
  `#event-feed-prod` has its post ([User Guide](../user-guide.md#site-tab)).
- **The live flags are as expected:**

  ```bash
  curl -s https://fmicodes.com/api/config
  # {"MATCHING_CONFIRMED":false,"MENTORS_STAY_TUNED":...,"PREFERENCES_OPEN":false,"RANKINGS_LIVE":false,"REGISTRATION_OPEN":false,"REQUIRE_EMAIL_VERIFICATION":false}
  ```

- **No release is pending.** Nothing waits to be promoted or migrated: promote now or after the
  event, never during the rush.

## Before the opening

- **The organiser logs in to Mission Control early**, the day before or the morning of. Since
  #220 the admin login is limited per account like any other (15 attempts a minute,
  [ADR-014](../adr/014-rate-limits-keyed-on-account-and-user.md)), so anyone who knows
  `ADMIN_EMAIL` can keep a fresh admin login refused for as long as they keep sending wrong
  passwords. A session that is already open lasts 3 days (`JWT_EXPIRY_DAYS`) and is not ended by
  that. A fresh login also hashes a password, so at the peak it can be shed like anyone's.
  Keep the tab open, and log in again before the 3 days run out if the event outlasts them.
- **Everyone is in place** with the role they hold ([During](#during)), 15 minutes before.
- **Nothing is merging.** A merge to `main` rolls out staging on the same node, image pull
  included. Staging's quota caps its CPU and prod's requests come first, but staging's
  bursts and the pull's disk and network still come out of the headroom prod has during the
  rush. Hold merges until the rush is over. A **Clear migration
  Jobs** PR, staging's or prod's, still merges by itself; it touches only `infra/`, so nothing
  is built or rolled out and Flux only prunes a finished migration Job. To hold even that, run
  `gh workflow disable "Clear migration Jobs"` before the rush and
  `gh workflow enable "Clear migration Jobs"` after.

## During

One person can hold several roles; every role has a name next to it before the day.

| Role            | Watches                                                                                                                                                                                                            | Acts                                                         |
| --------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------ | ------------------------------------------------------------ |
| Mission Control | Mission Control (logged in, **SITE** tab open), `#event-feed-prod`, the REGISTRATION tab's slots and queue                                                                                                         | Closes and reopens registration, nothing else                |
| Dashboard       | Grafana **FMI Codes → FMI Production**: request rate, latency, 5xx share, site 5xx share, 429s by route, register and login p95, hash sheds, backend CPU and throttling, pods ready and restarts, emails, node CPU | Calls a threshold out to the other two                       |
| Cluster         | `#cluster-alerts-prod` and a terminal on the cluster machine: the pods and Postgres connections (below)                                                                                                            | Runs the levers on the cluster ([When to act](#when-to-act)) |

The cluster machine needs two terminals, each with `NS` and `db` defined first (top of this
page), since the first command never returns:

```bash
kubectl -n $NS get pods -w                      # RESTARTS stays 0, every backend pod 1/1
```

```bash
while sleep 5; do
  db -tAc "SELECT now()::time(0), COUNT(*) FILTER (WHERE backend_type = 'client backend'), COUNT(*) FILTER (WHERE wait_event_type = 'Lock' AND wait_event = 'advisory') FROM pg_stat_activity"
done                                            # time | connections (all databases) | waiting on the registration lock
```

Postgres has no exporter, so connections are only in this loop. It counts every database,
since `max_connections` is a cap for the whole server. Expected at the peak: about 130 at most
(4 pods x 4 workers x 8, plus a few) and a handful waiting on the lock that serialises every
team change ([ADR-004](../adr/004-advisory-lock-registration-queue.md)).

What normal looks like in the opening minutes (the staging run, #222): register p95 under half
a second, no 5xx, no restarts. A short burst of 429s at the peak is expected: password hashes
past a pod's cap are shed with a 429 (**Password Hash Sheds**), and the SPA retries register
and login by itself after `Retry-After`. **429s by Route** counts both kinds; the sheds carry no
route, so the rate-limit share of register and login is their 429 rate minus the shed rate.

Reading the panels:

- **Register and Login p95** is interpolated from the latency buckets, which step from 2.5 s
  to 5 s, so a value between them is an estimate.
- **5xx Share** has a 2-minute line for the threshold below and the 5-minute one
  `BackendHighErrorRate` uses. Both count only answers Flask finished: a 504 from ingress-nginx
  for a request stuck past its 60 s (Gunicorn's timeout never ends a hung request thread) is in
  neither. **Site 5xx Share (at the tunnel)** next to it counts every request to
  `fmicodes.com`, those 504s included, plus requests that got no answer at all; its 5-minute
  line is what `SiteHighErrorRate` pages on. The site share climbing while Flask's stays flat
  points at requests stuck behind the backend ([Site errors](#site-errors)).
- **Backend Pods Ready** lags: readiness drops a pod only after 2 minutes of failed probes.
- **Node CPU Busy** has one line per machine, each its whole CPU with staging and monitoring
  included.

The rush is over when **Request Rate** has been back to its everyday level and **429s by
Route** near zero for 15 minutes. Then the ground rules below lift, but if the backend was
[scaled to 6](#scale-the-backend), resume Flux and wait for 4 pods first: every rollout or
restart after the rush waits for that.

## Ground rules

- **No `kubectl` fixes.** Flux applies git every 5 minutes and drops what `kubectl` changed
  ([Change a config value](index.md#change-a-config-value), #187). The one exception is the
  scale lever below, which suspends Flux first.
- **No rollouts during the rush.** No promote, no `apply-config.sh`, no `rotate-secret.sh`, no
  restart. Each one rolls the backend, and under load more draining pods hold their
  connections at once than the budget counts ([Rollouts](../deployment.md#rollouts)). That
  rules out every config change, rate limits included, until the rush is over. No
  `deploy-stateful.sh` either: when the stateful manifests changed it restarts Postgres or Redis.
- **Mission Control switches are always safe.** They take effect on the next request in every
  pod and need no deploy ([Feature flags during the event](../deployment.md#feature-flags-during-the-event)).
- **A git change takes about 10 minutes to reach prod:** the PR's CI (about 4 minutes), the
  merge, then Flux within 5 minutes, or at once with
  `flux reconcile kustomization fmi-codes -n flux-system --with-source`. A ConfigMap change
  then still needs a restart, so it waits for the rush to end.

## When to act

Agreed before the event (#223). Signals are on **FMI Production** unless they say otherwise.

| Signal                                               | Threshold                                                                                   | Lever                                                                                                                                                                          |
| ---------------------------------------------------- | ------------------------------------------------------------------------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------ |
| **Register and Login p95**                           | over 3 s for 5 minutes, with **Password Hash Sheds** steady and **Node CPU Busy** under 70% | [Scale the backend](#scale-the-backend) from 4 to 6 pods                                                                                                                       |
| **5xx Share** (2m line)                              | over 5% for 2 minutes                                                                       | [Read the logs](#read-the-logs). A bug or a database fault: [close registration](#close-registration)                                                                          |
| **Site 5xx Share (at the tunnel)** (2m line)         | over 5% for 2 minutes                                                                       | [Site errors](#site-errors)                                                                                                                                                    |
| **429s by Route** on register or login, beyond sheds | steady                                                                                      | Nothing live: the address limit can only change with a rollout. The SPA retries after `Retry-After`. Note it for the next event                                                |
| **Backend Pods Ready and Restarts**                  | 2 or more pods unready or restarting                                                        | [Close registration](#close-registration), fix, reopen                                                                                                                         |
| Postgres connections (the loop)                      | over 220                                                                                    | No rollout of any kind. If the lock waiters keep climbing, [close registration](#close-registration): it stops new accounts, but people already registered keep changing teams |

`SiteHighErrorRate` (critical: over 5% of the site's requests failing for 5 minutes, at least
0.05 a second), `BackendHighErrorRate` (5xx over 5% for 10 minutes, muted while the site alert
fires) and `BackendHighThrottleRate` (over 10% of requests answered 429 for 10 minutes) post
to `#cluster-alerts-prod` as well, but the thresholds above act sooner.

### Scale the backend

More pods add hashing CPU without restarting the ones serving. Only when the node has the CPU
for it: 6 pods can burst to 18 cores, so check **Node CPU Busy** first.

```bash
flux suspend kustomization fmi-codes -n flux-system
kubectl -n $NS scale deployment/backend --replicas=6
kubectl -n $NS rollout status deployment/backend --timeout=300s
```

6 pods' pools are 192 connections, 202 with the migrate step, backups and the operator,
inside 250. **No rollout while at 6:** a surge pod plus a draining one make 8 pods, 256
connections and 266 with the reserve, against 250. While Flux is suspended nothing deploys to prod, image
bumps included. Don't commit `replicas: 6` either: `test_capacity_budget.py` fails it for the
same reason.

When the rush is over, give the pods back to git, which still says 4 (a scale-down, not a
rollout):

```bash
flux resume kustomization fmi-codes -n flux-system   # Flux drops kubectl's replicas and scales back to 4
kubectl -n $NS get deploy backend -o jsonpath='{.status.replicas} {.status.readyReplicas}{"\n"}'   # 4 4 before anything else rolls
```

### Close registration

Mission Control → **SITE** → **PARTICIPANT REGISTRATION** → **CLOSE NOW**. Registration is
refused on the next request, open pages show it closed within 30 seconds, and
`#event-feed-prod` gets the post. Accounts and teams made so far stay, and registered
participants can still create, join and leave teams. Closing by hand does not cancel a pending
schedule, so if the panel still shows one (a closing time, say), click **CANCEL SCHEDULE**
too. Tell participants where you announce (Discord) that registration paused and when it
reopens. Once fixed, reopen with **OPEN NOW**, or **SCHEDULE** it for the time you announced.

If Mission Control can't be used (the admin can't log in, or its page won't load), close it in
the database. It takes effect within 10 seconds (the flags' cache) and posts nothing to the event
feed, so post it by hand:

```bash
db -c "UPDATE feature_flags SET enabled = FALSE, scheduled_value = NULL, scheduled_at = NULL, updated_at = NOW() WHERE name = 'registration_open'"
```

### Read the logs

```bash
kubectl -n $NS logs -l app.kubernetes.io/name=fmi-codes-backend -c backend --since=10m --prefix --tail=-1 |
  grep -E 'ERROR|Traceback' | tail -50
```

`connection pool exhausted` or `connection to server ... failed` point at Postgres (the loop
above); the same error on every request of one route points at a bug.

### Site errors

`SiteHighErrorRate` in `#cluster-alerts-prod`, or **Site 5xx Share (at the tunnel)** over 5%:
visitors are getting errors, which Flask's **5xx Share** may not show
([ADR-023](../adr/023-site-errors-from-the-tunnel.md)). Find out who answered them:

```bash
kubectl -n $NS get pods -l app.kubernetes.io/name=fmi-codes-backend   # ready, restarting?
kubectl -n ingress-nginx logs deploy/ingress-nginx-controller --since=10m |
  grep -E '" 50[234] ' | tail -20                                      # nginx's 502, 503, 504 and their routes
kubectl -n $NS logs -l app.kubernetes.io/name=cloudflared --since=10m --prefix --tail=-1 |
  grep -i error | tail -20
```

- **504s on POST routes** (register, team changes) with Flask's share flat: requests stuck
  past nginx's 60 s, most likely queued on the registration lock. The loop's lock waiters
  climbing confirms it: [close registration](#close-registration) to stop new accounts, then
  [read the logs](#read-the-logs) for a slow query.
- **502s or 503s**: backend pods died mid-request or none is ready. **Backend Pods Ready and
  Restarts** and [Read the logs](#read-the-logs) say why.
- **No 5xx in nginx's log, errors in cloudflared's**: requests that never got an answer.
  Errors reaching the origin mean ingress-nginx itself is down
  (`kubectl -n ingress-nginx get pods`). Only cancelled requests mean visitors gave up or hit
  Cloudflare's 100 s cutoff, usually on a slow site: check **Register and Login p95**.

A hung GET that nginx retried onto a healthy pod reaches the visitor as a slow success, so it
is in neither share ([Not covered](alerts.md#cluster-alerts)).

## After the matching is confirmed

Confirming the matching freezes teams: participants can't create, join, apply to, leave or
disband a team, captains can't remove members or accept applications, and nobody can re-rank
([ADR-019](../adr/019-freeze-teams-on-confirmed-matching.md)). Every team page says to contact
the organizers, so the changes below come to you, and you make them in Mission Control →
**TEAMS**. Nothing there needs a deploy, each change takes effect on the next request and
`#event-feed-prod` gets a post naming the team. Nothing moves a slot by itself any more: use
**REGISTRATION** for that.

- **A mentor drops out.** For each of their teams: pick the team, **REMOVE** the mentor under
  **MENTORS**, add a replacement from **Add a mentor…** (each shows how many teams they already
  have; going past 3 only warns) and **SAVE MENTORS**. The team sees the new list at once.
- **A captain goes home.** Pick the team, choose the **New captain** next to the captain's row,
  then **REMOVE** the captain. The new captain takes over in the same step; the team is not
  disbanded and keeps its slot, even below 3 members.
- **A member switches teams.** **REMOVE** them from the old team, then type their email under
  the new one and **ADD MEMBER** (up to 6). The old team keeps its slot.
- **A team never shows up.** **REGISTRATION** → **UNREGISTER**. Its mentors are released in the
  same step and the queue is not promoted. To give the slot to the first queued team, click
  **REGISTER** on it, then give it mentors in **TEAMS** (it has none, and its page says the
  organizers haven't assigned any yet).

Don't run **MATCHING** again to fix one team: a run clears the confirmation, reopens team changes
for everyone and replaces every hand edit until you confirm again. If you do re-run, check
**REGISTRATION** first: a team you took below 3 members still holds its slot and would get
mentors, so **UNREGISTER** it before the run, and a team you filled to 3 waits in **QUEUE**
even next to a free slot (nothing fills one while matching is confirmed), so **REGISTER** it.

## Mail

Every registration emails a verification link, and password resets and join requests send mail
too, all through one account: the council's Gmail, which allows about 500 recipients in any
24 hours, a rolling window rather than a calendar day (Google publishes no exact figure for
SMTP). That covers a real opening (18 teams of up to 6, about 90 coders at the last event),
but not abuse: the register limit allows 300 a minute from one address
([ADR-014](../adr/014-rate-limits-keyed-on-account-and-user.md)), so one script can spend the
quota in under two minutes. After that, verification links, password resets and join-request
mail fail for everyone for up to 24 hours.

Verification mail is queued in each worker (4 senders a worker, so up to 64 at once across 4
pods) and sent after the registration answers. Each send logs in to Gmail on its own, which at
the peak can draw Gmail's throttling. A send still queued when its pod stops is lost.

That is why `REQUIRE_EMAIL_VERIFICATION` stays off for the rush: with it on, a spent quota
would stop everyone from forming a team. With it off, a lost verification mail costs nothing
on the day, and the participant sends a new one from **PROFILE** later.

**How to tell.** Every send is counted in `mail_sent_total{kind, result}` (`kind` is
`verification`, `reset` or `join_request`; `result` is `sent`, `failed` or `skipped`, the last
when no SMTP credentials are set). The **Emails** panel shows them, and `MailSendFailing` posts
to `#cluster-alerts-prod` after 3 failed sends in 15 minutes. The log says why:

```bash
kubectl -n $NS logs -l app.kubernetes.io/name=fmi-codes-backend -c backend --since=1h --prefix --tail=-1 |
  grep 'Failed to send'
```

| The error contains                                            | Means                                                                                                                                                                               |
| ------------------------------------------------------------- | ----------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `5.4.5` (a daily sending limit or quota exceeded)             | The day's quota is spent                                                                                                                                                            |
| `421 4.7.0` or `454 4.7.0` (try again later, too many logins) | Gmail is throttling the account for now; sends recover by themselves                                                                                                                |
| `5.7.8` (username and password not accepted)                  | The app password was revoked or changed: set it again with `ENV=prod bash infra/k8s/scripts/rotate-secret.sh MAIL_PASSWORD`, after the rush and at 4 pods (it restarts the backend) |
| a timeout or connection error                                 | SMTP unreachable from the cluster                                                                                                                                                   |

**What to do when the quota is spent.**

- During the rush: nothing in the cluster. The site keeps working, and registration never waits
  for mail. Tell participants that verification and reset emails are delayed until the next
  day. A reset request still answers that the email was sent, so expect questions.
- Wait it out: the limit lifts within 24 hours, and participants resend their verification
  link from **PROFILE**.
- Or switch to a second Gmail account once the rush is over (below). Keep that account and its
  app password ready in the password manager before the day if you want this option.

**Switch to a second account.** After the rush, and with Flux resumed and the backend back at 4
pods if it was [scaled](#scale-the-backend): a suspended Kustomization never applies the
change, and a restart at 6 pods breaks the connection budget. First set `MAIL_USERNAME` in
`infra/k8s/base/app/backend.yaml` (it is not in the ConfigMap today, so the backend uses the
default in `backend/config.py`) and merge it. Staging inherits the base, which is harmless
while its `MAIL_PASSWORD` stays empty. The change alone restarts nothing, and a restart before
Flux applies it would pair the old username with the new password, so wait for it:

```bash
flux reconcile kustomization fmi-codes -n flux-system --with-source
kubectl -n $NS get configmap fmi-codes-backend-config -o jsonpath='{.data.MAIL_USERNAME}{"\n"}'   # the new account
```

Then set the new account's app password right away, which restarts the backend onto both. Until
it does, a pod that restarts for any other reason pairs the new username with the old password,
so keep the gap short:

```bash
ENV=prod bash infra/k8s/scripts/rotate-secret.sh MAIL_PASSWORD
```
