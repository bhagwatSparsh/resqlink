"""Volunteer sign-up and approval, over fake AWS (moto): DynamoDB for the waiting list, Cognito for the accounts.

The rules being protected:
  * anyone may ask, but the reply never reveals anything and the form cannot be used to probe for accounts;
  * only the control room can see the waiting list or decide;
  * approving makes a Responders account (never a control-room one) with a one-time password that is shown once
    and kept nowhere, and only one control-room user can win an approval.
"""

import hashlib
import json
import logging
import os
import re
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from unittest import mock

import boto3
from botocore.exceptions import ClientError
from moto import mock_aws

import helpers

VOLUNTEER = {"name": "Asha Nair", "email": "Asha.Nair@Example.org", "phone": "+91 98765-43210",
             "area": "Peelamedu, Coimbatore", "note": "I have a boat and a first-aid certificate.", "consent": True}
CONTROL = helpers.control_room("Dispatcher")
PRIYA = helpers.responder("Priya")


def body_of(response):
    return json.loads(response["body"])


class VolunteerBase(unittest.TestCase):
    def setUp(self):
        helpers.fake_aws_credentials()
        self.moto = mock_aws()  # started by hand: the tests live in subclasses, which a class decorator would not cover
        self.moto.start()
        self.addCleanup(self.moto.stop)
        self.ddb = boto3.client("dynamodb")
        self.cognito = boto3.client("cognito-idp")
        for name, key in (("requests", "requestId"), ("volunteers", "volunteerId")):
            self.ddb.create_table(TableName=name, BillingMode="PAY_PER_REQUEST",
                                  AttributeDefinitions=[{"AttributeName": key, "AttributeType": "S"}],
                                  KeySchema=[{"AttributeName": key, "KeyType": "HASH"}])
        self.pool = self.cognito.create_user_pool(
            PoolName="t", UsernameAttributes=["email"],
            Policies={"PasswordPolicy": {"MinimumLength": 10, "RequireLowercase": True, "RequireUppercase": True,
                                         "RequireNumbers": True, "RequireSymbols": False}})["UserPool"]["Id"]
        for group in ("Responders", "ControlRoom"):
            self.cognito.create_group(UserPoolId=self.pool, GroupName=group)
        sqs = boto3.client("sqs")
        queue = sqs.create_queue(QueueName="q")["QueueUrl"]
        dlq = sqs.create_queue(QueueName="d")["QueueUrl"]
        os.environ.update(TABLE_NAME="requests", QUEUE_URL=queue, DLQ_URL=dlq, VOLUNTEERS_TABLE="volunteers", USER_POOL_ID=self.pool)
        self.api = helpers.load_lambda("api")

    # ---- helpers ----
    def call(self, route, body=None, user=None, volunteer_id=None):
        params = {"volunteerId": volunteer_id} if volunteer_id else None
        return self.api.handler(helpers.api_event(route, body, path_params=params, user=user), None)

    def apply(self, **changes):
        data = {**VOLUNTEER, **changes}
        return self.call("POST /volunteers", {k: v for k, v in data.items() if v is not None})

    def stored(self):
        return {i["volunteerId"]: i for i in boto3.resource("dynamodb").Table("volunteers").scan()["Items"]}

    def vid(self, email="asha.nair@example.org"):
        return hashlib.sha256(email.encode()).hexdigest()[:24]

    def approve(self, volunteer_id=None, user=CONTROL):
        return self.call("POST /volunteers/{volunteerId}/approve", user=user, volunteer_id=volunteer_id or self.vid())

    def decline(self, volunteer_id=None, user=CONTROL):
        return self.call("POST /volunteers/{volunteerId}/decline", user=user, volunteer_id=volunteer_id or self.vid())

    def groups(self, email):
        return {g["GroupName"] for g in self.cognito.admin_list_groups_for_user(UserPoolId=self.pool, Username=email)["Groups"]}

    def user(self, email):
        found = self.cognito.admin_get_user(UserPoolId=self.pool, Username=email)
        return {a["Name"]: a["Value"] for a in found["UserAttributes"]}, found


