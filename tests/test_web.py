"""Tests for the web Lambda and for the static files it serves."""

import re
import unittest

import helpers

web = helpers.load_lambda("web")
STATIC = web.STATIC_DIR


def get_home():
    return web.handler({"routeKey": "GET /"}, None)


def get_file(name):
    return web.handler(
        {"routeKey": "GET /static/{file}", "pathParameters": {"file": name}}, None
    )


class ServingTests(unittest.TestCase):
    def test_home_serves_the_page(self):
        r = get_home()
        self.assertEqual(r["statusCode"], 200)
        self.assertTrue(r["headers"]["Content-Type"].startswith("text/html"))
        self.assertIn("<title>ResQLink</title>", r["body"])

    def test_home_is_always_rechecked_but_assets_are_cached_briefly(self):
        self.assertEqual(get_home()["headers"]["Cache-Control"], "no-cache")
        self.assertEqual(get_file("app.js")["headers"]["Cache-Control"], "public, max-age=60")

    def test_content_types(self):
        expected = {
            "app.js": "application/javascript",
            "logic.js": "application/javascript",
            "config.js": "application/javascript",
            "leaflet.js": "application/javascript",
            "styles.css": "text/css",
            "fonts.css": "text/css",
            "leaflet.css": "text/css",
            "contours.svg": "image/svg+xml",
        }
        for name, content_type in expected.items():
            with self.subTest(name=name):
                r = get_file(name)
                self.assertEqual(r["statusCode"], 200)
                self.assertTrue(r["headers"]["Content-Type"].startswith(content_type))
                self.assertTrue(r["body"])

    def test_get_help_form_has_the_message_box_with_a_microphone(self):
        body = get_home()["body"]
        for needle in ('id="voice-btn"', 'id="voice-lang"', 'value="en-IN"', 'value="hi-IN"', 'value="ta-IN"',
                       'id="voice-note"', 'id="desc-count"', 'class="composer"'):
            self.assertIn(needle, body)
        # the box says what to write (the spaces inside the brackets are no-break spaces on purpose)
        self.assertIn("Put your emergency message (Max 2 sentences)", body.replace("\u00a0", " "))
        # still the same 500-character field that is sent as the description
        self.assertIn('id="description"', body)
        self.assertIn('maxlength="500"', body)
        # the old "What is happening?" field is gone
        self.assertNotIn("What is happening?", body)

    def test_message_box_sits_between_the_112_notice_and_the_form_sections(self):
        body = get_home()["body"]
        notice = body.index("In immediate danger? Call")
        box = body.index('id="description"')
        need = body.index("What do you need?")
        who = body.index("Who needs help?")
        self.assertLess(notice, box)
        self.assertLess(box, need)
        self.assertLess(box, who)

    def test_every_response_has_security_headers(self):
        for r in (get_home(), get_file("app.js"), get_file("nope.js")):
            h = r["headers"]
            self.assertEqual(h["X-Content-Type-Options"], "nosniff")
            self.assertEqual(h["Referrer-Policy"], "no-referrer")
            self.assertIn("script-src 'self'", h["Content-Security-Policy"])
            self.assertIn("frame-ancestors 'none'", h["Content-Security-Policy"])
            # the page may use the location and the microphone (voice typing), and nothing else
            self.assertEqual(h["Permissions-Policy"], "geolocation=(self), microphone=(self)")

    def test_config_js_carries_the_login_settings_from_the_environment(self):
        import os
        keep = {k: os.environ.get(k) for k in ("COGNITO_REGION", "COGNITO_CLIENT_ID")}
        try:
            os.environ.update(COGNITO_REGION="ap-south-1", COGNITO_CLIENT_ID="1abc2defgh3ijklm4nopqr5stu")
            r = get_file("config.js")
            self.assertIn('window.RESQ_AUTH = {"region": "ap-south-1", "clientId": "1abc2defgh3ijklm4nopqr5stu"};', r["body"])
            self.assertIn('window.RESQ_API_BASE = ""', r["body"], "the static settings are still there")
            self.assertEqual(r["headers"]["Cache-Control"], "no-cache")  # it changes when the stack is redeployed
            self.assertIn("https://cognito-idp.ap-south-1.amazonaws.com", r["headers"]["Content-Security-Policy"])
            self.assertIn("https://cognito-idp.ap-south-1.amazonaws.com", get_home()["headers"]["Content-Security-Policy"])
        finally:
            for k, v in keep.items():
                if v is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = v

    def test_without_login_settings_the_page_knows_and_the_policy_stays_tight(self):
        import os
        keep = {k: os.environ.pop(k, None) for k in ("COGNITO_REGION", "COGNITO_CLIENT_ID")}
        try:
            r = get_file("config.js")
            self.assertTrue(r["body"].rstrip().endswith("window.RESQ_AUTH = null;"))
            self.assertNotIn("cognito", r["headers"]["Content-Security-Policy"])
        finally:
            for k, v in keep.items():
                if v is not None:
                    os.environ[k] = v

    def test_login_settings_that_look_wrong_are_never_put_into_a_script(self):
        import os
        keep = {k: os.environ.get(k) for k in ("COGNITO_REGION", "COGNITO_CLIENT_ID")}
        hostile = [
            ("ap-south-1", '1abc"; alert(1); //'),
            ('ap-south-1"; alert(1); //', "1abc2defgh3ijklm4nopqr5stu"),
            ("ap-south-1", "short"),
            ("evil.example.com/x", "1abc2defgh3ijklm4nopqr5stu"),
            ("", ""),
        ]
        try:
            for region, client in hostile:
                with self.subTest(region=region, client=client):
                    os.environ.update(COGNITO_REGION=region, COGNITO_CLIENT_ID=client)
                    r = get_file("config.js")
                    self.assertTrue(r["body"].rstrip().endswith("window.RESQ_AUTH = null;"))
                    self.assertNotIn("alert(1)", r["body"])
                    self.assertNotIn("evil.example.com", r["headers"]["Content-Security-Policy"])
        finally:
            for k, v in keep.items():
                if v is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = v

    def test_unknown_files_are_404(self):
        for name in ["", "missing.js", "index", "APP.JS", "app.js ", "app.js%00"]:
            with self.subTest(name=name):
                self.assertEqual(get_file(name)["statusCode"], 404)

    def test_path_tricks_cannot_escape_the_static_folder(self):
        tricks = [
            "../app.py",
            "..%2Fapp.py",
            "../../api/app.py",
            "..\\app.py",
            "/etc/passwd",
            "static/../app.py",
            "./app.js",
            "app.py",
        ]
        for name in tricks:
            with self.subTest(name=name):
                r = get_file(name)
                self.assertEqual(r["statusCode"], 404)
                self.assertNotIn("def handler", r["body"])

    def test_missing_path_parameters_do_not_crash(self):
        r = web.handler({"routeKey": "GET /static/{file}", "pathParameters": None}, None)
        self.assertEqual(r["statusCode"], 404)

    def test_only_files_in_the_static_folder_are_allowed(self):
        on_disk = {p.name for p in STATIC.iterdir() if p.is_file()}
        self.assertEqual(web.ALLOWED, on_disk)


