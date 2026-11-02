"""Tests for scripts/make_user.py, run against a simulated Cognito (moto).

The tool talks to AWS through the `aws` command. Here the command is replaced by a stand-in that turns
each call into the matching boto3 call on a moto user pool, so the parameter names and shapes are checked
by botocore's own model of the API and the behaviour (groups, enabled flag, existing users) by moto.
"""

import importlib.util
import json
import os
import re
import subprocess
import sys
import unittest
from pathlib import Path
from unittest import mock

import boto3
import botocore.session
from moto import mock_aws

ROOT = Path(__file__).resolve().parent.parent
spec = importlib.util.spec_from_file_location("make_user", ROOT / "scripts" / "make_user.py")
mu = importlib.util.module_from_spec(spec)
spec.loader.exec_module(mu)

REGION = "ap-south-1"
GOOD = "Fine-Passw0rd"


def _pascal(flag):
    return "".join(part.capitalize() for part in flag.lstrip("-").split("-"))


def _snake(operation):
    return operation.replace("-", "_")


class FakeAws:
    """Stands in for `subprocess.run([aws, service, operation, --flags ...])`."""

    def __init__(self, pool_id, stack_name="resqlink"):
        self.pool_id, self.stack_name = pool_id, stack_name
        self.client = boto3.client("cognito-idp", region_name=REGION)
        self.model = botocore.session.get_session().get_service_model("cognito-idp")
        self.calls = []

    def __call__(self, command, **kwargs):
        _, service, operation, *rest = command
        self.calls.append((service, operation, rest))
        if service == "cloudformation":
            if "--stack-name" in rest and rest[rest.index("--stack-name") + 1] != self.stack_name:
                return self._error("ValidationError", "DescribeStacks", f"Stack with id {rest[rest.index('--stack-name') + 1]} does not exist")
            stacks = {"Stacks": [{"Outputs": [{"OutputKey": "UserPoolId", "OutputValue": self.pool_id},
                                              {"OutputKey": "ApiUrl", "OutputValue": "https://x"}]}]}
            return subprocess.CompletedProcess(command, 0, json.dumps(stacks), "")
        params, i = {}, 0
        shapes = self.model.operation_model("".join(p.capitalize() for p in operation.split("-"))).input_shape.members
        while i < len(rest):
            flag = rest[i]
            if flag in ("--region", "--output"):
                i += 2
                continue
            key = _pascal(flag)
            kind = shapes[key].type_name
            if kind == "boolean":
                params[key], i = True, i + 1
            else:
                value = rest[i + 1]
                params[key] = json.loads(value) if kind in ("list", "structure") else value
                i += 2
        try:
            response = getattr(self.client, _snake(operation))(**params)
        except self.client.exceptions.ClientError as err:
            return self._error(err.response["Error"]["Code"], "".join(p.capitalize() for p in operation.split("-")), err.response["Error"]["Message"])
        response.pop("ResponseMetadata", None)
        return subprocess.CompletedProcess(command, 0, json.dumps(response, default=str), "")

    @staticmethod
    def _error(code, op, message):
        return subprocess.CompletedProcess([], 254, "", f"An error occurred ({code}) when calling the {op} operation: {message}")


class Base(unittest.TestCase):
    def setUp(self):
        self.env = mock.patch.dict(os.environ, {"AWS_ACCESS_KEY_ID": "x", "AWS_SECRET_ACCESS_KEY": "x", "AWS_DEFAULT_REGION": REGION})
        self.env.start()
        self.moto = mock_aws()
        self.moto.start()
        self.pool = boto3.client("cognito-idp", region_name=REGION).create_user_pool(
            PoolName="t", UsernameAttributes=["email"], AdminCreateUserConfig={"AllowAdminCreateUserOnly": True})["UserPool"]["Id"]
        for group in ("Responders", "ControlRoom"):
            boto3.client("cognito-idp", region_name=REGION).create_group(UserPoolId=self.pool, GroupName=group)
        self.fake = FakeAws(self.pool)
        self.patch = mock.patch.object(mu.subprocess, "run", self.fake)
        self.patch.start()
        self.which = mock.patch.object(mu.shutil, "which", lambda name: "/usr/bin/" + name)
        self.which.start()
        self.cognito = self.fake.client

    def tearDown(self):
        self.which.stop()
        self.patch.stop()
        self.moto.stop()
        self.env.stop()

    def run_tool(self, *argv, password=GOOD, answers=()):
        env = {"RESQLINK_NEW_PASSWORD": password} if password is not None else {}
        out = []
        with mock.patch.dict(os.environ, env), mock.patch("builtins.input", side_effect=list(answers)), \
                mock.patch("builtins.print", lambda *a, **k: out.append(" ".join(str(x) for x in a))):
            code = mu.main(list(argv))
        return code, "\n".join(out)

    def groups(self, email):
        return {g["GroupName"] for g in self.cognito.admin_list_groups_for_user(UserPoolId=self.pool, Username=email)["Groups"]}

    def attrs(self, email):
        user = self.cognito.admin_get_user(UserPoolId=self.pool, Username=email)
        return {a["Name"]: a["Value"] for a in user["UserAttributes"]}, user


