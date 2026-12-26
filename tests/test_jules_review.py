import json
import os
import re
import tempfile
import unittest
from pathlib import Path
from typing import Any, Mapping
from unittest.mock import patch

from lawman.jules_review import (
    PullRequest,
    ReviewError,
    final_agent_message,
    find_jules_source,
    load_pull_request,
    review_comment,
    run,
    session_request,
    upsert_review_comment,
    wait_for_session,
)

ROOT = Path(__file__).resolve().parents[1]
WORKFLOW = ROOT / ".github" / "workflows" / "jules-review.yml"
DOCUMENTATION = ROOT / "docs" / "jules-reviews.md"
MODULE = ROOT / "lawman" / "jules_review.py"
SHA = "a" * 40


class FakeClient:
    def __init__(self, responses: list[Any]) -> None:
        self.responses = responses
        self.requests: list[tuple[str, str, Mapping[str, Any] | None]] = []

    def request(self, method: str, path: str, payload: Mapping[str, Any] | None = None) -> Any:
        self.requests.append((method, path, payload))
        if not self.responses:
            raise AssertionError(f"unexpected request: {method} {path}")
        response = self.responses.pop(0)
        if isinstance(response, Exception):
            raise response
        return response


def pull_request(*, head_repository: str = "fscottmiller/lawman", draft: bool = False) -> PullRequest:
    return PullRequest(
        repository="fscottmiller/lawman",
        number=16,
        head_ref="agent/advisory-jules-reviews",
        head_sha=SHA,
        head_repository=head_repository,
        base_ref="main",
        draft=draft,
    )


def pull_request_document(
    *, head_repository: str = "fscottmiller/lawman", draft: bool = False
) -> dict[str, Any]:
    return {
        "number": 16,
        "draft": draft,
        "head": {
            "ref": "agent/advisory-jules-reviews",
            "sha": SHA,
            "repo": {"full_name": head_repository},
        },
        "base": {"ref": "main"},
    }