class ApplyTests(VolunteerBase):
    def test_a_good_request_is_kept_as_pending_and_nothing_private_is_shown_back(self):
        r = self.apply()
        self.assertEqual(r["statusCode"], 202)
        reply = body_of(r)
        self.assertEqual(set(reply), {"status", "message"})
        self.assertNotIn("asha", r["body"].lower())
        record = self.stored()[self.vid()]
        self.assertEqual((record["status"], record["name"], record["email"], record["phone"], record["area"]),
                         ("PENDING", "Asha Nair", "asha.nair@example.org", "+919876543210", "Peelamedu, Coimbatore"))
        self.assertAlmostEqual(int(record["expiresAt"]) - time.time(), self.api.PENDING_KEPT_SECONDS, delta=30)

    def test_no_sign_in_is_needed(self):
        self.assertEqual(self.call("POST /volunteers", VOLUNTEER, user=None)["statusCode"], 202)

    def test_bad_input_is_refused_with_a_reason_and_nothing_is_stored(self):
        cases = {
            "no name": {"name": ""}, "one-letter name": {"name": "A"}, "digits only name": {"name": "12345"},
            "long name": {"name": "x" * 41}, "no email": {"email": ""}, "bad email": {"email": "asha@"},
            "email with spaces": {"email": "a b@example.org"}, "long email": {"email": "a" * 120 + "@example.org"},
            "no phone": {"phone": ""}, "letters in phone": {"phone": "call me"}, "short phone": {"phone": "12345"},
            "no area": {"area": ""}, "long area": {"area": "x" * 81}, "long note": {"note": "x" * 201},
            "no consent": {"consent": None}, "consent false": {"consent": False}, "consent as text": {"consent": "yes"},
        }
        for label, change in cases.items():
            with self.subTest(label):
                self.assertEqual(self.apply(**change)["statusCode"], 400, label)
        self.assertEqual(self.stored(), {})

    def test_the_body_must_be_a_json_object(self):
        for raw in ("not json", "[1, 2]", "null", ""):
            with self.subTest(raw=raw):
                event = helpers.api_event("POST /volunteers")
                event["body"] = raw
                self.assertEqual(self.api.handler(event, None)["statusCode"], 400)

    def test_asking_twice_keeps_the_first_entry_and_gives_the_same_reply(self):
        first = self.apply()
        second = self.apply(email="ASHA.NAIR@example.org", name="Someone Else", phone="9000000000")
        self.assertEqual(first["body"], second["body"])
        self.assertEqual(len(self.stored()), 1)
        self.assertEqual(self.stored()[self.vid()]["name"], "Asha Nair")

    def test_the_reply_is_the_same_for_an_email_that_already_has_an_account_or_was_declined(self):
        self.cognito.admin_create_user(UserPoolId=self.pool, Username="have@example.org", MessageAction="SUPPRESS",
                                       UserAttributes=[{"Name": "email", "Value": "have@example.org"}])
        replies = {self.apply(email="have@example.org")["body"], self.apply(email="new@example.org")["body"]}
        self.apply()
        self.decline()
        replies.add(self.apply()["body"])
        self.assertEqual(len(replies), 1, "the form must not reveal who already has an account or was declined")
        self.assertEqual(self.stored()[self.vid()]["status"], "DECLINED")

    def test_a_hidden_box_that_only_scripts_fill_in_is_a_trap(self):
        r = self.apply(website="http://spam.example", email="not even an email")
        self.assertEqual(r["statusCode"], 202)
        self.assertEqual(self.stored(), {})

    def test_what_the_visitor_cannot_choose(self):
        self.apply(status="APPROVED", volunteerId="x" * 24, expiresAt=1, role="ControlRoom", decidedBy="me")
        record = self.stored()[self.vid()]
        self.assertEqual(record["status"], "PENDING")
        self.assertFalse({"role", "decidedBy"} & set(record))
        self.assertGreater(int(record["expiresAt"]), time.time() + 1000)

    def test_a_flood_of_fake_requests_cannot_fill_the_table(self):
        self.api.MAX_WAITING_VOLUNTEERS = 3
        for n in range(3):
            self.assertEqual(self.apply(email=f"v{n}@example.org")["statusCode"], 202)
        refused = self.apply(email="late@example.org")
        self.assertEqual(refused["statusCode"], 503)
        self.assertIn("try again later", body_of(refused)["error"])
        self.decline(self.vid("v0@example.org"))
        self.assertEqual(self.apply(email="late@example.org")["statusCode"], 202, "decided requests do not count as waiting")

    def test_it_says_so_when_sign_up_is_not_set_up(self):
        self.api.VOLUNTEERS_TABLE = ""
        for route, user in (("POST /volunteers", None), ("GET /volunteers", CONTROL)):
            self.assertEqual(self.call(route, VOLUNTEER if route.startswith("POST") else None, user=user)["statusCode"], 503)

    def test_text_is_cleaned(self):
        self.apply(name="  Asha \n  Nair\t", area="  Peelamedu   \u0007 Coimbatore ", note=" a\u0000b ")
        record = self.stored()[self.vid()]
        self.assertEqual((record["name"], record["area"], record["note"]), ("Asha Nair", "Peelamedu Coimbatore", "ab"))