class CreateTests(Base):
    def test_a_responder_is_created_with_a_permanent_password_and_one_role(self):
        code, out = self.run_tool("create", "Priya@Example.org ".strip(), "--role", "responder", "--name", "Priya")
        self.assertEqual(code, 0, out)
        email = "Priya@Example.org"
        attrs, user = self.attrs(email)
        self.assertEqual(attrs["name"], "Priya")
        self.assertEqual(attrs["email_verified"], "true")
        self.assertEqual(user["UserStatus"], "CONFIRMED", "the password is permanent, so there is no 'change it' step on first sign-in")
        self.assertEqual(self.groups(email), {"Responders"})
        self.assertIn("Created", out)
        self.assertNotIn(GOOD, out, "the password must never be printed")

    def test_no_welcome_email_is_sent(self):
        self.run_tool("create", "a@example.org", "--role", "responder")
        create = [c for c in self.fake.calls if c[1] == "admin-create-user"][0]
        self.assertIn("SUPPRESS", create[2])

    def test_a_control_room_account_gets_the_other_group(self):
        self.run_tool("create", "boss@example.org", "--role", "control-room", "--name", "District control room")
        self.assertEqual(self.groups("boss@example.org"), {"ControlRoom"})

    def test_the_name_defaults_to_the_start_of_the_email_and_is_cleaned(self):
        self.run_tool("create", "kiran.v@example.org", "--role", "responder")
        self.assertEqual(self.attrs("kiran.v@example.org")[0]["name"], "kiran.v")
        self.run_tool("create", "long@example.org", "--role", "responder", "--name", "  " + "x" * 80 + "\n")
        self.assertEqual(len(self.attrs("long@example.org")[0]["name"]), mu.NAME_MAX)

    def test_running_it_again_resets_the_password_and_swaps_the_role_after_asking(self):
        self.run_tool("create", "a@example.org", "--role", "responder", "--name", "Asha")
        code, out = self.run_tool("create", "a@example.org", "--role", "control-room", answers=["yes"])
        self.assertEqual(code, 0, out)
        self.assertIn("Updated", out)
        self.assertEqual(self.groups("a@example.org"), {"ControlRoom"}, "never left in both roles")
        self.assertEqual(self.attrs("a@example.org")[0]["name"], "Asha", "the name stays unless one is given")

    def test_saying_no_changes_nothing(self):
        self.run_tool("create", "a@example.org", "--role", "responder")
        before = len(self.fake.calls)
        code, out = self.run_tool("create", "a@example.org", "--role", "control-room", answers=["no"])
        self.assertEqual(code, 1)
        self.assertIn("Nothing was changed", out)
        self.assertEqual(self.groups("a@example.org"), {"Responders"})
        self.assertNotIn("admin-set-user-password", [c[1] for c in self.fake.calls[before:]])

    def test_yes_flag_skips_the_question(self):
        self.run_tool("create", "a@example.org", "--role", "responder")
        code, _ = self.run_tool("--yes", "create", "a@example.org", "--role", "control-room")
        self.assertEqual(code, 0)

    def test_bad_input_is_refused_before_anything_is_created(self):
        for argv, password in ((("create", "not-an-email", "--role", "responder"), GOOD),
                               (("create", "a@example.org", "--role", "responder"), "short1A"),
                               (("create", "a@example.org", "--role", "responder"), "alllowercase123"),
                               (("create", "a@example.org", "--role", "responder"), "NoNumbersHereAtAll")):
            with self.subTest(argv=argv, password=password):
                code, out = self.run_tool(*argv, password=password)
                self.assertEqual(code, 1)
                self.assertEqual(self.cognito.list_users(UserPoolId=self.pool)["Users"], [])
                self.assertNotIn(password, out)

    def test_the_two_typed_passwords_must_match(self):
        with mock.patch.object(mu.getpass, "getpass", side_effect=[GOOD, GOOD + "x"]), mock.patch.dict(os.environ, clear=False):
            os.environ.pop("RESQLINK_NEW_PASSWORD", None)
            with self.assertRaises(mu.Failure):
                mu.ask_password("a@example.org")

    def test_the_stack_can_be_named_and_a_wrong_name_is_explained(self):
        code, out = self.run_tool("--stack", "other", "create", "a@example.org", "--role", "responder")
        self.assertEqual(code, 1)
        self.assertIn("could not read the stack 'other'", out)

    def test_pool_id_can_be_given_directly(self):
        code, _ = self.run_tool("--pool-id", self.pool, "--stack", "does-not-exist", "create", "a@example.org", "--role", "responder")
        self.assertEqual(code, 0)


