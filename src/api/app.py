"""ResQLink API Lambda (behind an HTTP API).

Routes (the first group is open to everyone; the second needs a responder sign-in,
which API Gateway checks before this code runs)

  POST /sos                            a citizen sends an SOS. It goes to the
                                       queue, never straight to the database.
                                       The phone may add requestId (a UUID, so
                                       a retry is safe) and delayedSeconds (how
                                       long it was waiting for a signal).
  GET  /requests/{requestId}           where one request stands. Only what the
                                       person who sent it needs: no phone number,
                                       no location, no responder name.
  GET  /status                         queue and dead-letter-queue depth

  An SOS may carry one small photo (a JPEG, already shrunk on the phone). It is checked,
  kept in its own table and shown only to signed-in responders. A photo problem never
  stops the SOS itself: the SOS is queued either way and the reply says what happened.

  GET  /requests                       dashboard list, highest priority first
  POST /requests/{requestId}/claim     the signed-in responder takes a request
                                       ("I'll take this"). One holder at a time.
  POST /requests/{requestId}/release   give it back (the control room may release
                                       anyone's)
  POST /requests/{requestId}/resolve   mark a request resolved
  GET  /requests/{requestId}/photo     the photo that came with a request, if any

Volunteer sign-up (so a new person can ask to become a responder, before any disaster):

  POST /volunteers                     open to everyone: "I would like to help".
                                       Stored as PENDING; nothing is shown back.
  GET  /volunteers                     control room only: the pending requests
  POST /volunteers/{id}/approve        control room only: creates the responder account
                                       with a one-time temporary password that is shown
                                       once, for the control room to pass on by phone
  POST /volunteers/{id}/decline        control room only

Who is acting comes from the sign-in token, never from the request body.
"""

import base64
import hashlib
import json
import logging
import os
import re
import secrets
import time
import uuid
from datetime import datetime, timedelta, timezone
from decimal import Decimal

import boto3
from boto3.dynamodb.conditions import Attr
from botocore.exceptions import ClientError

logger = logging.getLogger()
logger.setLevel(logging.INFO)

TABLE_NAME = os.environ["TABLE_NAME"]
QUEUE_URL = os.environ["QUEUE_URL"]
DLQ_URL = os.environ["DLQ_URL"]
VOLUNTEERS_TABLE = os.environ.get("VOLUNTEERS_TABLE", "")
USER_POOL_ID = os.environ.get("USER_POOL_ID", "")
PHOTOS_TABLE = os.environ.get("PHOTOS_TABLE", "")

NEED_TYPES = {"medical", "rescue", "water", "food", "shelter", "other"}
UUID_RE = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")
MAX_LIST_ITEMS = 1000
MAX_DELAY_SECONDS = 7 * 24 * 3600  # an SOS older than a week is not an emergency any more
RESPONDER_NAME_MAX = 40
ROLE_RESPONDER = "Responders"
ROLE_CONTROL_ROOM = "ControlRoom"
# What the person who sent a request may learn about it (and nothing else).
PUBLIC_FIELDS = ("requestId", "status", "priorityLevel", "priorityReasons", "createdAt")
COUNT_CACHE_SECONDS = int(os.environ.get("COUNT_CACHE_SECONDS", "10"))
# A responder who took a request and went silent must not block it forever:
# after this long, another responder may take it over.
STALE_CLAIM_SECONDS = int(os.environ.get("STALE_CLAIM_SECONDS", "1800"))

# Volunteer sign-up limits. People's details are kept only as long as they are needed.
VOLUNTEER_NAME_MIN, VOLUNTEER_NAME_MAX = 2, RESPONDER_NAME_MAX
VOLUNTEER_AREA_MAX = 80
VOLUNTEER_NOTE_MAX = 200
MAX_WAITING_VOLUNTEERS = 300  # a flood of fake sign-ups cannot fill the table
APPROVAL_LOCK_SECONDS = 120  # one control-room user approves a request at a time; a stuck try is free again after this
PENDING_KEPT_SECONDS = 60 * 24 * 3600
DECIDED_KEPT_SECONDS = 14 * 24 * 3600
VOLUNTEER_ID_RE = re.compile(r"^[0-9a-f]{24}$")
EMAIL_RE = re.compile(r"^[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}$")
PHONE_RE = re.compile(r"^\+?[0-9]{7,15}$")

