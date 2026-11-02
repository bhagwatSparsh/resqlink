"""ResQLink processor Lambda.

Triggered by the SQS queue. For every SOS message it:
  1. scores the priority,
  2. saves the request to DynamoDB (idempotent, so retries are safe),
  3. alerts responders through SNS if the request is CRITICAL or HIGH.

Failure handling:
  * A failed message goes back to the queue and is retried.
  * After 3 failed receives SQS moves it to the dead-letter queue (DLQ),
    so no request is ever lost.
  * The recovery Lambda later moves DLQ messages back once we are healthy.

Chaos switch (for the live demo): when the SSM parameter is "on" the whole
function fails on purpose, simulating an outage.
"""

import json
import logging
import os
import time
from datetime import datetime, timezone
from decimal import Decimal

import boto3
from botocore.exceptions import ClientError

from scoring import score_request

logger = logging.getLogger()
logger.setLevel(logging.INFO)

TABLE_NAME = os.environ["TABLE_NAME"]
RESPONDER_TOPIC_ARN = os.environ.get("RESPONDER_TOPIC_ARN", "")
CHAOS_PARAM = os.environ.get("CHAOS_PARAM", "")

ALERT_LEVELS = {"CRITICAL", "HIGH"}
CHAOS_CACHE_SECONDS = 10

_table = boto3.resource("dynamodb").Table(TABLE_NAME)
_sns = boto3.client("sns")
_ssm = boto3.client("ssm")
_chaos_cache = {"on": False, "checked_at": 0.0}


class SimulatedOutage(RuntimeError):
    """Raised on purpose when the chaos switch is on."""


def _chaos_enabled():
    """Read the chaos switch from SSM, cached for a few seconds."""
    now = time.time()
    if now - _chaos_cache["checked_at"] > CHAOS_CACHE_SECONDS:
        on = False
        if CHAOS_PARAM:
            try:
                value = _ssm.get_parameter(Name=CHAOS_PARAM)["Parameter"]["Value"]
                on = value.strip().lower() == "on"
            except Exception:  # if SSM is unreachable, fail safe: stay "off"
                logger.warning("could not read chaos switch, assuming off")
        _chaos_cache.update(on=on, checked_at=now)
    return _chaos_cache["on"]


def _check_chaos():
    if _chaos_enabled():
        raise SimulatedOutage("chaos switch is ON: simulated processing outage")


def health_check():
    """Called by the recovery Lambda to ask: are you able to work again?"""
    _check_chaos()
    _table.get_item(Key={"requestId": "__healthcheck__"})  # proves DynamoDB works
    return {"healthy": True}


def _notify_responders(item):
    if not RESPONDER_TOPIC_ARN:
        return
    lat, lon = item["lat"], item["lon"]
    message = (
        f"{item['priorityLevel']} {item['needType']} SOS "
        f"(score {item['priorityScore']})\n"
        f"People affected: {item['peopleCount']}\n"
        f"Details: {item.get('description') or 'none given'}\n"
        f"Contact: {item.get('contact') or 'none given'}\n"
        f"Photo: {'attached (open the dashboard to see it)' if item.get('hasPhoto') else 'none'}\n"
        f"Map: https://www.google.com/maps?q={lat},{lon}\n"
        f"Request ID: {item['requestId']}"
    )
    try:
        _sns.publish(
            TopicArn=RESPONDER_TOPIC_ARN,
            Subject=f"[{item['priorityLevel']}] {item['needType']} SOS"[:100],
            Message=message,
        )
    except Exception:
        # The request is already saved. A failed alert must not fail the message.
        logger.exception("could not send responder alert for %s", item["requestId"])


def _process(msg):
    result = score_request(
        msg["needType"],
        msg.get("peopleCount", 1),
        msg.get("vulnerable", False),
        msg.get("description", ""),
    )
    item = {
        "requestId": msg["requestId"],
        "createdAt": msg["createdAt"],
        "processedAt": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "needType": msg["needType"],
        "lat": Decimal(str(msg["lat"])),
        "lon": Decimal(str(msg["lon"])),
        "peopleCount": int(msg.get("peopleCount", 1)),
        "vulnerable": bool(msg.get("vulnerable", False)),
        "description": msg.get("description", ""),
        "contact": msg.get("contact", ""),
        "priorityScore": result["score"],
        "priorityLevel": result["level"],
        "priorityReasons": result["reasons"],
        "status": "OPEN",
    }
    if msg.get("hasPhoto") is True:
        item["hasPhoto"] = True  # the picture itself is in its own table; this only says it exists
    try:
        _table.put_item(Item=item, ConditionExpression="attribute_not_exists(requestId)")
    except ClientError as err:
        if err.response["Error"]["Code"] == "ConditionalCheckFailedException":
            logger.info("duplicate delivery of %s, already saved", msg["requestId"])
            return
        raise

    logger.info("saved %s as %s (%s)", item["requestId"], item["priorityLevel"], item["priorityScore"])
    if item["priorityLevel"] in ALERT_LEVELS:
        _notify_responders(item)


def handler(event, context):
    # Direct invoke from the recovery Lambda.
    if isinstance(event, dict) and event.get("healthcheck"):
        return health_check()

    # Outage simulation: the whole invocation fails, so the Lambda Errors
    # metric goes up and every message returns to the queue for a retry.
    _check_chaos()

    failures = []
    for record in event["Records"]:
        try:
            _process(json.loads(record["body"]))
        except Exception:
            logger.exception("failed to process message %s", record["messageId"])
            failures.append({"itemIdentifier": record["messageId"]})
    # Only the failed messages are retried; the rest are deleted from the queue.
    return {"batchItemFailures": failures}
