"""ResQLink recovery Lambda: the "self-healing" part.

Runs every minute (EventBridge schedule) and immediately when the dead-letter
queue alarm fires (EventBridge rule on the CloudWatch alarm).

Logic:
  1. Is anything sitting in the dead-letter queue? If not, do nothing.
  2. Ask the processor Lambda if it is healthy again (a real health check).
  3. If it is healthy, redrive the dead-letter messages back to the main
     queue so they get processed. If not, wait and try again next minute.

No human has to run a command. Failed requests are replayed automatically
once the system can handle them.
"""

import json
import logging
import os

import boto3
from botocore.exceptions import ClientError

logger = logging.getLogger()
logger.setLevel(logging.INFO)

DLQ_URL = os.environ["DLQ_URL"]
DLQ_ARN = os.environ["DLQ_ARN"]
QUEUE_ARN = os.environ["QUEUE_ARN"]
PROCESSOR_FUNCTION = os.environ["PROCESSOR_FUNCTION"]
OPS_TOPIC_ARN = os.environ.get("OPS_TOPIC_ARN", "")

_sqs = boto3.client("sqs")
_lambda = boto3.client("lambda")
_sns = boto3.client("sns")


def _dlq_depth():
    attrs = _sqs.get_queue_attributes(
        QueueUrl=DLQ_URL, AttributeNames=["ApproximateNumberOfMessages"]
    )["Attributes"]
    return int(attrs["ApproximateNumberOfMessages"])


def _processor_healthy():
    """Invoke the processor's health check. Returns (healthy, reason)."""
    try:
        resp = _lambda.invoke(
            FunctionName=PROCESSOR_FUNCTION,
            InvocationType="RequestResponse",
            Payload=json.dumps({"healthcheck": True}).encode(),
        )
    except ClientError as err:
        return False, f"could not invoke processor: {err.response['Error']['Code']}"
    if "FunctionError" in resp:
        detail = resp["Payload"].read().decode("utf-8", "replace")[:300]
        return False, f"processor reported an error: {detail}"
    return True, "ok"


def _redrive_running():
    tasks = _sqs.list_message_move_tasks(SourceArn=DLQ_ARN, MaxResults=1).get("Results", [])
    return bool(tasks) and tasks[0].get("Status") in ("RUNNING", "CANCELLING")


def _notify(subject, message):
    if not OPS_TOPIC_ARN:
        return
    try:
        _sns.publish(TopicArn=OPS_TOPIC_ARN, Subject=subject[:100], Message=message)
    except Exception:
        logger.exception("could not send ops notification")


def handler(event, context):
    depth = _dlq_depth()
    if depth == 0:
        logger.info("dead-letter queue is empty, nothing to recover")
        return {"action": "none", "deadLetterCount": 0}

    healthy, reason = _processor_healthy()
    if not healthy:
        logger.warning("%d message(s) in DLQ but processor is not healthy yet: %s", depth, reason)
        return {"action": "waiting", "deadLetterCount": depth, "reason": reason}

    if _redrive_running():
        logger.info("a redrive is already running, not starting another")
        return {"action": "redrive-in-progress", "deadLetterCount": depth}

    _sqs.start_message_move_task(SourceArn=DLQ_ARN, DestinationArn=QUEUE_ARN)
    logger.info("processor healthy again: redriving %d message(s) from the DLQ", depth)
    _notify(
        "ResQLink auto-recovery started",
        f"The processor is healthy again. Replaying {depth} failed SOS request(s) "
        "from the dead-letter queue. No requests were lost.",
    )
    return {"action": "redrive-started", "deadLetterCount": depth}
