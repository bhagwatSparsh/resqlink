"""Photos that come with an SOS, over fake AWS (moto).

The rules being protected:
  * a photo never stops an SOS: whatever is wrong with it, the SOS is still queued and the reply says what happened;
  * only a small, real JPEG is kept (size, type and pixel size are checked from the bytes, not from what the sender says);
  * a day's allowance caps how much can be stored, so an open form cannot run up a bill;
  * only signed-in responders can see a photo; the open lookup and the queue never carry the picture.
"""

import base64
import json
import logging
import os
import time
import unittest
from unittest import mock

import boto3
from botocore.exceptions import ClientError
from moto import mock_aws

import helpers

SOS = {"needType": "rescue", "lat": 11.0168, "lon": 76.9558, "peopleCount": 4, "vulnerable": True,
       "description": "Water is rising, we are on the roof", "contact": "9999999999"}
REQUEST_ID = "0b7c1d52-6f34-4c0e-9d1a-3a5e8f2b7c10"
PRIYA = helpers.responder("Priya")
CONTROL = helpers.control_room("Dispatcher")
NO_ROLE = helpers.responder("Guest", groups=None)


def fake_jpeg(width=800, height=600, padding=3000, marker=b"\xff\xc0"):
    """The smallest thing that is a JPEG as far as the header goes (the picture data is just filler)."""
    app0 = b"\xff\xe0\x00\x10JFIF\x00\x01\x01\x00\x00\x01\x00\x01\x00\x00"
    sof = marker + (17).to_bytes(2, "big") + b"\x08" + height.to_bytes(2, "big") + width.to_bytes(2, "big") + \
        b"\x03\x01\x22\x00\x02\x11\x01\x03\x11\x01"
    scan = b"\xff\xda\x00\x08\x01\x01\x00\x00\x3f\x00"
    return b"\xff\xd8" + app0 + sof + scan + b"\x00" * padding + b"\xff\xd9"


def b64(data):
    return base64.b64encode(data).decode()


def body_of(response):
    return json.loads(response["body"])


class PhotoBase(unittest.TestCase):
    def setUp(self):
        helpers.fake_aws_credentials()
        self.moto = mock_aws()  # started by hand: the tests live in subclasses, which a class decorator would not cover
        self.moto.start()
        self.addCleanup(self.moto.stop)
        self.ddb = boto3.client("dynamodb")
        self.sqs = boto3.client("sqs")
        for name in ("requests", "photos"):
            self.ddb.create_table(TableName=name, BillingMode="PAY_PER_REQUEST",
                                  AttributeDefinitions=[{"AttributeName": "requestId", "AttributeType": "S"}],
                                  KeySchema=[{"AttributeName": "requestId", "KeyType": "HASH"}])
        self.queue = self.sqs.create_queue(QueueName="q")["QueueUrl"]
        dlq = self.sqs.create_queue(QueueName="d")["QueueUrl"]
        os.environ.update(TABLE_NAME="requests", QUEUE_URL=self.queue, DLQ_URL=dlq, PHOTOS_TABLE="photos")
        self.api = helpers.load_lambda("api")

    # ---- helpers ----
    def send(self, photo="__none__", **changes):
        body = {**SOS, "requestId": REQUEST_ID, **changes}
        if photo != "__none__":
            body["photo"] = photo
        return self.api.handler(helpers.api_event("POST /sos", body), None)

    def queued(self):
        messages = self.sqs.receive_message(QueueUrl=self.queue, MaxNumberOfMessages=10, VisibilityTimeout=0).get("Messages", [])
        return [json.loads(m["Body"]) for m in messages]

    def stored(self):
        return {i["requestId"]: i for i in boto3.resource("dynamodb").Table("photos").scan()["Items"]}

    def photo_items(self):
        return {k: v for k, v in self.stored().items() if not k.startswith("#")}

    def get_photo(self, request_id=REQUEST_ID, user=PRIYA):
        return self.api.handler(helpers.api_event("GET /requests/{requestId}/photo", path_params={"requestId": request_id}, user=user), None)