class PageIntegrityTests(unittest.TestCase):
    """The page must only refer to files that exist, and stay inside the CSP."""

    @classmethod
    def setUpClass(cls):
        cls.html = (STATIC / "index.html").read_text(encoding="utf-8")

    def test_every_local_reference_exists_and_is_served(self):
        refs = re.findall(r'(?:src|href)="(/static/[^"#?]+)"', self.html)
        self.assertGreaterEqual(len(refs), 6)
        for ref in refs:
            with self.subTest(ref=ref):
                name = ref.removeprefix("/static/")
                self.assertEqual(get_file(name)["statusCode"], 200)

    def test_scripts_load_in_dependency_order(self):
        scripts = re.findall(r'<script src="/static/([^"]+)"', self.html)
        self.assertEqual(scripts, ["config.js", "leaflet.js", "logic.js", "app.js"])

    def test_no_inline_script_and_no_inline_event_handlers(self):
        # the CSP only allows script files from our own address
        for tag in re.findall(r"<script\b[^>]*>", self.html):
            self.assertIn("src=", tag)
        for tag in re.findall(r"<script\b[^>]*>(.*?)</script>", self.html, flags=re.S):
            self.assertEqual(tag.strip(), "")
        self.assertIsNone(re.search(r"\son[a-z]+\s*=", self.html), "inline event handler found")
        self.assertNotIn("javascript:", self.html)

    def test_four_views_and_the_menu_are_wired_up(self):
        for view in ("view-home", "view-help", "view-dash", "view-how"):
            self.assertIn(f'id="{view}"', self.html)
        # the three-line button controls the panel that really exists
        self.assertIn('id="menu-btn"', self.html)
        self.assertIn('aria-controls="drawer"', self.html)
        self.assertRegex(self.html, r'<aside class="drawer" id="drawer" role="dialog" aria-modal="true"')
        self.assertIn('id="menu-close"', self.html)
        self.assertIn('id="scrim"', self.html)
        # the skip link lands on something that can take focus
        self.assertIn('<main id="main" tabindex="-1">', self.html)

    def test_every_menu_and_jump_link_goes_somewhere(self):
        ids = set(re.findall(r'\sid="([^"]+)"', self.html))
        targets = set(re.findall(r'data-go="([^"]+)"', self.html))
        self.assertTrue(targets, "expected links with data-go")
        for target in targets:
            with self.subTest(target=target):
                if target.startswith("how-"):
                    self.assertIn(target, ids, "a How it works section is missing")
                else:
                    self.assertIn(target, {"home", "help", "dash", "how", "volunteer"})
        # plain in-page links must also point at a real view or section
        for href in re.findall(r'href="#([^"]+)"', self.html):
            with self.subTest(href=href):
                self.assertIn(href, {"home", "help", "dashboard", "how", "main", "volunteer"} | ids)

    def test_menu_links_match_the_hash_names_the_script_understands(self):
        js = (STATIC / "app.js").read_text(encoding="utf-8")
        for hash_name in ("#home", "#help", "#dashboard", "#how", "#volunteer"):
            with self.subTest(hash_name=hash_name):
                self.assertIn(hash_name, js)
        self.assertIn("'#how-'", js)

    def test_no_inline_styles(self):
        # all styling lives in styles.css, so the page also works with a stricter CSP later
        self.assertIsNone(re.search(r'\sstyle\s*=', self.html), "inline style attribute found")

    def test_live_numbers_have_a_home_in_the_page(self):
        # the how-it-works diagram shows the same live numbers as the home page
        for element_id in ("h-queue", "h-dlq", "h-saved", "j-queue", "j-dlq", "j-saved", "menu-health", "menu-health-text"):
            with self.subTest(element_id=element_id):
                self.assertIn(f'id="{element_id}"', self.html)

    def test_no_external_resources(self):
        # the only outside address the app may use is the map tile server (set in app.js)
        # and the "open in Google Maps" link (built in logic.js).
        for match in re.findall(r'(?:src|href)="(https?://[^"]+)"', self.html):
            self.fail(f"external resource in index.html: {match}")

    def test_every_element_id_used_by_the_script_exists_in_the_page(self):
        js = (STATIC / "app.js").read_text(encoding="utf-8")
        ids_in_html = set(re.findall(r'\sid="([^"]+)"', self.html))
        wanted = set(re.findall(r"\$\('#([A-Za-z0-9_-]+)'\)", js))
        wanted |= set(re.findall(r"getElementById\('([^']+)'\)", js))
        self.assertTrue(wanted, "expected app.js to look up elements by id")
        missing = sorted(wanted - ids_in_html)
        self.assertEqual(missing, [], f"app.js looks for ids that index.html does not have: {missing}")


