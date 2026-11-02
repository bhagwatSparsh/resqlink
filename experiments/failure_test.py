#!/usr/bin/env python3
"""ResQLink failure experiment: does an outage lose any SOS request?

What it does, in order (about 5 minutes per run):

  1. Pre-flight: finds the `aws` command, reads the chaos switch, checks the
     system is idle and healthy.
  2. Baseline: sends a few normal requests while everything works.
  3. Outage: switches the processor OFF (the chaos switch), then keeps sending
     requests. The intake API must keep accepting them (HTTP 202).
  4. Waits while the failed requests fall into the dead-letter queue (DLQ).
  5. Fix: switches the processor back ON, then does NOTHING else. The recovery
     Lambda has to notice and replay the DLQ by itself.
  6. Measures: requests lost, peak DLQ size, time until everything is saved.

The chaos switch is ALWAYS switched back off at the end, even if you press
Ctrl+C or something goes wrong.

Only the Python standard library is used. The script talks to the app over
HTTPS and to AWS through the `aws` command-line tool (only for the chaos
switch). Everything it sends is made-up test data labelled [TEST ...]. After a
run the test requests are marked resolved so the dashboard's "Open" list stays
clean (use --keep to leave them open).

The list of requests and the "resolve" button are for signed-in responders, so
the script signs in with a responder account (--user). It asks for the password
(or reads it from the RESQLINK_PASSWORD variable) and never writes it anywhere.
Sending the SOS requests itself needs no account.

Usage (PowerShell, from the resqlink folder):
    py experiments\\failure_test.py --user you@example.org --check   # safe: checks everything, sends nothing
    py experiments\\failure_test.py --user you@example.org           # one full run
    py experiments\\failure_test.py --user you@example.org --runs 3  # three runs, with min/median/max
    py experiments\\failure_test.py --off                            # panic button: switch the failure off
"""

import argparse
import base64
import csv
import getpass
import json
import os
import re
import shutil
import signal
import statistics
import subprocess
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

DEFAULT_API = "https://p14zprfno7.execute-api.ap-south-1.amazonaws.com"
DEFAULT_PARAM = "/resqlink/chaos"
DEFAULT_REGION = "ap-south-1"
RESULTS_DIR = Path(__file__).resolve().parent / "results"


class Failure(Exception):
    """Something the person running the script needs to know about."""


# ----------------------------------------------------------------------
# Talking to the app and to AWS
# ----------------------------------------------------------------------

def http(base, method, path, body=None, timeout=20, token=None):
    """Returns (status, parsed_json_or_None, milliseconds). Status 0 = no answer."""
    data = json.dumps(body).encode("utf-8") if body is not None else None
    headers = {"Content-Type": "application/json"} if data is not None else {}
    if token:
        headers["Authorization"] = "Bearer " + token
    request = urllib.request.Request(base + path, data=data, method=method, headers=headers)
    started = time.monotonic()
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            raw, status = response.read(), response.status
    except urllib.error.HTTPError as err:
        raw, status = err.read(), err.code
    except Exception:
        return 0, None, (time.monotonic() - started) * 1000
    try:
        parsed = json.loads(raw)
    except ValueError:
        parsed = None
    return status, parsed, (time.monotonic() - started) * 1000


class Account:
    """A responder account the script signs in with, the same way the dashboard page does
    (Cognito, USER_PASSWORD_AUTH). Only the sign-in token is kept, never the password
    beyond the moment it is needed, and nothing is written to disk."""

    RENEW_WHEN_LEFT = 600  # sign in again when fewer than this many seconds are left

    def __init__(self, user, password, region, client_id, endpoint=None):
        self.user, self.region, self.client_id = user, region, client_id
        self.endpoint = endpoint or f"https://cognito-idp.{region}.amazonaws.com/"
        self._password = password
        self._token, self._expires_at = None, 0.0

    def _initiate(self):
        """One InitiateAuth call. Returns (id_token, seconds_valid). Raises Failure."""
        body = json.dumps({"AuthFlow": "USER_PASSWORD_AUTH", "ClientId": self.client_id,
                           "AuthParameters": {"USERNAME": self.user, "PASSWORD": self._password}}).encode("utf-8")
        request = urllib.request.Request(self.endpoint, data=body, method="POST", headers={
            "Content-Type": "application/x-amz-json-1.1",
            "X-Amz-Target": "AWSCognitoIdentityProviderService.InitiateAuth"})
        try:
            with urllib.request.urlopen(request, timeout=20) as response:
                data = json.loads(response.read())
        except urllib.error.HTTPError as err:
            try:
                kind = str(json.loads(err.read()).get("__type", "")).split("#")[-1]
            except ValueError:
                kind = ""
            if kind in ("NotAuthorizedException", "UserNotFoundException"):
                raise Failure("sign-in refused: wrong email or password.")
            raise Failure(f"sign-in failed ({kind or 'HTTP ' + str(err.code)}).")
        except Exception as err:
            raise Failure(f"could not reach the sign-in service: {err}")
        if data.get("ChallengeName"):
            raise Failure(f"this account must finish a step first ({data['ChallengeName']}). "
                          "Sign in once on the website or ask the control room to set a permanent password.")
        result = data.get("AuthenticationResult") or {}
        if not result.get("IdToken"):
            raise Failure("sign-in did not return a token.")
        return result["IdToken"], int(result.get("ExpiresIn", 3600))

    def sign_in(self):
        token, seconds = self._initiate()
        self._token, self._expires_at = token, time.monotonic() + seconds

    def token(self):
        """A valid token, signing in again when the old one is about to run out."""
        if self._token is None or time.monotonic() > self._expires_at - self.RENEW_WHEN_LEFT:
            self.sign_in()
        return self._token

    def name(self):
        """Who the token says we are (read from the token for display only; the server checks it)."""
        try:
            part = (self._token or "").split(".")[1]
            claims = json.loads(base64.urlsafe_b64decode(part + "=" * (-len(part) % 4)))
            return str(claims.get("email") or claims.get("sub") or self.user)
        except Exception:
            return self.user


