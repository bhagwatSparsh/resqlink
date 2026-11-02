"""The escalation Lambda: a CRITICAL request that nobody has taken gets one more email.

DynamoDB is faked with moto (so the conditional writes behave like the real thing);
the email service is a stand-in whose calls we can inspect."""

import os
import unittest
from datetime import datetime, timedelta, timezone
from unittest.mock import MagicMock, patch

import boto3
from moto import mock_aws

import helpers

TOPIC = "arn:aws:sns:ap-south-1:123456789012:responders"
MESSAGE = {
    "requestId": "3f2b8c1e-7a4d-4e6b-9c0a-1d2e3f4a5b6c",
    "createdAt": "2026-10-12T10:00:00+00:00",
    "needType": "medical",
    "lat": 11.0168,
    "lon": 76.9558,
    "peopleCount": 3,
    "vulnerable": True,
    "description": "Elderly father is bleeding after the wall collapsed",
    "contact": "9999999999",
}


def stamp(minutes_ago):
    return (datetime.now(timezone.utc) - timedelta(minutes=minutes_ago)).isoformat(timespec="seconds")


@mock_aws
class EscalationTests(unittest.TestCase):
    def setUp(self):
        helpers.fake_aws_credentials()
        boto3.client("dynamodb").create_table(
            TableName="requests",
            BillingMode="PAY_PER_REQUEST",
            AttributeDefinitions=[{"AttributeName": "requestId", "AttributeType": "S"}],
            KeySchema=[{"AttributeName": "requestId", "KeyType": "HASH"}],
        )
        self.table = boto3.resource("dynamodb").Table("requests")
        os.environ.update(TABLE_NAME="requests", RESPONDER_TOPIC_ARN=TOPIC,
                          QUEUE_URL="https://sqs.example/q", DLQ_URL="https://sqs.example/dlq")
        os.environ.pop("ESCALATE_AFTER_MINUTES", None)
        self.esc = helpers.load_lambda("escalation")
        self.esc._sns = MagicMock()
        self.sent = self.esc._sns.publish
        self.n = 0

    # ---- helpers ----
    def put(self, minutes_ago=15, level="CRITICAL", status="OPEN", **extra):
        self.n += 1
        item = {
            "requestId": f"00000000-0000-4000-8000-{self.n:012d}",
            "status": status, "priorityLevel": level, "priorityScore": 92,
            "needType": "medical", "peopleCount": 3, "lat": "11.0168", "lon": "76.9558",
            "description": "Elderly father is bleeding", "contact": "9999999999",
            "processedAt": None if minutes_ago is None else stamp(minutes_ago),
        }
        item.update(extra)
        item = {k: v for k, v in item.items() if v is not None}
        self.table.put_item(Item=item)
        return item["requestId"]

    def row(self, request_id):
        return self.table.get_item(Key={"requestId": request_id}, ConsistentRead=True)["Item"]

    def run_check(self):
        return self.esc.handler({}, None)

    # ---- who gets escalated ----
    def test_a_critical_request_nobody_took_is_escalated_once(self):
        rid = self.put(15)
        result = self.run_check()
        self.assertEqual((result["due"], result["sent"], result["failed"], result["skipped"]), (1, 1, 0, 0))
        self.sent.assert_called_once()
        self.assertIn("escalatedAt", self.row(rid))
        # the next minutes do not repeat it
        self.run_check()
        self.run_check()
        self.sent.assert_called_once()

    def test_it_goes_to_the_responder_topic_with_everything_a_responder_needs(self):
        rid = self.put(25)
        self.run_check()
        sent = self.sent.call_args.kwargs
        self.assertEqual(sent["TopicArn"], TOPIC)
        self.assertEqual(sent["Subject"], "[ESCALATION] CRITICAL medical SOS still untaken")
        for expected in ("for 25 minutes", "Need: medical (score 92)", "People affected: 3", "Elderly father is bleeding",
                         "9999999999", "google.com/maps?q=11.0168,76.9558", rid, "I'll take this"):
            self.assertIn(expected, sent["Message"])

    def test_a_young_request_waits_and_the_boundary_is_the_setting(self):
        young = self.put(9.5)
        old = self.put(10.5)
        self.run_check()
        self.assertNotIn("escalatedAt", self.row(young))
        self.assertIn("escalatedAt", self.row(old))
        self.sent.assert_called_once()

    def test_the_waiting_time_comes_from_the_setting(self):
        two = self.put(3)
        with patch.dict(os.environ, {"ESCALATE_AFTER_MINUTES": "2"}):
            self.run_check()
        self.assertIn("escalatedAt", self.row(two))
        young = self.put(1)
        with patch.dict(os.environ, {"ESCALATE_AFTER_MINUTES": "2"}):
            self.run_check()
        self.assertNotIn("escalatedAt", self.row(young))

    def test_a_bad_setting_means_ten_minutes(self):
        for bad in ("", "abc", "0", "-5", "1441", "99999", "2.5", " "):
            with self.subTest(setting=bad), patch.dict(os.environ, {"ESCALATE_AFTER_MINUTES": bad}):
                self.assertEqual(self.esc._minutes(), 10)
        for good, expected in (("1", 1), ("2", 2), ("10", 10), ("1440", 1440)):
            with self.subTest(setting=good), patch.dict(os.environ, {"ESCALATE_AFTER_MINUTES": good}):
                self.assertEqual(self.esc._minutes(), expected)
        with patch.dict(os.environ, clear=False):
            os.environ.pop("ESCALATE_AFTER_MINUTES", None)
            self.assertEqual(self.esc._minutes(), 10)

    def test_only_critical_requests_are_escalated(self):
        for level in ("HIGH", "MEDIUM", "LOW"):
            self.put(120, level=level)
        self.assertEqual(self.run_check()["due"], 0)
        self.sent.assert_not_called()

    def test_taken_or_resolved_requests_are_left_alone(self):
        assigned = self.put(120, status="ASSIGNED", assignedTo="Priya")
        resolved = self.put(120, status="RESOLVED")
        self.assertEqual(self.run_check()["due"], 0)
        self.sent.assert_not_called()
        self.assertNotIn("escalatedAt", self.row(assigned))
        self.assertNotIn("escalatedAt", self.row(resolved))

    def test_a_request_that_was_already_escalated_is_not_escalated_again(self):
        # for example a responder took it after the email and gave it back later
        self.put(120, escalatedAt=stamp(100))
        self.assertEqual(self.run_check()["due"], 0)
        self.sent.assert_not_called()

    def test_records_without_a_saved_time_are_ignored_not_alerted(self):
        self.put(None)
        self.assertEqual(self.run_check()["due"], 0)
        self.sent.assert_not_called()

    def test_the_wait_is_counted_from_when_it_was_saved_not_from_the_phone_clock(self):
        # a phone that was offline for three days: createdAt is old, but responders only just saw it
        self.put(1, createdAt=stamp(60 * 24 * 3))
        self.assertEqual(self.run_check()["due"], 0)
        self.sent.assert_not_called()

    # ---- never twice, never after someone took it ----
    def test_a_request_taken_at_the_last_second_is_not_escalated(self):
        rid = self.put(15, status="ASSIGNED", assignedTo="Priya")
        listed_as_open = {**self.row(rid), "status": "OPEN"}  # what the scan saw a moment earlier
        self.assertEqual(self.esc._escalate(listed_as_open, datetime.now(timezone.utc), 10), "skipped")
        self.sent.assert_not_called()
        self.assertNotIn("escalatedAt", self.row(rid))

    def test_two_overlapping_runs_send_one_email(self):
        rid = self.put(15)
        seen_by_both = self.row(rid)
        now = datetime.now(timezone.utc)
        self.assertEqual(self.esc._escalate(seen_by_both, now, 10), "sent")
        self.assertEqual(self.esc._escalate(seen_by_both, now, 10), "skipped")
        self.sent.assert_called_once()

    def test_the_real_take_button_stops_the_escalation(self):
        """Uses the real processor and API code, so the field names and statuses cannot drift apart."""
        processor = helpers.load_lambda("processor")
        processor._sns = MagicMock()
        processor._process(MESSAGE)  # saved exactly as the real processor saves it
        rid = MESSAGE["requestId"]
        self.table.update_item(Key={"requestId": rid}, UpdateExpression="SET processedAt = :t",
                               ExpressionAttributeValues={":t": stamp(20)})
        self.assertEqual(self.row(rid)["priorityLevel"], "CRITICAL")

        api = helpers.load_lambda("api")
        taken = api.handler(helpers.api_event("POST /requests/{requestId}/claim",
                                              path_params={"requestId": rid}, user=helpers.responder()), None)
        self.assertEqual(taken["statusCode"], 200)
        self.assertEqual(self.run_check()["due"], 0)
        self.sent.assert_not_called()

        # given back and still untaken: it counts as untaken again, and is escalated (once)
        api.handler(helpers.api_event("POST /requests/{requestId}/release",
                                      path_params={"requestId": rid}, user=helpers.responder()), None)
        self.assertEqual(self.run_check()["sent"], 1)
        self.assertEqual(self.run_check()["due"], 0)

    def test_a_request_saved_by_the_real_processor_is_found(self):
        processor = helpers.load_lambda("processor")
        processor._sns = MagicMock()
        processor._process(MESSAGE)
        self.table.update_item(Key={"requestId": MESSAGE["requestId"]}, UpdateExpression="SET processedAt = :t",
                               ExpressionAttributeValues={":t": stamp(20)})
        result = self.run_check()
        self.assertEqual((result["due"], result["sent"]), (1, 1))
        self.assertIn(MESSAGE["requestId"], self.sent.call_args.kwargs["Message"])

    # ---- when the email cannot be sent ----
    def test_a_failed_email_is_tried_again_next_minute(self):
        rid = self.put(15)
        self.sent.side_effect = RuntimeError("SNS is down")
        result = self.run_check()
        self.assertEqual((result["sent"], result["failed"]), (0, 1))
        self.assertNotIn("escalatedAt", self.row(rid))  # not marked, so not forgotten
        self.sent.side_effect = None
        self.sent.reset_mock()
        self.assertEqual(self.run_check()["sent"], 1)
        self.sent.assert_called_once()
        self.assertIn("escalatedAt", self.row(rid))

    def test_one_broken_record_does_not_stop_the_others(self):
        good = self.put(15)
        broken = {"status": "OPEN"}  # no requestId at all
        with patch.object(self.esc, "_due_requests", return_value=[broken, self.row(good)]):
            result = self.run_check()
        self.assertEqual((result["sent"], result["failed"]), (1, 1))
        self.assertIn("escalatedAt", self.row(good))

    def test_a_database_error_on_one_request_does_not_stop_the_others(self):
        first, second = self.put(30), self.put(15)
        real = self.esc._mark
        calls = []

        def flaky(request_id, when):
            calls.append(request_id)
            if request_id == first:
                raise RuntimeError("DynamoDB hiccup")
            return real(request_id, when)

        with patch.object(self.esc, "_mark", side_effect=flaky):
            result = self.run_check()
        self.assertEqual(calls, [first, second])
        self.assertEqual((result["sent"], result["failed"]), (1, 1))
        self.assertNotIn("escalatedAt", self.row(first))

    # ---- never a flood ----
    def test_at_most_ten_emails_a_minute_oldest_first_and_the_rest_next_minute(self):
        ids = [self.put(60 - i) for i in range(13)]  # ids[0] is the oldest
        first = self.run_check()
        self.assertEqual((first["due"], first["sent"]), (13, 10))
        marked = {i for i in ids if "escalatedAt" in self.row(i)}
        self.assertEqual(marked, set(ids[:10]))
        second = self.run_check()
        self.assertEqual((second["due"], second["sent"]), (3, 3))
        self.assertEqual(self.sent.call_count, 13)

    # ---- housekeeping ----
    def test_with_no_topic_nothing_is_marked_or_sent(self):
        rid = self.put(15)
        self.esc.TOPIC_ARN = ""
        self.assertEqual(self.run_check(), {"action": "none"})
        self.sent.assert_not_called()
        self.assertNotIn("escalatedAt", self.row(rid))

    def test_a_long_table_is_read_page_by_page(self):
        pages = [{"Items": [{"requestId": "a", "processedAt": "2026-10-12T10:05:00+00:00"}],
                  "LastEvaluatedKey": {"requestId": "a"}},
                 {"Items": [{"requestId": "b", "processedAt": "2026-10-12T10:01:00+00:00"}]}]
        fake = MagicMock()
        fake.scan.side_effect = pages
        self.esc._table = fake
        found = self.esc._due_requests("2026-10-12T11:00:00+00:00")
        self.assertEqual([i["requestId"] for i in found], ["b", "a"])  # oldest first
        self.assertEqual(fake.scan.call_args_list[1].kwargs["ExclusiveStartKey"], {"requestId": "a"})

    def test_the_subject_is_one_plain_line(self):
        self.put(15, needType="med\nical☃" + "x" * 200)
        self.run_check()
        subject = self.sent.call_args.kwargs["Subject"]
        self.assertTrue(subject.isascii() and "\n" not in subject and len(subject) <= 100, subject)

    def test_the_function_may_only_read_and_mark(self):
        text = (helpers.ROOT / "template.yaml").read_text(encoding="utf-8")
        part = text[text.index("  EscalationFunction:"):text.index("  # ---", text.index("  EscalationFunction:"))]
        self.assertIn("dynamodb:Scan", part)
        self.assertIn("dynamodb:UpdateItem", part)
        for too_much in ("DynamoDBCrudPolicy", "dynamodb:PutItem", "dynamodb:DeleteItem", "dynamodb:*", "sns:*", "PhotosTable"):
            self.assertNotIn(too_much, part)
        self.assertRegex(part, r"Schedule:\s*rate\(1 minute\)")
        self.assertRegex(part, r'ESCALATE_AFTER_MINUTES:\s*"10"')
        self.assertRegex(part, r"RESPONDER_TOPIC_ARN:\s*!Ref ResponderTopic")
        self.assertRegex(part, r"TABLE_NAME:\s*!Ref RequestsTable")


if __name__ == "__main__":
    unittest.main()