# Photos: one small JPEG per request. The limits keep storage tiny and the bill at zero.
PHOTO_MAX_BYTES = 120 * 1024            # after shrinking on the phone a photo is about 40-100 KB
PHOTO_MAX_SIDE = 2048                   # pixels; the page makes them at most 1024
PHOTO_KEPT_SECONDS = 14 * 24 * 3600
MAX_PHOTOS_PER_DAY = int(os.environ.get("MAX_PHOTOS_PER_DAY", "300"))
PHOTO_COUNTER_KEPT_SECONDS = 3 * 24 * 3600
_SOF_MARKERS = {0xC0, 0xC1, 0xC2, 0xC3, 0xC5, 0xC6, 0xC7, 0xC9, 0xCA, 0xCB, 0xCD, 0xCE, 0xCF}

_table = boto3.resource("dynamodb").Table(TABLE_NAME)
_photos = boto3.resource("dynamodb").Table(PHOTOS_TABLE or "photos-not-set")
_volunteers = boto3.resource("dynamodb").Table(VOLUNTEERS_TABLE or "volunteers-not-set")
_sqs = boto3.client("sqs")
_cognito = boto3.client("cognito-idp")


class ValidationError(Exception):
    pass


class Unauthorized(Exception):
    """No valid sign-in."""


class Forbidden(Exception):
    """Signed in, but the account has no responder role."""


class Unavailable(Exception):
    """Not set up, or too busy right now."""


def _json_default(value):
    if isinstance(value, Decimal):
        return int(value) if value == value.to_integral_value() else float(value)
    raise TypeError(f"cannot serialise {type(value)}")


def respond(status, body, headers=None):
    # CORS headers are added by the HTTP API itself (see template.yaml).
    return {
        "statusCode": status,
        "headers": {"Content-Type": "application/json", **(headers or {})},
        "body": json.dumps(body, default=_json_default),
    }


def _now():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


# ---------- validation ----------

def _parse_body(event):
    raw = event.get("body") or ""
    if event.get("isBase64Encoded"):
        raw = base64.b64decode(raw).decode("utf-8")
    try:
        data = json.loads(raw)
    except ValueError:
        raise ValidationError("body must be valid JSON")
    if not isinstance(data, dict):
        raise ValidationError("body must be a JSON object")
    return data


def _number(value, name, low, high):
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValidationError(f"{name} must be a number")
    if not low <= value <= high:
        raise ValidationError(f"{name} must be between {low} and {high}")
    return value


def _validate_sos(data):
    need = str(data.get("needType", "")).strip().lower()
    if need not in NEED_TYPES:
        raise ValidationError(f"needType must be one of: {', '.join(sorted(NEED_TYPES))}")

    people = data.get("peopleCount", 1)
    if isinstance(people, bool) or not isinstance(people, int) or not 1 <= people <= 1000:
        raise ValidationError("peopleCount must be a whole number from 1 to 1000")

    description = str(data.get("description", "")).strip()
    if len(description) > 500:
        raise ValidationError("description must be at most 500 characters")

    contact = str(data.get("contact", "")).strip()
    if len(contact) > 60:
        raise ValidationError("contact must be at most 60 characters")

    return {
        "needType": need,
        "lat": _number(data.get("lat"), "lat", -90, 90),
        "lon": _number(data.get("lon"), "lon", -180, 180),
        "peopleCount": people,
        "vulnerable": bool(data.get("vulnerable", False)),
        "description": description,
        "contact": contact,
    }


# ---------- who is acting ----------

def _groups(raw):
    """The groups claim as a set. API Gateway may hand it over as a list or as the
    text "[Responders ControlRoom]", so both are accepted."""
    if isinstance(raw, (list, tuple, set)):
        items = list(raw)
    else:
        items = re.split(r"[,\s]+", str(raw or "").strip().strip("[]"))
    return {str(i).strip().strip("\"'") for i in items if str(i).strip().strip("\"'")}


def _who(event):
    """The signed-in responder, from the token API Gateway already checked.

    Raises Unauthorized when there is no token (a route left open by mistake must
    still refuse), and Forbidden when the account has no role.
    """
    claims = (((event.get("requestContext") or {}).get("authorizer") or {}).get("jwt") or {}).get("claims") or {}
    sub = claims.get("sub")
    if not sub:
        raise Unauthorized("sign in required")
    groups = _groups(claims.get("cognito:groups"))
    if not groups & {ROLE_RESPONDER, ROLE_CONTROL_ROOM}:
        raise Forbidden("this account has no responder role")
    name = " ".join(str(claims.get("name") or "").split())
    if not name:
        name = str(claims.get("email") or "").split("@")[0]
    name = "".join(c for c in name if c.isprintable())[:RESPONDER_NAME_MAX].strip() or "Responder"
    return {"sub": str(sub), "name": name, "controlRoom": ROLE_CONTROL_ROOM in groups}


