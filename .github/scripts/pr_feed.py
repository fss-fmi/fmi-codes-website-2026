"""Threaded PR feed for the #pr-updates Slack channel (issue #154).

Run by .github/workflows/slack-pr-feed.yaml on pull_request_target and
issue_comment events, and on workflow_run once a PR review relay run
(.github/workflows/pr-review-relay.yaml) completes. Reads the event from
GITHUB_EVENT_PATH and only calls the Slack and GitHub APIs; it never checks out
or runs PR code. Reviews are read from the API: the relay run only says which
PR to look at (issue #163).

One parent message per ready PR, edited in place as its state changes; every
later event is a one-line reply in its thread. The first reply lists the commits
the PR was posted with, and each later push lists its new ones (issue #171).
Draft PRs post nothing until they are ready. Flux image-bump PRs get a single
one-liner, edited in place, no thread. Only PRs from this repo's own branches
are posted: a fork's PR, its comments and its reviews post nothing.
"""

import json
import logging
import math
import os
import re
import sys
import time
from datetime import datetime

import slack_notify
from github_api import GitHub, can_push, pr_candidates
from slack_notify import REPLY_EVENT_TYPE, escape, link, pr_metadata, reply_metadata

logger = logging.getLogger("pr_feed")

FLUX_BRANCH = "flux-image-updates"
# kustomization.yaml lines Flux rewrites: newTag: <tag> # {"$imagepolicy": "flux-system:<policy>:tag"}
TAG_LINE_RE = re.compile(
    r'^([+-])\s*newTag:\s*(\S+)\s*#\s*\{"\$imagepolicy":\s*"[^:"]+:([^:"]+):tag"\}'
)
TITLE_PAIR_RE = re.compile(r"(\S+) -> (\S+)")
CREATES_PARENT = {"opened", "ready_for_review", "reopened"}
TRANSITIONS = {"ready_for_review", "converted_to_draft", "closed", "reopened"}
# Issue events after which a PR is open again.
OPENING_EVENTS = {"ready_for_review", "reopened"}
STATUS_EMOJI = {"open": "🟢", "draft": "📝", "merged": "🟣", "closed": "🔴"}
OPENING_KEY = "opening"
COMMITS_SHOWN = 5
# GET /pulls/{n}/commits returns at most this many, sorted by date.
MAX_PR_COMMITS = 250
SUBJECT_CHARS = 72
POLL_SECONDS = 5
# How long a push run waits for the run that posts the parent or marks it ready.
PARENT_POLLS = 12
# How long a push run waits for the commit list to catch up with the pushed head.
COMMIT_POLLS = 3
# Slack and GitHub clocks can disagree by this much.
CLOCK_SKEW_SECONDS = 60
# A relay scan posts no review older than this before its run, so the first
# scan of a PR whose reviews were never posted doesn't flood its thread.
REVIEW_WINDOW_SECONDS = 3600
# A relay scan waits for a missing parent only if the PR turned open this recently.
PARENT_WAIT_SECONDS = 300
# Pages of 100 read from the reviews and issue events lists. Every reply in an
# inline thread is a review of its own, and reviews come oldest first.
MAX_LIST_PAGES = 30


class CommitListLagError(Exception):
    """The pushed head is still the PR's head but missing from its commit list."""


def epoch(iso: str) -> float:
    return datetime.fromisoformat(iso.replace("Z", "+00:00")).timestamp()


def meta_payload(message: dict) -> dict:
    return (message.get("metadata") or {}).get("event_payload") or {}


def ancestors(sha: str, by_sha: dict[str, dict]) -> set[str]:
    """*sha* and its ancestors among the PR's own commits (the base branch's are absent)."""
    seen, stack = set(), [sha]
    while stack:
        current = stack.pop()
        if current in seen or current not in by_sha:
            continue
        seen.add(current)
        stack.extend(p["sha"] for p in by_sha[current].get("parents") or [])
    return seen


def from_this_repo(pr: dict, repo: str) -> bool:
    """Whether the PR's head branch lives in *repo*. A deleted fork has no head repo."""
    return (pr["head"].get("repo") or {}).get("full_name") == repo