def client_id_from_config(text):
    """The sign-in settings are published by the app itself in /config.js. Returns
    (region, client_id) or None when the app has no sign-in."""
    match = re.search(r"window\.RESQ_AUTH\s*=\s*(\{.*?\})\s*;", text, re.S)
    if not match:
        return None
    try:
        data = json.loads(match.group(1))
        region, client_id = str(data["region"]), str(data["clientId"])
    except (ValueError, KeyError, TypeError):
        return None
    if not re.fullmatch(r"[a-z]{2}(-[a-z]+)+-\d", region) or not re.fullmatch(r"[A-Za-z0-9]{10,64}", client_id):
        return None
    return region, client_id


def open_account(args, base):
    """Sign in with --user, or return None when no account was asked for."""
    if not args.user:
        return None
    request = urllib.request.Request(base + "/config.js", headers={"Accept": "application/javascript"})
    try:
        with urllib.request.urlopen(request, timeout=20) as response:
            found = client_id_from_config(response.read().decode("utf-8", "replace"))
    except Exception as err:
        raise Failure(f"could not read {base}/config.js to find the sign-in settings: {err}")
    if not found:
        raise Failure("this app has no sign-in set up (config.js has no sign-in settings). "
                      "Deploy the version with login first, or run without --user.")
    region, client_id = found
    password = os.environ.get("RESQLINK_PASSWORD") or getpass.getpass(f"Password for {args.user} (typing is hidden): ")
    account = Account(args.user, password, region, client_id, args.auth_endpoint)
    account.sign_in()
    return account


class Chaos:
    """The SSM parameter that makes the processor fail on purpose."""

    def __init__(self, name, region, aws):
        self.name, self.region, self.aws = name, region, aws
        self.touched = False

    def _run(self, args):
        command = [self.aws] + args + ["--region", self.region]
        try:
            done = subprocess.run(command, capture_output=True, text=True, timeout=60)
        except (OSError, subprocess.TimeoutExpired) as err:
            raise Failure(f"could not run the aws command: {err}")
        if done.returncode != 0:
            raise Failure("aws said: " + (done.stderr.strip() or done.stdout.strip() or "no details"))
        return done.stdout.strip()

    def get(self):
        return self._run(["ssm", "get-parameter", "--name", self.name,
                          "--query", "Parameter.Value", "--output", "text"]).strip().lower()

    def set(self, value):
        self._run(["ssm", "put-parameter", "--name", self.name, "--value", value,
                   "--type", "String", "--overwrite"])
        self.touched = True

    def restore(self):
        """Switch the failure off no matter what. Returns True if confirmed off."""
        last = ""
        for _ in range(3):
            try:
                self.set("off")
                if self.get() == "off":
                    return True
            except Failure as err:
                last = str(err)
            time.sleep(2)
        print("  (last error: " + last + ")")
        return False


# ----------------------------------------------------------------------
# Test requests
# ----------------------------------------------------------------------

QUIET_NEEDS = ["water", "food", "shelter", "other"]  # all score below 65, so no alert emails


def build_payload(index, run_id, kind):
    """A made-up request. Every 10th request in the outage batch is life-threatening,
    to show that urgent requests are delayed by the outage but never lost."""
    lat = round(11.0168 + ((index * 37) % 100) / 2000.0, 5)
    lon = round(76.9558 + ((index * 53) % 100) / 2000.0, 5)
    label = f"[TEST {run_id} {kind} #{index + 1}]"
    if kind == "outage" and index % 10 == 0:
        payload = {
            "needType": "medical", "peopleCount": 4, "vulnerable": True,
            "description": f"{label} Elderly father trapped, needs insulin",
        }
        expected = "CRITICAL"
    else:
        need = QUIET_NEEDS[index % len(QUIET_NEEDS)]
        payload = {
            "needType": need, "peopleCount": 1 + index % 3, "vulnerable": False,
            "description": f"{label} {need} needed",
        }
        expected = None
    payload.update(lat=lat, lon=lon, contact="")
    return payload, expected