# ---------- routes ----------

def _client_request_id(data):
    """The phone may pick the request id itself (a UUID).

    This is what makes "send it again when the signal returns" safe: if the
    first try reached us but the reply was lost, the retry carries the same id,
    and the processor saves each id only once.
    """
    supplied = data.get("requestId")
    if supplied is None:
        return str(uuid.uuid4())
    if not isinstance(supplied, str) or not UUID_RE.match(supplied):
        raise ValidationError("requestId must be a lowercase UUID")
    return supplied


def _created_at(data):
    """When the person pressed Send, not when the signal came back.

    A phone that was offline for 20 minutes reports delayedSeconds=1200, and
    responders then see "20 min ago". Counting seconds on the phone (instead of
    sending its clock time) keeps a wrong phone clock from mattering.
    """
    delay = data.get("delayedSeconds", 0)
    if isinstance(delay, bool) or not isinstance(delay, (int, float)):
        raise ValidationError("delayedSeconds must be a number")
    delay = int(max(0, min(delay, MAX_DELAY_SECONDS)))
    return (datetime.now(timezone.utc) - timedelta(seconds=delay)).isoformat(timespec="seconds")


def _jpeg_size(data):
    """(width, height) of a JPEG, read from its header. Raises ValueError if it is not a JPEG.

    Only the header is read, never the picture itself, so a "small file with huge dimensions"
    (which would make a responder's browser struggle) can be refused before it is stored."""
    if len(data) < 4 or data[:3] != b"\xff\xd8\xff":
        raise ValueError("not a JPEG")
    i = 2
    while i + 4 <= len(data):
        if data[i] != 0xFF:
            raise ValueError("damaged JPEG")
        marker = data[i + 1]
        if marker == 0xFF:  # padding byte
            i += 1
            continue
        i += 2
        if marker == 0x01 or 0xD0 <= marker <= 0xD8:  # markers that have no length
            continue
        if marker == 0xD9:  # end of image before any size: damaged
            break
        if i + 2 > len(data):
            break
        length = int.from_bytes(data[i:i + 2], "big")
        if length < 2:
            raise ValueError("damaged JPEG")
        if marker in _SOF_MARKERS:
            if length < 8 or i + 7 > len(data):
                raise ValueError("damaged JPEG")
            height = int.from_bytes(data[i + 3:i + 5], "big")
            width = int.from_bytes(data[i + 5:i + 7], "big")
            return width, height
        i += length
    raise ValueError("no size found in the JPEG")