class SafetyTests(unittest.TestCase):
    """Request data comes from strangers, so the scripts must never turn it into HTML."""

    def test_scripts_never_write_html(self):
        for name in ("app.js", "logic.js"):
            src = (STATIC / name).read_text(encoding="utf-8")
            for banned in ("innerHTML", "outerHTML", "insertAdjacentHTML", "document.write", "eval(", "new Function"):
                with self.subTest(file=name, banned=banned):
                    self.assertNotIn(banned, src)

    def test_csp_allows_only_what_the_app_needs(self):
        csp = web.CONTENT_SECURITY_POLICY
        self.assertIn("default-src 'self'", csp)
        self.assertIn("connect-src 'self'", csp)
        self.assertNotIn("unsafe-eval", csp)
        self.assertNotIn("script-src 'self' 'unsafe-inline'", csp)
        self.assertIn("https://tile.openstreetmap.org", csp)
        self.assertIn("https://server.arcgisonline.com", csp)
        self.assertNotIn("cartocdn", csp)

    def test_tile_requests_name_the_site_that_is_asking(self):
        # The page itself sends no referrer (Referrer-Policy: no-referrer), but the
        # map providers refuse tile requests that carry none. Leaflet's per-tile
        # referrerPolicy option is how only the tiles send it.
        js = (STATIC / "app.js").read_text(encoding="utf-8")
        self.assertIn("TILE_REFERRER = 'origin'", js)
        self.assertEqual(js.count("referrerPolicy: TILE_REFERRER"), 2, "the tiles and the one-tile check")
        self.assertNotIn("cartocdn", js)

    def test_fonts_are_embedded_not_downloaded(self):
        css = (STATIC / "fonts.css").read_text(encoding="utf-8")
        self.assertEqual(css.count("@font-face"), 2)
        self.assertEqual(css.count("url(data:font/woff2;base64,"), 2)
        self.assertNotIn("http", css.replace("https://openfontlicense.org", ""), "no font may come from another site")
        self.assertIn("font-src 'self' data:", web.CONTENT_SECURITY_POLICY)
        self.assertTrue((STATIC / "fonts-LICENSE.txt").exists(), "the font licences must ship with the fonts")

    def test_fonts_are_the_ones_credited_in_the_licence_file(self):
        css = (STATIC / "fonts.css").read_text(encoding="utf-8")
        licence = (STATIC / "fonts-LICENSE.txt").read_text(encoding="utf-8")
        for family, package in (("Big Shoulders Display", "big-shoulders-display"), ("Instrument Sans", "instrument-sans")):
            with self.subTest(family=family):
                self.assertIn(f'font-family: "{family}"', css)
                self.assertIn(f"===== {package} =====", licence)
        styles = (STATIC / "styles.css").read_text(encoding="utf-8")
        self.assertIn('"Big Shoulders Display"', styles)
        self.assertIn('"Instrument Sans"', styles)

    def test_stylesheet_only_loads_our_own_files_or_inline_data(self):
        styles = (STATIC / "styles.css").read_text(encoding="utf-8")
        urls = re.findall(r"url\(\s*['\"]?([^'\")]+)", styles)
        self.assertTrue(urls)
        for url in urls:
            with self.subTest(url=url[:60]):
                self.assertFalse(url.startswith(("http:", "https:", "//")), "external address in styles.css")
                if url.startswith("/static/"):
                    self.assertEqual(get_file(url.removeprefix("/static/"))["statusCode"], 200)
                else:
                    self.assertTrue(url.startswith("data:"), "only inline data is allowed besides /static files")

    def test_contour_texture_is_a_plain_svg_without_scripts(self):
        svg = (STATIC / "contours.svg").read_text(encoding="utf-8")
        self.assertTrue(svg.startswith("<svg"))
        for banned in ("<script", "onload", "href=", "<image", "foreignObject"):
            with self.subTest(banned=banned):
                self.assertNotIn(banned, svg)
        self.assertLess(len(svg), 120_000, "keep the texture light")

    def test_replace_children_never_gets_a_null(self):
        # replaceChildren(null) writes the word "null" on the page (this showed under
        # "Requests" when there was no hotspot), so no call may be handed a null or undefined
        script = (STATIC / "app.js").read_text(encoding="utf-8")
        calls = 0
        for match in re.finditer(r"replaceChildren\(", script):
            depth, i = 1, match.end()
            while depth and i < len(script):
                depth += {"(": 1, ")": -1}.get(script[i], 0)
                i += 1
            arguments = script[match.end():i - 1]
            calls += 1
            with self.subTest(call=arguments[:60]):
                self.assertIsNone(re.search(r"\bnull\b|\bundefined\b", arguments))
        self.assertGreaterEqual(calls, 5)  # the scan really found the calls

    def test_offline_send_is_wired_into_the_page(self):
        page = get_home()["body"]
        script = (STATIC / "app.js").read_text(encoding="utf-8")
        styles = (STATIC / "styles.css").read_text(encoding="utf-8")
        # the bar sits outside every view, so it shows on all pages
        bar = page[page.index('id="outbox"'):]
        self.assertLess(page.index('id="outbox"'), page.index('id="main"'))
        self.assertIn('id="outbox-send"', bar)
        self.assertIn('role="status"', page[page.index('id="outbox"') - 40:page.index('id="outbox"') + 60])
        # the waiting screen has both looks of the tracker and the call-112 note
        for needed in ('id="tracker-send"', 'id="tracker-call"', 'class="ico-saved"', 'class="ico-sent"'):
            with self.subTest(needed=needed):
                self.assertIn(needed, page)
        self.assertIn("tel:112", page[page.index('id="tracker-call"'):][:300])
        # the script keeps the outbox under one key and retries on the right events
        self.assertEqual(script.count("'resqlink.outbox'"), 1)
        for needed in ("addEventListener('online'", "visibilityState", "R.newRequestId()", "R.requestBody("):
            with self.subTest(needed=needed):
                self.assertIn(needed, script)
        for needed in (".outbox {", '.tracker[data-mode="pending"]', ".tracker-call"):
            with self.subTest(needed=needed):
                self.assertIn(needed, styles)

    def test_outbox_never_writes_html_or_sends_personal_data_anywhere_else(self):
        script = (STATIC / "app.js").read_text(encoding="utf-8")
        section = script[script.index("the outbox"):script.index("Get help: following a request")]
        self.assertNotIn("innerHTML", section)
        self.assertNotIn("sendBeacon", section)
        # the only network call in the outbox goes through the same-origin api() helper
        self.assertNotIn("fetch(", section)

    def test_sign_in_is_wired_into_the_page(self):
        page = get_home()["body"]
        script = (STATIC / "app.js").read_text(encoding="utf-8")
        for needed in ('id="signin"', 'id="signin-form"', 'id="signin-email"', 'id="signin-password"',
                       'id="signin-error"', 'id="account"', 'id="signout"', 'id="dash-body"', 'data-step="taken"'):
            with self.subTest(needed=needed):
                self.assertIn(needed, page)
        # password managers must recognise the form
        self.assertIn('autocomplete="current-password"', page)
        self.assertIn('autocomplete="username"', page)
        # the responder routes the page calls are the ones the server has
        for route in ("'/claim'", "'/release'", "'/resolve'"):
            with self.subTest(route=route):
                self.assertIn(route, script)

    def test_the_password_and_token_are_handled_carefully(self):
        script = (STATIC / "app.js").read_text(encoding="utf-8")
        # the session lives in sessionStorage (gone when the tab closes), under one key, never in localStorage
        self.assertEqual(script.count("'resqlink.session'"), 1)
        self.assertEqual(script.count("sessionStorage.setItem(SESSION_KEY"), 1)
        self.assertNotIn("localStorage.setItem(SESSION_KEY", script)
        self.assertNotIn("storeSet(SESSION_KEY", script)
        # the password is sent to the sign-in service once, and never kept, logged or shown
        self.assertEqual(script.count("PASSWORD: password"), 1)
        self.assertNotIn("console.", script)
        self.assertEqual(script.count("'#signin-password').value = ''"), 1, "the box is emptied after every try")
        # the only outside service the page signs in with is the one named in the server's settings
        self.assertEqual(script.count("cognito-idp."), 1)
        self.assertIn("AUTH.region", script)
        # the token is sent only by the helper meant for responder calls, and only to our own API
        self.assertEqual(script.count("'Bearer '"), 1)
        # responder routes always go through authedApi (which adds the token), never the plain helper
        self.assertEqual(re.findall(r"(?<!authed)\bapi\('/requests'", script), [])
        self.assertEqual(re.findall(r"(?<!authed)\bapi\('/requests/' \+ [^\n]*'/(?:claim|release|resolve)'", script), [])
        self.assertGreaterEqual(len(re.findall(r"authedApi\('/requests", script)), 4)

    def test_the_dashboard_is_hidden_until_somebody_signs_in(self):
        page = get_home()["body"]
        self.assertRegex(page, r'<section class="signin" id="signin"[^>]*\bhidden')
        script = (STATIC / "app.js").read_text(encoding="utf-8")
        start = script.index("function startDashboard()")
        self.assertIn("if (!auth.user) return;", script[start:start + 250],
                      "the dashboard must not start polling before a sign-in")
        # the open home page no longer reads the list of requests
        self.assertNotIn("homeLoop", script)

    def test_config_points_at_the_same_origin(self):
        config = (STATIC / "config.js").read_text(encoding="utf-8")
        self.assertRegex(config, r'RESQ_API_BASE\s*=\s*""')


if __name__ == "__main__":
    unittest.main()