def check_integrity(sent, item):
    """Names of fields that came back different from what was sent (should be none)."""
    payload, problems = sent["payload"], []
    for key in ("needType", "peopleCount", "vulnerable", "description", "contact"):
        if item.get(key) != payload.get(key):
            problems.append(key)
    for key in ("lat", "lon"):
        try:
            if abs(float(item.get(key)) - payload[key]) > 1e-6:
                problems.append(key)
        except (TypeError, ValueError):
            problems.append(key)
    if sent.get("expected_level") and item.get("priorityLevel") != sent["expected_level"]:
        problems.append("priorityLevel")
    return problems


# ----------------------------------------------------------------------
# Numbers
# ----------------------------------------------------------------------

def percentile(values, p):
    if not values:
        return None
    ordered = sorted(values)
    position = (len(ordered) - 1) * p / 100.0
    low = int(position)
    high = min(low + 1, len(ordered) - 1)
    return ordered[low] + (ordered[high] - ordered[low]) * (position - low)


def seconds_between(start_iso, end_iso):
    try:
        a = datetime.fromisoformat(str(start_iso).replace("Z", "+00:00"))
        b = datetime.fromisoformat(str(end_iso).replace("Z", "+00:00"))
    except ValueError:
        return None
    return (b - a).total_seconds()


def rounded(value, digits=1):
    return None if value is None else round(value, digits)


def minus(a, b):
    return None if a is None or b is None else a - b


def recovery_times(rows, fix_t):
    """After the fix: how long until the first, and until the last, accepted request showed up
    in the database, and until the dead-letter counter settled at 0.

    The first two use the SAVED count, which is exact. The dead-letter counter is only an
    approximate AWS counter and lags behind (in our real runs it stayed above 0 for 5 to 20
    seconds after every request was already saved), so it is reported separately.
    Times are the moments of the status checks, good to about one check interval (2-3 s).
    `rows` are timeline rows (dicts, numbers or strings); `fix_t` is seconds since the run began.
    """
    def num(value, default=None):
        try:
            return float(value)
        except (TypeError, ValueError):
            return default

    before = [r for r in rows if num(r.get("t_s"), 1e12) <= fix_t]
    after = [r for r in rows if num(r.get("t_s"), -1) > fix_t]
    saved_at_fix = int(num(before[-1].get("saved"), 0)) if before else 0
    first = all_saved = counter_zero = None
    within_30 = 0
    for r in after:
        t = num(r["t_s"]) - fix_t
        saved, accepted = int(num(r.get("saved"), 0)), int(num(r.get("accepted"), 0))
        if first is None and saved > saved_at_fix:
            first = t
        if t <= 30:
            within_30 = max(within_30, saved - saved_at_fix)
        if all_saved is None and accepted > 0 and saved == accepted:
            all_saved = t
    if all_saved is not None:
        tail = [r for r in after if num(r["t_s"]) - fix_t >= all_saved - 1e-9]
        for a, b in zip(tail, tail[1:]):
            if num(a.get("dead_letter")) == 0 and num(b.get("dead_letter")) == 0:
                counter_zero = num(a["t_s"]) - fix_t
                break
    return {"first_saved": first, "all_saved": all_saved, "counter_zero": counter_zero,
            "saved_within_30s": within_30}


# ----------------------------------------------------------------------
# One run
# ----------------------------------------------------------------------