class SendingAPhotoTests(PhotoBase):
    def test_a_good_photo_is_kept_and_the_sos_says_so(self):
        jpeg = fake_jpeg()
        r = self.send(b64(jpeg))
        self.assertEqual(r["statusCode"], 202)
        reply = body_of(r)
        self.assertEqual((reply["status"], reply["photo"]), ("QUEUED", "attached"))
        self.assertNotIn("photoNote", reply)
        item = self.photo_items()[REQUEST_ID]
        self.assertEqual(bytes(item["data"].value), jpeg)
        self.assertEqual((item["contentType"], int(item["width"]), int(item["height"])), ("image/jpeg", 800, 600))
        self.assertAlmostEqual(int(item["expiresAt"]) - time.time(), self.api.PHOTO_KEPT_SECONDS, delta=30)

    def test_the_queue_only_carries_a_flag_never_the_picture(self):
        self.send(b64(fake_jpeg()))
        messages = self.sqs.receive_message(QueueUrl=self.queue, MaxNumberOfMessages=10).get("Messages", [])
        self.assertEqual(len(messages), 1)
        body = json.loads(messages[0]["Body"])
        self.assertIs(body["hasPhoto"], True)
        self.assertNotIn("photo", body)
        self.assertLess(len(messages[0]["Body"]), 2000)

    def test_an_sos_without_a_photo_is_exactly_as_before(self):
        for photo in ("__none__", None, ""):
            with self.subTest(photo=photo):
                r = self.send(photo)
                self.assertEqual(r["statusCode"], 202)
                self.assertNotIn("photo", body_of(r))
        self.assertFalse(self.photo_items())
        self.assertTrue(all("hasPhoto" not in m for m in self.queued()))

    def test_a_photo_that_cannot_be_read_does_not_stop_the_sos(self):
        bad = {
            "not base64": "this is !!! not base64",
            "not text": 12345,
            "a list": ["a"],
            "a png": b64(b"\x89PNG\r\n\x1a\n" + b"\x00" * 500),
            "a web page": b64(b"<html><script>alert(1)</script></html>"),
            "an svg": b64(b"<svg xmlns='http://www.w3.org/2000/svg'><script>alert(1)</script></svg>"),
            "too short": b64(b"\xff\xd8"),
            "a jpeg with no size": b64(b"\xff\xd8\xff\xe0\x00\x10JFIF\x00\x01\x01\x00\x00\x01\x00\x01\x00\x00\xff\xd9"),
            "no start marker": b64(b"GI" + fake_jpeg()[2:]),
            "stray characters inside the base64": b64(fake_jpeg())[:100] + "!!!" + b64(fake_jpeg())[100:],
            "a cut-off header": b64(fake_jpeg()[:25]),
            "a cut-off picture": b64(fake_jpeg()[:-1]),
            "a cut-off picture, longer": b64(fake_jpeg(padding=5000)[:3000]),
        }
        for name, photo in bad.items():
            with self.subTest(name):
                r = self.send(photo)
                self.assertEqual(r["statusCode"], 202, name)
                reply = body_of(r)
                self.assertEqual(reply["status"], "QUEUED")
                self.assertEqual(reply["photo"], "not_attached")
                self.assertTrue(reply["photoNote"])
        self.assertFalse(self.photo_items())
        waiting = self.sqs.get_queue_attributes(QueueUrl=self.queue, AttributeNames=["ApproximateNumberOfMessages"])["Attributes"]
        self.assertEqual(int(waiting["ApproximateNumberOfMessages"]), len(bad), "every SOS was queued")
        self.assertTrue(all("hasPhoto" not in m for m in self.queued()))

    def test_size_limit(self):
        limit = self.api.PHOTO_MAX_BYTES
        ok = fake_jpeg(padding=limit - len(fake_jpeg(padding=0)))
        self.assertEqual(len(ok), limit)
        self.assertEqual(body_of(self.send(b64(ok)))["photo"], "attached")
        too_big = fake_jpeg(padding=limit - len(fake_jpeg(padding=0)) + 1)
        r = self.send(b64(too_big), requestId="1b7c1d52-6f34-4c0e-9d1a-3a5e8f2b7c10")
        self.assertEqual(r["statusCode"], 202)
        self.assertEqual(body_of(r)["photo"], "not_attached")
        self.assertIn("too large", body_of(r)["photoNote"])
        self.assertEqual(list(self.photo_items()), [REQUEST_ID])

    def test_a_huge_picture_in_a_tiny_file_is_refused_by_its_header(self):
        side = self.api.PHOTO_MAX_SIDE
        cases = {"wide": (side + 1, 100), "tall": (100, side + 1), "enormous": (60000, 60000), "no width": (0, 100), "no height": (100, 0)}
        for name, (w, h) in cases.items():
            with self.subTest(name):
                reply = body_of(self.send(b64(fake_jpeg(w, h))))
                self.assertEqual(reply["photo"], "not_attached", name)
        self.assertEqual(body_of(self.send(b64(fake_jpeg(side, side)), requestId="2b7c1d52-6f34-4c0e-9d1a-3a5e8f2b7c10"))["photo"], "attached")

    def test_zero_padding_after_the_end_of_the_picture_is_tolerated(self):
        self.assertEqual(body_of(self.send(b64(fake_jpeg() + b"\x00\x00\x00")))["photo"], "attached")

    def test_the_other_kinds_of_jpeg_header_are_understood(self):
        for marker in (b"\xff\xc0", b"\xff\xc1", b"\xff\xc2"):  # baseline, extended, progressive
            with self.subTest(marker=marker):
                self.assertEqual(self.api._jpeg_size(fake_jpeg(321, 123, marker=marker)), (321, 123))

    def test_the_header_reader_skips_tables_and_padding(self):
        dht = b"\xff\xc4\x00\x06\x00\x01\x02\x03"  # a Huffman table looks like a size marker but is not one
        data = b"\xff\xd8" + b"\xff\xff" + dht + b"\xff\xdb\x00\x04\x00\x00" + fake_jpeg(640, 480)[2:]
        self.assertEqual(self.api._jpeg_size(data), (640, 480))

    def test_the_header_reader_never_runs_off_the_end(self):
        good = fake_jpeg()
        for cut in range(0, 40):
            with self.subTest(cut=cut):
                try:
                    self.api._jpeg_size(good[:cut])
                except ValueError:
                    pass  # an error is right; anything else would escape and be a bug
        for junk in (b"", b"\xff", b"\xff\xd8\xff", b"\xff\xd8\xff\xc0\x00\x00", b"\xff\xd8\xff\xe0\x00\x01", b"\xff\xd8\xff\xc0\xff\xff"):
            with self.subTest(junk=junk):
                with self.assertRaises(ValueError):
                    self.api._jpeg_size(junk)

    def test_the_sos_fields_are_still_checked_when_a_photo_comes_with_them(self):
        r = self.send(b64(fake_jpeg()), needType="banana")
        self.assertEqual(r["statusCode"], 400)
        self.assertFalse(self.photo_items(), "nothing is kept for an SOS that is refused")
        self.assertEqual(self.queued(), [])

    def test_sending_the_same_request_again_is_safe(self):
        photo = b64(fake_jpeg())
        first, second = self.send(photo), self.send(photo)
        self.assertEqual(body_of(first)["photo"], "attached")
        self.assertEqual(body_of(second)["photo"], "attached")
        self.assertEqual(list(self.photo_items()), [REQUEST_ID])

    def test_a_retry_cannot_swap_the_picture_that_was_kept(self):
        original = fake_jpeg(padding=100)
        self.send(b64(original))
        self.send(b64(fake_jpeg(padding=9000)))
        self.assertEqual(bytes(self.photo_items()[REQUEST_ID]["data"].value), original)


