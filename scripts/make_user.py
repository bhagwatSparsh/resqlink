#!/usr/bin/env python3
"""Responder accounts for ResQLink (a tool for the control room).

Nobody can sign themselves up: accounts are made here, by whoever holds the AWS
login for the project. Only the Python standard library and the `aws` command
are used. The password is typed hidden (or read from RESQLINK_NEW_PASSWORD), is
never written to a file, and no email is sent.

Two roles:
  responder      volunteers and field teams: see requests, take them, resolve them
  control-room   the same, and can also hand a request back ("Reassign") from anyone

Usage (PowerShell or the VS Code terminal, from the resqlink folder):
    py scripts\\make_user.py create priya@example.org --role responder --name "Priya"
    py scripts\\make_user.py create you@example.org --role control-room --name "Control room"
    py scripts\\make_user.py list
    py scripts\\make_user.py disable priya@example.org        # lock an account
    py scripts\\make_user.py enable priya@example.org

Running `create` again for an existing email sets a new password and the role you give.
Add --stack / --region if the project was deployed under another name or region.
"""

import argparse
import getpass
import json
import os
import re
import shutil
import subprocess
import sys

DEFAULT_STACK = "resqlink"
DEFAULT_REGION = "ap-south-1"
ROLES = {"responder": "Responders", "control-room": "ControlRoom"}
ROLE_WORDS = {"Responders": "Responder", "ControlRoom": "Control room"}
NAME_MAX = 40  # the same limit the API puts on a name it shows to others

# These must match PasswordPolicy in template.yaml (a test checks that they do).
PASSWORD_MIN_LENGTH = 10
PASSWORD_NEEDS = (("a lowercase letter", r"[a-z]"), ("an uppercase letter", r"[A-Z]"), ("a number", r"[0-9]"))

EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")


class Failure(Exception):
    """Something the person running the tool needs to know about."""


class Aws:
    """Runs the `aws` command and returns what it printed as JSON."""

    def __init__(self, command, region):
        self.command, self.region = command, region

    def run(self, *args):
        full = [self.command, *args, "--region", self.region, "--output", "json"]
        try:
            done = subprocess.run(full, capture_output=True, text=True, timeout=60)
        except (OSError, subprocess.TimeoutExpired) as err:
            raise Failure(f"could not run the aws command: {err}")
        if done.returncode != 0:
            error = done.stderr.strip() or done.stdout.strip() or "no details"
            found = re.search(r"\((\w+)\)", error)
            raise AwsError(found.group(1) if found else "", error)
        text = done.stdout.strip()
        return json.loads(text) if text else {}


class AwsError(Failure):
    def __init__(self, kind, text):
        super().__init__("aws said: " + text)
        self.kind = kind


# ----------------------------------------------------------------------
# Checks on what the person typed
# ----------------------------------------------------------------------

def check_email(email):
    email = email.strip()
    if not EMAIL_RE.match(email) or len(email) > 254:
        raise Failure(f"'{email}' does not look like an email address.")
    return email


def clean_name(name, email):
    name = " ".join((name or "").split()) or email.split("@")[0]
    name = "".join(c for c in name if c.isprintable())[:NAME_MAX].strip()
    return name or "Responder"


def password_problem(password):
    """None when the password is allowed, otherwise a plain sentence saying what is missing."""
    if len(password) < PASSWORD_MIN_LENGTH:
        return f"The password needs at least {PASSWORD_MIN_LENGTH} characters."
    missing = [words for words, pattern in PASSWORD_NEEDS if not re.search(pattern, password)]
    if missing:
        return "The password also needs " + " and ".join(missing) + "."
    return None


def ask_password(email):
    password = os.environ.get("RESQLINK_NEW_PASSWORD")
    if password is None:
        password = getpass.getpass(f"New password for {email} (typing is hidden): ")
        if getpass.getpass("Type it again: ") != password:
            raise Failure("the two passwords were different. Nothing was changed.")
    problem = password_problem(password)
    if problem:
        raise Failure(problem + " Nothing was changed.")
    return password


# ----------------------------------------------------------------------
# What it does in AWS
# ----------------------------------------------------------------------

def find_pool(aws, stack, pool_id=None):
    if pool_id:
        return pool_id
    try:
        stacks = aws.run("cloudformation", "describe-stacks", "--stack-name", stack).get("Stacks") or []
    except AwsError as err:
        raise Failure(f"could not read the stack '{stack}': {err}\n"
                      "  Check the stack name and region (--stack, --region), and that `aws sts get-caller-identity` works.")
    for output in (stacks[0].get("Outputs") if stacks else None) or []:
        if output.get("OutputKey") == "UserPoolId":
            return output["OutputValue"]
    raise Failure(f"the stack '{stack}' has no UserPoolId output. Deploy the version with login first (sam deploy).")


def groups_of(aws, pool, email):
    found = aws.run("cognito-idp", "admin-list-groups-for-user", "--user-pool-id", pool, "--username", email)
    return {g["GroupName"] for g in found.get("Groups", [])}