class Run:
    def __init__(self, args, base, chaos, number, account=None):
        self.a, self.base, self.chaos, self.number = args, base, chaos, number
        self.account = account
        self.started_utc = datetime.now(timezone.utc)
        self.run_id = self.started_utc.strftime("%Y%m%d-%H%M%S") + f"-r{number}"
        self.t0 = time.monotonic()
        self.phase = "start"
        self.chaos_state = "off"
        self.rows = []
        self.sent = {}       # requestId -> record of what we sent
        self.saved = {}      # requestId -> item as the database returned it
        self.rejected = []   # requests the API did not accept
        self.sample_errors = 0
        self.peak_dlq = 0
        self.peak_queue = 0
        self.last_dlq = 0
        self.last_queue = 0
        self.first_dlq_t = None
        self.first_degraded_t = None
        self.marks = {}      # named moments, in seconds since the run started
        self.slow_calls = 0  # calls that took more than 5 seconds
        self.slowest_ms = 0.0

    def call(self, method, path, body=None):
        status, data, ms = http(self.base, method, path, body, token=self.account.token() if self.account else None)
        if ms > 5000:
            self.slow_calls += 1
        self.slowest_ms = max(self.slowest_ms, ms)
        return status, data, ms

    def t(self):
        return time.monotonic() - self.t0

    def mark(self, name):
        self.marks[name] = self.t()

    def say(self, text):
        print(f"[{self.t():6.1f}s] {text}", flush=True)

    # ---- watching the system ----

    def sample(self):
        """Read /status and /requests once, and add a row to the timeline."""
        s1, status, _ = self.call("GET", "/status")
        s2, listing, _ = self.call("GET", "/requests")
        row = {"t_s": round(self.t(), 1), "phase": self.phase, "chaos": self.chaos_state,
               "queue_waiting": "", "queue_in_flight": "", "dead_letter": "", "health": ""}
        if s1 == 200 and isinstance(status, dict):
            waiting = int(status.get("queueWaiting", 0))
            flight = int(status.get("queueInFlight", 0))
            dlq = int(status.get("deadLetterCount", 0))
            row.update(queue_waiting=waiting, queue_in_flight=flight, dead_letter=dlq,
                       health=status.get("health", ""))
            self.last_dlq, self.last_queue = dlq, waiting + flight
            self.peak_dlq = max(self.peak_dlq, dlq)
            self.peak_queue = max(self.peak_queue, waiting + flight)
            if dlq > 0 and self.first_dlq_t is None and "outage_on" in self.marks:
                self.first_dlq_t = self.t()
            if status.get("health") == "DEGRADED" and self.first_degraded_t is None and "outage_on" in self.marks:
                self.first_degraded_t = self.t()
        else:
            self.sample_errors += 1
        if s2 == 200 and isinstance(listing, dict) and isinstance(listing.get("items"), list):
            for item in listing["items"]:
                rid = item.get("requestId")
                if rid in self.sent and rid not in self.saved:
                    self.saved[rid] = item
                    self.sent[rid]["saved_t"] = self.t()
                    if self.phase == "recovering" and "first_saved" not in self.marks and self.sent[rid]["kind"] == "outage":
                        self.mark("first_saved")
                        self.say("the first request held back by the outage is saved (recovery has started)")
        else:
            self.sample_errors += 1
        row["saved"] = len(self.saved)
        row["accepted"] = len(self.sent)
        self.rows.append(row)

    def watch(self, seconds):
        end = time.monotonic() + seconds
        while True:
            self.sample()
            left = end - time.monotonic()
            if left <= 0:
                return
            time.sleep(min(self.a.sample_every, left))

    def wait_for(self, done, limit_s):
        """Sample until done() is true. Returns False if limit_s ran out first."""
        end = time.monotonic() + limit_s
        while True:
            self.sample()
            if done():
                return True
            if time.monotonic() >= end:
                return False
            time.sleep(self.a.sample_every)

    # ---- sending ----

    def send_batch(self, kind, count):
        for index in range(count):
            started = time.monotonic()
            payload, expected = build_payload(index, self.run_id, kind)
            status, data, ms = self.call("POST", "/sos", payload)
            record = {"kind": kind, "index": index, "http": status, "post_ms": round(ms),
                      "t_sent": round(self.t(), 1), "payload": payload, "expected_level": expected}
            if status == 202 and isinstance(data, dict) and data.get("requestId"):
                record["requestId"] = data["requestId"]
                self.sent[data["requestId"]] = record
            else:
                self.rejected.append(record)
            if (index + 1) % 5 == 0 or index + 1 == count:
                self.say(f"sent {index + 1}/{count} {kind} requests "
                         f"(accepted so far: {sum(1 for r in self.sent.values() if r['kind'] == kind)})")
            self.sample()
            rest = self.a.interval - (time.monotonic() - started)
            if rest > 0:
                time.sleep(rest)

    def of(self, kind):
        return [r for r in self.sent.values() if r["kind"] == kind]

    def all_saved(self):
        return len(self.sent) > 0 and len(self.saved) == len(self.sent)

    # ---- the experiment ----

    def execute(self):
        a = self.a
        print()
        print("=" * 66)
        print(f" RUN {self.number} of {a.runs}   id {self.run_id}")
        print("=" * 66)

        self.phase = "baseline"
        self.say(f"BASELINE: sending {a.n_base} normal requests (everything working)")
        self.mark("baseline_start")
        self.send_batch("baseline", a.n_base)
        ok = self.wait_for(lambda: len(self.saved) == len(self.sent), a.baseline_wait)
        self.say("baseline: all saved" if ok else "baseline: NOT everything saved in time (see summary)")

        self.phase = "outage"
        self.say("OUTAGE: switching the processor OFF (chaos switch = on)")
        self.chaos.set("on")
        self.chaos_state = "on"
        self.mark("outage_on")
        self.say(f"waiting {a.chaos_settle:.0f}s so every running copy of the processor sees the switch")
        self.watch(a.chaos_settle)
        self.mark("outage_sending_start")
        self.say(f"sending {a.n_out} requests DURING the outage; the API must still accept them")
        self.send_batch("outage", a.n_out)
        self.mark("outage_sending_end")
        accepted_out = len(self.of("outage"))

        self.phase = "outage_hold"
        self.say("waiting for the failed requests to fall into the dead-letter queue")
        reached = self.wait_for(lambda: self.last_dlq >= accepted_out, a.hold_max)
        if reached:
            self.mark("all_in_dlq")
            self.say(f"all {accepted_out} requests are in the dead-letter queue")
        else:
            self.say(f"hold limit reached with {self.last_dlq} in the dead-letter queue (continuing)")
        saved_out_before_fix = sum(1 for r in self.of("outage") if r["requestId"] in self.saved)
        self.say(f"saved to the database while the outage was on: {saved_out_before_fix} (should be 0)")
        peak_at_fix = self.last_dlq

        self.phase = "recovering"
        self.say("FIX: switching the processor back ON. From here on nobody touches anything.")
        self.chaos.set("off")
        self.chaos_state = "off"
        self.mark("fix")

        recovered = self.wait_for(self.all_saved, a.recover_max)
        if recovered:
            self.mark("all_saved")
            self.say("RECOVERED: every accepted request is now saved in the database")
            # AWS's queue counters are approximate and lag behind, so give the dead-letter counter time to settle
            self.phase = "settling"
            zeros = {"n": 0}

            def counter_is_zero():
                zeros["n"] = zeros["n"] + 1 if self.last_dlq == 0 else 0
                return zeros["n"] >= 2

            if not self.wait_for(counter_is_zero, a.counter_wait):
                self.say(f"the dead-letter counter still reads {self.last_dlq} (AWS counters can lag)")
        else:
            self.say("recovery did NOT finish within the time limit")
        self.mark("end")

        self.phase = "after"
        problems = {}
        for rid, item in self.saved.items():
            found = check_integrity(self.sent[rid], item)
            if found:
                problems[rid] = found

        if not a.keep:
            self.say("marking the test requests as resolved (so the dashboard stays clean)")
            for rid in list(self.saved):
                self.call("POST", f"/requests/{rid}/resolve")
                time.sleep(0.08)

        return self.summary(recovered, saved_out_before_fix, peak_at_fix, problems)

    # ---- results ----

    def summary(self, recovered, saved_out_before_fix, peak_at_fix, problems):
        m = self.marks
        outage = self.of("outage")
        baseline = self.of("baseline")
        sent_out = self.a.n_out
        age = lambda recs: [x for x in (seconds_between(self.saved[r["requestId"]].get("createdAt"),
                                                        self.saved[r["requestId"]].get("processedAt"))
                                        for r in recs if r["requestId"] in self.saved) if x is not None]
        base_age, out_age = age(baseline), age(outage)
        attempts_total = self.a.n_base + sent_out
        accepted_total = len(self.sent)
        not_saved = accepted_total - len(self.saved)
        in_queues = self.last_dlq + self.last_queue  # safe, but not processed yet
        # "Lost" means: accepted, not saved, and not sitting in any queue either.
        lost = max(0, not_saved - in_queues)
        lost_ids = [rid for rid in self.sent if rid not in self.saved] if lost else []
        critical = [r for r in outage if r.get("expected_level") == "CRITICAL"]
        critical_saved = sum(1 for r in critical if r["requestId"] in self.saved)
        fix = m.get("fix")
        out_on = m.get("outage_on")
        rec = recovery_times(self.rows, fix) if fix is not None else {}
        data = {
            "run_id": self.run_id,
            "started_utc": self.started_utc.isoformat(timespec="seconds"),
            "config": {"api": self.base, "n_baseline": self.a.n_base, "n_outage": sent_out,
                       "interval_s": self.a.interval, "chaos_settle_s": self.a.chaos_settle},
            "counts": {
                "attempted": attempts_total,
                "accepted_by_api": accepted_total,
                "rejected_by_api": len(self.rejected),
                "accepted_during_outage": len(outage),
                "saved_at_end": len(self.saved),
                "not_saved_at_end": not_saved,
                "still_in_queues_at_end": in_queues if not_saved else 0,
                "lost": lost,
                "lost_ids": lost_ids,
                "saved_while_outage_on": saved_out_before_fix,
                "fields_changed": len(problems),
                "critical_sent": len(critical),
                "critical_saved_as_critical": critical_saved - sum(1 for r in critical if r["requestId"] in problems),
                "sample_errors": self.sample_errors,
                "outage_saved_within_30s_of_fix": rec.get("saved_within_30s"),
                "slow_calls_over_5s": self.slow_calls,
                "slowest_call_s": round(self.slowest_ms / 1000.0, 1),
            },
            "peaks": {"dead_letter_queue": self.peak_dlq, "dead_letter_at_fix": peak_at_fix,
                      "queue_depth": self.peak_queue},
            "seconds": {
                "outage_start_to_first_dlq": rounded(minus(self.first_dlq_t, out_on)),
                "outage_start_to_degraded": rounded(minus(self.first_degraded_t, out_on)),
                "outage_start_to_all_in_dlq": rounded(minus(m.get("all_in_dlq"), out_on)),
                "outage_length": rounded(minus(fix, out_on)),
                "fix_to_first_saved": rounded(rec.get("first_saved")),
                "fix_to_all_saved": rounded(rec.get("all_saved")),
                "fix_to_dlq_counter_zero": rounded(rec.get("counter_zero")),
            },
            "processing_delay_s": {
                "baseline_median": rounded(statistics.median(base_age)) if base_age else None,
                "baseline_max": rounded(max(base_age)) if base_age else None,
                "outage_median": rounded(statistics.median(out_age)) if out_age else None,
                "outage_max": rounded(max(out_age)) if out_age else None,
            },
            "api_post_ms": {
                "baseline_median": rounded(statistics.median([r["post_ms"] for r in baseline]), 0) if baseline else None,
                "outage_median": rounded(statistics.median([r["post_ms"] for r in outage]), 0) if outage else None,
                "outage_p95": rounded(percentile([r["post_ms"] for r in outage], 95), 0) if outage else None,
            },
            "recovered_within_limit": bool(recovered),
            "marks_s": {k: round(v, 1) for k, v in m.items()},
        }
        data["verdict"] = verdict(data)
        return data

    def write_files(self, data):
        RESULTS_DIR.mkdir(parents=True, exist_ok=True)
        stem = RESULTS_DIR / f"failure_{self.run_id}"
        columns = ["t_s", "phase", "chaos", "queue_waiting", "queue_in_flight", "dead_letter", "health", "accepted", "saved"]
        with open(f"{stem}.csv", "w", newline="", encoding="utf-8") as handle:
            writer = csv.DictWriter(handle, fieldnames=columns)
            writer.writeheader()
            writer.writerows(self.rows)
        with open(f"{stem}.json", "w", encoding="utf-8") as handle:
            json.dump(data, handle, indent=2)
        return f"{stem}.csv", f"{stem}.json"