def timed_activities(activities: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [
        {"createTime": f"2026-08-12T00:00:{index:02d}Z", **activity}
        for index, activity in enumerate(activities)
    ]


class JulesReviewContract(unittest.TestCase):
    def test_workflow_triggers_reviews_for_supported_pull_request_events(self) -> None:
        workflow = WORKFLOW.read_text(encoding="utf-8")

        self.assertIn("pull_request_target:\n    branches: [main]", workflow)
        self.assertIn("types: [opened, reopened, ready_for_review, synchronize]", workflow)
        self.assertIn("workflow_dispatch:", workflow)
        setup_python_refs = re.findall(r"^ +- uses: actions/setup-python@(\S+)", workflow, re.MULTILINE)
        self.assertEqual(len(setup_python_refs), 2)
        for ref in setup_python_refs:
            self.assertRegex(ref, r"^[0-9a-f]{40}$")
        self.assertEqual(workflow.count('python-version: "3.11"'), 2)
        self.assertTrue(pull_request().trusted)
        self.assertTrue(pull_request(draft=True).draft)

        with tempfile.TemporaryDirectory() as directory:
            event = Path(directory) / "event.json"
            output = Path(directory) / "output"
            event.write_text(
                json.dumps({"pull_request": pull_request_document(draft=True)}),
                encoding="utf-8",
            )
            environment = {
                "GITHUB_REPOSITORY": "fscottmiller/lawman",
                "GITHUB_OUTPUT": str(output),
            }
            with patch.dict(os.environ, environment, clear=True):
                self.assertEqual(run(["--event", str(event), "--guard-only"]), 0)
            self.assertEqual(output.read_text(encoding="utf-8"), "reviewable=false\n")

            output.unlink()
            event.write_text(json.dumps({"pull_request": pull_request_document()}), encoding="utf-8")
            with patch.dict(os.environ, environment, clear=True):
                self.assertEqual(run(["--event", str(event), "--guard-only"]), 0)
            self.assertEqual(output.read_text(encoding="utf-8"), "reviewable=true\n")

    def test_workflow_skips_forks_without_exposing_secrets(self) -> None:
        workflow = WORKFLOW.read_text(encoding="utf-8")
        guard_job, review_job = workflow.split("\n  review:\n")

        self.assertNotIn("JULES_API_KEY", guard_job)
        self.assertIn("reviewable: ${{ steps.guard.outputs.reviewable }}", guard_job)
        self.assertIn("if: needs.guard.outputs.reviewable == 'true'", review_job)
        self.assertIn("JULES_API_KEY: ${{ secrets.JULES_API_KEY }}", review_job)
        self.assertFalse(pull_request(head_repository="someone/fork").trusted)

        with tempfile.TemporaryDirectory() as directory:
            event = Path(directory) / "event.json"
            output = Path(directory) / "output"
            summary = Path(directory) / "summary"
            event.write_text(
                json.dumps({"pull_request": pull_request_document(head_repository="someone/fork")}),
                encoding="utf-8",
            )
            environment = {
                "GITHUB_REPOSITORY": "fscottmiller/lawman",
                "GITHUB_OUTPUT": str(output),
                "GITHUB_STEP_SUMMARY": str(summary),
            }
            with patch.dict(os.environ, environment, clear=True):
                self.assertEqual(run(["--event", str(event), "--guard-only"]), 0)
            self.assertEqual(output.read_text(encoding="utf-8"), "reviewable=false\n")
            self.assertEqual(
                summary.read_text(encoding="utf-8"),
                "## Jules review\n\nSkipped: pull request from a fork. No Jules credential was provided.\n",
            )

    def test_session_request_is_bound_to_head_branch_and_review_only(self) -> None:
        request = session_request("sources/github/fscottmiller/lawman", pull_request())

        self.assertEqual(
            request["sourceContext"]["githubRepoContext"]["startingBranch"],
            "agent/advisory-jules-reviews",
        )
        self.assertEqual(request["automationMode"], "AUTOMATION_MODE_UNSPECIFIED")
        prompt = request["prompt"]
        self.assertNotIn(pull_request().head_ref, prompt)
        self.assertIn("against base branch main.", prompt)
        self.assertIn(SHA, prompt)
        self.assertIn(f"git checkout --detach {SHA}", prompt)
        self.assertIn("verify `git rev-parse HEAD`", prompt)
        self.assertIn("Immediately before the final message, run only `git rev-parse HEAD`", prompt)
        self.assertIn("Do not modify files", prompt)
        self.assertIn("do not make a merge decision", prompt.replace("\n", " "))

    def test_jules_failures_are_bounded_and_advisory(self) -> None:
        completed = wait_for_session(
            FakeClient([{"name": "sessions/1"}, {"name": "sessions/1", "state": "COMPLETED"}]),
            {"name": "sessions/1"},
            timeout=1.0,
            poll_interval=0.0,
        )
        self.assertEqual(completed["state"], "COMPLETED")

        timeout_client = FakeClient([])
        ticks = iter([0.0, 1.0])
        with self.assertRaisesRegex(ReviewError, "timed out"):
            wait_for_session(
                timeout_client,
                {"name": "sessions/1", "state": "QUEUED"},
                timeout=1.0,
                poll_interval=0.0,
                clock=lambda: next(ticks),
                sleep=lambda _: None,
            )

        with self.assertRaisesRegex(ReviewError, "failed"):
            wait_for_session(
                FakeClient([]),
                {"name": "sessions/1", "state": "FAILED"},
                timeout=1.0,
                poll_interval=0.0,
            )

        sleeps: list[float] = []
        for ticks, poll_interval, expected_sleep, fetches in (
            ([0.0, 0.0, 20.0], 30.0, 20.0, 0),
            ([0.0, 0.0, 15.0, 21.0], 15.0, 15.0, 1),
        ):
            with self.subTest(poll_interval=poll_interval):
                sleeps.clear()
                client = FakeClient([{"name": "sessions/1", "state": "COMPLETED"}])
                clock = iter(ticks)
                with self.assertRaisesRegex(ReviewError, "timed out"):
                    wait_for_session(
                        client,
                        {"name": "sessions/1", "state": "QUEUED"},
                        timeout=20.0,
                        poll_interval=poll_interval,
                        clock=lambda: next(clock),
                        sleep=sleeps.append,
                    )
                self.assertEqual(sleeps, [expected_sleep])
                self.assertEqual(client.requests, [("GET", "/sessions/1", None)] * fetches)

        with self.assertRaisesRegex(ReviewError, "unknown state"):
            wait_for_session(
                FakeClient([]),
                {"name": "sessions/1", "state": "FUTURE_STATE"},
                timeout=1.0,
                poll_interval=0.0,
            )
        with self.assertRaisesRegex(ReviewError, "API unavailable"):
            wait_for_session(
                FakeClient([ReviewError("API unavailable")]),
                {"name": "sessions/1"},
                timeout=1.0,
                poll_interval=0.0,
            )
        with self.assertRaisesRegex(ReviewError, "malformed"):
            final_agent_message(FakeClient([{"activities": {}}]), {"name": "sessions/1"}, SHA)
        workflow = WORKFLOW.read_text(encoding="utf-8")
        self.assertIn("continue-on-error: true", workflow)
        self.assertIn("timeout-minutes: 22", workflow)

        repeated_token = FakeClient(
            [
                {"activities": [], "nextPageToken": "same"},
                {"activities": [], "nextPageToken": "same"},
            ]
        )
        with self.assertRaisesRegex(ReviewError, "repeated a page token"):
            final_agent_message(repeated_token, {"name": "sessions/1"}, SHA)

        with tempfile.TemporaryDirectory() as directory:
            event = Path(directory) / "event.json"
            summary = Path(directory) / "summary"
            event.write_text(json.dumps({"pull_request": pull_request_document()}), encoding="utf-8")
            environment = {
                "GITHUB_REPOSITORY": "fscottmiller/lawman",
                "GITHUB_TOKEN": "unused",
                "JULES_API_KEY": "unused",
                "GITHUB_STEP_SUMMARY": str(summary),
            }
            jules = FakeClient([ReviewError("API unavailable")])
            with patch.dict(os.environ, environment, clear=True), patch(
                "lawman.jules_review._jules_client", return_value=jules
            ):
                self.assertEqual(run(["--event", str(event)]), 1)
            self.assertEqual(
                summary.read_text(encoding="utf-8"),
                "## Jules review\n\nAdvisory review unavailable: API unavailable\n",
            )

    def test_completed_session_produces_sha_specific_review_comment(self) -> None:
        client = FakeClient(
            [
                {
                    "activities": list(
                        reversed(
                            timed_activities([
                                {"agentMessaged": {"agentMessage": "Earlier note"}},
                                {
                                    "artifacts": [
                                        {
                                            "bashOutput": {
                                                "command": "git rev-parse HEAD",
                                                "output": SHA + "\n",
                                            }
                                        }
                                    ]
                                },
                                {"agentMessaged": {"agentMessage": "One actionable finding"}},
                            ])
                        )
                    )
                    + [{"progressUpdated": {"title": "Done"}}]
                }
            ]
        )
        session = {"name": "sessions/1", "state": "COMPLETED", "url": "https://jules.google.com/task/1"}

        message = final_agent_message(client, session, SHA)
        body = review_comment(pull_request(), session, message)

        self.assertEqual(message, "One actionable finding")
        self.assertIn(f"<!-- lawman-jules-review:{SHA} -->", body)
        self.assertIn(f"Reviewed commit `{SHA}`", body)
        self.assertIn("https://jules.google.com/task/1", body)
        self.assertIn("This comment is not an approval, a request for changes, or a merge decision.", body)

    def test_completed_session_rejects_unverified_or_stale_head(self) -> None:
        session = {"name": "sessions/1", "state": "COMPLETED"}
        cases = (
            [],
            [
                {
                    "artifacts": [
                        {
                            "bashOutput": {
                                "command": "git rev-parse HEAD",
                                "output": "b" * 40,
                                "exitCode": 0,
                            }
                        }
                    ]
                }
            ],
            [
                {
                    "artifacts": [
                        {
                            "bashOutput": {
                                "command": "git rev-parse HEAD",
                                "output": SHA,
                                "exitCode": 1,
                            }
                        }
                    ]
                }
            ],
            [
                {
                    "artifacts": [
                        {
                            "bashOutput": {
                                "command": "git status",
                                "output": "clean",
                                "exitCode": 0,
                            }
                        }
                    ]
                }
            ],
            [
                {
                    "artifacts": [
                        {
                            "bashOutput": {
                                "command": "git rev-parse HEAD",
                                "output": SHA,
                                "exitCode": 0,
                            }
                        }
                    ]
                },
                {"agentMessaged": {"agentMessage": "Looks good"}},
                {
                    "artifacts": [
                        {
                            "bashOutput": {
                                "command": "git status",
                                "output": "clean",
                                "exitCode": 0,
                            }
                        }
                    ]
                },
            ],
        )
        for activities in cases + (
            [
                {"artifacts": [{"bashOutput": {"command": "git rev-parse HEAD", "output": SHA}}]},
                {"agentMessaged": {"agentMessage": "Verified review"}},
                {"agentMessaged": {"agentMessage": "Unverified follow-up"}},
            ],
        ):
            if not any("agentMessaged" in activity for activity in activities):
                activities = [*activities, {"agentMessaged": {"agentMessage": "Looks good"}}]
            client = FakeClient([{"activities": timed_activities(activities)}])
            with self.subTest(activities=activities), self.assertRaisesRegex(
                ReviewError, "did not verify final HEAD"
            ):
                final_agent_message(client, session, SHA)

    def test_same_sha_review_comment_is_updated(self) -> None:
        marker = f"<!-- lawman-jules-review:{SHA} -->"
        client = FakeClient(
            [[{"id": 42, "body": marker + " old", "user": {"login": "github-actions[bot]"}}], {"id": 42}]
        )

        operation = upsert_review_comment(client, pull_request(), marker + " new")

        self.assertEqual(operation, "updated")
        self.assertEqual(client.requests[-1][0], "PATCH")
        self.assertEqual(client.requests[-1][1], "/repos/fscottmiller/lawman/issues/comments/42")
        self.assertEqual(client.requests[-1][2], {"body": marker + " new"})

    def test_forged_review_comment_marker_is_ignored(self) -> None:
        marker = f"<!-- lawman-jules-review:{SHA} -->"
        client = FakeClient(
            [
                [{"id": 41, "body": marker + " forged", "user": {"login": "attacker"}}],
                {"id": 42},
            ]
        )

        operation = upsert_review_comment(client, pull_request(), marker + " new")

        self.assertEqual(operation, "created")
        self.assertEqual(client.requests[-1][0], "POST")
        self.assertEqual(client.requests[-1][1], "/repos/fscottmiller/lawman/issues/16/comments")

    def test_review_integration_has_no_merge_authority(self) -> None:
        workflow = WORKFLOW.read_text(encoding="utf-8")
        guard_job, review_job = workflow.split("\n  review:\n")
        for job, next_key, pull_requests in ((guard_job, "outputs", "read"), (review_job, "steps", "write")):
            permissions = job.split("\n    permissions:\n", 1)[1].split(f"\n    {next_key}:", 1)[0]
            self.assertEqual(
                permissions.rstrip().splitlines(),
                ["      contents: read", f"      pull-requests: {pull_requests}"],
            )

        with tempfile.TemporaryDirectory() as directory:
            event = Path(directory) / "event.json"
            event.write_text(json.dumps({"pull_request": pull_request_document()}), encoding="utf-8")
            environment = {
                "GITHUB_REPOSITORY": "fscottmiller/lawman",
                "GITHUB_TOKEN": "unused",
                "JULES_API_KEY": "unused",
            }
            marker = f"<!-- lawman-jules-review:{SHA} -->"
            existing_comment = {"id": 42, "body": marker, "user": {"login": "github-actions[bot]"}}
            source = {"name": "sources/1", "githubRepo": {"owner": "fscottmiller", "repo": "lawman"}}
            session = {"name": "sessions/1", "state": "COMPLETED", "url": "https://jules.google.com/task/1"}
            activities = timed_activities([
                {"artifacts": [{"bashOutput": {"command": "git rev-parse HEAD", "output": SHA}}]},
                {"agentMessaged": {"agentMessage": "Advisory finding"}},
            ])
            for comments, method, path in (
                ([], "POST", "/repos/fscottmiller/lawman/issues/16/comments"),
                ([existing_comment], "PATCH", "/repos/fscottmiller/lawman/issues/comments/42"),
            ):
                github = FakeClient([comments, {"id": 42}])
                jules = FakeClient([{"sources": [source]}, session, {"activities": activities}])
                with (
                    self.subTest(method=method),
                    patch.dict(os.environ, environment, clear=True),
                    patch("lawman.jules_review._github_client", return_value=github),
                    patch("lawman.jules_review._jules_client", return_value=jules),
                ):
                    self.assertEqual(run(["--event", str(event)]), 0)
                    self.assertEqual(
                        [(verb, endpoint) for verb, endpoint, _ in github.requests],
                        [
                            ("GET", "/repos/fscottmiller/lawman/issues/16/comments?per_page=100&page=1"),
                            (method, path),
                        ],
                    )

    def test_pull_request_content_is_not_shell_interpolated(self) -> None:
        workflow = WORKFLOW.read_text(encoding="utf-8")
        module = MODULE.read_text(encoding="utf-8")

        self.assertIn("pull_request_target:", workflow)
        self.assertNotIn("\n  pull_request:\n", workflow)
        trusted_ref = "ref: ${{ github.event.repository.default_branch }}"
        self.assertEqual(workflow.count(trusted_ref), 2)
        self.assertNotIn("github.event.pull_request.base.sha", workflow)
        self.assertEqual(workflow.count("persist-credentials: false"), 2)
        self.assertNotIn("github.event.pull_request.title", workflow)
        self.assertNotIn("github.event.pull_request.body", workflow)
        self.assertNotIn("document.get(\"title\")", module)
        self.assertNotIn("document.get(\"body\")", module)
        run_bodies: list[list[str]] = []
        run_indent = None
        for line in workflow.splitlines():
            stripped = line.lstrip()
            if not stripped:
                continue
            indent = len(line) - len(stripped)
            if run_indent is not None and indent > run_indent:
                run_bodies[-1].append(stripped)
                continue
            run_indent = None
            if stripped.startswith(("run:", "- run:")):
                run_indent = indent + (2 if stripped.startswith("- ") else 0)
                run_bodies.append([stripped])
        self.assertEqual(len(run_bodies), 2)
        for body in run_bodies:
            self.assertNotIn("${{", "\n".join(body))

    def test_workflow_rejects_alternate_base_branches(self) -> None:
        workflow = WORKFLOW.read_text(encoding="utf-8")
        trigger = workflow.split("  workflow_dispatch:", 1)[0]

        self.assertIn("pull_request_target:\n    branches: [main]", trigger)
        self.assertNotIn("branches: ['**']", trigger)

        with tempfile.TemporaryDirectory() as directory:
            event = Path(directory) / "event.json"
            event.write_text(json.dumps({"inputs": {"pull_request": "16"}}), encoding="utf-8")
            document = pull_request_document()
            document["base"]["ref"] = "release"
            for args in ([], ["--guard-only"]):
                with self.subTest(args=args):
                    output = Path(directory) / ("guard-output" if args else "review-output")
                    summary = Path(directory) / ("guard-summary" if args else "review-summary")
                    environment = {
                        "GITHUB_REPOSITORY": "fscottmiller/lawman",
                        "GITHUB_OUTPUT": str(output),
                        "GITHUB_STEP_SUMMARY": str(summary),
                    }
                    github = FakeClient([document])
                    with (
                        patch.dict(os.environ, environment, clear=True),
                        patch("lawman.jules_review._github_client", return_value=github),
                        patch("lawman.jules_review._jules_client") as jules,
                    ):
                        self.assertEqual(run(["--event", str(event), *args]), 0)
                    self.assertEqual(github.requests, [("GET", "/repos/fscottmiller/lawman/pulls/16", None)])
                    jules.assert_not_called()
                    self.assertEqual(output.read_text(encoding="utf-8"), "reviewable=false\n")
                    self.assertIn("Skipped: pull request does not target main.", summary.read_text(encoding="utf-8"))

    def test_load_pull_request_uses_embedded_target_event(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            event = Path(directory) / "event.json"
            event.write_text(json.dumps({"pull_request": pull_request_document()}), encoding="utf-8")
            client = FakeClient([])

            loaded = load_pull_request(event, "fscottmiller/lawman", client)

        self.assertEqual(loaded, pull_request())
        self.assertEqual(client.requests, [])

    def test_load_pull_request_resolves_manual_dispatch_input(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            event = Path(directory) / "event.json"
            event.write_text(json.dumps({"inputs": {"pull_request": "16"}}), encoding="utf-8")
            client = FakeClient([pull_request_document()])

            loaded = load_pull_request(event, "fscottmiller/lawman", client)

        self.assertEqual(loaded, pull_request())
        self.assertEqual(client.requests, [("GET", "/repos/fscottmiller/lawman/pulls/16", None)])

    def test_load_pull_request_rejects_unreadable_and_malformed_events(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            missing = Path(directory) / "missing.json"
            malformed = Path(directory) / "malformed.json"
            malformed.write_text("{", encoding="utf-8")
            invalid_input = Path(directory) / "invalid-input.json"
            invalid_input.write_text(json.dumps({"inputs": {"pull_request": "zero"}}), encoding="utf-8")

            for event in (missing, malformed):
                with self.subTest(event=event.name), self.assertRaisesRegex(ReviewError, "unreadable"):
                    load_pull_request(event, "fscottmiller/lawman", FakeClient([]))
            with self.assertRaisesRegex(ReviewError, "positive integer"):
                load_pull_request(invalid_input, "fscottmiller/lawman", FakeClient([]))

    def test_jules_source_discovery_skips_unknown_sources_and_paginates(self) -> None:
        client = FakeClient(
            [
                {"sources": [{"name": "sources/future/1", "futureRepo": {}}], "nextPageToken": "next page"},
                {
                    "sources": [
                        {
                            "name": "sources/github/lawman",
                            "githubRepo": {"owner": "FScottMiller", "repo": "Lawman"},
                        }
                    ]
                },
            ]
        )

        source = find_jules_source(client, "fscottmiller/lawman")

        self.assertEqual(source, "sources/github/lawman")
        self.assertEqual(client.requests[1][1], "/sources?pageSize=100&pageToken=next%20page")

        repeated = FakeClient(
            [
                {"sources": [], "nextPageToken": "same"},
                {"sources": [], "nextPageToken": "same"},
            ]
        )
        with self.assertRaisesRegex(ReviewError, "repeated a page token"):
            find_jules_source(repeated, "fscottmiller/lawman")

    def test_review_comment_discovery_paginates(self) -> None:
        marker = f"<!-- lawman-jules-review:{SHA} -->"
        first_page = [{"id": identifier, "body": "unrelated"} for identifier in range(100)]
        client = FakeClient(
            [
                first_page,
                [{"id": 142, "body": marker + " old", "user": {"login": "github-actions[bot]"}}],
                {"id": 142},
            ]
        )

        operation = upsert_review_comment(client, pull_request(), marker + " new")

        self.assertEqual(operation, "updated")
        self.assertIn("page=2", client.requests[1][1])
        self.assertEqual(client.requests[-1][1], "/repos/fscottmiller/lawman/issues/comments/142")

    def test_jules_review_documentation_matches_public_behavior(self) -> None:
        documentation = DOCUMENTATION.read_text(encoding="utf-8")

        for claim in (
            "install the Jules GitHub app",
            "`JULES_API_KEY`",
            "targeting `main`",
            "Pull requests from forks are skipped",
            "advisory",
            "run it manually",
            "current default-branch implementation",
            "GitHub Actions jobs never execute pull-request code",
            "Jules does execute shell commands against its pull-request checkout",
            "not a capability sandbox",
        ):
            self.assertIn(claim, documentation)


if __name__ == "__main__":
    unittest.main()