def is_flux_bump(pr: dict, repo: str) -> bool:
    return pr["head"]["ref"] == FLUX_BRANCH and from_this_repo(pr, repo)


def pr_state(pr: dict) -> str:
    if pr.get("merged"):
        return "merged"
    if pr["state"] == "closed":
        return "closed"
    return "draft" if pr.get("draft") else "open"


def transition_text(event: dict, pr: dict) -> str:
    action = event["action"]
    actor = escape(event["sender"]["login"])
    if action == "closed":
        if pr.get("merged"):
            by = escape((pr.get("merged_by") or event["sender"])["login"])
            return f"🟣 merged into `{escape(pr['base']['ref'])}` by {by}"
        return f"🔴 closed without merging by {actor}"
    if action == "converted_to_draft":
        return f"📝 converted to draft by {actor}; updates paused until it's ready"
    if action == "reopened":
        paused = " as a draft; updates paused until it's ready" if pr.get("draft") else ""
        return f"🟢 reopened by {actor}{paused}"
    return f"🟢 ready for review again ({actor})"


def parent_text(pr: dict) -> str:
    status = STATUS_EMOJI[pr_state(pr)]
    return (
        f"{status} *{link(pr['html_url'], pr['title'])}* · #{pr['number']}"
        f" · {escape(pr['user']['login'])}"
        f" · `{escape(pr['base']['ref'])}` ← `{escape(pr['head']['ref'])}`"
    )


def subject(message: str) -> str:
    line = message.split("\n", 1)[0].strip()
    if len(line) > SUBJECT_CHARS:
        line = line[: SUBJECT_CHARS - 1].rstrip() + "…"
    return escape(line)


def changes_url(pr: dict, base: str, head: str) -> str:
    return f"{pr['html_url']}/files/{base}..{head}"


def commit_lines(pr: dict, commits: list[dict], changes: str) -> list[str]:
    """One line per commit, oldest first; past COMMITS_SHOWN a "+N more" link to *changes*."""
    lines = []
    for c in commits[:COMMITS_SHOWN]:
        url = f"{pr['html_url']}/commits/{c['sha']}"
        lines.append(f"• {link(url, c['sha'][:7])} {subject(c['commit']['message'])}")
    if len(commits) > COMMITS_SHOWN:
        lines.append(link(changes, f"+{len(commits) - COMMITS_SHOWN} more"))
    return lines


def push_text(pr: dict, pusher: str, commits: list[dict], base: str, head: str) -> str:
    """🔨 2 new commits by alice · view changes, then one line per commit, oldest first."""
    changes = changes_url(pr, base, head)
    noun = "commit" if len(commits) == 1 else "commits"
    header = f"🔨 {len(commits)} new {noun} by {escape(pusher)} · {link(changes, 'view changes')}"
    return "\n".join([header, *commit_lines(pr, commits, changes)])


def opening_text(pr: dict, commits: list[dict]) -> str:
    """🔨 3 commits in this PR · view changes, then one line per commit, oldest first."""
    changes = f"{pr['html_url']}/files"
    noun = "commit" if len(commits) == 1 else "commits"
    header = f"🔨 {len(commits)} {noun} in this PR · {link(changes, 'view changes')}"
    return "\n".join([header, *commit_lines(pr, commits, changes)])


def force_push_text(pr: dict, pusher: str, old: str, new: str) -> str:
    compare = f"{pr['base']['repo']['html_url']}/compare/{old}..{new}"
    return f"⚠️ force-pushed by {escape(pusher)} · {link(compare, f'{old[:7]} → {new[:7]}')}"


def draft_spans(pr: dict, events: list[dict]) -> list[tuple[float, float]]:
    """(start, end) of every stretch the PR spent as a draft, from its issue events.

    A PR opened as a draft has no convert_to_draft event: its first draft event is
    ready_for_review, and the draft ran from its creation. A draft still open has
    no end.
    """
    spans, start, seen = [], None, False
    drafts = [e for e in events if e.get("event") in ("convert_to_draft", "ready_for_review")]
    for e in sorted(drafts, key=lambda e: e["created_at"]):
        at = epoch(e["created_at"])
        if e["event"] == "convert_to_draft":
            start = at if start is None else start
        else:
            if start is None and not seen:
                start = epoch(pr["created_at"])
            if start is not None:
                spans.append((start, at))
            start = None
        seen = True
    if start is not None:
        spans.append((start, math.inf))
    return spans