def verdict(data):
    c = data["counts"]
    if c["accepted_by_api"] == 0:
        return "NO RESULT: the API accepted nothing"
    if c["lost"] == 0 and c["fields_changed"] == 0 and data["recovered_within_limit"]:
        if c["rejected_by_api"]:
            return f"PASS for what the API accepted (but it rejected {c['rejected_by_api']} request(s))"
        if c["saved_while_outage_on"]:
            return (f"PASS: nothing lost, nothing changed, recovered by itself "
                    f"(note: the outage was not total, {c['saved_while_outage_on']} request(s) were saved during it)")
        return "PASS: nothing lost, nothing changed, recovered by itself"
    if c["lost"]:
        return f"FAIL: {c['lost']} accepted request(s) are neither saved nor in any queue (lost)"
    if c["fields_changed"]:
        return f"FAIL: {c['fields_changed']} request(s) came back with different content"
    return (f"INCOMPLETE: recovery did not finish in time; {c['not_saved_at_end']} request(s) are still safe "
            "in the queues, waiting to be replayed")


def fmt(value, unit=""):
    return "n/a" if value is None else f"{value}{unit}"


def print_summary(data):
    c, s, p, d, a = data["counts"], data["seconds"], data["peaks"], data["processing_delay_s"], data["api_post_ms"]
    rows = [
        ("Requests sent in the run (baseline + outage)", c["attempted"]),
        ("Accepted by the API (HTTP 202)", c["accepted_by_api"]),
        ("   of which during the outage", c["accepted_during_outage"]),
        ("Rejected by the API", c["rejected_by_api"]),
        ("Saved in the database at the end", c["saved_at_end"]),
        ("Not saved yet, still waiting in a queue", c["still_in_queues_at_end"]),
        ("REQUESTS LOST", c["lost"]),
        ("Saved while the outage was on (expect 0)", c["saved_while_outage_on"]),
        ("Requests that came back changed", c["fields_changed"]),
        ("Life-threatening requests sent / still CRITICAL", f"{c['critical_sent']} / {c['critical_saved_as_critical']}"),
        ("Peak dead-letter queue", p["dead_letter_queue"]),
        ("Peak queue depth (waiting + in flight)", p["queue_depth"]),
        ("Outage start to first request in dead-letter queue", fmt(s["outage_start_to_first_dlq"], " s")),
        ("Outage start to health DEGRADED", fmt(s["outage_start_to_degraded"], " s")),
        ("Outage start to all requests in dead-letter queue", fmt(s["outage_start_to_all_in_dlq"], " s")),
        ("Outage length (on to fix)", fmt(s["outage_length"], " s")),
        ("Fix to the first held-back request saved", fmt(s["fix_to_first_saved"], " s")),
        ("Held-back requests saved within 30 s of the fix", f"{c['outage_saved_within_30s_of_fix']} of {c['accepted_during_outage']}"),
        ("FIX TO EVERYTHING SAVED (time to recover)", fmt(s["fix_to_all_saved"], " s")),
        ("Fix to dead-letter counter at 0 (it lags)", fmt(s["fix_to_dlq_counter_zero"], " s")),
        ("Normal processing delay, median / max", f"{fmt(d['baseline_median'], ' s')} / {fmt(d['baseline_max'], ' s')}"),
        ("Outage-request delay (created to saved), median / max", f"{fmt(d['outage_median'], ' s')} / {fmt(d['outage_max'], ' s')}"),
        ("API answer time, normal / during outage (median)", f"{fmt(a['baseline_median'], ' ms')} / {fmt(a['outage_median'], ' ms')}"),
        ("Calls over 5 s (slow network) / slowest call", f"{c['slow_calls_over_5s']} / {c['slowest_call_s']} s"),
    ]
    print()
    print("-" * 66)
    print(f" RESULT  run {data['run_id']}")
    print("-" * 66)
    for label, value in rows:
        print(f"  {label:<54} {value}")
    print("-" * 66)
    print("  " + data["verdict"])
    print("-" * 66)