def _read_photo(raw):
    """The bytes of a photo sent as base64 text. Raises ValueError with a sentence for the person."""
    if not isinstance(raw, str):
        raise ValueError("The photo was not in a form we can read.")
    if len(raw) > (PHOTO_MAX_BYTES * 4) // 3 + 8:
        raise ValueError("The photo is too large. It must be under %d KB." % (PHOTO_MAX_BYTES // 1024))
    try:
        data = base64.b64decode(raw, validate=True)
    except ValueError:
        raise ValueError("The photo was not in a form we can read.")
    if not data or len(data) > PHOTO_MAX_BYTES:
        raise ValueError("The photo is too large. It must be under %d KB." % (PHOTO_MAX_BYTES // 1024))
    try:
        width, height = _jpeg_size(data)
    except ValueError:
        raise ValueError("Only JPEG photos can be attached.")
    if not data.rstrip(b"\x00").endswith(b"\xff\xd9"):  # a picture that was cut off would show up broken
        raise ValueError("The photo is incomplete. Please choose it again.")
    if not (1 <= width <= PHOTO_MAX_SIDE and 1 <= height <= PHOTO_MAX_SIDE):
        raise ValueError("The photo is too large in pixels. It must be at most %d by %d." % (PHOTO_MAX_SIDE, PHOTO_MAX_SIDE))
    return data, width, height


def _take_photo_slot():
    """Count today's photo. False once the day's allowance is used (a cap on stored data, so the bill stays at zero)."""
    today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    try:
        _photos.update_item(
            Key={"requestId": "#day-" + today},
            UpdateExpression="ADD #n :one SET expiresAt = :gone",
            ConditionExpression="attribute_not_exists(#n) OR #n < :cap",
            ExpressionAttributeNames={"#n": "n"},
            ExpressionAttributeValues={":one": 1, ":cap": MAX_PHOTOS_PER_DAY, ":gone": int(time.time()) + PHOTO_COUNTER_KEPT_SECONDS})
        return True
    except ClientError as err:
        if err.response["Error"]["Code"] == "ConditionalCheckFailedException":
            return False
        raise


def _store_photo(raw, request_id):
    """Keep the photo that came with an SOS. Returns (attached, note). Never raises: whatever goes
    wrong with a photo, the SOS itself is still queued."""
    try:
        if not PHOTOS_TABLE:
            return False, "Photos are not switched on."
        data, width, height = _read_photo(raw)
        if not _take_photo_slot():
            return False, "Photos are paused for today because many were sent."
        try:
            _photos.put_item(
                Item={"requestId": request_id, "data": data, "contentType": "image/jpeg", "width": width, "height": height,
                      "createdAt": _now(), "expiresAt": int(time.time()) + PHOTO_KEPT_SECONDS},
                ConditionExpression="attribute_not_exists(requestId)")
        except ClientError as err:
            # Sending the same request again (a retry) finds the photo already kept: that is fine.
            if err.response["Error"]["Code"] != "ConditionalCheckFailedException":
                raise
        return True, None
    except ValueError as err:
        return False, str(err)
    except Exception:
        logger.exception("could not keep the photo for %s", request_id)
        return False, "The photo could not be saved right now."


def create_sos(event):
    data = _parse_body(event)
    sos = _validate_sos(data)
    sos["requestId"] = _client_request_id(data)
    sos["createdAt"] = _created_at(data)
    photo_sent = data.get("photo") not in (None, "")
    attached, photo_note = _store_photo(data.get("photo"), sos["requestId"]) if photo_sent else (False, None)
    if attached:
        sos["hasPhoto"] = True
    _sqs.send_message(QueueUrl=QUEUE_URL, MessageBody=json.dumps(sos))
    reply = {
        "requestId": sos["requestId"],
        "status": "QUEUED",
        "message": "SOS received and safely queued.",
    }
    if photo_sent:
        reply["photo"] = "attached" if attached else "not_attached"
        if photo_note:
            reply["photoNote"] = photo_note
    return respond(202, reply)


def list_requests(event):
    _who(event)
    params = event.get("queryStringParameters") or {}
    wanted_status = (params.get("status") or "").upper()

    items, kwargs = [], {}
    while True:
        page = _table.scan(**kwargs)
        items.extend(page["Items"])
        if "LastEvaluatedKey" not in page or len(items) >= MAX_LIST_ITEMS:
            break
        kwargs["ExclusiveStartKey"] = page["LastEvaluatedKey"]

    if wanted_status:
        items = [i for i in items if i.get("status") == wanted_status]
    for item in items:
        _mark_stale(item)
    items.sort(key=lambda i: (-i.get("priorityScore", 0), i.get("createdAt", "")))
    return respond(200, {"count": len(items), "items": items})


def get_request(event):
    request_id = (event.get("pathParameters") or {}).get("requestId", "")
    if not UUID_RE.match(request_id):
        raise ValidationError("requestId is not valid")
    item = _table.get_item(Key={"requestId": request_id}).get("Item")
    if not item:
        # Not in the database yet: it is either still in the queue or unknown.
        return respond(200, {"requestId": request_id, "status": "PENDING"})
    return respond(200, {k: item[k] for k in PUBLIC_FIELDS if k in item})


def get_photo(event):
    """The photo that came with a request. Signed-in responders only; it is not part of the open lookup."""
    _who(event)
    request_id = _request_id_from_path(event)
    if not PHOTOS_TABLE:
        return respond(404, {"error": "no photo"})
    item = _photos.get_item(Key={"requestId": request_id}).get("Item")
    if not item or "data" not in item:
        return respond(404, {"error": "no photo"})
    data = item["data"]
    data = bytes(data.value) if hasattr(data, "value") else bytes(data)
    return respond(200, {"contentType": "image/jpeg", "width": item.get("width"), "height": item.get("height"),
                         "data": base64.b64encode(data).decode("ascii")},
                   headers={"Cache-Control": "private, no-store"})


def _request_id_from_path(event):
    request_id = (event.get("pathParameters") or {}).get("requestId", "")
    if not UUID_RE.match(request_id):
        raise ValidationError("requestId is not valid")
    return request_id


def _stale_cutoff():
    return (datetime.now(timezone.utc) - timedelta(seconds=STALE_CLAIM_SECONDS)).isoformat(timespec="seconds")


def _mark_stale(item):
    """Tell the dashboard when a claim has been silent long enough to take over."""
    if item.get("status") == "ASSIGNED":
        item["claimStale"] = str(item.get("assignedAt", "")) < _stale_cutoff()
    return item


def _is_conditional_failure(err):
    return err.response["Error"]["Code"] == "ConditionalCheckFailedException"


def _current(request_id):
    return _table.get_item(Key={"requestId": request_id}, ConsistentRead=True).get("Item")


def claim_request(event):
    """Take a request. DynamoDB checks and writes in one step, so when two
    responders press the button at the same moment exactly one of them wins."""
    who = _who(event)
    request_id = _request_id_from_path(event)
    try:
        _table.update_item(
            Key={"requestId": request_id},
            UpdateExpression="SET #s = :assigned, assignedTo = :name, assignedSub = :me, assignedAt = :now",
            ConditionExpression=(
                "#s = :open OR (#s = :assigned AND (assignedSub = :me OR assignedAt < :stale))"
            ),
            ExpressionAttributeNames={"#s": "status"},
            ExpressionAttributeValues={
                ":open": "OPEN", ":assigned": "ASSIGNED", ":me": who["sub"], ":name": who["name"],
                ":now": _now(), ":stale": _stale_cutoff(),
            },
        )
    except ClientError as err:
        if not _is_conditional_failure(err):
            raise
        item = _current(request_id)
        if not item:
            return respond(404, {"error": "request not found"})
        if item.get("status") == "RESOLVED":
            return respond(409, {"error": "already resolved", "status": "RESOLVED"})
        return respond(409, {"error": "already taken", "status": "ASSIGNED", "assignedTo": item.get("assignedTo")})
    # Pressing the button again (same account) just renews the claim.
    return respond(200, {"requestId": request_id, "status": "ASSIGNED", "assignedTo": who["name"]})


def release_request(event):
    """Give a request back. The responder who took it can; so can the control room."""
    who = _who(event)
    request_id = _request_id_from_path(event)
    condition = "#s = :assigned" if who["controlRoom"] else "#s = :assigned AND assignedSub = :me"
    values = {":open": "OPEN", ":assigned": "ASSIGNED"}
    if not who["controlRoom"]:
        values[":me"] = who["sub"]
    try:
        _table.update_item(
            Key={"requestId": request_id},
            UpdateExpression="SET #s = :open REMOVE assignedTo, assignedSub, assignedAt",
            ConditionExpression=condition,
            ExpressionAttributeNames={"#s": "status"},
            ExpressionAttributeValues=values,
        )
    except ClientError as err:
        if not _is_conditional_failure(err):
            raise
        item = _current(request_id)
        if not item:
            return respond(404, {"error": "request not found"})
        if item.get("status") == "OPEN":
            return respond(200, {"requestId": request_id, "status": "OPEN"})  # already free
        if item.get("status") == "RESOLVED":
            return respond(409, {"error": "already resolved", "status": "RESOLVED"})
        return respond(409, {"error": "only the responder who took it, or the control room, can release it",
                             "status": "ASSIGNED", "assignedTo": item.get("assignedTo")})
    return respond(200, {"requestId": request_id, "status": "OPEN"})


def resolve_request(event):
    who = _who(event)
    request_id = _request_id_from_path(event)
    try:
        _table.update_item(
            Key={"requestId": request_id},
            UpdateExpression="SET #s = :resolved, resolvedAt = :now, resolvedBy = :name",
            ConditionExpression="attribute_exists(requestId) AND #s <> :resolved",
            ExpressionAttributeNames={"#s": "status"},
            ExpressionAttributeValues={":resolved": "RESOLVED", ":now": _now(), ":name": who["name"]},
        )
    except ClientError as err:
        if not _is_conditional_failure(err):
            raise
        if not _current(request_id):
            return respond(404, {"error": "request not found"})
        # already resolved: pressing the button twice is harmless
    return respond(200, {"requestId": request_id, "status": "RESOLVED"})


# ---------- volunteer sign-up ----------

def _volunteer_id(email):
    """The same email always gives the same id, so asking twice never makes two entries."""
    return hashlib.sha256(email.encode("utf-8")).hexdigest()[:24]


def _clean_line(value, name, low, high):
    text = " ".join(str(value or "").split())  # tabs and line breaks become single spaces
    text = " ".join("".join(c for c in text if c.isprintable()).split())  # other control characters are dropped
    if not low <= len(text) <= high:
        raise ValidationError(f"{name} must be {low} to {high} characters" if low else f"{name} must be at most {high} characters")
    return text


def _validate_volunteer(data):
    name = _clean_line(data.get("name"), "name", VOLUNTEER_NAME_MIN, VOLUNTEER_NAME_MAX)
    if not any(c.isalpha() for c in name):
        raise ValidationError("name must contain letters")
    email = str(data.get("email") or "").strip().lower()
    if len(email) > 120 or not EMAIL_RE.match(email):
        raise ValidationError("email does not look right")
    phone = re.sub(r"[\s\-()]", "", str(data.get("phone") or ""))
    if not PHONE_RE.match(phone):
        raise ValidationError("phone must be 7 to 15 digits (a leading + is fine)")
    area = _clean_line(data.get("area"), "area", 2, VOLUNTEER_AREA_MAX)
    note = _clean_line(data.get("note"), "note", 0, VOLUNTEER_NOTE_MAX) if data.get("note") else ""
    if data.get("consent") is not True:
        raise ValidationError("please tick the box that allows the control room to contact you")
    return {"name": name, "email": email, "phone": phone, "area": area, "note": note}


def _volunteers_ready():
    if not VOLUNTEERS_TABLE or not USER_POOL_ID:
        raise Unavailable("volunteer sign-up is not set up")


def _control_room(event):
    who = _who(event)
    if not who["controlRoom"]:
        raise Forbidden("only the control room can do this")
    return who


def _volunteer_id_from_path(event):
    volunteer_id = (event.get("pathParameters") or {}).get("volunteerId", "")
    if not VOLUNTEER_ID_RE.match(volunteer_id):
        raise ValidationError("volunteerId is not valid")
    return volunteer_id


def _count_waiting_volunteers():
    total, kwargs = 0, {}
    while True:
        page = _volunteers.scan(Select="COUNT", FilterExpression=Attr("status").eq("PENDING"), **kwargs)
        total += page["Count"]
        if "LastEvaluatedKey" not in page:
            return total
        kwargs["ExclusiveStartKey"] = page["LastEvaluatedKey"]


def create_volunteer(event):
    """Anyone may ask to become a responder. Nothing private is shown back, and asking
    twice (or asking after being declined) gets the same reply, so the form cannot be
    used to find out who already has an account."""
    _volunteers_ready()
    data = _parse_body(event)
    thanks = respond(202, {"status": "RECEIVED",
                           "message": "Thank you. The control room will review your request and may call you to check."})
    if str(data.get("website") or "").strip():
        return thanks  # a hidden box that only a script fills in: pretend it worked
    volunteer = _validate_volunteer(data)
    if _count_waiting_volunteers() >= MAX_WAITING_VOLUNTEERS:
        raise Unavailable("too many requests are waiting for review right now. Please try again later.")
    volunteer.update(volunteerId=_volunteer_id(volunteer["email"]), status="PENDING", createdAt=_now(),
                     expiresAt=int(time.time()) + PENDING_KEPT_SECONDS)
    try:
        _volunteers.put_item(Item=volunteer, ConditionExpression="attribute_not_exists(volunteerId)")
    except ClientError as err:
        if not _is_conditional_failure(err):
            raise
    return thanks


def _approval_cutoff():
    return (datetime.now(timezone.utc) - timedelta(seconds=APPROVAL_LOCK_SECONDS)).isoformat(timespec="seconds")


def list_volunteers(event):
    """The requests waiting for a decision (and any whose approval got stuck, so they can be retried)."""
    _control_room(event)
    _volunteers_ready()
    cutoff = _approval_cutoff()
    items, kwargs = [], {}
    while True:
        page = _volunteers.scan(**kwargs)
        items.extend(i for i in page["Items"] if i.get("status") == "PENDING"
                     or (i.get("status") == "APPROVING" and str(i.get("approvingAt", "")) < cutoff))
        if "LastEvaluatedKey" not in page:
            break
        kwargs["ExclusiveStartKey"] = page["LastEvaluatedKey"]
    items.sort(key=lambda i: i.get("createdAt", ""))
    shown = [{k: i.get(k, "") for k in ("volunteerId", "name", "email", "phone", "area", "note", "createdAt")} for i in items]
    return respond(200, {"count": len(shown), "items": shown})


def _change_status(volunteer_id, condition, values, update):
    """One conditional update on a volunteer record. Returns the new record, or None when the condition did not hold."""
    try:
        return _volunteers.update_item(
            Key={"volunteerId": volunteer_id}, UpdateExpression=update, ConditionExpression=condition,
            ExpressionAttributeNames={"#s": "status"}, ExpressionAttributeValues=values, ReturnValues="ALL_NEW",
        )["Attributes"]
    except ClientError as err:
        if not _is_conditional_failure(err):
            raise
        return None


def _decline(volunteer_id, who):
    return _change_status(
        volunteer_id, "#s = :pending",
        {":new": "DECLINED", ":pending": "PENDING", ":who": who["name"], ":now": _now(), ":gone": int(time.time()) + DECIDED_KEPT_SECONDS},
        "SET #s = :new, decidedBy = :who, decidedAt = :now, expiresAt = :gone")


def _take_approval(volunteer_id, who):
    """PENDING -> APPROVING for one caller only. Two control-room users pressing Approve together
    would otherwise each make a different temporary password and only one of them would work."""
    return _change_status(
        volunteer_id, "#s = :pending OR (#s = :approving AND approvingAt < :stale)",
        {":approving": "APPROVING", ":pending": "PENDING", ":who": who["name"], ":now": _now(), ":stale": _approval_cutoff()},
        "SET #s = :approving, approvingBy = :who, approvingAt = :now")


def _finish_approval(volunteer_id, who):
    return _change_status(
        volunteer_id, "#s = :approving",
        {":new": "APPROVED", ":approving": "APPROVING", ":who": who["name"], ":now": _now(), ":gone": int(time.time()) + DECIDED_KEPT_SECONDS},
        "SET #s = :new, decidedBy = :who, decidedAt = :now, expiresAt = :gone REMOVE approvingBy, approvingAt")


def _give_back_approval(volunteer_id):
    """The account could not be made: put the request back in the waiting list."""
    try:
        _change_status(volunteer_id, "#s = :approving", {":pending": "PENDING", ":approving": "APPROVING"},
                       "SET #s = :pending REMOVE approvingBy, approvingAt")
    except Exception:
        logger.exception("could not put volunteer %s back in the waiting list", volunteer_id)


def _temporary_password():
    """A one-time password for the control room to read out over the phone. The pool needs a capital,
    a small letter and a digit; look-alike characters (0 and O, 1 and l and I) are left out."""
    upper, lower, digits = "ABCDEFGHJKLMNPQRSTUVWXYZ", "abcdefghijkmnopqrstuvwxyz", "23456789"
    chars = [secrets.choice(upper), secrets.choice(lower), secrets.choice(digits)]
    chars += [secrets.choice(upper + lower + digits) for _ in range(9)]
    secrets.SystemRandom().shuffle(chars)
    return "-".join("".join(chars[i:i + 4]) for i in range(0, 12, 4))


def approve_volunteer(event):
    """Make the responder account. The temporary password is returned this once, to the control
    room, and is not stored anywhere; the volunteer must choose their own at the first sign-in.
    Only ever the Responders role: a control-room account can only be made with the admin tool."""
    who = _control_room(event)
    _volunteers_ready()
    volunteer_id = _volunteer_id_from_path(event)
    held = _take_approval(volunteer_id, who)
    if held is None:
        item = _volunteers.get_item(Key={"volunteerId": volunteer_id}, ConsistentRead=True).get("Item")
        if not item:
            return respond(404, {"error": "volunteer request not found"})
        if item["status"] == "APPROVED":
            return respond(200, {"volunteerId": volunteer_id, "status": "APPROVED"})  # the password cannot be shown again
        if item["status"] == "APPROVING":
            return respond(409, {"error": "someone in the control room is approving this right now", "status": "APPROVING"})
        return respond(409, {"error": "this request was already " + item["status"].lower(), "status": item["status"]})

    email, temporary, existing = held["email"], _temporary_password(), False
    try:
        try:
            _cognito.admin_create_user(
                UserPoolId=USER_POOL_ID, Username=email, TemporaryPassword=temporary, MessageAction="SUPPRESS",
                UserAttributes=[{"Name": "email", "Value": email}, {"Name": "email_verified", "Value": "true"},
                                {"Name": "name", "Value": held["name"]}])
        except ClientError as err:
            if err.response["Error"]["Code"] != "UsernameExistsException":
                raise
            existing = True
            if _cognito.admin_list_groups_for_user(UserPoolId=USER_POOL_ID, Username=email).get("Groups"):
                # This email already has an account with a role: leave it exactly as it is.
                _finish_approval(volunteer_id, who)
                return respond(200, {"volunteerId": volunteer_id, "status": "APPROVED", "existing": True})
            # An account with no role is what a half-finished earlier try leaves behind: finish it.
            _cognito.admin_set_user_password(UserPoolId=USER_POOL_ID, Username=email, Password=temporary, Permanent=False)
        _cognito.admin_add_user_to_group(UserPoolId=USER_POOL_ID, Username=email, GroupName=ROLE_RESPONDER)
    except ClientError:
        logger.exception("could not make the account for volunteer %s", volunteer_id)
        _give_back_approval(volunteer_id)
        return respond(502, {"error": "the account could not be made. Nothing was lost; press Approve again."})
    try:
        _finish_approval(volunteer_id, who)
    except Exception:
        # The account exists, so the password must still be shown; the record is repaired on the next Approve.
        logger.exception("could not mark volunteer %s as approved", volunteer_id)
    return respond(200, {"volunteerId": volunteer_id, "status": "APPROVED", "existing": existing,
                         "email": email, "name": held["name"], "temporaryPassword": temporary},
                   headers={"Cache-Control": "no-store"})


def decline_volunteer(event):
    who = _control_room(event)
    _volunteers_ready()
    volunteer_id = _volunteer_id_from_path(event)
    if _decline(volunteer_id, who) is None:
        item = _volunteers.get_item(Key={"volunteerId": volunteer_id}, ConsistentRead=True).get("Item")
        if not item:
            return respond(404, {"error": "volunteer request not found"})
        if item["status"] != "DECLINED":
            return respond(409, {"error": "this request was already " + item["status"].lower(), "status": item["status"]})
    return respond(200, {"volunteerId": volunteer_id, "status": "DECLINED"})


def _queue_counts(url):
    attrs = _sqs.get_queue_attributes(
        QueueUrl=url,
        AttributeNames=["ApproximateNumberOfMessages", "ApproximateNumberOfMessagesNotVisible"],
    )["Attributes"]
    return int(attrs["ApproximateNumberOfMessages"]), int(attrs["ApproximateNumberOfMessagesNotVisible"])


_count_cache = {"at": 0.0, "n": None}


def _saved_count():
    """How many requests are saved: just a number, so the open home page can show it
    without being allowed to read the requests themselves. Cached for a few seconds,
    and never allowed to break the health check if the database is the thing failing."""
    now = time.time()
    if now - _count_cache["at"] > COUNT_CACHE_SECONDS:
        try:
            total, kwargs = 0, {}
            while True:
                page = _table.scan(Select="COUNT", **kwargs)
                total += page["Count"]
                if "LastEvaluatedKey" not in page:
                    break
                kwargs["ExclusiveStartKey"] = page["LastEvaluatedKey"]
            _count_cache.update(at=now, n=total)
        except Exception:
            logger.exception("could not count saved requests")
            _count_cache.update(at=now, n=None)
    return _count_cache["n"]


def system_status(event):
    waiting, in_flight = _queue_counts(QUEUE_URL)
    dlq_waiting, dlq_in_flight = _queue_counts(DLQ_URL)
    return respond(200, {
        "queueWaiting": waiting,
        "queueInFlight": in_flight,
        "deadLetterCount": dlq_waiting + dlq_in_flight,
        "health": "DEGRADED" if (dlq_waiting + dlq_in_flight) > 0 else "OK",
        "savedCount": _saved_count(),
        "checkedAt": _now(),
    })


ROUTES = {
    "POST /sos": create_sos,
    "GET /requests": list_requests,
    "GET /requests/{requestId}": get_request,
    "POST /requests/{requestId}/claim": claim_request,
    "POST /requests/{requestId}/release": release_request,
    "POST /requests/{requestId}/resolve": resolve_request,
    "GET /requests/{requestId}/photo": get_photo,
    "GET /status": system_status,
    "POST /volunteers": create_volunteer,
    "GET /volunteers": list_volunteers,
    "POST /volunteers/{volunteerId}/approve": approve_volunteer,
    "POST /volunteers/{volunteerId}/decline": decline_volunteer,
}


def handler(event, context):
    route = ROUTES.get(event.get("routeKey"))
    if route is None:
        return respond(404, {"error": "route not found"})
    try:
        return route(event)
    except ValidationError as err:
        return respond(400, {"error": str(err)})
    except Unauthorized as err:
        return respond(401, {"error": str(err)})
    except Forbidden as err:
        return respond(403, {"error": str(err)})
    except Unavailable as err:
        return respond(503, {"error": str(err)})
    except Exception:
        logger.exception("unhandled error on %s", event.get("routeKey"))
        return respond(500, {"error": "internal error"})
