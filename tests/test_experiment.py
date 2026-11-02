"""Tests for the pure parts of experiments/failure_test.py (the failure experiment).

The experiment itself needs the live system, so it is not run here. These tests protect
the numbers it reports and the promises it makes (no alert-email flood, a verdict that
cannot say PASS when something is lost).
"""

import base64
import csv
import importlib.util
import json
import os
import sys
import threading
import unittest
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src" / "processor"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from scoring import score_request  # noqa: E402
import helpers  # noqa: E402

spec = importlib.util.spec_from_file_location("failure_test", ROOT / "experiments" / "failure_test.py")
ft = importlib.util.module_from_spec(spec)
spec.loader.exec_module(ft)


class PayloadTests(unittest.TestCase):
    def test_outage_batch_has_exactly_the_planned_life_threatening_requests(self):
        levels = []
        for i in range(30):
            payload, expected = ft.build_payload(i, "run", "outage")
            levels.append(score_request(payload["needType"], payload["peopleCount"],
                                        payload["vulnerable"], payload["description"])["level"])
            self.assertEqual(expected == "CRITICAL", levels[-1] == "CRITICAL")
        self.assertEqual(levels.count("CRITICAL"), 3)

    def test_nothing_else_triggers_an_alert_email(self):
        # responders are emailed for HIGH and CRITICAL only, so test traffic must stay below that
        for kind, count in (("baseline", 40), ("outage", 40)):
            for i in range(count):
                payload, expected = ft.build_payload(i, "run", kind)
                level = score_request(payload["needType"], payload["peopleCount"],
                                      payload["vulnerable"], payload["description"])["level"]
                if expected != "CRITICAL":
                    self.assertIn(level, ("MEDIUM", "LOW"), f"{kind} #{i}")

    def test_payloads_are_valid_for_the_api_and_labelled_as_tests(self):
        for kind in ("baseline", "outage"):
            for i in range(12):
                payload, _ = ft.build_payload(i, "20260101-000000-r1", kind)
                self.assertIn("[TEST 20260101-000000-r1", payload["description"])
                self.assertLessEqual(len(payload["description"]), 500)
                self.assertTrue(-90 <= payload["lat"] <= 90 and -180 <= payload["lon"] <= 180)
                self.assertTrue(1 <= payload["peopleCount"] <= 1000)
                self.assertIn(payload["needType"], {"medical", "rescue", "water", "food", "shelter", "other"})


class IntegrityTests(unittest.TestCase):
    def setUp(self):
        self.payload, self.expected = ft.build_payload(0, "run", "outage")
        self.sent = {"payload": self.payload, "expected_level": self.expected}
        self.item = dict(self.payload, priorityLevel="CRITICAL")

    def test_identical_record_has_no_problems(self):
        self.assertEqual(ft.check_integrity(self.sent, self.item), [])

    def test_changed_text_is_noticed(self):
        self.item["description"] += " (edited)"
        self.assertEqual(ft.check_integrity(self.sent, self.item), ["description"])

    def test_wrong_priority_for_a_life_threatening_request_is_noticed(self):
        self.item["priorityLevel"] = "LOW"
        self.assertEqual(ft.check_integrity(self.sent, self.item), ["priorityLevel"])

    def test_moved_location_and_missing_fields_are_noticed(self):
        self.item["lat"] = self.payload["lat"] + 0.01
        del self.item["lon"]
        self.assertEqual(sorted(ft.check_integrity(self.sent, self.item)), ["lat", "lon"])


class NumbersTests(unittest.TestCase):
    def test_percentile(self):
        self.assertIsNone(ft.percentile([], 95))
        self.assertEqual(ft.percentile([5], 95), 5)
        self.assertEqual(ft.percentile([1, 2, 3, 4], 50), 2.5)
        self.assertAlmostEqual(ft.percentile(list(range(1, 101)), 95), 95.05)

    def test_seconds_between_server_timestamps(self):
        self.assertEqual(ft.seconds_between("2026-10-10T10:00:00+00:00", "2026-10-10T10:01:30+00:00"), 90)
        self.assertIsNone(ft.seconds_between("nonsense", "2026-10-10T10:01:30+00:00"))

    def test_minus_and_rounded_pass_missing_values_through(self):
        self.assertIsNone(ft.minus(None, 1))
        self.assertIsNone(ft.rounded(None))
        self.assertEqual(ft.minus(5.5, 2), 3.5)


