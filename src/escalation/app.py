"""ResQLink escalation Lambda: "has nobody taken this yet?"

Runs every minute (EventBridge schedule). A CRITICAL request that is still OPEN
(nobody has pressed "I'll take this") ESCALATE_AFTER_MINUTES after responders
could first see it gets one more email on the responder topic, so it cannot be
forgotten while everyone is busy.

How it stays safe:
  * Each request is escalated at most once. Before sending, the function marks
    the request (`escalatedAt`) with a DynamoDB conditional update that only
    succeeds while the request is still OPEN and not yet marked. If a responder
    takes it in the same second, or two runs overlap, only one of them wins.
  * If the email cannot be sent, the mark is removed again, so the next minute
    tries again instead of silently losing the alert.
  * At most MAX_ALERTS_PER_RUN emails go out in one run, so a bad minute cannot
    flood anyone's inbox. The rest wait for the next run.
  * It only reads requests that are already saved. A request still waiting in
    the queue is covered by the dead-letter-queue alarm and the recovery function.

The time is counted from `processedAt` (when the system saved the request and
responders could see it), not from the phone's clock, so a phone that was
offline for hours does not cause an instant alert.
"""

import logging
import os
from datetime import datetime, timedelta, timezone

import boto3
from boto3.dynamodb.conditions import Attr
from botocore.exceptions import ClientError

logger = logging.getLogger()
logger.setLevel(logging.INFO)

TABLE_NAME = os.environ["TABLE_NAME"]
TOPIC_ARN = os.environ.get("RESPONDER_TOPIC_ARN", "")
DEFAULT_MINUTES = 10
MAX_ALERTS_PER_RUN = 10
MAX_SCAN_PAGES = 50  # the request records are small, so one page is about 1,500 of them

_table = boto3.resource("dynamodb").Table(TABLE_NAME)
_sns = boto3.client("sns")


def _minutes():
    """How long a critical request may sit untaken. A bad setting falls back to the default."""
    try:
        value = int(os.environ.get("ESCALATE_AFTER_MINUTES", DEFAULT_MINUTES))
    except (TypeError, ValueError):
        return DEFAULT_MINUTES
    return value if 1 <= value <= 1440 else DEFAULT_MINUTES


def _now():
    return datetime.now(timezone.utc)


def _stamp(moment):
    # the same format the processor writes, so text comparison in DynamoDB sorts by time
    return moment.isoformat(timespec="seconds")


def _is_conditional_failure(err):
    return err.response["Error"]["Code"] == "ConditionalCheckFailedException"


def _due_requests(cutoff):
    """CRITICAL requests still OPEN, saved before `cutoff`, not escalated yet. Oldest first."""
    found, kwargs = [], {
        "FilterExpression": (
            Attr("status").eq("OPEN")
            & Attr("priorityLevel").eq("CRITICAL")
            & Attr("processedAt").lt(cutoff)
            & Attr("escalatedAt").not_exists()
        )
    }
    for _ in range(MAX_SCAN_PAGES):
        page = _table.scan(**kwargs)
        found.extend(page["Items"])
        if "LastEvaluatedKey" not in page:
            break
        kwargs["ExclusiveStartKey"] = page["LastEvaluatedKey"]
    found.sort(key=lambda i: str(i.get("processedAt", "")))
    return found


def _waited_minutes(item, now, fallback):
    try:
        saved = datetime.fromisoformat(str(item["processedAt"]))
        return max(fallback, int((now - saved).total_seconds() // 60))
    except (KeyError, ValueError):
        return fallback


def _plain(text, limit):
    """Subject lines must be plain one-line ASCII."""
    return "".join(ch for ch in str(text) if 32 <= ord(ch) < 127)[:limit]


def _email(item, waited):
    lat, lon = item.get("lat"), item.get("lon")
    subject = _plain(f"[ESCALATION] CRITICAL {item.get('needType', '')} SOS still untaken", 100)
    message = (
        f"Nobody has taken this CRITICAL request for {waited} minutes.\n\n"
        f"Need: {item.get('needType')} (score {item.get('priorityScore')})\n"
        f"People affected: {item.get('peopleCount')}\n"
        f"Details: {item.get('description') or 'none given'}\n"
        f"Contact: {item.get('contact') or 'none given'}\n"
        f"Photo: {'attached (open the dashboard to see it)' if item.get('hasPhoto') else 'none'}\n"
        f"Map: https://www.google.com/maps?q={lat},{lon}\n"
        f"Request ID: {item.get('requestId')}\n\n"
        "Open the responder dashboard and press \"I'll take this\", or phone a volunteer."
    )
    return subject, message


def _mark(request_id, stamp):
    """Claim the right to alert for this request. False if it was taken or already alerted."""
    try:
        _table.update_item(
            Key={"requestId": request_id},
            UpdateExpression="SET escalatedAt = :now",
            ConditionExpression="#s = :open AND attribute_not_exists(escalatedAt)",
            ExpressionAttributeNames={"#s": "status"},
            ExpressionAttributeValues={":open": "OPEN", ":now": stamp},
        )
        return True
    except ClientError as err:
        if _is_conditional_failure(err):
            return False
        raise


def _unmark(request_id, stamp):
    try:
        _table.update_item(
            Key={"requestId": request_id},
            UpdateExpression="REMOVE escalatedAt",
            ConditionExpression="escalatedAt = :now",
            ExpressionAttributeValues={":now": stamp},
        )
    except Exception:
        logger.exception("could not undo the escalation mark on %s", request_id)


def _escalate(item, now, minutes):
    request_id = item["requestId"]
    stamp = _stamp(now)
    if not _mark(request_id, stamp):
        return "skipped"  # taken in the meantime, or another run got there first
    subject, message = _email(item, _waited_minutes(item, now, minutes))
    try:
        _sns.publish(TopicArn=TOPIC_ARN, Subject=subject, Message=message)
    except Exception:
        logger.exception("could not send the escalation for %s; will try again next minute", request_id)
        _unmark(request_id, stamp)
        return "failed"
    logger.info("escalated %s", request_id)
    return "sent"


def handler(event, context):
    if not TOPIC_ARN:
        logger.info("no responder topic configured, nothing to do")
        return {"action": "none"}

    now = _now()
    minutes = _minutes()
    due = _due_requests(_stamp(now - timedelta(minutes=minutes)))
    counts = {"sent": 0, "failed": 0, "skipped": 0}
    for item in due[:MAX_ALERTS_PER_RUN]:
        try:
            outcome = _escalate(item, now, minutes)
        except Exception:  # one bad record must not stop the others; the next run tries again
            logger.exception("could not escalate %s", item.get("requestId"))
            outcome = "failed"
        counts[outcome] += 1
    if len(due) > MAX_ALERTS_PER_RUN:
        logger.warning("%d requests are due; sent at most %d now, the rest wait for the next run",
                       len(due), MAX_ALERTS_PER_RUN)
    logger.info("escalation check: %d due, %s", len(due), counts)
    return {"action": "checked", "due": len(due), **counts}