def print_aggregate(all_data):
    keys = [("Requests lost", lambda d: d["counts"]["lost"]),
            ("Peak dead-letter queue", lambda d: d["peaks"]["dead_letter_queue"]),
            ("First request in dead-letter queue (s)", lambda d: d["seconds"]["outage_start_to_first_dlq"]),
            ("Fix to first held-back request saved (s)", lambda d: d["seconds"]["fix_to_first_saved"]),
            ("Fix to everything saved (s)", lambda d: d["seconds"]["fix_to_all_saved"])]
    print()
    print("=" * 66)
    print(f" ALL {len(all_data)} RUNS: min / median / max")
    print("=" * 66)
    for label, pick in keys:
        values = [v for v in (pick(d) for d in all_data) if v is not None]
        if values:
            print(f"  {label:<44} {min(values)} / {rounded(statistics.median(values))} / {max(values)}")
        else:
            print(f"  {label:<44} n/a")
    print("  Verdicts: " + "; ".join(d["verdict"].split(":")[0] for d in all_data))


# ----------------------------------------------------------------------
# Pre-flight and main
# ----------------------------------------------------------------------

def preflight(args, base, chaos, account=None):
    print("PRE-FLIGHT CHECKS")
    print(f"  app address ........ {base}")
    status, data, ms = http(base, "GET", "/status")
    if status != 200 or not isinstance(data, dict):
        raise Failure(f"the app did not answer /status properly (HTTP {status}). Check the address and your internet.")
    print(f"  app answers ........ yes ({ms:.0f} ms)")

    status, _, _ = http(base, "GET", "/requests", token=account.token() if account else None)
    if status == 200:
        print("  can read the list .. yes" + (f" (signed in as {account.name()})" if account else " (this app needs no sign-in)"))
    elif status == 401 and not account:
        raise Failure("the responder list now needs a sign-in. Add --user your@email (the password is asked, hidden).")
    elif status == 401:
        raise Failure("the app refused the sign-in token (HTTP 401). Check that the computer's clock is right and try again.")
    elif status == 403:
        raise Failure("this account has no responder role (HTTP 403). Ask the control room to add it to the Responders group.")
    else:
        raise Failure(f"the list of requests did not answer properly (HTTP {status}).")

    try:
        value = chaos.get()
    except Failure as err:
        raise Failure(f"cannot read the chaos switch {chaos.name}: {err}\n"
                      "  Check that `aws sts get-caller-identity` works in this window and that the region is right.")
    print(f"  chaos switch ....... {value}   ({chaos.name})")
    if value != "off":
        print("  it was left ON by an earlier test, so switching it off first")
    chaos.set("off")
    if chaos.get() != "off":
        raise Failure("could not switch the chaos switch off")
    print("  can write switch ... yes")

    waited = 0
    while True:
        status, data, _ = http(base, "GET", "/status")
        busy = (data or {}).get("deadLetterCount", 0) or (data or {}).get("queueWaiting", 0) or (data or {}).get("queueInFlight", 0)
        if status == 200 and not busy:
            break
        if args.force:
            print("  system not idle, continuing because of --force")
            break
        if waited >= args.idle_wait:
            raise Failure("the system is not idle (the queue or dead-letter queue still has messages). "
                          "Wait a few minutes (the recovery job runs every minute) and try again, or use --force.")
        print(f"  waiting for the queues to empty ({waited}s) ...")
        time.sleep(10)
        waited += 10
    print("  system idle ........ yes (queue and dead-letter queue are empty)")
    print("  all checks passed")