class DailyAllowanceTests(PhotoBase):
    def test_after_the_days_allowance_photos_are_paused_but_sos_still_go(self):
        self.api.MAX_PHOTOS_PER_DAY = 3
        replies = []
        for n in range(5):
            replies.append(body_of(self.send(b64(fake_jpeg()), requestId=f"{n}b7c1d52-6f34-4c0e-9d1a-3a5e8f2b7c10")))
        self.assertEqual([r["photo"] for r in replies], ["attached"] * 3 + ["not_attached"] * 2)
        self.assertIn("paused for today", replies[3]["photoNote"])
        self.assertEqual(len(self.photo_items()), 3)
        self.assertEqual(len(self.queued()), 5, "all five SOS were queued")

    def test_the_counter_deletes_itself_and_cannot_be_read_as_a_photo(self):
        self.send(b64(fake_jpeg()))
        counters = {k: v for k, v in self.stored().items() if k.startswith("#day-")}
        self.assertEqual(len(counters), 1)
        counter = next(iter(counters.values()))
        self.assertEqual(int(counter["n"]), 1)
        self.assertAlmostEqual(int(counter["expiresAt"]) - time.time(), self.api.PHOTO_COUNTER_KEPT_SECONDS, delta=30)
        r = self.get_photo(next(iter(counters)))
        self.assertEqual(r["statusCode"], 400, "a counter name is not a request id")

    def test_the_allowance_is_per_day(self):
        self.api.MAX_PHOTOS_PER_DAY = 1
        self.assertEqual(body_of(self.send(b64(fake_jpeg())))["photo"], "attached")
        self.assertEqual(body_of(self.send(b64(fake_jpeg()), requestId="3b7c1d52-6f34-4c0e-9d1a-3a5e8f2b7c10"))["photo"], "not_attached")
        real = self.api.datetime

        class Tomorrow(real):
            @classmethod
            def now(cls, tz=None):
                return real.now(tz) + __import__("datetime").timedelta(days=1)

        with mock.patch.object(self.api, "datetime", Tomorrow):
            self.assertEqual(body_of(self.send(b64(fake_jpeg()), requestId="4b7c1d52-6f34-4c0e-9d1a-3a5e8f2b7c10"))["photo"], "attached")

    def test_a_rejected_photo_does_not_use_up_the_allowance(self):
        self.api.MAX_PHOTOS_PER_DAY = 1
        self.send(b64(b"<html>"), requestId="5b7c1d52-6f34-4c0e-9d1a-3a5e8f2b7c10")
        self.assertEqual(body_of(self.send(b64(fake_jpeg())))["photo"], "attached")