class ListAndSwitchTests(Base):
    def setUp(self):
        super().setUp()
        self.run_tool("create", "priya@example.org", "--role", "responder", "--name", "Priya")
        self.run_tool("create", "boss@example.org", "--role", "control-room", "--name", "Control room")
        self.cognito.admin_create_user(UserPoolId=self.pool, Username="norole@example.org", MessageAction="SUPPRESS",
                                       UserAttributes=[{"Name": "email", "Value": "norole@example.org"}])

    def test_list_shows_role_name_and_whether_enabled(self):
        code, out = self.run_tool("list")
        self.assertEqual(code, 0)
        lines = {line.split()[0]: line for line in out.splitlines() if "@" in line}
        self.assertIn("Responder", lines["priya@example.org"])
        self.assertIn("Control room", lines["boss@example.org"])
        self.assertIn("NO ROLE", lines["norole@example.org"])
        self.assertIn("enabled", lines["priya@example.org"])

    def test_disable_locks_the_account_and_says_the_honest_limit(self):
        code, out = self.run_tool("disable", "priya@example.org")
        self.assertEqual(code, 0)
        self.assertFalse(self.attrs("priya@example.org")[1]["Enabled"])
        self.assertIn("up to an hour", out)
        self.assertIn("admin-user-global-sign-out", [c[1] for c in self.fake.calls], "their refresh token is revoked too")
        _, listing = self.run_tool("list")
        self.assertIn("DISABLED", [l for l in listing.splitlines() if "priya" in l][0])

    def test_enable_turns_it_back_on(self):
        self.run_tool("disable", "priya@example.org")
        code, out = self.run_tool("enable", "priya@example.org")
        self.assertEqual(code, 0)
        self.assertTrue(self.attrs("priya@example.org")[1]["Enabled"])
        self.assertNotIn("up to an hour", out)

    def test_an_unknown_account_is_explained(self):
        code, out = self.run_tool("disable", "ghost@example.org")
        self.assertEqual(code, 1)
        self.assertIn("there is no account for ghost@example.org", out)

    def test_an_empty_pool_says_how_to_start(self):
        for email in ("priya@example.org", "boss@example.org", "norole@example.org"):
            self.cognito.admin_delete_user(UserPoolId=self.pool, Username=email)
        code, out = self.run_tool("list")
        self.assertEqual(code, 0)
        self.assertIn("No accounts yet", out)


class RulesAgreeWithTheTemplateTests(unittest.TestCase):
    def test_password_rules_match_the_user_pool_in_template_yaml(self):
        text = (ROOT / "template.yaml").read_text(encoding="utf-8")
        block = text[text.index("PasswordPolicy:"):]
        block = block[:block.index("\n\n")]
        self.assertEqual(int(re.search(r"MinimumLength:\s*(\d+)", block).group(1)), mu.PASSWORD_MIN_LENGTH)
        wanted = {"lowercase": "a lowercase letter", "uppercase": "an uppercase letter", "numbers": "a number"}
        for key, words in wanted.items():
            self.assertRegex(block, rf"Require{key.capitalize()}:\s*true")
            self.assertIn(words, [w for w, _ in mu.PASSWORD_NEEDS])
        self.assertRegex(block, r"RequireSymbols:\s*false")

    def test_group_names_match_the_template_and_the_api(self):
        template = (ROOT / "template.yaml").read_text(encoding="utf-8")
        api = (ROOT / "src" / "api" / "app.py").read_text(encoding="utf-8")
        for group in mu.ROLES.values():
            self.assertIn(f"GroupName: {group}", template)
            self.assertIn(f'"{group}"', api)

    def test_the_name_limit_matches_the_api(self):
        api = (ROOT / "src" / "api" / "app.py").read_text(encoding="utf-8")
        self.assertEqual(int(re.search(r"RESPONDER_NAME_MAX\s*=\s*(\d+)", api).group(1)), mu.NAME_MAX)

    def test_script_is_standard_library_only_and_plain_ascii(self):
        text = (ROOT / "scripts" / "make_user.py").read_text(encoding="utf-8")
        text.encode("ascii")
        imports = {line.split()[1].split(".")[0] for line in text.splitlines() if line.startswith(("import ", "from "))}
        self.assertLessEqual(imports, {"argparse", "getpass", "json", "os", "re", "shutil", "subprocess", "sys"})

    def test_the_password_is_never_a_command_line_option_of_the_tool(self):
        with self.assertRaises(SystemExit), mock.patch("sys.stderr"):
            mu.parse(["create", "a@example.org", "--role", "responder", "--password", "x"])


if __name__ == "__main__":
    unittest.main()
