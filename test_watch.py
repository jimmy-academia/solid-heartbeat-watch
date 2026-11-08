#!/usr/bin/env python3
"""Offline tests by default; --check evaluates a fetched heartbeat and notifies."""
import datetime as dt
import json
import os
from pathlib import Path
import runpy
import re
import subprocess
import sys
import tempfile
import textwrap
import unittest
from unittest.mock import patch
import urllib.request

MAX_AGE = 20 * 60


def classify(raw, now):
    try:
        if raw is None or len(raw) > 4096:
            return "down"
        data = json.loads(raw)
        if not isinstance(data, dict) or set(data) != {"v", "at", "ok"}:
            return "down"
        if type(data["v"]) is not int or data["v"] != 1 or type(data["ok"]) is not bool:
            return "down"
        if not isinstance(data["at"], str) or not re.fullmatch(
                r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d{1,6})?(?:Z|\+00:00)", data["at"]):
            return "down"
        at = dt.datetime.fromisoformat(data["at"].replace("Z", "+00:00"))
        age = (now - at).total_seconds()
        return "up" if -300 <= age <= MAX_AGE else "down"
    except (ValueError, TypeError, OverflowError, RecursionError):
        return "down"


def check(heartbeat, state, send, now):
    try:
        with heartbeat.open("rb") as handle:
            raw = handle.read(4097)
    except OSError:
        raw = None
    current = classify(raw, now)
    try:
        previous = state.read_text().strip()
    except (OSError, UnicodeError):
        previous = "up"
    if previous not in ("up", "down"):
        previous = "up"
    if current != previous:
        # A failed push leaves the old state, so the next run retries.
        send(current, current == "up" and json.loads(raw)["ok"] is False)
    state.parent.mkdir(parents=True, exist_ok=True)
    temporary = state.with_suffix(".tmp")
    temporary.write_text(current + "\n")
    temporary.replace(state)
    return current


def notify(current, findings=False):
    topic = os.environ.get("NTFY_TOPIC", "")
    if not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", topic):
        raise RuntimeError("NTFY_TOPIC is missing or invalid")
    down = current == "down"
    request = urllib.request.Request(
        "https://ntfy.sh/" + topic,
        data=("Solid heartbeat down: stale or unavailable." if down else
              "Solid heartbeat recovered." + (" Monitor reports findings (ok:false)." if findings else "")).encode(),
        headers={"Title": "Solid heartbeat: " + current, "Priority": "high" if down else "default",
                 "Content-Type": "text/plain; charset=utf-8"}, method="POST")
    # Do not follow redirects with the secret URL or print an exception containing it.
    class NoRedirect(urllib.request.HTTPRedirectHandler):
        def redirect_request(self, req, fp, code, msg, headers, newurl):
            return None
    try:
        with urllib.request.build_opener(NoRedirect()).open(request, timeout=15) as response:
            if not 200 <= response.status < 300:
                raise RuntimeError("ntfy delivery failed")
    except OSError:
        raise RuntimeError("ntfy delivery failed") from None


