"""The deployment template and the code must agree about which routes exist.

A route that is in the code but not in template.yaml works on your laptop and
answers 404 once deployed. This test catches that before `sam deploy`."""

import ast
import os
import re
import unittest

import helpers

ROOT = helpers.ROOT


def routes_in_code(lambda_name):
    """The keys of the ROUTES dictionary in src/<lambda_name>/app.py, read without importing it."""
    tree = ast.parse((ROOT / "src" / lambda_name / "app.py").read_text(encoding="utf-8"))
    for node in ast.walk(tree):
        if isinstance(node, ast.Assign) and any(getattr(t, "id", "") == "ROUTES" for t in node.targets):
            if isinstance(node.value, ast.Dict):
                return {k.value for k in node.value.keys}
    return None


def routes_in_template():
    text = (ROOT / "template.yaml").read_text(encoding="utf-8")
    pairs = re.findall(r"Path:\s*(\S+)\s*\n\s*Method:\s*(\S+)", text)
    return {f"{method} {path}" for path, method in pairs}


# routes that need a sign-in; everything else must stay open. (The three volunteer routes also check
# in the code that the account is a control-room account; that is tested with the API.)
SIGN_IN_REQUIRED = {
    "GET /requests",
    "POST /requests/{requestId}/claim",
    "POST /requests/{requestId}/release",
    "POST /requests/{requestId}/resolve",
    "GET /requests/{requestId}/photo",
    "GET /volunteers",
    "POST /volunteers/{volunteerId}/approve",
    "POST /volunteers/{volunteerId}/decline",
}


def translated_api_paths():
    """Translate template.yaml the way `sam deploy` does and return {route: security}.

    Needs aws-sam-translator (installed together with cfn-lint). Function code
    locations are replaced with a dummy S3 address, because only the API matters here."""
    os.environ.setdefault("AWS_DEFAULT_REGION", "ap-south-1")
    from samtranslator.translator.transform import transform
    from samtranslator.yaml_helper import yaml_parse
    from samtranslator.translator.managed_policy_translator import ManagedPolicyLoader

    class FakeIam:
        def get_paginator(self, name):
            class Pages:
                def paginate(self, **kw):
                    return [{"Policies": []}]
            return Pages()

    template = yaml_parse((ROOT / "template.yaml").read_text(encoding="utf-8"))
    for resource in template["Resources"].values():
        if resource.get("Type") == "AWS::Serverless::Function":
            resource["Properties"]["CodeUri"] = "s3://bucket/key"
    out = transform(template, {}, ManagedPolicyLoader(FakeIam()))
    api = next(r for r in out["Resources"].values() if r["Type"] == "AWS::ApiGatewayV2::Api")
    routes = {}
    for path, methods in api["Properties"]["Body"]["paths"].items():
        for method, spec in methods.items():
            routes[f"{method.upper()} {path}"] = spec.get("security")
    return routes, api["Properties"]["Body"]


def sam_translator_available():
    try:
        import samtranslator  # noqa: F401
        return True
    except ImportError:
        return False


@unittest.skipUnless(sam_translator_available(), "pip install aws-sam-translator (comes with cfn-lint)")
class SignInTests(unittest.TestCase):
    def test_exactly_the_responder_routes_need_a_sign_in(self):
        routes, _ = translated_api_paths()
        protected = {route for route, security in routes.items() if security}
        self.assertEqual(protected, SIGN_IN_REQUIRED)
        for route in protected:
            self.assertEqual(routes[route], [{"ResponderJwt": []}], route)

    def test_the_form_the_tracker_and_the_health_check_stay_open(self):
        routes, _ = translated_api_paths()
        for route in ("POST /sos", "GET /requests/{requestId}", "GET /status", "GET /", "GET /static/{file}",
                      "POST /volunteers"):
            with self.subTest(route=route):
                self.assertIn(route, routes)
                self.assertFalse(routes[route], "a person in danger must never meet a login screen")

    def test_tokens_are_checked_against_our_pool_and_our_app(self):
        _, body = translated_api_paths()
        scheme = body["components"]["securitySchemes"]["ResponderJwt"]["x-amazon-apigateway-authorizer"]
        self.assertEqual(scheme["type"], "jwt")
        self.assertEqual(scheme["identitySource"], "$request.header.Authorization")
        self.assertEqual(scheme["jwtConfiguration"]["audience"], [{"Ref": "UserPoolClient"}])
        self.assertIn("UserPool", str(scheme["jwtConfiguration"]["issuer"]))

    def test_the_open_volunteer_form_is_throttled_harder_than_the_rest(self):
        _, body = translated_api_paths()
        text = (ROOT / "template.yaml").read_text(encoding="utf-8")
        default = int(re.search(r"DefaultRouteSettings:.*?ThrottlingRateLimit:\s*(\d+)", text, re.S).group(1))
        form = re.search(r'"POST /volunteers":\s*\n\s*ThrottlingBurstLimit:\s*(\d+)\s*\n\s*ThrottlingRateLimit:\s*(\d+)', text)
        self.assertIsNotNone(form, "the open volunteer form needs its own, lower limit")
        self.assertLess(int(form.group(2)), default)
        self.assertLessEqual(int(form.group(1)), 10)

    def test_the_browser_may_send_the_authorization_header(self):
        _, body = translated_api_paths()
        self.assertIn("authorization", [h.lower() for h in body["x-amazon-apigateway-cors"]["allowHeaders"]])