class WaitingListTests(VolunteerBase):
    def setUp(self):
        super().setUp()
        for n, name in enumerate(["Asha Nair", "Ben Joseph", "Chitra Rao"]):
            self.apply(name=name, email=f"v{n}@example.org")
            time.sleep(1.05)  # createdAt has one-second precision

    def test_only_the_control_room_may_see_it(self):
        self.assertEqual(self.call("GET /volunteers")["statusCode"], 401)
        self.assertEqual(self.call("GET /volunteers", user=PRIYA)["statusCode"], 403)
        self.assertEqual(self.call("GET /volunteers", user=helpers.responder("Nobody", groups=None))["statusCode"], 403)
        self.assertEqual(self.call("GET /volunteers", user=CONTROL)["statusCode"], 200)

    def test_it_lists_waiting_people_oldest_first_with_just_what_is_needed(self):
        listing = body_of(self.call("GET /volunteers", user=CONTROL))
        self.assertEqual(listing["count"], 3)
        self.assertEqual([i["name"] for i in listing["items"]], ["Asha Nair", "Ben Joseph", "Chitra Rao"])
        self.assertEqual(set(listing["items"][0]), {"volunteerId", "name", "email", "phone", "area", "note", "createdAt"})

    def test_decided_requests_leave_the_list(self):
        self.approve(self.vid("v0@example.org"))
        self.decline(self.vid("v1@example.org"))
        names = [i["name"] for i in body_of(self.call("GET /volunteers", user=CONTROL))["items"]]
        self.assertEqual(names, ["Chitra Rao"])

    def test_a_stuck_approval_comes_back_after_a_couple_of_minutes_but_not_before(self):
        key = self.vid("v0@example.org")
        table = boto3.resource("dynamodb").Table("volunteers")
        table.update_item(Key={"volunteerId": key}, UpdateExpression="SET #s = :a, approvingAt = :t",
                          ExpressionAttributeNames={"#s": "status"},
                          ExpressionAttributeValues={":a": "APPROVING", ":t": self.api._now()})
        self.assertNotIn(key, [i["volunteerId"] for i in body_of(self.call("GET /volunteers", user=CONTROL))["items"]])
        table.update_item(Key={"volunteerId": key}, UpdateExpression="SET approvingAt = :t",
                          ExpressionAttributeValues={":t": "2020-01-01T00:00:00+00:00"})
        self.assertIn(key, [i["volunteerId"] for i in body_of(self.call("GET /volunteers", user=CONTROL))["items"]])


