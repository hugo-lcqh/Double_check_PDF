"""Annotate changes containing text that looks like a digital signature."""

from __future__ import annotations

import re
import unicodedata

from pdf_checker.models import SIGNATURE_APPEARANCE_NOTE, DiffChange

_MAX_MARKER_LINE_LENGTH = 300

_SIGNER_LINE_RE = re.compile(
    r"(?:digitally signed by|signed by|ký bởi|ký số bởi|người ký\s*:)\s*+(?:[:-]\s*+)?+\S[^\r\n]{1,109}",
    re.IGNORECASE,
)
_OID_LINE_RE = re.compile(
    r"oid\.0\.9\.2342\.19200300\.100\.1\.1\s*=\s*"
    r"(?:(?:mst|cccd|cmnd|hc|passport|id)\s*:\s*)?[A-Z0-9][A-Z0-9-]{3,23},?",
    re.IGNORECASE,
)
_DN_PREFIX_RE = re.compile(r"dn\s*:", re.IGNORECASE)
_DN_KEY_RE = re.compile(r"[a-z0-9.]{1,36}", re.IGNORECASE)
_DN_VALUE_RE = re.compile(r"[^;=,]{1,100}")

def _is_strict_dn_line(line: str) -> bool:
    if len(line) > _MAX_MARKER_LINE_LENGTH:
        return False
    prefix = _DN_PREFIX_RE.match(line)
    if prefix is None:
        return False
    pairs = line[prefix.end():].removesuffix(",").split(",", maxsplit=10)
    if len(pairs) > 10:
        return False
    for pair in pairs:
        key, separator, value = pair.partition("=")
        if not separator or not _DN_KEY_RE.fullmatch(key.strip()) or not _DN_VALUE_RE.fullmatch(value.strip()):
            return False
    return True


def _has_signature_marker(line: str) -> bool:
    if len(line) > _MAX_MARKER_LINE_LENGTH:
        return False
    line = unicodedata.normalize("NFC", line.strip())
    return bool(
        _SIGNER_LINE_RE.fullmatch(line) or _OID_LINE_RE.fullmatch(line) or _is_strict_dn_line(line)
    )


def note_signature_changes(changes: list[DiffChange]) -> None:
    """Add one informational note when changed text contains a new signature marker."""
    for change in changes:
        if not change.inserted_chars or SIGNATURE_APPEARANCE_NOTE in change.risk_reasons:
            continue
        markers = {
            line.strip() for line in change.modified_text.splitlines() if _has_signature_marker(line)
        }
        if markers and markers.difference(line.strip() for line in change.original_text.splitlines()):
            change.risk_reasons.append(SIGNATURE_APPEARANCE_NOTE)
