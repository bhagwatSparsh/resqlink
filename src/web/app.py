"""ResQLink web Lambda: serves the SOS form and responder dashboard.

The app is plain HTML, CSS and JavaScript (no build step) stored in ./static.
Serving it from the same HTTP API as the backend gives us:
  * HTTPS for free, which the browser needs for "Use my location"
  * the same address for pages and API calls, so there is no CORS to fight
  * nothing extra to pay for, host or keep available

Routes
  GET /                 the app (index.html)
  GET /static/{file}    one of the files in ./static (an exact-name allow-list)

config.js is the one file that is not served as it is on disk: the login settings
(which Cognito pool, which app) only exist after deployment, so they are added from
the function's environment. That way nobody has to copy an ID by hand.
"""

import json
import os
import re
from pathlib import Path

STATIC_DIR = Path(__file__).resolve().parent / "static"

CONTENT_TYPES = {
    ".html": "text/html; charset=utf-8",
    ".js": "application/javascript; charset=utf-8",
    ".css": "text/css; charset=utf-8",
    ".txt": "text/plain; charset=utf-8",
    ".svg": "image/svg+xml",
}

# Only files that exist in ./static can be served, matched by exact name.
# "../app.py" or any other path trick can never match this list.
ALLOWED = {p.name for p in STATIC_DIR.iterdir() if p.is_file()}

# The page loads scripts and styles only from itself, map tiles only from the
# two public tile servers it can use (OpenStreetMap, with Esri as the backup),
# and talks only to its own API (plus a one-tile check against those servers)
# and, for signing in, to Amazon Cognito in our own region.
_CSP_TEMPLATE = (
    "default-src 'self'; "
    "script-src 'self'; "
    "style-src 'self' 'unsafe-inline'; "
    "img-src 'self' data: https://tile.openstreetmap.org https://server.arcgisonline.com; "
    "font-src 'self' data:; "
    "connect-src 'self' https://tile.openstreetmap.org https://server.arcgisonline.com{auth}; "
    "base-uri 'none'; "
    "form-action 'self'; "
    "frame-ancestors 'none'"
)
_REGION_RE = re.compile(r"^[a-z]{2}(-[a-z]+)+-\d$")  # for example ap-south-1
_CLIENT_ID_RE = re.compile(r"^[A-Za-z0-9]{10,64}$")


def _auth_settings():
    """The Cognito settings from the environment, or None when sign-in is not set up
    (or the values look wrong: they end up in a script, so they are checked)."""
    region = os.environ.get("COGNITO_REGION", "")
    client_id = os.environ.get("COGNITO_CLIENT_ID", "")
    if _REGION_RE.match(region) and _CLIENT_ID_RE.match(client_id):
        return {"region": region, "clientId": client_id}
    return None


def content_security_policy():
    auth = _auth_settings()
    extra = f" https://cognito-idp.{auth['region']}.amazonaws.com" if auth else ""
    return _CSP_TEMPLATE.format(auth=extra)


# What the policy is when sign-in is not set up (kept for tests and for reading).
CONTENT_SECURITY_POLICY = _CSP_TEMPLATE.format(auth="")


def _config_js(static_text):
    return static_text.rstrip("\n") + "\nwindow.RESQ_AUTH = " + json.dumps(_auth_settings()) + ";\n"


def _response(status, body, content_type, cache_control):
    return {
        "statusCode": status,
        "headers": {
            "Content-Type": content_type,
            "Cache-Control": cache_control,
            "Content-Security-Policy": content_security_policy(),
            "X-Content-Type-Options": "nosniff",
            "Referrer-Policy": "no-referrer",
            "Permissions-Policy": "geolocation=(self), microphone=(self)",
        },
        "body": body,
    }


def handler(event, context):
    if event.get("routeKey") == "GET /":
        name = "index.html"
    else:
        name = (event.get("pathParameters") or {}).get("file", "")

    if name not in ALLOWED:
        return _response(404, "Not found", "text/plain; charset=utf-8", "no-store")

    content_type = CONTENT_TYPES.get(Path(name).suffix, "application/octet-stream")
    body = (STATIC_DIR / name).read_text(encoding="utf-8")
    if name == "config.js":
        body = _config_js(body)
    # The page and its settings are always re-checked. Other files may be reused for a minute.
    cache = "no-cache" if name in ("index.html", "config.js") else "public, max-age=60"
    return _response(200, body, content_type, cache)