class WhenPhotoStorageFailsTests(PhotoBase):
    def test_a_storage_error_never_stops_the_sos(self):
        boom = ClientError({"Error": {"Code": "InternalServerError", "Message": "x"}}, "PutItem")
        with mock.patch.object(self.api._photos, "put_item", side_effect=boom):
            r = self.send(b64(fake_jpeg()))
        self.assertEqual(r["statusCode"], 202)
        reply = body_of(r)
        self.assertEqual(reply["photo"], "not_attached")
        self.assertIn("could not be saved right now", reply["photoNote"])
        self.assertTrue(self.queued() and "hasPhoto" not in self.queued()[0])

    def test_a_broken_allowance_counter_never_stops_the_sos(self):
        boom = ClientError({"Error": {"Code": "ProvisionedThroughputExceededException", "Message": "x"}}, "UpdateItem")
        with mock.patch.object(self.api._photos, "update_item", side_effect=boom):
            r = self.send(b64(fake_jpeg()))
        self.assertEqual((r["statusCode"], body_of(r)["photo"]), (202, "not_attached"))
        self.assertEqual(len(self.queued()), 1)

    def test_photos_switched_off_means_sos_only(self):
        self.api.PHOTOS_TABLE = ""
        r = self.send(b64(fake_jpeg()))
        self.assertEqual((r["statusCode"], body_of(r)["photo"]), (202, "not_attached"))
        self.assertEqual(len(self.queued()), 1)

    def test_a_queue_error_after_the_photo_was_kept_is_retried_cleanly(self):
        boom = ClientError({"Error": {"Code": "InternalError", "Message": "x"}}, "SendMessage")
        with mock.patch.object(self.api._sqs, "send_message", side_effect=boom):
            self.assertEqual(self.send(b64(fake_jpeg()))["statusCode"], 500)
        retry = self.send(b64(fake_jpeg()))
        self.assertEqual((retry["statusCode"], body_of(retry)["photo"]), (202, "attached"))
        self.assertEqual(len(self.queued()), 1)
        self.assertEqual(list(self.photo_items()), [REQUEST_ID])

    def test_the_picture_is_never_written_to_the_logs(self):
        photo = b64(fake_jpeg(padding=700))
        boom = ClientError({"Error": {"Code": "InternalServerError", "Message": "x"}}, "PutItem")
        with self.assertLogs(level=logging.INFO) as logs:
            logging.getLogger().info("start")
            with mock.patch.object(self.api._photos, "put_item", side_effect=boom):
                self.send(photo)
            self.send(b64(b"nope"), requestId="6b7c1d52-6f34-4c0e-9d1a-3a5e8f2b7c10")
        text = "\n".join(logs.output)
        self.assertNotIn(photo[:60], text)
        self.assertIn("could not keep the photo", text)