RECORDED = ROOT / "experiments" / "recorded"


def recorded_run(name):
    """A real run on the live AWS stack (11 Oct 2026): its timeline and the summary the script printed then."""
    rows = list(csv.DictReader(open(RECORDED / f"failure_{name}.csv", encoding="utf-8")))
    summary = json.load(open(RECORDED / f"failure_{name}.json", encoding="utf-8"))
    # the old script marked "all saved" on the first row where the dead-letter counter read 0
    first_clean = next(float(r["t_s"]) for r in rows
                       if r["phase"] == "recovering" and r["dead_letter"] == "0" and r["saved"] == r["accepted"])
    fix_t = first_clean - summary["seconds"]["fix_to_all_saved"]
    return rows, summary, fix_t


class RecoveryTimesOnRealRunsTests(unittest.TestCase):
    """The three real runs. They showed that the dead-letter counter lags behind reality, so the
    recovery time must come from the saved count. These numbers are what the presentation quotes."""

    def check(self, name, first_saved_bracket, all_saved, within_30, counter_zero):
        rows, summary, fix_t = recorded_run(name)
        got = ft.recovery_times(rows, fix_t)
        self.assertGreaterEqual(got["first_saved"], first_saved_bracket[0])
        self.assertLessEqual(got["first_saved"], first_saved_bracket[1])
        self.assertAlmostEqual(got["all_saved"], all_saved, places=1)
        self.assertEqual(got["saved_within_30s"], within_30)
        self.assertAlmostEqual(got["counter_zero"], counter_zero, places=1)
        # the counter-based number is never earlier than the database-based one
        self.assertGreaterEqual(got["counter_zero"], got["all_saved"])
        self.assertEqual(summary["counts"]["lost"], 0)

    def test_run_1_everything_saved_19_seconds_after_the_fix(self):
        self.check("20261011-100010-r1", (0, 17.5), 19.4, 30, 32.6)

    def test_run_2_everything_saved_16_seconds_after_the_fix(self):
        self.check("20261011-101134-r1", (0, 14.0), 16.4, 30, 24.7)

    def test_run_3_needed_a_second_round_for_nine_requests(self):
        # 21 of 30 came back within 3 seconds; the other 9 bounced back to the dead-letter queue
        # and waited for the next one-minute recovery check
        self.check("20261011-101546-r2", (0, 3.5), 62.4, 21, 81.6)

    def test_the_old_first_sign_number_was_noise_not_recovery(self):
        for name in ("20261011-100010-r1", "20261011-101134-r1", "20261011-101546-r2"):
            rows, summary, fix_t = recorded_run(name)
            self.assertLess(summary["seconds"]["fix_to_first_progress"], 1.0)  # what the first script claimed
        # in run 1 nothing was actually saved until 14+ seconds after the fix
        rows, _, fix_t = recorded_run("20261011-100010-r1")
        self.assertGreater(ft.recovery_times(rows, fix_t)["first_saved"], 14)

    def test_works_when_nothing_is_ever_saved(self):
        rows = [{"t_s": "1", "saved": "0", "accepted": "5", "dead_letter": "5"},
                {"t_s": "9", "saved": "0", "accepted": "5", "dead_letter": "5"}]
        got = ft.recovery_times(rows, 0.5)
        self.assertEqual((got["first_saved"], got["all_saved"], got["counter_zero"]), (None, None, None))