def parse(argv):
    p = argparse.ArgumentParser(description="ResQLink failure experiment (see the top of this file).")
    p.add_argument("--api", default=os.environ.get("RESQLINK_API", DEFAULT_API), help="app address without a trailing slash")
    p.add_argument("--user", default=os.environ.get("RESQLINK_USER"), help="responder email to sign in with (password is asked, or set RESQLINK_PASSWORD)")
    p.add_argument("--auth-endpoint", default=None, help=argparse.SUPPRESS)
    p.add_argument("--param", default=DEFAULT_PARAM, help="name of the chaos switch parameter")
    p.add_argument("--region", default=DEFAULT_REGION)
    p.add_argument("--aws", default="aws", help="name of the aws command")
    p.add_argument("--runs", type=int, default=1, help="how many full runs (default 1)")
    p.add_argument("--n-base", type=int, default=10, help="requests sent before the outage")
    p.add_argument("--n-out", type=int, default=30, help="requests sent during the outage")
    p.add_argument("--interval", type=float, default=1.0, help="seconds between requests")
    p.add_argument("--sample-every", type=float, default=2.0, help="seconds between status checks")
    p.add_argument("--chaos-settle", type=float, default=15.0, help="seconds to wait after switching the outage on")
    p.add_argument("--baseline-wait", type=float, default=60.0)
    p.add_argument("--hold-max", type=float, default=300.0, help="longest wait for requests to reach the dead-letter queue")
    p.add_argument("--recover-max", type=float, default=420.0, help="longest wait for recovery after the fix")
    p.add_argument("--counter-wait", type=float, default=60.0, help="how long to let the dead-letter counter settle after everything is saved")
    p.add_argument("--idle-wait", type=float, default=150.0)
    p.add_argument("--gap", type=float, default=30.0, help="seconds to rest between runs")
    p.add_argument("--keep", action="store_true", help="leave the test requests open on the dashboard")
    p.add_argument("--force", action="store_true", help="run even if the queues are not empty")
    p.add_argument("--yes", action="store_true", help="do not ask for confirmation")
    p.add_argument("--check", action="store_true", help="only run the pre-flight checks")
    p.add_argument("--off", action="store_true", help="panic button: switch the failure off and exit")
    a = p.parse_args(argv)
    if a.runs < 1 or a.n_out < 1:
        p.error("--runs and --n-out must be at least 1")
    if a.n_base < 0:
        p.error("--n-base cannot be negative")
    return a