def review_text(review: dict, floor: float, drafts=()) -> str | None:
    """The thread line for a REST review submitted at or after *floor*, or None.

    Reviews submitted inside one of the *drafts* spans are never posted. Says
    nothing about whether the reviewer may be posted; check that apart.
    """
    user, submitted = review.get("user"), review.get("submitted_at")
    if not user or not submitted or user.get("type") == "Bot":
        return None
    at = epoch(submitted)
    if at < floor or any(start <= at < end for start, end in drafts):
        return None
    # The REST API spells states in upper case, the webhook in lower case.
    state = (review.get("state") or "").lower()
    reviewer = escape(user["login"])
    if state == "approved":
        return f"✅ {link(review['html_url'], 'approved')} by {reviewer}"
    if state == "changes_requested":
        return f"🔁 {link(review['html_url'], 'changes requested')} by {reviewer}"
    if state == "commented" and (review.get("body") or "").strip():
        # Each reply in an inline thread is its own "commented" review with an empty
        # body; only reviews with a summary are worth a line, or replies flood the thread.
        return f"💬 {link(review['html_url'], 'review comments')} by {reviewer}"
    return None


def bumps_from_files(files: list[dict]) -> list[tuple[str, str, str]]:
    """(image, old, new) for every image tag the PR's diff changes."""
    old, new = {}, {}
    for f in files:
        for line in (f.get("patch") or "").splitlines():
            m = TAG_LINE_RE.match(line)
            if m:
                sign, tag, policy = m.groups()
                (old if sign == "-" else new)[policy] = tag
    bumps = []
    for policy in sorted(new):
        image = policy.removesuffix("-staging").removesuffix("-prod")
        bumps.append((image, old.get(policy, "?"), new[policy]))
    return bumps


def flux_text(pr: dict, bumps: list[tuple[str, str, str]], suffix: str = "") -> str:
    """⬆️ fmi-codes-backend, fmi-codes-frontend bumped A → B · #152[ · suffix]"""
    groups: dict[tuple[str, str], list[str]] = {}
    for image, old, new in bumps:
        groups.setdefault((old, new), []).append(image)
    if not groups:
        # Fall back to the commit-message title: deploy: bump A -> B C -> D
        for old, new in dict.fromkeys(TITLE_PAIR_RE.findall(pr["title"])):
            groups[(old, new)] = ["staging images"]
    if groups:
        parts = [
            f"{', '.join(images)} bumped `{escape(old)}` → `{escape(new)}`"
            for (old, new), images in groups.items()
        ]
        body = "; ".join(parts)
    else:
        body = escape(pr["title"])
    line = f"⬆️ {body} · {link(pr['html_url'], '#' + str(pr['number']))}"
    return f"{line} · {suffix}" if suffix else line


def flux_suffix(pr: dict) -> str:
    if pr.get("merged"):
        return "merged ✅"
    if pr["state"] == "closed":
        return "closed without merging"
    return ""