class VerdictTests(unittest.TestCase):
    def data(self, **counts):
        base = {"accepted_by_api": 40, "lost": 0, "fields_changed": 0, "rejected_by_api": 0,
                "saved_while_outage_on": 0, "not_saved_at_end": 0}
        base.update(counts)
        return {"counts": base, "recovered_within_limit": True}

    def test_pass_needs_nothing_lost_nothing_changed_and_recovery(self):
        self.assertTrue(ft.verdict(self.data()).startswith("PASS"))

    def test_any_loss_is_a_fail(self):
        self.assertTrue(ft.verdict(self.data(lost=1)).startswith("FAIL"))

    def test_changed_content_is_a_fail(self):
        self.assertTrue(ft.verdict(self.data(fields_changed=2)).startswith("FAIL"))

    def test_unfinished_recovery_is_incomplete_not_pass(self):
        d = self.data(not_saved_at_end=7)
        d["recovered_within_limit"] = False
        self.assertTrue(ft.verdict(d).startswith("INCOMPLETE"))

    def test_nothing_accepted_is_no_result(self):
        self.assertTrue(ft.verdict(self.data(accepted_by_api=0)).startswith("NO RESULT"))

    def test_rejections_and_a_leaky_outage_are_mentioned(self):
        self.assertIn("rejected 3", ft.verdict(self.data(rejected_by_api=3)))
        self.assertIn("not total", ft.verdict(self.data(saved_while_outage_on=2)))


class _Server:
    """A tiny local web server that records what it was sent and answers from a script."""

    def __init__(self, answer):
        outer = self
        self.seen = []

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def _go(self):
                length = int(self.headers.get("Content-Length") or 0)
                body = self.rfile.read(length).decode() if length else ""
                outer.seen.append({"path": self.path, "headers": dict(self.headers), "body": body})
                status, payload = answer(self.path, self.headers, body)
                data = json.dumps(payload).encode()
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            do_GET = do_POST = _go

        self.httpd = HTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.httpd.server_address[1]}"
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()

    def close(self):
        self.httpd.shutdown()
        self.httpd.server_close()


def _fake_jwt(claims):
    part = base64.urlsafe_b64encode(json.dumps(claims).encode()).decode().rstrip("=")
    return f"header.{part}.signature"