class ApproveTests(VolunteerBase):
    def setUp(self):
        super().setUp()
        self.apply()

    def test_only_the_control_room_may_decide(self):
        for action in (self.approve, self.decline):
            self.assertEqual(action(user=None)["statusCode"], 401)
            self.assertEqual(action(user=PRIYA)["statusCode"], 403)
        self.assertEqual(self.stored()[self.vid()]["status"], "PENDING")
        with self.assertRaises(ClientError):
            self.cognito.admin_get_user(UserPoolId=self.pool, Username="asha.nair@example.org")

    def test_approving_makes_a_responder_account_and_shows_a_one_time_password(self):
        r = self.approve()
        reply = body_of(r)
        self.assertEqual(r["statusCode"], 200)
        self.assertEqual((reply["status"], reply["existing"], reply["email"], reply["name"]),
                         ("APPROVED", False, "asha.nair@example.org", "Asha Nair"))
        password = reply["temporaryPassword"]
        self.assertGreaterEqual(len(password), 10)
        self.assertTrue(re.search(r"[a-z]", password) and re.search(r"[A-Z]", password) and re.search(r"[0-9]", password))
        self.assertEqual(r["headers"]["Cache-Control"], "no-store")
        attrs, found = self.user("asha.nair@example.org")
        self.assertEqual((attrs["name"], attrs["email_verified"]), ("Asha Nair", "true"))
        self.assertEqual(found["UserStatus"], "FORCE_CHANGE_PASSWORD", "they must choose their own password first")
        self.assertEqual(self.groups("asha.nair@example.org"), {"Responders"})

    def test_the_account_is_never_a_control_room_account_whatever_is_asked(self):
        self.apply(email="evil@example.org", role="ControlRoom", group="ControlRoom", name="Evil One")
        self.approve(self.vid("evil@example.org"))
        self.assertEqual(self.groups("evil@example.org"), {"Responders"})

    def test_no_email_is_sent_and_the_password_goes_to_cognito_as_a_temporary_one(self):
        with mock.patch.object(self.api, "_cognito", wraps=self.api._cognito) as spy:
            self.approve()
        kwargs = spy.admin_create_user.call_args.kwargs
        self.assertEqual(kwargs["MessageAction"], "SUPPRESS")
        self.assertNotIn("DesiredDeliveryMediums", kwargs)
        self.assertEqual(kwargs["UserPoolId"], self.pool)

    def test_the_password_is_shown_once_and_kept_nowhere(self):
        password = body_of(self.approve())["temporaryPassword"]
        everything = json.dumps(self.stored(), default=str)
        self.assertNotIn(password, everything)
        self.assertNotIn(password.replace("-", ""), everything)
        again = self.approve()
        self.assertEqual(again["statusCode"], 200)
        self.assertEqual(body_of(again), {"volunteerId": self.vid(), "status": "APPROVED"})

    def test_pressing_approve_twice_makes_one_account(self):
        with mock.patch.object(self.api, "_cognito", wraps=self.api._cognito) as spy:
            first, second = self.approve(), self.approve()
        self.assertEqual(spy.admin_create_user.call_count, 1)
        self.assertIn("temporaryPassword", body_of(first))
        self.assertNotIn("temporaryPassword", body_of(second))

    def test_the_record_keeps_who_decided_and_schedules_its_own_removal(self):
        self.approve()
        record = self.stored()[self.vid()]
        self.assertEqual((record["status"], record["decidedBy"]), ("APPROVED", "Dispatcher"))
        self.assertNotIn("approvingBy", record)
        self.assertAlmostEqual(int(record["expiresAt"]) - time.time(), self.api.DECIDED_KEPT_SECONDS, delta=30)

    def test_only_one_of_many_simultaneous_approvals_gets_the_password(self):
        with ThreadPoolExecutor(8) as pool:
            replies = list(pool.map(lambda _: self.approve(), range(8)))
        with_password = [r for r in replies if "temporaryPassword" in body_of(r)]
        self.assertEqual(len(with_password), 1, [r["statusCode"] for r in replies])
        self.assertTrue(all(r["statusCode"] in (200, 409) for r in replies))
        self.assertEqual(self.stored()[self.vid()]["status"], "APPROVED")
        self.assertEqual(self.groups("asha.nair@example.org"), {"Responders"})

    def test_someone_else_approving_right_now_means_wait(self):
        self.api._take_approval(self.vid(), {"name": "Colleague"})
        r = self.approve()
        self.assertEqual(r["statusCode"], 409)
        self.assertEqual(body_of(r)["status"], "APPROVING")
        self.assertEqual(self.stored()[self.vid()]["approvingBy"], "Colleague")

    def test_a_stuck_approval_can_be_taken_over_after_the_lock_runs_out(self):
        self.api._take_approval(self.vid(), {"name": "Colleague"})
        boto3.resource("dynamodb").Table("volunteers").update_item(
            Key={"volunteerId": self.vid()}, UpdateExpression="SET approvingAt = :t", ExpressionAttributeValues={":t": "2020-01-01T00:00:00+00:00"})
        self.assertIn("temporaryPassword", body_of(self.approve()))

    def test_decisions_are_final(self):
        self.assertEqual(self.decline()["statusCode"], 200)
        self.assertEqual(self.decline()["statusCode"], 200, "pressing Decline twice is harmless")
        r = self.approve()
        self.assertEqual((r["statusCode"], body_of(r)["status"]), (409, "DECLINED"))
        with self.assertRaises(ClientError):
            self.cognito.admin_get_user(UserPoolId=self.pool, Username="asha.nair@example.org")

    def test_an_approved_request_cannot_be_declined(self):
        self.approve()
        r = self.decline()
        self.assertEqual((r["statusCode"], body_of(r)["status"]), (409, "APPROVED"))
        self.assertEqual(self.groups("asha.nair@example.org"), {"Responders"})

    def test_unknown_and_malformed_ids(self):
        for action in (self.approve, self.decline):
            self.assertEqual(action("0" * 24)["statusCode"], 404)
            for bad in ("short", "G" * 24, "../" + "a" * 21, "A" * 24):
                self.assertEqual(action(bad)["statusCode"], 400, bad)

    def test_an_email_that_already_has_a_role_is_left_exactly_as_it_is(self):
        email = "asha.nair@example.org"
        self.cognito.admin_create_user(UserPoolId=self.pool, Username=email, MessageAction="SUPPRESS", TemporaryPassword="Orig-Passw0rd",
                                       UserAttributes=[{"Name": "email", "Value": email}, {"Name": "name", "Value": "Existing Boss"}])
        self.cognito.admin_set_user_password(UserPoolId=self.pool, Username=email, Password="Orig-Passw0rd", Permanent=True)
        self.cognito.admin_add_user_to_group(UserPoolId=self.pool, Username=email, GroupName="ControlRoom")
        r = self.approve()
        self.assertEqual(body_of(r), {"volunteerId": self.vid(), "status": "APPROVED", "existing": True})
        attrs, found = self.user(email)
        self.assertEqual((attrs["name"], found["UserStatus"]), ("Existing Boss", "CONFIRMED"))
        self.assertEqual(self.groups(email), {"ControlRoom"}, "no extra role, no password reset")
        self.assertEqual(self.stored()[self.vid()]["status"], "APPROVED")

    def test_an_account_with_no_role_is_finished_with_a_new_temporary_password(self):
        email = "asha.nair@example.org"
        self.cognito.admin_create_user(UserPoolId=self.pool, Username=email, MessageAction="SUPPRESS", TemporaryPassword="Orig-Passw0rd",
                                       UserAttributes=[{"Name": "email", "Value": email}])
        r = self.approve()
        reply = body_of(r)
        self.assertTrue(reply["existing"])
        self.assertIn("temporaryPassword", reply)
        self.assertEqual(self.groups(email), {"Responders"})

    def test_when_cognito_fails_nothing_is_lost_and_pressing_approve_again_works(self):
        with mock.patch.object(self.api, "_cognito") as broken:
            broken.admin_create_user.side_effect = ClientError({"Error": {"Code": "InternalErrorException", "Message": "boom"}}, "AdminCreateUser")
            r = self.approve()
        self.assertEqual(r["statusCode"], 502)
        self.assertNotIn("temporaryPassword", r["body"])
        self.assertEqual(self.stored()[self.vid()]["status"], "PENDING")
        self.assertIn("temporaryPassword", body_of(self.approve()))

    def test_when_the_role_cannot_be_given_the_retry_finishes_the_job(self):
        real = self.api._cognito
        with mock.patch.object(self.api, "_cognito", wraps=real) as flaky:
            flaky.admin_add_user_to_group.side_effect = ClientError({"Error": {"Code": "InternalErrorException", "Message": "boom"}}, "AdminAddUserToGroup")
            self.assertEqual(self.approve()["statusCode"], 502)
        self.assertEqual(self.groups("asha.nair@example.org"), set())
        self.assertEqual(self.stored()[self.vid()]["status"], "PENDING")
        retry = body_of(self.approve())
        self.assertIn("temporaryPassword", retry)
        self.assertEqual(self.groups("asha.nair@example.org"), {"Responders"})

    def test_if_only_the_bookkeeping_fails_the_password_is_still_shown(self):
        with mock.patch.object(self.api, "_finish_approval", side_effect=RuntimeError("db hiccup")):
            r = self.approve()
        self.assertEqual(r["statusCode"], 200)
        self.assertIn("temporaryPassword", body_of(r))
        self.assertEqual(self.groups("asha.nair@example.org"), {"Responders"})

    def test_logs_never_contain_the_password_or_the_person(self):
        with self.assertLogs(level="INFO") as logs, mock.patch.object(self.api, "_cognito", wraps=self.api._cognito) as flaky:
            logging.getLogger().info("start")
            flaky.admin_add_user_to_group.side_effect = ClientError({"Error": {"Code": "InternalErrorException", "Message": "boom"}}, "AdminAddUserToGroup")
            self.approve()
            flaky.admin_add_user_to_group.side_effect = None  # the second try goes through
            password = body_of(self.approve())["temporaryPassword"]
        text = "\n".join(logs.output)
        self.assertNotIn(password, text)
        self.assertNotIn("asha", text.lower())