def create_user(aws, pool, email, role, name, name_given, password, confirm):
    """Make the account (or reset an existing one) and put it in exactly one role. Returns True if it already existed."""
    existed = False
    try:
        aws.run("cognito-idp", "admin-create-user", "--user-pool-id", pool, "--username", email,
                "--message-action", "SUPPRESS",
                "--user-attributes", json.dumps([{"Name": "email", "Value": email},
                                                  {"Name": "email_verified", "Value": "true"},
                                                  {"Name": "name", "Value": name}]))
    except AwsError as err:
        if err.kind != "UsernameExistsException":
            raise
        existed = True
        if not confirm(f"{email} already has an account. Set a new password and the role '{role}' for it? Type yes: "):
            raise Failure("Cancelled. Nothing was changed.")
        if name_given:
            aws.run("cognito-idp", "admin-update-user-attributes", "--user-pool-id", pool, "--username", email,
                    "--user-attributes", json.dumps([{"Name": "name", "Value": name}]))
    try:
        aws.run("cognito-idp", "admin-set-user-password", "--user-pool-id", pool, "--username", email,
                "--password", password, "--permanent")
    except AwsError as err:
        if err.kind == "InvalidPasswordException":
            raise Failure("Cognito did not accept that password (it may have stricter rules than this tool knows). Try a longer one.")
        raise
    wanted = ROLES[role]
    current = groups_of(aws, pool, email)
    for other in set(ROLES.values()) - {wanted}:
        if other in current:
            aws.run("cognito-idp", "admin-remove-user-from-group", "--user-pool-id", pool, "--username", email, "--group-name", other)
    if wanted not in current:
        aws.run("cognito-idp", "admin-add-user-to-group", "--user-pool-id", pool, "--username", email, "--group-name", wanted)
    return existed


def list_users(aws, pool):
    """Rows of (email, name, role, enabled) for every account."""
    roles = {}
    for group in ROLES.values():
        for user in aws.run("cognito-idp", "list-users-in-group", "--user-pool-id", pool, "--group-name", group).get("Users", []):
            roles[user["Username"]] = ROLE_WORDS[group]
    rows = []
    for user in aws.run("cognito-idp", "list-users", "--user-pool-id", pool).get("Users", []):
        attrs = {a["Name"]: a["Value"] for a in user.get("Attributes", [])}
        rows.append((attrs.get("email", user["Username"]), attrs.get("name", ""),
                     roles.get(user["Username"], "NO ROLE"), bool(user.get("Enabled", True))))
    return sorted(rows)


def set_enabled(aws, pool, email, enabled):
    try:
        aws.run("cognito-idp", "admin-enable-user" if enabled else "admin-disable-user",
                "--user-pool-id", pool, "--username", email)
        if not enabled:
            aws.run("cognito-idp", "admin-user-global-sign-out", "--user-pool-id", pool, "--username", email)
    except AwsError as err:
        if err.kind == "UserNotFoundException":
            raise Failure(f"there is no account for {email}. Use `list` to see the accounts.")
        raise


# ----------------------------------------------------------------------
# Command line
# ----------------------------------------------------------------------

def parse(argv):
    p = argparse.ArgumentParser(description="ResQLink responder accounts (see the top of this file).")
    p.add_argument("--stack", default=DEFAULT_STACK, help="name of the deployed stack (default resqlink)")
    p.add_argument("--region", default=DEFAULT_REGION)
    p.add_argument("--aws", default="aws", help="name of the aws command")
    p.add_argument("--pool-id", default=None, help="user pool id (normally read from the stack)")
    p.add_argument("--yes", action="store_true", help="do not ask for confirmation")
    sub = p.add_subparsers(dest="command", required=True)
    c = sub.add_parser("create", help="make an account, or reset the password and role of an existing one")
    c.add_argument("email")
    c.add_argument("--role", required=True, choices=sorted(ROLES))
    c.add_argument("--name", default=None, help="the name other responders see (default: the start of the email)")
    sub.add_parser("list", help="show every account, its role and whether it is enabled")
    for word in ("disable", "enable"):
        sub.add_parser(word, help=f"{word} an account").add_argument("email")
    return p.parse_args(argv)


def main(argv=None):
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(errors="replace")
        except Exception:
            pass
    args = parse(argv)
    command = shutil.which(args.aws)
    if not command:
        print(f"ERROR: the '{args.aws}' command was not found. Open a new terminal window and try `aws --version`.")
        return 2
    aws = Aws(command, args.region)

    def confirm(question):
        return args.yes or input(question).strip().lower() == "yes"

    try:
        if args.command in ("create", "disable", "enable"):
            email = check_email(args.email)
        pool = find_pool(aws, args.stack, args.pool_id)
        if args.command == "create":
            name = clean_name(args.name, email)
            password = ask_password(email)
            existed = create_user(aws, pool, email, args.role, name, bool(args.name), password, confirm)
            print(("Updated" if existed else "Created") + f" {email} as {ROLE_WORDS[ROLES[args.role]]} (shown to others as '{name}').")
            print("They sign in on the Responder dashboard page with that email and password.")
        elif args.command == "list":
            rows = list_users(aws, pool)
            if not rows:
                print("No accounts yet. Make one with: py scripts\\make_user.py create you@example.org --role control-room")
            for email, name, role, enabled in rows:
                print(f"  {email:<34} {name:<22} {role:<13} {'enabled' if enabled else 'DISABLED'}")
        else:
            enabled = args.command == "enable"
            set_enabled(aws, pool, email, enabled)
            print(f"{email} is now {'enabled' if enabled else 'disabled'}.")
            if not enabled:
                print("They cannot sign in again. A sign-in they already hold can keep working for up to an hour")
                print("(it is checked by its signature, not by asking Cognito each time), then it cannot be renewed.")
    except Failure as err:
        print(f"\nERROR: {err}")
        return 1
    except KeyboardInterrupt:
        print("\nStopped by you. Nothing more was changed.")
        return 130
    return 0


if __name__ == "__main__":
    sys.exit(main())