class ViewingAPhotoTests(PhotoBase):
    def setUp(self):
        super().setUp()
        self.jpeg = fake_jpeg(1024, 768, padding=5000)
        self.send(b64(self.jpeg))

    def test_a_signed_in_responder_gets_the_exact_picture(self):
        for user in (PRIYA, CONTROL):
            with self.subTest(user=user["name"]):
                r = self.get_photo(user=user)
                self.assertEqual(r["statusCode"], 200)
                body = body_of(r)
                self.assertEqual(base64.b64decode(body["data"]), self.jpeg)
                self.assertEqual((body["contentType"], body["width"], body["height"]), ("image/jpeg", 1024, 768))
                self.assertEqual(r["headers"]["Cache-Control"], "private, no-store")

    def test_nobody_else_gets_it(self):
        self.assertEqual(self.get_photo(user=None)["statusCode"], 401)
        self.assertEqual(self.get_photo(user=NO_ROLE)["statusCode"], 403)

    def test_unknown_and_malformed_ids(self):
        self.assertEqual(self.get_photo("9b7c1d52-6f34-4c0e-9d1a-3a5e8f2b7c10")["statusCode"], 404)
        for bad in ("nope", "../x", REQUEST_ID.upper(), ""):
            with self.subTest(bad=bad):
                self.assertEqual(self.get_photo(bad)["statusCode"], 400)

    def test_the_open_lookup_never_shows_the_photo_or_even_that_one_exists(self):
        boto3.resource("dynamodb").Table("requests").put_item(Item={
            "requestId": REQUEST_ID, "status": "OPEN", "priorityLevel": "HIGH", "priorityReasons": ["x"], "createdAt": "2026-10-11T10:00:00+00:00",
            "hasPhoto": True, "lat": 1, "lon": 2, "contact": "1"})
        r = self.api.handler(helpers.api_event("GET /requests/{requestId}", path_params={"requestId": REQUEST_ID}), None)
        self.assertEqual(r["statusCode"], 200)
        self.assertEqual(set(body_of(r)), {"requestId", "status", "priorityLevel", "priorityReasons", "createdAt"})

    def test_the_dashboard_list_says_which_requests_have_a_photo_without_carrying_it(self):
        boto3.resource("dynamodb").Table("requests").put_item(Item={
            "requestId": REQUEST_ID, "status": "OPEN", "priorityScore": 70, "hasPhoto": True, "createdAt": "x"})
        r = self.api.handler(helpers.api_event("GET /requests", user=PRIYA), None)
        item = body_of(r)["items"][0]
        self.assertIs(item["hasPhoto"], True)
        self.assertNotIn("data", item)
        self.assertLess(len(r["body"]), 1000)


class ProcessorTests(unittest.TestCase):
    def setUp(self):
        helpers.fake_aws_credentials()
        self.moto = mock_aws()
        self.moto.start()
        self.addCleanup(self.moto.stop)
        ddb = boto3.client("dynamodb")
        ddb.create_table(TableName="requests", BillingMode="PAY_PER_REQUEST",
                         AttributeDefinitions=[{"AttributeName": "requestId", "AttributeType": "S"}],
                         KeySchema=[{"AttributeName": "requestId", "KeyType": "HASH"}])
        os.environ.update(TABLE_NAME="requests", RESPONDER_TOPIC_ARN="arn:aws:sns:ap-south-1:123456789012:r", CHAOS_PARAM="")
        self.processor = helpers.load_lambda("processor")
        self.processor._sns = mock.MagicMock()

    def run_message(self, **extra):
        message = {**SOS, "requestId": REQUEST_ID, "createdAt": "2026-10-11T10:00:00+00:00", **extra}
        result = self.processor.handler({"Records": [{"messageId": "m1", "body": json.dumps(message)}]}, None)
        self.assertEqual(result["batchItemFailures"], [])
        return boto3.resource("dynamodb").Table("requests").get_item(Key={"requestId": REQUEST_ID})["Item"]

    def test_the_saved_request_remembers_that_it_has_a_photo(self):
        self.assertIs(self.run_message(hasPhoto=True)["hasPhoto"], True)

    def test_only_a_real_true_counts(self):
        for value in ("true", "yes", 1, "1", None, [True]):
            with self.subTest(value=value):
                boto3.resource("dynamodb").Table("requests").delete_item(Key={"requestId": REQUEST_ID})
                self.assertNotIn("hasPhoto", self.run_message(hasPhoto=value))

    def test_no_flag_means_no_field(self):
        self.assertNotIn("hasPhoto", self.run_message())

    def test_the_alert_email_says_a_photo_is_waiting(self):
        self.run_message(hasPhoto=True)
        self.assertIn("Photo: attached", self.processor._sns.publish.call_args.kwargs["Message"])
        self.processor._sns.publish.reset_mock()
        boto3.resource("dynamodb").Table("requests").delete_item(Key={"requestId": REQUEST_ID})
        self.run_message()
        self.assertIn("Photo: none", self.processor._sns.publish.call_args.kwargs["Message"])


if __name__ == "__main__":
    unittest.main()