class FirstSignInTests(VolunteerBase):
    def test_the_temporary_password_signs_in_but_must_be_changed(self):
        client = self.cognito.create_user_pool_client(UserPoolId=self.pool, ClientName="web", GenerateSecret=False,
                                                      ExplicitAuthFlows=["ALLOW_USER_PASSWORD_AUTH", "ALLOW_REFRESH_TOKEN_AUTH"])["UserPoolClient"]["ClientId"]
        self.apply()
        password = body_of(self.approve())["temporaryPassword"]
        result = self.cognito.initiate_auth(AuthFlow="USER_PASSWORD_AUTH", ClientId=client,
                                            AuthParameters={"USERNAME": "asha.nair@example.org", "PASSWORD": password})
        self.assertEqual(result["ChallengeName"], "NEW_PASSWORD_REQUIRED")
        self.assertNotIn("AuthenticationResult", result)


class TemporaryPasswordTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        helpers.fake_aws_credentials()
        sqs_env = {"TABLE_NAME": "t", "QUEUE_URL": "q", "DLQ_URL": "d"}
        with mock.patch.dict(os.environ, sqs_env):
            cls.api = helpers.load_lambda("api")

    def test_every_password_meets_the_pool_rules_and_can_be_read_over_the_phone(self):
        seen = set()
        for _ in range(300):
            p = self.api._temporary_password()
            seen.add(p)
            self.assertRegex(p, r"^[A-Za-z0-9]{4}-[A-Za-z0-9]{4}-[A-Za-z0-9]{4}$")
            self.assertTrue(re.search(r"[a-z]", p) and re.search(r"[A-Z]", p) and re.search(r"[0-9]", p), p)
            self.assertFalse(set("0OIl1") & set(p), p)
        self.assertEqual(len(seen), 300, "passwords must not repeat")

    def test_it_uses_a_cryptographic_random_source(self):
        text = (helpers.ROOT / "src" / "api" / "app.py").read_text(encoding="utf-8")
        section = text[text.index("def _temporary_password"):text.index("def approve_volunteer")]
        self.assertIn("secrets.", section)
        self.assertNotIn("random.", section.replace("secrets.SystemRandom", ""))


if __name__ == "__main__":
    unittest.main()