class TemplateTests(unittest.TestCase):
    def test_nobody_can_sign_themselves_up(self):
        text = (ROOT / "template.yaml").read_text(encoding="utf-8")
        self.assertRegex(text, r"AllowAdminCreateUserOnly:\s*true")
        self.assertIn("ControlRoom", text)
        self.assertRegex(text, r"GroupName:\s*Responders")

    def test_api_routes_in_the_code_are_all_deployed(self):
        code = routes_in_code("api")
        self.assertTrue(code, "could not read ROUTES from src/api/app.py")
        missing = code - routes_in_template()
        self.assertEqual(missing, set(), "in the code but not in template.yaml")

    def test_every_deployed_route_has_code_behind_it(self):
        in_template = routes_in_template()
        known = (routes_in_code("api") or set()) | {"GET /", "GET /static/{file}"}
        self.assertEqual(in_template - known, set(), "in template.yaml but no code answers it")

    def test_the_claim_routes_exist(self):
        for route in ("POST /requests/{requestId}/claim", "POST /requests/{requestId}/release"):
            with self.subTest(route=route):
                self.assertIn(route, routes_in_template())
                self.assertIn(route, routes_in_code("api"))

    def test_the_api_can_only_make_accounts_in_our_own_pool(self):
        text = (ROOT / "template.yaml").read_text(encoding="utf-8")
        api_part = text[text.index("ApiFunction:"):text.index("WebFunction:")]
        block = api_part[api_part.index("cognito-idp:AdminCreateUser") - 120:]
        block = block[:block.index("Resource:") + 60]
        actions = set(re.findall(r"cognito-idp:(\w+)", api_part))
        self.assertEqual(actions, {"AdminCreateUser", "AdminSetUserPassword", "AdminAddUserToGroup", "AdminListGroupsForUser"})
        self.assertNotIn("*", re.sub(r"#.*", "", block), "no wildcard actions or resources")
        self.assertIn("Resource: !GetAtt UserPool.Arn", block)
        for forbidden in ("AdminDeleteUser", "AdminUpdateUserAttributes", "AdminRemoveUserFromGroup", "ListUsers", "AdminDisableUser"):
            self.assertNotIn(forbidden, api_part)

    def test_the_volunteer_table_cleans_itself_and_the_code_uses_the_same_attribute(self):
        text = (ROOT / "template.yaml").read_text(encoding="utf-8")
        table = text[text.index("VolunteersTable:"):text.index("DeadLetterQueue:")]
        self.assertRegex(table, r"TimeToLiveSpecification:\s*\n\s*AttributeName:\s*expiresAt\s*\n\s*Enabled:\s*true")
        self.assertIn("PAY_PER_REQUEST", table)
        code = (ROOT / "src" / "api" / "app.py").read_text(encoding="utf-8")
        self.assertIn("expiresAt", code)

    def test_the_photo_table_cleans_itself_and_only_the_api_can_use_it(self):
        text = (ROOT / "template.yaml").read_text(encoding="utf-8")
        table = text[text.index("  PhotosTable:"):text.index("DeadLetterQueue:")]
        self.assertRegex(table, r"TimeToLiveSpecification:\s*\n\s*AttributeName:\s*expiresAt\s*\n\s*Enabled:\s*true")
        self.assertIn("PAY_PER_REQUEST", table)
        api_part = text[text.index("ApiFunction:"):text.index("WebFunction:")]
        self.assertRegex(api_part, r"PHOTOS_TABLE:\s*!Ref PhotosTable")
        self.assertRegex(api_part, r"DynamoDBCrudPolicy:\s*\n\s*TableName:\s*!Ref PhotosTable")
        # the processor only learns that a photo exists (a flag in the message); it never touches the pictures
        for other in ("ProcessorFunction:", "RecoveryFunction:", "WebFunction:"):
            part = text[text.index(other):]
            part = part[:part.index("\n  # ---") if "\n  # ---" in part else len(part)]
            self.assertNotIn("PhotosTable", part, other + " must not be able to read photos")

    def test_the_photo_route_is_for_signed_in_responders_only(self):
        routes, _ = translated_api_paths()
        self.assertEqual(routes["GET /requests/{requestId}/photo"], [{"ResponderJwt": []}])
        self.assertTrue(routes["POST /sos"] in (None, [], {}) or not routes["POST /sos"], "sending an SOS stays open")

    def test_the_api_gets_the_settings_the_code_reads(self):
        text = (ROOT / "template.yaml").read_text(encoding="utf-8")
        api_part = text[text.index("ApiFunction:"):text.index("WebFunction:")]
        code = (ROOT / "src" / "api" / "app.py").read_text(encoding="utf-8")
        # settings with a real default (like COUNT_CACHE_SECONDS) are optional; the ones that are required, or
        # that switch a feature off when empty, must be given
        needed = set(re.findall(r'os\.environ\["([A-Z_]+)"\]', code)) | set(re.findall(r'os\.environ\.get\("([A-Z_]+)",\s*""\)', code))
        self.assertTrue({"TABLE_NAME", "VOLUNTEERS_TABLE", "USER_POOL_ID"} <= needed)
        for name in sorted(needed):
            with self.subTest(variable=name):
                self.assertRegex(api_part, rf"\b{name}:", f"{name} is read by the API but not set in template.yaml")

    def test_the_api_may_write_to_the_table(self):
        # claim and release update existing records, so the API needs more than read access
        text = (ROOT / "template.yaml").read_text(encoding="utf-8")
        api_part = text[text.index("ApiFunction:"):text.index("WebFunction:")]
        self.assertIn("DynamoDBCrudPolicy", api_part)


if __name__ == "__main__":
    unittest.main()