def main(argv=None):
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(errors="replace")
        except Exception:
            pass
    args = parse(argv)
    base = args.api.rstrip("/")
    aws = shutil.which(args.aws)
    if not aws:
        print(f"ERROR: the '{args.aws}' command was not found. Open a new PowerShell window and try `aws --version`.")
        return 2
    chaos = Chaos(args.param, args.region, aws)
    if args.off:
        if chaos.restore():
            print("Chaos switch is OFF. The system is back to normal.")
            return 0
        print("Could not confirm that the switch is off. Check `aws sts get-caller-identity` and the region.")
        return 3

    # If this window is asked to stop in any other way (not only Ctrl+C), still clean up.
    def stop_cleanly(signum, frame):
        raise KeyboardInterrupt()

    for name in ("SIGTERM", "SIGBREAK", "SIGHUP"):
        if hasattr(signal, name):
            try:
                signal.signal(getattr(signal, name), stop_cleanly)
            except (ValueError, OSError):
                pass

    results, code = [], 0
    try:
        account = open_account(args, base)
        preflight(args, base, chaos, account)
        if args.check:
            return 0
        minutes = args.runs * (args.n_base + args.n_out + 200) / 60.0
        print()
        print("PLAN")
        print(f"  {args.runs} run(s). Each run: send {args.n_base} normal requests, switch the processor OFF,")
        print(f"  send {args.n_out} more during the outage, wait for them to land in the dead-letter queue,")
        print("  switch the processor back ON, and measure how long the system takes to heal itself.")
        print(f"  Expect roughly {minutes:.0f}-{minutes * 1.6:.0f} minutes. Test data only; the failure is always switched off at the end.")
        print("  Tip: open the Responder dashboard in a browser and watch the pipeline strip while this runs.")
        if not args.yes and input("\nType yes to start: ").strip().lower() != "yes":
            print("Cancelled. Nothing was sent.")
            return 0
        for number in range(1, args.runs + 1):
            run = Run(args, base, chaos, number, account)
            data = run.execute()
            csv_path, json_path = run.write_files(data)
            results.append(data)
            print_summary(data)
            print(f"  timeline: {csv_path}")
            print(f"  summary:  {json_path}")
            if number < args.runs:
                print(f"\nresting {args.gap:.0f}s before the next run ...")
                time.sleep(args.gap)
        if len(results) > 1:
            print_aggregate(results)
    except KeyboardInterrupt:
        print("\nStopped by you.")
        code = 130
    except Failure as err:
        print(f"\nERROR: {err}")
        code = 1
    finally:
        if chaos.touched:
            print("\nSwitching the failure off ...")
            if chaos.restore():
                print("Chaos switch is OFF. The system is back to normal.")
            else:
                print("!!! COULD NOT CONFIRM THAT THE FAILURE IS OFF. Run this now:")
                print(f"    aws ssm put-parameter --name {args.param} --value off --overwrite --region {args.region}")
                code = code or 3
    return code


if __name__ == "__main__":
    sys.exit(main())
