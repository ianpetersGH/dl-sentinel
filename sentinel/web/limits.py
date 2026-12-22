"""Limits shared by the HTTP listener and Flask's body consumers."""

from ..upgrade.stage import MAX_UPLOAD

MAX_CSV_BYTES = 2 * 1024 * 1024
MAX_ORDINARY_BODY = 3 * 1024 * 1024
# The package limit is for ZIP bytes; multipart headers/metadata need space.
MAX_REQUEST_BODY = MAX_UPLOAD + 1024 * 1024
MAX_REQUEST_HEADERS = 64 * 1024
MAX_FORM_PARTS = 16
