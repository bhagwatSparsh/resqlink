"""End-to-end test of the data path with mocked AWS (moto):
API -> SQS -> processor -> DynamoDB -> API, plus the chaos switch."""

import json
import unittest
from decimal import Decimal

import boto3
from moto import mock_aws

import helpers

SOS = {
    "needType": "medical",
    "lat": 11.0168,
    "lon": 76.9558,
    "peopleCount": 3,
    "vulnerable": True,
    "description": "Elderly father is bleeding after the wall collapsed",
    "contact": "9999999999",
}


@mock_aws
class FlowTests(unittest.TestCase):
    def setUp(self):
        helpers.fake_aws_credentials()
        self.sqs = boto3.client("sqs")
        self.ddb = boto3.client("dynamodb")
        self.sns = boto3.client("sns")
        self.ssm = boto3.client("ssm")

        self.ddb.create_table(
            TableName="requests",
            BillingMode="PAY_PER_REQUEST",
            AttributeDefinitions=[{"AttributeName": "requestId", "AttributeType": "S"}],
            KeySchema=[{"AttributeName": "requestId", "KeyType": "HASH"}],
        )
        self.dlq_url = self.sqs.create_queue(QueueName="dlq")["QueueUrl"]
        dlq_arn = self.sqs.get_queue_attributes(
            QueueUrl=self.dlq_url, AttributeNames=["QueueArn"]
        )["Attributes"]["QueueArn"]
        self.queue_url = self.sqs.create_queue(
            QueueName="sos",
            Attributes={"RedrivePolicy": json.dumps({"deadLetterTargetArn": dlq_arn, "maxReceiveCount": 3})},
        )["QueueUrl"]
        self.topic_arn = self.sns.create_topic(Name="responders")["TopicArn"]
        self.ssm.put_parameter(Name="/test/chaos", Type="String", Value="off")

        import os
        os.environ.update(
            TABLE_NAME="requests",
            QUEUE_URL=self.queue_url,
            DLQ_URL=self.dlq_url,
            RESPONDER_TOPIC_ARN=self.topic_arn,
            CHAOS_PARAM="/test/chaos",
        )
        self.api = helpers.load_lambda("api")
        self.processor = helpers.load_lambda("processor")

    # ---- helpers ----
    def post_sos(self, body=None):
        return self.api.handler(helpers.api_event("POST /sos", body if body is not None else SOS), None)

    def run_processor_once(self):
        event = helpers.sqs_event_from_queue(self.sqs, self.queue_url)
        return self.processor.handler(event, None), event

    # ---- intake ----
    def test_valid_sos_is_queued_not_saved(self):
        resp = self.post_sos()
        self.assertEqual(resp["statusCode"], 202)
        body = json.loads(resp["body"])
        self.assertEqual(body["status"], "QUEUED")
        # Nothing in the database yet; the message is safe in the queue.
        self.assertEqual(self.ddb.scan(TableName="requests")["Count"], 0)
        attrs = self.sqs.get_queue_attributes(
            QueueUrl=self.queue_url, AttributeNames=["ApproximateNumberOfMessages"]
        )["Attributes"]
        self.assertEqual(attrs["ApproximateNumberOfMessages"], "1")

    def test_invalid_requests_are_rejected(self):
        bad_bodies = [
            {**SOS, "needType": "pizza"},
            {**SOS, "lat": 200},
            {**SOS, "lon": "abc"},
            {**SOS, "peopleCount": 0},
            {**SOS, "peopleCount": True},
            {**SOS, "description": "x" * 501},
        ]
        for body in bad_bodies:
            with self.subTest(body=body):
                self.assertEqual(self.post_sos(body)["statusCode"], 400)

    def test_non_json_body_is_rejected(self):
        event = helpers.api_event("POST /sos")
        event["body"] = "not json"
        self.assertEqual(self.api.handler(event, None)["statusCode"], 400)

    # ---- sending again after a lost signal ----
    def test_phone_can_choose_the_request_id(self):
        chosen = "3f2b8c1e-7a4d-4e6b-9c0a-1d2e3f4a5b6c"
        body = json.loads(self.post_sos({**SOS, "requestId": chosen})["body"])
        self.assertEqual(body["requestId"], chosen)
        message = json.loads(self.sqs.receive_message(QueueUrl=self.queue_url)["Messages"][0]["Body"])
        self.assertEqual(message["requestId"], chosen)

    def test_bad_client_request_ids_are_rejected(self):
        for bad in ["abc", "", 123, ["x"], "../etc", "3F2B8C1E-7A4D-4E6B-9C0A-1D2E3F4A5B6C", "__healthcheck__"]:
            with self.subTest(requestId=bad):
                self.assertEqual(self.post_sos({**SOS, "requestId": bad})["statusCode"], 400)

    def test_retry_with_the_same_id_is_saved_and_alerted_once(self):
        from unittest.mock import MagicMock
        self.processor._sns = MagicMock()
        chosen = "3f2b8c1e-7a4d-4e6b-9c0a-1d2e3f4a5b6c"
        # the first try reached us, but the phone never got the reply, so it tries again
        self.assertEqual(self.post_sos({**SOS, "requestId": chosen})["statusCode"], 202)
        self.assertEqual(self.post_sos({**SOS, "requestId": chosen})["statusCode"], 202)
        result, event = self.run_processor_once()
        self.assertEqual(len(event["Records"]), 2)
        self.assertEqual(result, {"batchItemFailures": []})
        self.assertEqual(self.ddb.scan(TableName="requests")["Count"], 1)
        self.processor._sns.publish.assert_called_once()

    def test_a_delayed_request_keeps_the_time_the_person_pressed_send(self):
        from datetime import datetime, timezone
        self.post_sos({**SOS, "delayedSeconds": 1200})
        self.run_processor_once()
        item = json.loads(self.api.handler(helpers.api_event("GET /requests", user=helpers.responder()), None)["body"])["items"][0]
        age = (datetime.now(timezone.utc) - datetime.fromisoformat(item["createdAt"])).total_seconds()
        self.assertAlmostEqual(age, 1200, delta=15)

    def test_delay_is_clamped_and_must_be_a_number(self):
        from datetime import datetime, timezone
        for delay, low, high in [(-50, 0, 15), (10**9, 7 * 24 * 3600 - 15, 7 * 24 * 3600 + 15), (0, 0, 15)]:
            with self.subTest(delay=delay):
                self.post_sos({**SOS, "delayedSeconds": delay})
        self.run_processor_once()
        ages = sorted(
            (datetime.now(timezone.utc) - datetime.fromisoformat(i["createdAt"])).total_seconds()
            for i in json.loads(self.api.handler(helpers.api_event("GET /requests", user=helpers.responder()), None)["body"])["items"]
        )
        self.assertLess(ages[0], 15)
        self.assertLess(ages[1], 15)
        self.assertAlmostEqual(ages[2], 7 * 24 * 3600, delta=15)
        for bad in ["soon", True, None, [1]]:
            with self.subTest(bad=bad):
                self.assertEqual(self.post_sos({**SOS, "delayedSeconds": bad})["statusCode"], 400)

    def test_requests_without_the_new_fields_still_work(self):
        # older pages and the curl examples in the README send neither field
        body = json.loads(self.post_sos()["body"])
        self.assertRegex(body["requestId"], r"^[0-9a-f-]{36}$")

    def test_unknown_route_is_404(self):
        self.assertEqual(self.api.handler(helpers.api_event("GET /nope"), None)["statusCode"], 404)

    # ---- processing ----
    def test_full_flow_saves_scored_request_and_alerts(self):
        from unittest.mock import MagicMock
        self.processor._sns = MagicMock()
        request_id = json.loads(self.post_sos()["body"])["requestId"]
        result, _ = self.run_processor_once()
        self.assertEqual(result, {"batchItemFailures": []})

        # A CRITICAL request must alert responders, with a map link.
        self.processor._sns.publish.assert_called_once()
        sent = self.processor._sns.publish.call_args.kwargs
        self.assertEqual(sent["TopicArn"], self.topic_arn)
        self.assertIn("CRITICAL", sent["Subject"])
        self.assertIn("google.com/maps?q=11.0168,76.9558", sent["Message"])

        listing = json.loads(self.api.handler(helpers.api_event("GET /requests", user=helpers.responder()), None)["body"])
        self.assertEqual(listing["count"], 1)
        item = listing["items"][0]
        self.assertEqual(item["requestId"], request_id)
        self.assertEqual(item["priorityLevel"], "CRITICAL")
        self.assertEqual(item["status"], "OPEN")
        self.assertEqual(item["lat"], 11.0168)
        self.assertTrue(item["priorityReasons"])

    def test_dashboard_sorted_by_priority(self):
        self.post_sos({**SOS, "needType": "food", "description": "hungry", "vulnerable": False, "peopleCount": 1})
        self.post_sos()  # critical medical
        self.post_sos({**SOS, "needType": "shelter", "description": "", "vulnerable": False, "peopleCount": 1})
        self.run_processor_once()
        items = json.loads(self.api.handler(helpers.api_event("GET /requests", user=helpers.responder()), None)["body"])["items"]
        scores = [i["priorityScore"] for i in items]
        self.assertEqual(scores, sorted(scores, reverse=True))
        self.assertEqual(items[0]["needType"], "medical")

    def test_processing_same_message_twice_is_safe(self):
        self.post_sos()
        event = helpers.sqs_event_from_queue(self.sqs, self.queue_url)
        self.processor.handler(event, None)
        self.processor.handler(event, None)  # duplicate delivery
        self.assertEqual(self.ddb.scan(TableName="requests")["Count"], 1)

    def test_bad_message_fails_alone_and_good_ones_still_succeed(self):
        self.post_sos()
        event = helpers.sqs_event_from_queue(self.sqs, self.queue_url)
        event["Records"].append({"messageId": "bad-1", "body": "{not json"})
        result = self.processor.handler(event, None)
        self.assertEqual(result["batchItemFailures"], [{"itemIdentifier": "bad-1"}])
        self.assertEqual(self.ddb.scan(TableName="requests")["Count"], 1)

    # ---- resolve / status ----
    def test_resolve_and_status_lookup(self):
        request_id = json.loads(self.post_sos()["body"])["requestId"]
        pending = self.api.handler(helpers.api_event("GET /requests/{requestId}", path_params={"requestId": request_id}), None)
        self.assertEqual(json.loads(pending["body"])["status"], "PENDING")

        self.run_processor_once()
        resolve = self.api.handler(
            helpers.api_event("POST /requests/{requestId}/resolve", path_params={"requestId": request_id},
                              user=helpers.responder()), None)
        self.assertEqual(resolve["statusCode"], 200)
        got = json.loads(self.api.handler(
            helpers.api_event("GET /requests/{requestId}", path_params={"requestId": request_id}), None)["body"])
        self.assertEqual(got["status"], "RESOLVED")

        open_only = json.loads(self.api.handler(helpers.api_event("GET /requests", query={"status": "open"}, user=helpers.responder()), None)["body"])
        self.assertEqual(open_only["count"], 0)

    # ---- signing in, claiming, releasing ----
    UNKNOWN_ID = "11111111-1111-1111-1111-111111111111"
    PRIYA = helpers.responder("Priya")
    ARJUN = helpers.responder("Arjun")
    DISPATCHER = helpers.control_room("Dispatcher")

    def route(self, key, request_id, body=None, user=PRIYA):
        resp = self.api.handler(helpers.api_event(key, body, path_params={"requestId": request_id}, user=user), None)
        return resp["statusCode"], json.loads(resp["body"])

    def listing(self, user=PRIYA, query=None):
        resp = self.api.handler(helpers.api_event("GET /requests", query=query, user=user), None)
        return resp["statusCode"], json.loads(resp["body"])

    def saved_request(self):
        request_id = json.loads(self.post_sos()["body"])["requestId"]
        self.run_processor_once()
        return request_id

    def stored(self, request_id):
        _, body = self.listing()
        return next(i for i in body["items"] if i["requestId"] == request_id)

    def claim(self, rid, user=PRIYA, body=None):
        return self.route("POST /requests/{requestId}/claim", rid, body, user)

    def release(self, rid, user=PRIYA):
        return self.route("POST /requests/{requestId}/release", rid, None, user)

    def resolve(self, rid, user=PRIYA):
        return self.route("POST /requests/{requestId}/resolve", rid, None, user)

    def test_responder_routes_refuse_someone_who_is_not_signed_in(self):
        rid = self.saved_request()
        self.assertEqual(self.listing(user=None)[0], 401)
        for action in (self.claim, self.release, self.resolve):
            with self.subTest(action=action.__name__):
                self.assertEqual(action(rid, user=None)[0], 401)
        self.assertEqual(self.stored(rid)["status"], "OPEN")  # and nothing was changed

    def test_an_account_without_a_responder_role_is_refused(self):
        rid = self.saved_request()
        for groups in (None, "[]", "", "[Guests]", "[responders]"):
            with self.subTest(groups=groups):
                user = helpers.responder("Mallory", groups=groups)
                self.assertEqual(self.listing(user=user)[0], 403)
                self.assertEqual(self.claim(rid, user=user)[0], 403)
        self.assertEqual(self.stored(rid)["status"], "OPEN")

    def test_the_groups_claim_is_understood_in_every_format_api_gateway_uses(self):
        for groups in ("[Responders]", "[Responders ControlRoom]", "Responders,ControlRoom", ["Responders"],
                       '["ControlRoom"]', "[ControlRoom]"):
            with self.subTest(groups=groups):
                self.assertEqual(self.listing(user=helpers.responder("Sam", groups=groups))[0], 200)

    def test_a_responder_can_take_an_open_request(self):
        rid = self.saved_request()
        status, body = self.claim(rid)
        self.assertEqual((status, body["status"], body["assignedTo"]), (200, "ASSIGNED", "Priya"))
        item = self.stored(rid)
        self.assertEqual((item["status"], item["assignedTo"], item["assignedSub"]), ("ASSIGNED", "Priya", "sub-priya"))
        self.assertTrue(item["assignedAt"])
        self.assertFalse(item["claimStale"])

    def test_the_name_comes_from_the_sign_in_never_from_the_request(self):
        rid = self.saved_request()
        status, body = self.claim(rid, body={"responder": "Mallory"})
        self.assertEqual((status, body["assignedTo"]), (200, "Priya"))
        self.assertEqual(self.stored(rid)["assignedTo"], "Priya")

    def test_names_are_tidied_and_fall_back_to_the_email(self):
        cases = [
            (helpers.responder("  Priya \n  Nair  "), "Priya Nair"),
            ({**helpers.responder("x"), "name": ""}, "x"),  # no name: the part of the email before the @
            ({k: v for k, v in helpers.responder("Arjun", email="arjun.k@example.org").items() if k != "name"}, "arjun.k"),
            (helpers.responder("N" * 90), "N" * 40),
            (helpers.responder("Bad\x00Name"), "BadName"),
            (helpers.responder("<b>x</b>"), "<b>x</b>"),  # kept as plain text; the page only ever shows text
        ]
        for user, expected in cases:
            with self.subTest(expected=expected):
                rid = self.saved_request()
                status, body = self.claim(rid, user=user)
                self.assertEqual((status, body["assignedTo"]), (200, expected))

    def test_a_second_responder_cannot_take_a_request_that_is_taken(self):
        rid = self.saved_request()
        self.claim(rid)
        status, body = self.claim(rid, user=self.ARJUN)
        self.assertEqual(status, 409)
        self.assertEqual(body["assignedTo"], "Priya")  # the loser learns who has it
        self.assertEqual(self.stored(rid)["assignedTo"], "Priya")  # and nothing was overwritten

    def test_the_same_responder_pressing_again_is_harmless(self):
        rid = self.saved_request()
        self.claim(rid)
        status, body = self.claim(rid)
        self.assertEqual((status, body["assignedTo"]), (200, "Priya"))

    def test_two_accounts_with_the_same_display_name_are_different_people(self):
        rid = self.saved_request()
        self.claim(rid, user=helpers.responder("Priya", sub="sub-one"))
        namesake = helpers.responder("Priya", sub="sub-two")
        self.assertEqual(self.claim(rid, user=namesake)[0], 409)
        self.assertEqual(self.release(rid, user=namesake)[0], 409)
        self.assertEqual(self.stored(rid)["assignedSub"], "sub-one")

    def test_many_responders_pressing_at_the_same_moment_only_one_wins(self):
        import threading
        rid = self.saved_request()
        results = []

        def press(n):
            results.append(self.claim(rid, user=helpers.responder(f"Responder {n}", sub=f"sub-{n}")))

        threads = [threading.Thread(target=press, args=(n,)) for n in range(12)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        winners = [body["assignedTo"] for status, body in results if status == 200]
        self.assertEqual(len(results), 12)
        self.assertEqual(len(winners), 1)
        self.assertEqual(self.stored(rid)["assignedTo"], winners[0])

    def test_only_the_owner_or_the_control_room_can_release_a_request(self):
        rid = self.saved_request()
        self.claim(rid)
        status, body = self.release(rid, user=self.ARJUN)
        self.assertEqual((status, body["assignedTo"]), (409, "Priya"))
        self.assertEqual(self.stored(rid)["status"], "ASSIGNED")

        status, body = self.release(rid, user=self.DISPATCHER)  # the control room can reassign
        self.assertEqual((status, body["status"]), (200, "OPEN"))
        item = self.stored(rid)
        self.assertEqual(item["status"], "OPEN")
        for gone in ("assignedTo", "assignedSub", "assignedAt"):
            self.assertNotIn(gone, item)
        self.assertEqual(self.claim(rid, user=self.ARJUN)[0], 200)  # and somebody else can now take it

        self.assertEqual(self.release(rid, user=self.ARJUN)[0], 200)  # the owner can release their own
        self.assertEqual(self.stored(rid)["status"], "OPEN")

    def test_releasing_a_request_nobody_holds_is_harmless(self):
        rid = self.saved_request()
        status, body = self.release(rid)
        self.assertEqual((status, body["status"]), (200, "OPEN"))

    def test_a_resolved_request_cannot_be_taken_or_released(self):
        rid = self.saved_request()
        self.resolve(rid)
        for action in (self.claim, self.release):
            status, body = action(rid)
            self.assertEqual((status, body["status"]), (409, "RESOLVED"), action.__name__)
        self.assertEqual(self.stored(rid)["status"], "RESOLVED")

    def test_resolving_records_who_did_it_and_keeps_who_took_it(self):
        rid = self.saved_request()
        self.claim(rid)
        status, _ = self.resolve(rid, user=self.ARJUN)
        self.assertEqual(status, 200)
        item = self.stored(rid)
        self.assertEqual((item["status"], item["assignedTo"], item["resolvedBy"]), ("RESOLVED", "Priya", "Arjun"))

    def test_resolving_twice_keeps_the_first_resolved_time(self):
        rid = self.saved_request()
        self.resolve(rid)
        first = self.stored(rid)["resolvedAt"]
        self.ddb.update_item(TableName="requests", Key={"requestId": {"S": rid}},
                             UpdateExpression="SET resolvedAt = :t", ExpressionAttributeValues={":t": {"S": "2020-01-01T00:00:00+00:00"}})
        status, body = self.resolve(rid, user=self.ARJUN)
        self.assertEqual((status, body["status"]), (200, "RESOLVED"))
        self.assertEqual(self.stored(rid)["resolvedAt"], "2020-01-01T00:00:00+00:00")
        self.assertNotEqual(first, "2020-01-01T00:00:00+00:00")

    def test_unknown_request_is_404_for_claim_release_and_resolve(self):
        for action in (self.claim, self.release, self.resolve):
            with self.subTest(action=action.__name__):
                self.assertEqual(action(self.UNKNOWN_ID)[0], 404)

    def test_a_request_still_waiting_in_the_queue_cannot_be_taken(self):
        rid = json.loads(self.post_sos()["body"])["requestId"]  # not processed yet
        self.assertEqual(self.claim(rid)[0], 404)
        self.assertEqual(self.ddb.scan(TableName="requests")["Count"], 0)  # and no ghost record was created

    def test_bad_request_ids_are_rejected(self):
        rid = self.saved_request()
        for bad in ("../etc/passwd", "not-a-uuid", ""):
            with self.subTest(bad=bad):
                self.assertEqual(self.claim(bad)[0], 400)
        self.assertEqual(self.stored(rid)["status"], "OPEN")

    def test_a_silent_claim_can_be_taken_over_but_a_fresh_one_cannot(self):
        rid = self.saved_request()
        self.claim(rid)
        self.assertEqual(self.claim(rid, user=self.ARJUN)[0], 409)

        old = "2020-01-01T00:00:00+00:00"
        self.ddb.update_item(TableName="requests", Key={"requestId": {"S": rid}},
                             UpdateExpression="SET assignedAt = :t", ExpressionAttributeValues={":t": {"S": old}})
        self.assertTrue(self.stored(rid)["claimStale"])  # the dashboard is told it can be taken over
        status, body = self.claim(rid, user=self.ARJUN)
        self.assertEqual((status, body["assignedTo"]), (200, "Arjun"))
        item = self.stored(rid)
        self.assertEqual((item["assignedTo"], item["assignedSub"]), ("Arjun", "sub-arjun"))
        self.assertFalse(item["claimStale"])  # the clock restarted

    def test_the_dashboard_list_shows_who_took_what(self):
        a = self.saved_request()
        b = self.saved_request()
        self.claim(a)
        _, body = self.listing()
        by_id = {i["requestId"]: i for i in body["items"]}
        self.assertEqual(by_id[a]["assignedTo"], "Priya")
        self.assertEqual(by_id[b]["status"], "OPEN")
        self.assertNotIn("assignedTo", by_id[b])
        _, only_open = self.listing(query={"status": "open"})
        self.assertEqual([i["requestId"] for i in only_open["items"]], [b])

    # ---- what the person who sent a request may see ----
    def public_lookup(self, rid):
        resp = self.api.handler(helpers.api_event("GET /requests/{requestId}", path_params={"requestId": rid}), None)
        return resp["statusCode"], json.loads(resp["body"])

    def test_the_public_lookup_shows_progress_but_nothing_private(self):
        rid = self.saved_request()
        private = {"contact", "lat", "lon", "description", "peopleCount", "vulnerable", "assignedTo", "assignedSub",
                   "assignedAt", "resolvedBy", "processedAt", "priorityScore", "needType"}
        for stage in ("OPEN", "ASSIGNED", "RESOLVED"):
            if stage == "ASSIGNED":
                self.claim(rid)
            if stage == "RESOLVED":
                self.resolve(rid)
            with self.subTest(stage=stage):
                status, body = self.public_lookup(rid)
                self.assertEqual(status, 200)
                self.assertEqual(body["status"], stage)
                self.assertEqual(set(body) & private, set(), "nothing private may leave through the open route")
                self.assertTrue(body["priorityReasons"])
                self.assertEqual(body["priorityLevel"], "CRITICAL")

    def test_the_public_lookup_of_a_request_still_in_the_queue_says_pending(self):
        rid = json.loads(self.post_sos()["body"])["requestId"]
        self.assertEqual(self.public_lookup(rid), (200, {"requestId": rid, "status": "PENDING"}))

    def test_status_includes_the_saved_count_and_survives_a_database_problem(self):
        from unittest.mock import MagicMock
        self.saved_request()
        self.saved_request()
        self.api._count_cache["at"] = 0.0
        body = json.loads(self.api.handler(helpers.api_event("GET /status"), None)["body"])
        self.assertEqual(body["savedCount"], 2)

        self.api._count_cache["at"] = 0.0
        self.api._table = MagicMock()
        self.api._table.scan.side_effect = RuntimeError("database down")
        resp = self.api.handler(helpers.api_event("GET /status"), None)
        self.assertEqual(resp["statusCode"], 200, "the health check must still answer when the database is the problem")
        self.assertIsNone(json.loads(resp["body"])["savedCount"])

    def test_resolving_unknown_request_is_404(self):
        resp = self.api.handler(helpers.api_event(
            "POST /requests/{requestId}/resolve",
            path_params={"requestId": "11111111-1111-1111-1111-111111111111"}, user=helpers.responder()), None)
        self.assertEqual(resp["statusCode"], 404)

    def test_invalid_request_id_is_400(self):
        resp = self.api.handler(helpers.api_event(
            "GET /requests/{requestId}", path_params={"requestId": "../etc/passwd"}), None)
        self.assertEqual(resp["statusCode"], 400)

    def test_system_status_reports_queue_and_health(self):
        self.post_sos()
        body = json.loads(self.api.handler(helpers.api_event("GET /status"), None)["body"])
        self.assertEqual(body["queueWaiting"], 1)
        self.assertEqual(body["deadLetterCount"], 0)
        self.assertEqual(body["health"], "OK")
        self.sqs.send_message(QueueUrl=self.dlq_url, MessageBody="{}")
        body = json.loads(self.api.handler(helpers.api_event("GET /status"), None)["body"])
        self.assertEqual(body["health"], "DEGRADED")

    # ---- chaos switch ----
    def set_chaos(self, value):
        self.ssm.put_parameter(Name="/test/chaos", Type="String", Value=value, Overwrite=True)
        self.processor._chaos_cache["checked_at"] = 0.0  # skip the 10 s cache

    def test_chaos_on_makes_processor_fail_and_keeps_message_in_queue(self):
        self.post_sos()
        self.set_chaos("on")
        event = helpers.sqs_event_from_queue(self.sqs, self.queue_url)
        with self.assertRaises(self.processor.SimulatedOutage):
            self.processor.handler(event, None)
        self.assertEqual(self.ddb.scan(TableName="requests")["Count"], 0)

    def test_health_check_follows_chaos_switch(self):
        self.assertEqual(self.processor.handler({"healthcheck": True}, None), {"healthy": True})
        self.set_chaos("on")
        with self.assertRaises(self.processor.SimulatedOutage):
            self.processor.handler({"healthcheck": True}, None)
        self.set_chaos("off")
        self.assertEqual(self.processor.handler({"healthcheck": True}, None), {"healthy": True})

    def test_requests_survive_an_outage_and_are_saved_after_recovery(self):
        ids = {json.loads(self.post_sos()["body"])["requestId"] for _ in range(3)}
        self.set_chaos("on")
        event = helpers.sqs_event_from_queue(self.sqs, self.queue_url)
        with self.assertRaises(self.processor.SimulatedOutage):
            self.processor.handler(event, None)
        self.set_chaos("off")
        self.processor.handler(event, None)  # the retried delivery
        saved = {i["requestId"]["S"] for i in self.ddb.scan(TableName="requests")["Items"]}
        self.assertEqual(saved, ids)


if __name__ == "__main__":
    unittest.main()