class WatchTests(unittest.TestCase):
    now = dt.datetime(2026, 11, 8, 12, tzinfo=dt.timezone.utc)

    def payload(self, seconds=0, **changes):
        return json.dumps({"v": 1, "at": (self.now - dt.timedelta(seconds=seconds)).isoformat(),
                           "ok": True, **changes}).encode()

    def test_age_boundary_and_future_clock(self):
        for age, expected in [(0, "up"), (1200, "up"), (1201, "down"), (-300, "up"), (-301, "down")]:
            with self.subTest(age=age):
                self.assertEqual(classify(self.payload(age), self.now), expected)
        self.assertEqual(classify(self.payload(at="2026-11-08T12:00:00Z"), self.now), "up")

    def test_fetch_failure_and_invalid_payloads_fail_closed(self):
        for raw in [None, b"", b"not json", b"null", b"[]", b"{}", b"x" * 4097, b"[" * 1500 + b"]" * 1500,
                    self.payload(ok=1), self.payload(v=True), self.payload(v=2),
                    self.payload(at="tomorrow"), self.payload(at="2026-11-08T12:00:00"),
                    self.payload(at="2026-13-08T12:00:00Z"), self.payload(extra="private")]:
            with self.subTest(raw=raw):
                self.assertEqual(classify(raw, self.now), "down")

    def test_state_changes_initial_outage_and_recovery(self):
        with tempfile.TemporaryDirectory() as directory:
            heartbeat, state = Path(directory) / "heartbeat.json", Path(directory) / "state"
            sent = []
            def send(current, findings):
                sent.append((current, findings))
            heartbeat.write_bytes(self.payload())
            self.assertEqual(check(heartbeat, state, send, self.now), "up")
            self.assertEqual(sent, [])
            heartbeat.unlink()
            for _ in range(2):
                self.assertEqual(check(heartbeat, state, send, self.now), "down")
            heartbeat.write_bytes(self.payload())
            for _ in range(2):
                check(heartbeat, state, send, self.now)
            self.assertEqual(sent, [("down", False), ("up", False)])
            state.unlink()
            heartbeat.unlink()
            check(heartbeat, state, send, self.now)
            self.assertEqual(sent, [("down", False), ("up", False), ("down", False)])
            for corrupt in (b"corrupt", b"\xff"):
                state.write_bytes(corrupt)
                before = len(sent)
                check(heartbeat, state, send, self.now)
                self.assertEqual(sent[before:], [("down", False)])

    def test_failed_push_keeps_state_for_retry(self):
        with tempfile.TemporaryDirectory() as directory:
            heartbeat, state = Path(directory) / "missing", Path(directory) / "state"
            state.write_text("up\n")
            def fail(*_):
                raise RuntimeError("delivery failed")
            with self.assertRaises(RuntimeError):
                check(heartbeat, state, fail, self.now)
            self.assertEqual(state.read_text(), "up\n")
            sent = []
            def send(current, findings):
                sent.append((current, findings))
            check(heartbeat, state, send, self.now)
            self.assertEqual(sent, [("down", False)])

    def test_findings_do_not_hide_outage_or_flap_and_recovery_mentions_them(self):
        with tempfile.TemporaryDirectory() as directory:
            heartbeat, state = Path(directory) / "heartbeat.json", Path(directory) / "state"
            sent = []
            def send(current, findings):
                sent.append((current, findings))
            for ok in (True, False, True, False):
                heartbeat.write_bytes(self.payload(ok=ok))
                self.assertEqual(check(heartbeat, state, send, self.now), "up")
            self.assertEqual(sent, [])
            heartbeat.unlink()
            check(heartbeat, state, send, self.now)
            heartbeat.write_bytes(self.payload(ok=False))
            check(heartbeat, state, send, self.now)
            check(heartbeat, state, send, self.now)
            self.assertEqual(sent, [("down", False), ("up", True)])
            with patch.dict(os.environ, {"NTFY_TOPIC": "offline-test"}), \
                    patch.object(urllib.request, "build_opener") as opener:
                opener.return_value.open.return_value.__enter__.return_value.status = 200
                notify(*sent[-1])
                request = opener.return_value.open.call_args.args[0]
                self.assertIn(b"ok:false", request.data)
                self.assertIn(b"recovered", request.data)

    def test_missing_secret_notices_without_fetch_notification_or_state_write(self):
        with patch.dict(os.environ, {"NTFY_TOPIC": ""}), \
                patch.object(sys, "argv", [__file__, "--check"]), \
                patch.object(urllib.request, "build_opener") as opener, \
                patch.object(Path, "open") as opened, patch.object(Path, "write_text") as written, \
                patch("builtins.print") as printed:
            runpy.run_path(__file__, run_name="__main__")
            opener.assert_not_called()
            opened.assert_not_called()
            written.assert_not_called()
            self.assertIn("::notice::", printed.call_args.args[0])

    def test_workflow_secret_gate_saves_only_after_configured_success(self):
        workflow = (Path(__file__).parent / ".github/workflows/watch.yml").read_text()
        notify_step = workflow.split("        id: notify\n", 1)[1].split("      - name: Save acknowledged state", 1)[0]
        source = textwrap.dedent(notify_step.split("        run: |\n", 1)[1])
        self.assertIn("if: steps.notify.outputs.configured == 'true'", workflow)
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory) / "output"
            for configured, status in [(False, 0), (True, 0), (True, 1)]:
                output.write_text("")
                # Stub only the CLI; exercise the real workflow shell and output gate.
                result = subprocess.run(["bash", "-c", f"python3() {{ return {status}; }}\n" + source],
                                        env={**os.environ, "NTFY_TOPIC": "offline-test" if configured else "",
                                             "GITHUB_OUTPUT": str(output)}, capture_output=True, text=True)
                self.assertEqual(result.returncode, status)
                self.assertEqual(output.read_text(), "configured=true\n" if configured and status == 0 else "")

    def test_workflow_guards_for_schedule_and_dispatch_without_event_repository(self):
        for name in ("watch", "keepalive"):
            workflow = (Path(__file__).parent / f".github/workflows/{name}.yml").read_text()
            condition = re.search(r"^    if: (.+)$", workflow, re.M).group(1)
            self.assertNotIn("github.event.repository", workflow)
            for event in ({"schedule": "3-58/5 * * * *"}, {"inputs": {}}):
                self.assertNotIn("repository", event)
                for repository, ref, expected in [
                        ("jimmy-academia/solid-heartbeat-watch", "refs/heads/main", True),
                        ("jimmy-academia/solid-heartbeat-watch", "refs/heads/other", False),
                        ("other/fork", "refs/heads/main", False)]:
                    expression = condition.replace("github.repository", repr(repository)).replace(
                        "github.ref", repr(ref)).replace("&&", "and")
                    self.assertEqual(eval(expression, {"__builtins__": {}}), expected)
            if name == "keepalive":
                self.assertIn("GH_DEFAULT_BRANCH: ${{ github.ref_name }}", workflow)

    def test_keepalive_preserves_tree_and_never_force_updates(self):
        workflow = (Path(__file__).parent / ".github/workflows/keepalive.yml").read_text()
        source = workflow.split("python3 -B - <<'PY'\n", 1)[1].rsplit("          PY", 1)[0]
        calls = []
        replies = [{"object": {"sha": "parent"}}, {"tree": {"sha": "unchanged-tree"}},
                   {"sha": "new-commit"}, {}]
        def respond(request, timeout):
            calls.append((request.method, request.full_url,
                          None if request.data is None else json.loads(request.data)))
            class Response:
                def __enter__(self):
                    return self
                def __exit__(self, *args):
                    pass
                def read(self):
                    return json.dumps(replies.pop(0)).encode()
            return Response()
        with patch.dict(os.environ, {"GH_TOKEN": "offline-test", "GH_REPOSITORY": "owner/watch",
                                     "GH_DEFAULT_BRANCH": "main"}), \
                patch.object(urllib.request, "urlopen", side_effect=respond), patch("builtins.print"):
            exec(compile(textwrap.dedent(source), "keepalive", "exec"), {})
        self.assertEqual([call[0] for call in calls], ["GET", "GET", "POST", "PATCH"])
        self.assertEqual(calls[2][2], {"message": "Keep scheduled heartbeat checks active",
                                     "tree": "unchanged-tree", "parents": ["parent"]})
        self.assertEqual(calls[3][2], {"sha": "new-commit", "force": False})
        self.assertTrue(calls[3][1].endswith("/git/refs/heads/main"))


if __name__ == "__main__":
    if sys.argv[1:] == ["--check"]:
        try:
            if not os.environ.get("NTFY_TOPIC"):
                print("::notice::NTFY_TOPIC is not configured; alerting skipped and state not acknowledged.")
            else:
                print("Heartbeat: " + check(Path(".watch/heartbeat.json"), Path(".watch/state"),
                                            notify, dt.datetime.now(dt.timezone.utc)))
        except Exception:
            # No traceback: HTTP exceptions can include the secret topic in their URL.
            sys.exit("Heartbeat check or notification failed; state was not acknowledged. See setup and retry.")
    else:
        unittest.main()