class Feed:
    def __init__(self, slack, channel: str, repo: str, github=None, sleep=time.sleep):
        self.slack = slack
        self.channel = channel
        self.repo = repo
        self.github = github
        self.sleep = sleep

    def oldest(self, pr: dict) -> float:
        # The parent never predates the PR.
        return epoch(pr["created_at"]) - CLOCK_SKEW_SECONDS

    def find(self, pr: dict):
        return self.slack.find_pr_message(self.channel, self.repo, pr["number"], self.oldest(pr))

    def _post_parent(self, pr: dict, text: str, kind: str, head: str | None = None) -> str:
        return self.slack.post_unique(
            self.channel,
            text,
            self._meta(pr, kind, head),
            self.oldest(pr),
            repo=self.repo,
            pr_number=pr["number"],
        )

    def _meta(self, pr: dict, kind: str, head: str | None = None) -> dict:
        return pr_metadata(self.repo, pr["number"], kind, state=pr_state(pr), head=head)

    def _reply(self, parent: dict, text: str, metadata=None) -> None:
        self.slack.post(self.channel, text, thread_ts=parent["ts"], metadata=metadata)

    def reply_once(self, pr: dict, parent: dict, text: str, key: str) -> None:
        """A thread reply keyed by what it reports; a re-run finds it and stays silent."""
        if self.slack.find_reply(
            self.channel,
            parent["ts"],
            REPLY_EVENT_TYPE,
            repo=self.repo,
            pr_number=pr["number"],
            key=key,
        ):
            return
        self.slack.post(
            self.channel,
            text,
            thread_ts=parent["ts"],
            metadata=reply_metadata(self.repo, pr["number"], key),
        )

    def _update_parent(self, pr: dict, parent: dict) -> None:
        # Keep the head the parent was posted at: this run is not ordered with
        # push runs, so writing the current head here could skip their commits.
        meta = self._meta(pr, "pr", meta_payload(parent).get("head"))
        self.slack.update(self.channel, parent["ts"], parent_text(pr), metadata=meta)

    def can_push(self, user: dict, pr: dict) -> bool:
        head_repo = (pr["head"].get("repo") or {}).get("full_name")
        return can_push(self.github, self.repo, user, head_repo)

    def handle(self, event_name: str, event: dict) -> None:
        if event_name == "pull_request_review":
            # Only an older merge ref's copy of the workflow still runs on reviews, and
            # without the slack environment. The relay's scan posts the review.
            return
        if event_name == "workflow_run":
            self._handle_relay(event["workflow_run"])
            return
        if event_name == "issue_comment":
            comment = event["comment"]
            # Cheap checks first: most comments are discarded before any API call.
            if (
                event["action"] != "created"
                or "pull_request" not in event["issue"]
                or comment["user"].get("type") == "Bot"
                or not self.github
            ):
                return
            pr = self.github(f"/repos/{self.repo}/pulls/{event['issue']['number']}")
        else:
            pr = event["pull_request"]
        if not from_this_repo(pr, self.repo):
            logger.info("#%s is from a fork; not posted", pr["number"])
            return
        if not self.can_push(pr["user"], pr):
            logger.info(
                "#%s is by %s, who can't push here; not posted", pr["number"], pr["user"]["login"]
            )
            return
        if is_flux_bump(pr, self.repo):
            self._handle_flux(event_name, event, pr)
        elif event_name == "pull_request_target" and event["action"] == "synchronize":
            self._handle_push(event, pr)
        elif event_name == "pull_request_target":
            self._handle_pr(event, pr)
        elif event_name == "issue_comment":
            self._handle_comment(event, pr)

    def _handle_pr(self, event: dict, pr: dict) -> None:
        action = event["action"]
        if action not in CREATES_PARENT | TRANSITIONS | {"edited"}:
            return
        parent = self.find(pr)
        new = pr_state(pr)
        if not parent:
            if action in CREATES_PARENT and new == "open":
                head = pr["head"].get("sha")
                ts = self._post_parent(pr, parent_text(pr), "pr", head)
                self._post_opening_commits(pr, ts, head)
            return
        old = meta_payload(parent).get("state")
        if action in CREATES_PARENT and old == new == "open":
            # A re-run or duplicate of the event that posted the parent: finish its list.
            self._post_opening_commits(pr, parent["ts"], meta_payload(parent).get("head"))
            return
        renamed = action == "edited" and {"title", "base"} & set(event.get("changes") or {})
        # Replies only on a real state change, so re-runs and duplicate events stay silent.
        if action in TRANSITIONS and old != new:
            metadata = None
            head = pr["head"].get("sha")
            if new == "open" and head:
                # The next push lists commits from here on, not those pushed while
                # the PR was a draft or closed.
                metadata = reply_metadata(self.repo, pr["number"], f"state:open:{head}", head)
            # Before the parent turns open: a waiting push run must find this head.
            self._reply(parent, transition_text(event, pr), metadata)
        if old != new or renamed:
            self._update_parent(pr, parent)

    def _post_opening_commits(self, pr: dict, parent_ts: str, head: str | None) -> None:
        """List the commits the PR had when its parent was posted, up to the head it recorded.

        The first push reply starts after that head, so the two never overlap.
        """
        if not head or not self.github:
            return
        if self.slack.find_reply(
            self.channel,
            parent_ts,
            REPLY_EVENT_TYPE,
            repo=self.repo,
            pr_number=pr["number"],
            key=OPENING_KEY,
        ):
            return
        commits = self._commits_with(pr, head)
        if commits is None:
            return
        by_sha = {c["sha"]: c for c in commits}
        if head in by_sha:
            shas = ancestors(head, by_sha)
            text = opening_text(pr, [c for c in commits if c["sha"] in shas])
        else:
            files = f"{pr['html_url']}/files"
            text = f"🔨 over {MAX_PR_COMMITS} commits in this PR · {link(files, 'view changes')}"
        self.slack.post(
            self.channel,
            text,
            thread_ts=parent_ts,
            metadata=reply_metadata(self.repo, pr["number"], OPENING_KEY),
        )

    def _handle_push(self, event: dict, pr: dict) -> None:
        """One reply per push listing its new commits, or saying it was a force push.

        Push runs for one PR queue in order (the workflow's concurrency group), but
        GitHub cancels all but the newest pending run. So each reply records the head
        it reached, and the next one lists every commit after it, covering any run
        that was cancelled.
        """
        if pr.get("draft") or pr["state"] != "open" or not self.github:
            return
        sender = event["sender"]
        if not self.can_push(sender, pr):
            logger.info("Push to #%s by %s, who can't push here", pr["number"], sender["login"])
            return
        parent = self._open_parent(pr)
        if not parent:
            return
        before, after = event["before"], event["after"]
        # Both ends, so a later push back to an earlier head is still reported.
        key = f"push:{before}..{after}"
        replies = self.slack.find_replies(
            self.channel, parent["ts"], REPLY_EVENT_TYPE, repo=self.repo, pr_number=pr["number"]
        )
        # One history read serves the duplicate check and the recorded heads.
        if any(meta_payload(r).get("key") == key for r in replies):
            return
        heads = [meta_payload(m).get("head") for m in (parent, *replies)]
        heads = [h for h in heads if h]
        # Parents posted before heads were recorded fall back to the event.
        last = heads[-1] if heads else before

        commits = self._commits_with(pr, after)
        if commits is None:
            return
        by_sha = {c["sha"]: c for c in commits}
        pusher = sender["login"]
        metadata = reply_metadata(self.repo, pr["number"], key, after)
        if after not in by_sha:
            text = (
                f"🔨 new commits by {escape(pusher)}"
                f" · {link(changes_url(pr, before, after), 'view changes')}"
                f" (over {MAX_PR_COMMITS} commits, not listed)"
            )
            self._reply(parent, text, metadata)
            return
        if last not in by_sha:
            self._reply(parent, force_push_text(pr, pusher, last, after), metadata)
            return
        # By ancestry, not list position: GitHub sorts PR commits by date, so a
        # cherry-pick or merged branch can sort before commits it comes after.
        new_shas = ancestors(after, by_sha) - ancestors(last, by_sha)
        new = [c for c in commits if c["sha"] in new_shas]
        if new:
            self._reply(parent, push_text(pr, pusher, new, last, after), metadata)

    def _open_parent(self, pr: dict):
        """The parent once it exists and is open, or None.

        The run that posts the parent or marks it ready is not in the push
        concurrency group, so a push right after "Ready for review" can start first.
        Going ahead without it would list commits pushed while the PR was a draft.
        """
        for attempt in range(PARENT_POLLS):
            parent = self.find(pr)
            payload = meta_payload(parent) if parent else {}
            if payload.get("kind") == "flux":
                return None
            if payload.get("state") == "open":
                return parent
            if (
                parent
                and pr_state(self.github(f"/repos/{self.repo}/pulls/{pr['number']}")) != "open"
            ):
                # The event says this push landed while the PR was open, so it left
                # "open" afterwards; nothing is pending that would record a head.
                return parent
            if attempt < PARENT_POLLS - 1:
                self.sleep(POLL_SECONDS)
        logger.info("#%s has no open parent; push not posted", pr["number"])
        return None

    def _commits_with(self, pr: dict, after: str):
        """The PR's commits, once they include *after*; None if the PR moved past it."""
        for attempt in range(COMMIT_POLLS):
            commits = self.pr_commits(pr)
            if any(c["sha"] == after for c in commits):
                return commits
            head = self.github(f"/repos/{self.repo}/pulls/{pr['number']}")["head"]["sha"]
            if head != after:
                logger.info(
                    "%s is no longer #%s's head; a later run covers it", after, pr["number"]
                )
                return None
            if len(commits) >= MAX_PR_COMMITS:
                return commits
            if attempt < COMMIT_POLLS - 1:
                self.sleep(POLL_SECONDS)
        raise CommitListLagError(
            f"{after} is #{pr['number']}'s head but not in its commit list yet"
        )

    def pr_commits(self, pr: dict) -> list[dict]:
        commits = []
        for page in range(1, MAX_PR_COMMITS // 100 + 2):
            batch = self.github(
                f"/repos/{self.repo}/pulls/{pr['number']}/commits", per_page=100, page=page
            )
            commits.extend(batch)
            if len(batch) < 100:
                break
        return commits

    def _handle_relay(self, run: dict) -> None:
        """A review relay run finished: post its PR's reviews that the thread lacks.

        The relay's workflow file comes from the PR's merge ref, so its run is only a
        pointer to the PR; every review is read from the API. Relay runs for one head
        branch queue in order and GitHub cancels all but the newest pending one, so
        each scan covers the reviews of the runs cancelled before it.
        """
        if run.get("event") != "pull_request_review" or not self.github:
            return
        created = epoch(run["created_at"])
        for pr in self._relay_prs(run, created - REVIEW_WINDOW_SECONDS):
            self._post_reviews(pr, created)

    def _relay_prs(self, run: dict, since: float) -> list[dict]:
        """The PRs the relay run can be for, re-read.

        Every PR at the run's head commit: one branch can be PR'd into two bases. A
        head branch name can also be reused, so the lookup can return closed PRs from
        long ago; without a PR at the head (pushed since the review), every PR still
        open or updated inside the window.
        """

        def live(p: dict) -> bool:
            return p["state"] == "open" or epoch(p["updated_at"]) >= since

        def reread(p: dict) -> dict:
            return self.github(f"/repos/{self.repo}/pulls/{p['number']}")

        candidates = pr_candidates(self.github, self.repo, run, "all")
        at_head = [p for p in candidates if (p.get("head") or {}).get("sha") == run["head_sha"]]
        if at_head:
            return [reread(p) for p in at_head]
        # Entries from the list API already carry state and updated_at; the run's don't.
        maybe = [p for p in candidates if "state" not in p or live(p)]
        return [pr for pr in map(reread, maybe) if live(pr)]

    def _post_reviews(self, pr: dict, run_created: float) -> None:
        if not from_this_repo(pr, self.repo):
            logger.info("#%s is from a fork; its reviews are not posted", pr["number"])
            return
        if not self.can_push(pr["user"], pr):
            logger.info("#%s is by %s, who can't push here", pr["number"], pr["user"]["login"])
            return
        if is_flux_bump(pr, self.repo) or pr.get("draft"):
            return
        events = self.pr_list(f"/repos/{self.repo}/issues/{pr['number']}/events")
        parent = self._wait_for_parent(pr, events, run_created)
        if not parent:
            return
        replies = self.slack.find_replies(
            self.channel, parent["ts"], REPLY_EVENT_TYPE, repo=self.repo, pr_number=pr["number"]
        )
        keys = {meta_payload(r).get("key") for r in replies}
        # Not the parent's ts: a parent waited for is posted after the review it waited for.
        floor = run_created - REVIEW_WINDOW_SECONDS
        # The PR isn't a draft now, so a span with no end means its events were cut off.
        spans = [s for s in draft_spans(pr, events) if s[1] != math.inf]
        trusted: dict[str, bool] = {}
        for review in self.pr_list(f"/repos/{self.repo}/pulls/{pr['number']}/reviews"):
            key = f"review:{review['id']}"
            text = review_text(review, floor, spans)
            if not text or key in keys:
                continue
            login = review["user"]["login"]
            if login not in trusted:
                trusted[login] = self.can_push(review["user"], pr)
            if trusted[login]:
                self._reply(parent, text, reply_metadata(self.repo, pr["number"], key))
                keys.add(key)

    def _wait_for_parent(self, pr: dict, events: list[dict], run_created: float):
        """The PR's parent, or None.

        A PR opened or made ready moments before the review may not have one yet: the
        run that posts it is outside the relay's concurrency group. Only then, wait.
        """
        opened = max(
            [epoch(pr["created_at"])]
            + [epoch(e["created_at"]) for e in events if e.get("event") in OPENING_EVENTS]
        )
        wait = pr["state"] == "open" and opened >= run_created - PARENT_WAIT_SECONDS
        for attempt in range(PARENT_POLLS):
            parent = self.find(pr)
            if parent or not wait:
                return parent
            if attempt < PARENT_POLLS - 1:
                self.sleep(POLL_SECONDS)
        logger.info("#%s has no parent; its reviews are not posted", pr["number"])
        return None

    def pr_list(self, path: str) -> list[dict]:
        """Every page of a list endpoint, in the order GitHub returns it."""
        items = []
        for page in range(1, MAX_LIST_PAGES + 1):
            batch = self.github(path, per_page=100, page=page)
            items.extend(batch)
            if len(batch) < 100:
                return items
        logger.warning("%s has over %d entries; the rest are not read", path, len(items))
        return items

    def _handle_comment(self, event: dict, pr: dict) -> None:
        comment = event["comment"]
        if pr.get("draft") or not self.can_push(comment["user"], pr):
            return
        parent = self.find(pr)
        if parent:
            text = (
                f"💬 {link(comment['html_url'], 'comment')} by {escape(comment['user']['login'])}"
            )
            self.reply_once(pr, parent, text, f"comment:{comment['id']}")

    def _handle_flux(self, event_name: str, event: dict, pr: dict) -> None:
        if event_name != "pull_request_target" or pr.get("draft"):
            return
        if event["action"] not in (
            "opened",
            "reopened",
            "ready_for_review",
            "closed",
            "synchronize",
        ):
            return
        parent = self.find(pr)
        if event["action"] in ("closed", "synchronize") and not parent:
            return
        head = pr["head"].get("sha")
        if event["action"] == "synchronize":
            # Flux pushed newer tags to the open bump PR: re-render them, which also
            # drops a "CI failed" that belonged to the old head. A re-delivery for
            # the head already shown must keep it.
            if meta_payload(parent).get("head") == event["after"]:
                return
            head = event["after"]
        elif parent:
            head = meta_payload(parent).get("head")
        text = flux_text(pr, self.bumps(pr), flux_suffix(pr))
        if parent:
            meta = self._meta(pr, "flux", head)
            self.slack.update(self.channel, parent["ts"], text, metadata=meta)
        else:
            self._post_parent(pr, text, "flux", head)

    def bumps(self, pr: dict) -> list[tuple[str, str, str]]:
        if not self.github:
            return []
        try:
            return bumps_from_files(self.github(f"/repos/{self.repo}/pulls/{pr['number']}/files"))
        except Exception as e:
            logger.warning("Could not read the bump PR's files, using its title: %s", e)
            return []


def main() -> int:
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
    token = os.environ.get("SLACK_BOT_TOKEN", "")
    channel = os.environ.get("SLACK_PR_CHANNEL_ID", "")
    if not token or not channel:
        logger.info("SLACK_BOT_TOKEN or SLACK_PR_CHANNEL_ID not set; skipping")
        return 0
    with open(os.environ["GITHUB_EVENT_PATH"], encoding="utf-8") as f:
        event = json.load(f)
    gh_token = os.environ.get("GITHUB_TOKEN", "")
    github = GitHub(gh_token).get if gh_token else None
    feed = Feed(slack_notify.Slack(token), channel, event["repository"]["full_name"], github)
    try:
        feed.handle(os.environ["GITHUB_EVENT_NAME"], event)
    except slack_notify.SlackError as e:
        logger.error("Slack call failed: %s", e)
        return 1
    except OSError as e:
        logger.error("GitHub call failed: %s", e)
        return 1
    except CommitListLagError as e:
        logger.error("%s; re-run this job to post its commits", e)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