class SignInTests(unittest.TestCase):
    """The experiment reads the protected list, so it has to sign in like the dashboard does."""

    CLIENT = "1abc2defgh3ijklm4nopqr5stu"

    def test_it_finds_the_settings_the_web_lambda_really_publishes(self):
        web = helpers.load_lambda("web")
        keep = {k: os.environ.get(k) for k in ("COGNITO_REGION", "COGNITO_CLIENT_ID")}
        try:
            os.environ.update(COGNITO_REGION="ap-south-1", COGNITO_CLIENT_ID=self.CLIENT)
            body = web.handler({"routeKey": "GET /static/{file}", "pathParameters": {"file": "config.js"}}, None)["body"]
            self.assertEqual(ft.client_id_from_config(body), ("ap-south-1", self.CLIENT))
            for name in keep:
                os.environ.pop(name)
            body = web.handler({"routeKey": "GET /static/{file}", "pathParameters": {"file": "config.js"}}, None)["body"]
            self.assertIsNone(ft.client_id_from_config(body))
        finally:
            for name, value in keep.items():
                if value is None:
                    os.environ.pop(name, None)
                else:
                    os.environ[name] = value

    def test_odd_settings_are_not_trusted(self):
        for text in ('window.RESQ_AUTH = {"region": "ap-south-1", "clientId": "x"};',
                     'window.RESQ_AUTH = {"region": "evil.example/", "clientId": "%s"};' % self.CLIENT,
                     'window.RESQ_AUTH = {"clientId": "%s"};' % self.CLIENT,
                     "window.RESQ_AUTH = null;", "nothing here"):
            with self.subTest(text=text):
                self.assertIsNone(ft.client_id_from_config(text))

    def test_a_good_sign_in_sends_what_cognito_expects_and_keeps_only_the_token(self):
        token = _fake_jwt({"email": "priya@example.org", "sub": "abc"})
        server = _Server(lambda path, headers, body: (200, {"AuthenticationResult": {"IdToken": token, "ExpiresIn": 3600}}))
        try:
            account = ft.Account("priya@example.org", "Secret-123", "ap-south-1", self.CLIENT, server.url + "/")
            account.sign_in()
        finally:
            server.close()
        sent = server.seen[0]
        self.assertEqual(sent["headers"]["X-Amz-Target"], "AWSCognitoIdentityProviderService.InitiateAuth")
        self.assertEqual(json.loads(sent["body"]), {"AuthFlow": "USER_PASSWORD_AUTH", "ClientId": self.CLIENT,
                                                    "AuthParameters": {"USERNAME": "priya@example.org", "PASSWORD": "Secret-123"}})
        self.assertEqual(account.token(), token)
        self.assertEqual(account.name(), "priya@example.org")
        self.assertEqual(len(server.seen), 1, "a fresh token is reused, not requested again")

    def test_a_token_that_is_about_to_run_out_is_replaced(self):
        tokens = iter([_fake_jwt({"email": "a@b.co", "n": 1}), _fake_jwt({"email": "a@b.co", "n": 2})])
        server = _Server(lambda path, headers, body: (200, {"AuthenticationResult": {"IdToken": next(tokens), "ExpiresIn": 3600}}))
        try:
            account = ft.Account("a@b.co", "pw", "ap-south-1", self.CLIENT, server.url + "/")
            first = account.token()
            account._expires_at -= 3600 - ft.Account.RENEW_WHEN_LEFT + 5
            second = account.token()
        finally:
            server.close()
        self.assertNotEqual(first, second)
        self.assertEqual(len(server.seen), 2)

    def test_refusals_are_explained_and_never_repeat_the_password(self):
        cases = [
            ((400, {"__type": "NotAuthorizedException", "message": "Incorrect username or password."}), "wrong email or password"),
            ((400, {"__type": "UserNotFoundException"}), "wrong email or password"),
            ((200, {"ChallengeName": "NEW_PASSWORD_REQUIRED"}), "NEW_PASSWORD_REQUIRED"),
            ((200, {"AuthenticationResult": {}}), "did not return a token"),
        ]
        for (status, payload), expected in cases:
            with self.subTest(expected=expected, payload=payload):
                server = _Server(lambda path, headers, body, r=(status, payload): r)
                try:
                    account = ft.Account("a@b.co", "Secret-123", "ap-south-1", self.CLIENT, server.url + "/")
                    with self.assertRaises(ft.Failure) as caught:
                        account.sign_in()
                finally:
                    server.close()
                self.assertIn(expected, str(caught.exception))
                self.assertNotIn("Secret-123", str(caught.exception))

    def test_an_unreachable_sign_in_service_is_a_clear_failure(self):
        account = ft.Account("a@b.co", "pw", "ap-south-1", self.CLIENT, "http://127.0.0.1:9/")
        with self.assertRaises(ft.Failure):
            account.sign_in()

    def test_requests_carry_the_bearer_token_only_when_there_is_one(self):
        server = _Server(lambda path, headers, body: (200, {"ok": True}))
        try:
            ft.http(server.url, "GET", "/requests", token="abc.def.ghi")
            ft.http(server.url, "GET", "/status")
        finally:
            server.close()
        self.assertEqual(server.seen[0]["headers"]["Authorization"], "Bearer abc.def.ghi")
        self.assertNotIn("Authorization", server.seen[1]["headers"])

    def test_the_password_can_only_be_typed_hidden_or_come_from_the_environment(self):
        args = ft.parse(["--user", "a@b.co"])
        self.assertEqual(args.user, "a@b.co")
        self.assertFalse(hasattr(args, "password"), "a password on the command line would stay in the shell history")
        text = (ROOT / "experiments" / "failure_test.py").read_text(encoding="utf-8")
        self.assertIn("getpass.getpass", text)
        self.assertNotIn('"--password"', text)


class SafetyTests(unittest.TestCase):
    def test_script_uses_only_the_standard_library_and_plain_ascii(self):
        text = (ROOT / "experiments" / "failure_test.py").read_text(encoding="utf-8")
        text.encode("ascii")  # a Windows console must never meet a character it cannot print
        imports = {line.split()[1].split(".")[0] for line in text.splitlines() if line.startswith(("import ", "from "))}
        stdlib = {"argparse", "base64", "csv", "getpass", "json", "os", "re", "shutil", "signal", "statistics",
                  "subprocess", "sys", "time", "urllib", "datetime", "pathlib"}
        self.assertLessEqual(imports, stdlib)

    def test_the_failure_is_always_switched_off_in_a_finally_block(self):
        text = (ROOT / "experiments" / "failure_test.py").read_text(encoding="utf-8")
        tail = text[text.index("def main("):]
        self.assertIn("finally:", tail)
        self.assertIn("chaos.restore()", tail[tail.index("finally:"):])
        self.assertIn("SIGTERM", tail)


if __name__ == "__main__":
    unittest.main()
