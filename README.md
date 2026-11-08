# Solid heartbeat watch

A small external check for `https://jimmylife.tw/ops/heartbeat.json`. GitHub Actions
fetches it every five minutes, offset from the top of the hour, and sends a short
plain phone notification through ntfy.sh when its state changes. No third-party
heartbeat service, paid API, dependencies, or personal access token is required.
This repository must be **public**, with these four files on its default branch.
The repository is `jimmy-academia/solid-heartbeat-watch`, with `main` as its
default branch. Both workflows restrict execution to that repository and branch.

The heartbeat must contain exactly `v`, `at`, and `ok`: version 1, a UTC ISO 8601
timestamp, and a boolean `ok`. The watcher has only two states: `up` and `down`.
Fetch failure after retries, invalid JSON/schema, age over 20 minutes, or a
timestamp more than five minutes in the future means `down`. Exactly 20 minutes
old or five minutes ahead is still `up`. A fresh `ok: false` heartbeat stays
`up`: Solid's own monitor alerts on findings. A recovery notification mentions
`ok:false` if the recovered heartbeat reports findings. The writer refreshes
`at` on every completed run, including runs with findings; `ok` reflects findings.
This checks public ingress and recent monitor completion. It does not prove every
application works. The timestamp and one health bit are intentionally public.

## Set up

1. Publish these four files to a new public repository and enable Actions.
   Repository creation and publication are owner steps; they have not been performed.
2. Set one Actions repository secret with this command. It **prompts** for the
   value. Paste the existing private ntfy topic only into the hidden prompt:

   ```bash
   gh secret set NTFY_TOPIC --repo jimmy-academia/solid-heartbeat-watch
   ```

   Do not pass the value as a command argument, write it into a file, or print it.
   Use the same unguessable topic already subscribed to on the phone. Supported
   topic names contain 1–128 ASCII letters, digits, underscores, or hyphens.
3. Release the heartbeat writer and Caddy route on Solid using the JimmyLife
   P428 runbook. No GitHub secret, token, or topic goes into the heartbeat.
4. Start a manual run:

   ```bash
   gh workflow run watch.yml --repo jimmy-academia/solid-heartbeat-watch
   ```

   A first healthy check establishes state without sending a notification. A
   first down check sends an outage notification. Confirm a real scheduled run
   logs `Heartbeat: up` or `Heartbeat: down` rather than being skipped. From that
   GitHub runner, check for Cloudflare bot/WAF challenges (including HTML returned
   as 200); this endpoint must return the JSON without a challenge. Keep any
   exception limited to this public heartbeat route. To prove phone delivery and
   recovery, use the owner-approved missed-heartbeat drill in the runbook.

## Delivery and saved state

`watch.yml` needs only `contents: read`. It accepts scheduled/manual runs on the
default branch only. Checkout has no persisted Git credentials. Third-party
Actions are pinned to full commit SHAs; Python and curl come with the hosted
runner. Fetching uses a 10-second connection timeout, 20-second request timeout,
and two retries. A cache-busting query and no-cache request avoid reusing a
response. ntfy delivery has a 15-second timeout, does not follow redirects, and
never logs the secret URL or an exception that could contain it.

Before `NTFY_TOPIC` exists, the check emits an Actions notice and skips alerting
and state acknowledgement/cache save; this does not fail the job every five
minutes. Once configured, invalid secrets or rejected deliveries still fail
without acknowledging the transition, so the next run retries.

The cache holds only `up` or `down`, never the topic or heartbeat body. Runs are
serialized. Each run restores the newest default-branch cache with
prefix `heartbeat-v1-` and, when configured and successful, saves under a unique
run/attempt key. Repeated states are silent; `up -> down` alerts at high priority and `down -> up` at default
priority. The new state is acknowledged only after a successful ntfy response;
a failed push fails the job and retries the transition on the next run.

Cache eviction, deletion, or corruption resets the assumed previous state to
`up`. That can repeat a down alert or lose a recovery alert; it cannot suppress
an initial down alert. A push accepted by ntfy followed by a failed cache save
can also produce a duplicate. This is best-effort transition delivery, not an
exactly-once guarantee. Cache storage is bounded by GitHub's cache quota/eviction;
there are about 288 new cache entries each day, plus reruns, despite each entry
holding only one state word. No automatic pruning is added: deletion requires
`actions: write`, beyond this watcher's read-only permissions. GitHub quota and
eviction bound retained storage; the owner can review and remove old
`heartbeat-v1-` entries in the Actions cache UI, keeping the newest one.

Expected detection delay is roughly **10–30 minutes**, depending on the last
monitor run, the 20-minute age limit, and GitHub scheduling. This is not an SLA:
GitHub can delay/drop scheduled runs, and GitHub or ntfy outages can delay alerts.
Fetch failures alert on the next available run; `ok: false` alone does not alert.
Review failed Actions runs periodically; this watcher cannot report its own
scheduler being completely down.

## Keep schedules active

GitHub disables scheduled workflows in public repositories after 60 days without
repository activity. `keepalive.yml` makes one **empty commit** on the default
branch on the first day of each month, using only `GITHUB_TOKEN` and job-scoped
`contents: write`. It reuses the current tree, with no file edits and no extra
files. It updates the branch with `force: false`, so concurrent owner changes are
preserved; rerun a failed keepalive. Token-generated commits do not recursively
trigger workflows. No checkout, external Action, PAT, or `actions: write` is used.

Allow this workflow to write repository contents. A branch rule that forbids the
bot's commit will make keepalive fail; do not weaken protections silently. In
that case the owner must provide repository activity at least every 60 days.
If schedules are already disabled, re-enable both in the Actions UI and run them
manually. A monthly keepalive cannot revive itself after it has been disabled.

## Test locally, without network

```bash
python3 -B test_watch.py
```

This tests freshness boundaries, malformed data, initial/cache-lost state,
findings followed by a dead host, recovery with findings, notification retry,
unset-secret handling and the workflow cache-save gate, schedule/dispatch guards without an event repository, and
the keepalive API plan with stubbed responses. It does not fetch the site or send
a notification. `--check` is the live workflow entry point; do not use it for an
offline test.

## Pause and resume

In the repository Actions UI select **Watch Solid heartbeat → Disable workflow**.
Leave keepalive enabled if you want to resume later without the inactivity rule.
To stop all repository activity, disable **Keep scheduled checks active** too.
Re-enable the desired workflows and manually run the watcher to resume. Pausing
the watcher does not change Solid's monitor. Cache loss during a long pause has
the reset behavior described above. Never pause Solid's monitor for a drill
without Jimmy's explicit OK, and always restart its timer afterward.
