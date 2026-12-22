"""What the blueprints share: the service, request bodies, field checks.

Each `valid_*` reads one field of a JSON body through sentinel/validate.py and
answers a refusal with a 400.
"""

import hashlib
import hmac

from flask import abort, current_app, request

from .. import validate
from ..constants import MAX_NAME_LEN, PEXIP_LAYOUT_FALLBACK
from ..db import parse_json_list
from ..timeutil import local_today

# VMR aliases are dialled from a codec remote; Pexip PINs are digits only.
MAX_ALIAS_LEN = 32


def current_service():
    """The SentinelService this app was created over."""
    return current_app.config["SERVICE"]


def class_today(service):
    """Today in the configured class timezone, not the host's."""
    return local_today(service.config.timezone)


def participants_list(value):
    """The stored participants column as a list; unparseable reads as []."""
    return parse_json_list(value) or []


def json_body(*, allow_empty=False):
    """The request body as a dict, or a clean 400 (never a 500/415)."""
    if allow_empty and not request.get_data(cache=True):
        return {}
    body = request.get_json(silent=True)
    if not isinstance(body, dict):
        abort(400, description="Request body must be a JSON object.")
    return body


def checked(check, *args):
    """`check(*args)` from sentinel/validate.py, its ValueError a 400."""
    try:
        return check(*args)
    except ValueError as e:
        abort(400, description=str(e))


def required_str(body, key, max_len=MAX_NAME_LEN):
    value = body.get(key)
    if not isinstance(value, str) or not value.strip():
        abort(400, description=f"Missing or empty required field: {key}")
    return checked(validate.bounded, value.strip(), key, max_len)


def valid_date(body, key):
    return checked(validate.parse_date, required_str(body, key, max_len=10),
                    key)


def valid_time(body, key):
    return checked(validate.parse_time, required_str(body, key, max_len=5),
                    key)


def valid_flag(body, key, default=True):
    """An optional boolean field: absent means `default`, a non-boolean is
    a 400."""
    return checked(validate.parse_flag, body.get(key), key, default)


def valid_layout(body, key="host_view", allowed=None):
    """An optional Pexip layout name for this series.

    Absent, null or "" mean none (pexip.default_host_view applies); a value
    must be one of the known layouts.
    """
    value = body.get(key)
    if value is None:
        return None
    if not isinstance(value, str):
        abort(400, description=f"{key} must be a Pexip layout name.")
    value = value.strip()
    if not value:
        return None
    if allowed is not None and value not in allowed:
        abort(400, description=f"{value} is not a layout this Pexip offers.")
    return value


def valid_alias(body, key="alias"):
    """A VMR alias; must be numeric, since codec remotes dial numbers."""
    return checked(validate.parse_alias,
                    required_str(body, key, max_len=MAX_ALIAS_LEN))


def valid_pin(body, key="pin"):
    """An optional host PIN: absent, null or "" mean none; otherwise digits."""
    return checked(validate.parse_pin, body.get(key))


def valid_days(body, key="days_of_week"):
    """Accept "0,1,4" or [0, 1, 4]; return a normalized, sorted, deduped
    string."""
    return checked(validate.parse_days, body.get(key))


def layout_options(service):
    """[(value, label), ...] from Pexip, or the static fallback."""
    client = service.orchestrator.pexip
    try:
        return client.get_layout_options()
    except Exception:   # no Pexip client
        return list(PEXIP_LAYOUT_FALLBACK)


def uploaded_csv_text():
    """The multipart `file` as text, or a 400."""
    upload = request.files.get("file")
    if upload is None:
        abort(400, description="Upload a CSV file as multipart field 'file'.")
    try:
        from .limits import MAX_CSV_BYTES
        raw = upload.read(MAX_CSV_BYTES + 1)
        if len(raw) > MAX_CSV_BYTES:
            abort(413, description=f"CSV exceeds the {MAX_CSV_BYTES} byte limit.")
        return raw.decode("utf-8-sig")
    except UnicodeDecodeError:
        abort(400, description="The file must be UTF-8 (or ASCII) text.")


def csv_token(csv_text):
    """A dry run's confirm_token: the sha256 of the exact text reviewed."""
    return hashlib.sha256(csv_text.encode("utf-8")).hexdigest()


def confirmed_csv_text():
    """The uploaded text, when the form's confirm_token is its dry run's;
    otherwise a 400. The token is only a hash: the commit re-validates."""
    csv_text = uploaded_csv_text()
    supplied = request.form.get("confirm_token") or ""
    if not supplied or not hmac.compare_digest(
            supplied.encode("utf-8", "surrogatepass"), csv_token(csv_text).encode("ascii")):
        abort(400, description="confirm_token is missing or does not match "
                               "this file. Run the dry-run again and pass "
                               "back the token it returns.")
    return csv_text
