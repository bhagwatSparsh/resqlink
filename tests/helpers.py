"""Shared helpers: load each Lambda's app.py under its own module name
(they are all called app.py) and build fake AWS resources with moto."""

import importlib.util
import json
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def load_lambda(name):
    """Import src/<name>/app.py as module 'lambda_<name>'.

    The Lambda's own folder is put on sys.path first so that
    `from scoring import ...` works the same way it does on AWS.
    """
    folder = ROOT / "src" / name
    sys.path.insert(0, str(folder))
    try:
        spec = importlib.util.spec_from_file_location(f"lambda_{name}", folder / "app.py")
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
    finally:
        sys.path.remove(str(folder))
    return module


def fake_aws_credentials():
    os.environ.update(
        AWS_ACCESS_KEY_ID="testing",
        AWS_SECRET_ACCESS_KEY="testing",
        AWS_SESSION_TOKEN="testing",
        AWS_DEFAULT_REGION="ap-south-1",
    )


def responder(name="Priya", sub=None, groups="[Responders]", email=None):
    """The claims API Gateway passes on after it has checked a sign-in token."""
    claims = {"sub": sub or f"sub-{name.lower().replace(' ', '-')}", "email": email or f"{name.lower()}@example.org"}
    if name:
        claims["name"] = name
    if groups is not None:
        claims["cognito:groups"] = groups
    return claims


def control_room(name="Dispatcher", **kw):
    return responder(name, groups="[ControlRoom]", **kw)


def api_event(route_key, body=None, path_params=None, query=None, user=None):
    """An API Gateway event. `user` = the token claims of a signed-in responder (None = not signed in)."""
    event = {
        "routeKey": route_key,
        "body": json.dumps(body) if body is not None else None,
        "pathParameters": path_params,
        "queryStringParameters": query,
    }
    if user is not None:
        event["requestContext"] = {"authorizer": {"jwt": {"claims": user}}}
    return event


def sqs_event_from_queue(sqs, queue_url, max_messages=10):
    """Pull messages from the fake queue and wrap them like Lambda's SQS event."""
    resp = sqs.receive_message(QueueUrl=queue_url, MaxNumberOfMessages=max_messages)
    return {
        "Records": [
            {"messageId": m["MessageId"], "body": m["Body"], "receiptHandle": m["ReceiptHandle"]}
            for m in resp.get("Messages", [])
        ]
    }
