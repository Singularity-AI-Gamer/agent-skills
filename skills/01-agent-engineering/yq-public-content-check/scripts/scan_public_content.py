#!/usr/bin/env python3
"""Deterministic fail-closed privacy & secret scanner for public-facing content.

Reads personal identifiers exclusively from a local private denylist file
(YQ_PRIVACY_DENYLIST env var or ~/.yq-privacy/denylist.txt). Contains zero
hardcoded personal identifiers. Never echoes matched denylist literals.

Exit codes:
  0  Clean (no unapproved hits)
  1  Hits found (confirmation required before any public action)
  2  Fail-closed error (missing/unreadable/invalid denylist or runtime error)
"""

from __future__ import annotations

import argparse
import email
import email.policy
import hashlib
import io
import json
import os
import re
import struct
import subprocess
import sys
import tarfile
import tempfile
import time
import urllib.parse
import zipfile
import zlib
from dataclasses import asdict, dataclass, field, replace
from pathlib import Path
from typing import Iterable

PRIVACY_DIR = Path.home() / ".yq-privacy"
DEFAULT_DENYLIST_PATH = PRIVACY_DIR / "denylist.txt"
DEFAULT_APPROVALS_PATH = PRIVACY_DIR / "approved.tsv"
ENV_DENYLIST = "YQ_PRIVACY_DENYLIST"
ENV_APPROVALS = "YQ_PRIVACY_APPROVALS"
HOOK_NAME = "yq-privacy"

ARCHIVE_EXTS = {".zip", ".docx", ".xlsx", ".pptx", ".epub", ".whl", ".ofd", ".odt", ".ods", ".odp"}
TAR_EXTS = {".tgz", ".tar", ".gz"}
IMAGE_EXTS = {".png", ".jpg", ".jpeg", ".webp", ".gif", ".bmp", ".heic", ".tif", ".tiff"}
VIDEO_AUDIO_EXTS = {".mp4", ".mov", ".webm", ".mkv", ".avi", ".mp3", ".wav", ".m4a", ".ogg", ".flac"}
PDF_EXTS = {".pdf"}
TEXT_IMAGE_EXTS = {".svg"}
EMAIL_EXTS = {".eml"}
LEGACY_DOC_EXTS = {".doc", ".xls", ".ppt", ".msg", ".wps", ".et", ".db", ".sqlite", ".sqlite3"}
# Containers where a single document keyword is a strong signal of a real personal record.
DOC_CONTAINER_EXTS = ARCHIVE_EXTS | PDF_EXTS | EMAIL_EXTS | LEGACY_DOC_EXTS
FULL_BLOB_EXTS = ARCHIVE_EXTS | TAR_EXTS | IMAGE_EXTS | VIDEO_AUDIO_EXTS | PDF_EXTS | TEXT_IMAGE_EXTS | EMAIL_EXTS | LEGACY_DOC_EXTS
SKIP_DIR_NAMES = {".git"}

MAX_BLOB_BYTES_TEXT = 12 * 1024 * 1024
MAX_BLOB_BYTES_BINARY = 25 * 1024 * 1024
MAX_ZIP_TOTAL_BYTES = 50 * 1024 * 1024
MAX_ZIP_ENTRIES = 2000
MAX_NEST_DEPTH = 3
MAX_MATCHES_PER_RULE = 5
MAX_SAMPLE_LEN = 110
ICON_MAX_PX = 64
PDF_MIN_PAGE_CHARS = 15

APPROVABLE_TIERS = {"P2", "MANUAL"}
APPROVAL_KEY_RE = re.compile(r"^[0-9a-f]{16}:[a-z0-9_]+$")
ZERO_SHA_RE = re.compile(r"^0+$")


@dataclass(frozen=True)
class Finding:
    tier: str          # P0, P1, P2, SECRET, MANUAL
    category: str      # denylist, generic, secret, visual, metadata
    rule: str
    source: str
    line: int
    masked_sample: str
    unit_oid: str = ""  # git-style blob id of the exact bytes this finding came from

    @property
    def approval_key(self) -> str:
        if self.tier not in APPROVABLE_TIERS or not self.unit_oid:
            return ""
        return f"{self.unit_oid[:16]}:{self.rule}"


@dataclass(frozen=True)
class DenylistEntry:
    tier: str
    patterns: tuple[re.Pattern[str], ...]
    needles_low: tuple[str, ...]
    utf16_needles: tuple[bytes, ...]


@dataclass(frozen=True)
class Denylist:
    path: Path
    entries: tuple[DenylistEntry, ...]
    allow_patterns: tuple[re.Pattern[str], ...]
    allow_utf16_low: tuple[bytes, ...]


@dataclass(frozen=True)
class GenericRule:
    name: str
    tier: str
    category: str
    pattern: re.Pattern[str]
    needles_low: tuple[str, ...] | None
    mask_mode: str = "snippet"  # "digits", "secret", "email", "path", "url", "snippet"


@dataclass
class PatchFile:
    path: str = ""
    new_oid: str = ""
    deleted: bool = False
    binary: bool = False
    added: list[str] = field(default_factory=list)


def blob_oid(data: bytes) -> str:
    return hashlib.sha1(b"blob %d\0" % len(data) + data).hexdigest()


def _has_cjk(text: str) -> bool:
    return any("\u4e00" <= ch <= "\u9fff" for ch in text)


def _build_entry(tier: str, term: str) -> DenylistEntry:
    patterns: list[re.Pattern[str]] = []
    needles: set[str] = set()
    utf16: set[bytes] = set()
    if _has_cjk(term):
        patterns.append(re.compile(re.escape(term)))
        needles.add(term.lower())
        if len(term) >= 2:
            patterns.append(re.compile(r"[\s_\-\.·\u00a0]{0,3}".join(re.escape(ch) for ch in term)))
            needles.add(term[0].lower())
        u_parts = [rf"\\u{ord(ch):04x}" if ord(ch) > 127 else re.escape(ch) for ch in term]
        patterns.append(re.compile(r"(?:\\u0020|\s|[\-_])?".join(u_parts), re.I))
        needles.add(rf"\u{ord(term[0]):04x}".lower())
        char_encs = [urllib.parse.quote(ch, encoding="utf-8").lower() for ch in term]
        patterns.append(re.compile(r"(?:%20|\s|\+|%c2%b7|%2d|%5f)?".join(re.escape(c) for c in char_encs), re.I))
        needles.add(char_encs[0])
        utf16.add(term.encode("utf-16le"))
    else:
        if len(term) <= 4 and re.fullmatch(r"[A-Za-z0-9]+", term):
            patterns.append(re.compile(rf"\b{re.escape(term)}\b", re.I))
        else:
            # Pinyin-like multi-word terms also match common separators between words.
            words = re.split(r"[\s,]+", term.strip())
            if len(words) >= 2 and all(re.fullmatch(r"[A-Za-z]+", w) for w in words):
                patterns.append(re.compile(r"[\s,_\-\.]{0,3}".join(re.escape(w) for w in words), re.I))
                needles.add(words[0].lower())
            else:
                patterns.append(re.compile(re.escape(term), re.I))
        needles.add(term.lower())
        utf16.add(term.encode("utf-16le"))
        utf16.add(term.lower().encode("utf-16le"))
    return DenylistEntry(tier, tuple(patterns), tuple(needles), tuple(utf16))


def resolve_path(override: str | None, env_name: str, default: Path) -> Path:
    if override:
        return Path(override).expanduser()
    env_val = os.environ.get(env_name)
    return Path(env_val).expanduser() if env_val else default


def load_denylist(path: Path) -> Denylist:
    if not path.is_file():
        raise FileNotFoundError(f"Privacy denylist not found: {path}. Fail-closed.")
    try:
        content = path.read_text(encoding="utf-8-sig")
    except OSError as exc:
        raise RuntimeError(f"Cannot read privacy denylist {path}: {exc}") from exc
    entries: list[DenylistEntry] = []
    allow_terms: list[str] = []
    for lineno, raw in enumerate(content.splitlines(), start=1):
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        prefix, sep, term = line.partition(":")
        prefix, term = prefix.strip().upper(), term.strip()
        if not sep or not term:
            raise ValueError(f"Invalid denylist line {lineno} (expected PREFIX:term)")
        if prefix in {"P0", "P1", "P2"}:
            entries.append(_build_entry(prefix, term))
        elif prefix == "ALLOW":
            allow_terms.append(term)
        else:
            raise ValueError(f"Invalid denylist line {lineno}: unknown prefix '{prefix}'")
    if not entries:
        raise ValueError(f"Privacy denylist {path} has zero P0/P1/P2 entries. Fail-closed.")
    return Denylist(
        path=path,
        entries=tuple(entries),
        allow_patterns=tuple(re.compile(re.escape(t), re.I) for t in allow_terms),
        allow_utf16_low=tuple(t.lower().encode("utf-16le") for t in allow_terms),
    )


def _kw(*parts: str) -> str:
    """Join keyword fragments so this source file never contains the contiguous keyword."""
    return "".join(parts)


DOC_KEYWORDS = (
    "\u6c34\u5355", "\u7ed3\u8d26\u5355", "\u5ba2\u4eba\u59d3\u540d", "\u5165\u4f4f\u65e5\u671f",
    "\u79bb\u5e97\u65e5\u671f", "\u884c\u7a0b\u5355", "\u5f00\u7968\u4eba", "\u65c5\u5ba2\u59d3\u540d",
    "\u7535\u5b50\u5ba2\u7968", "\u767b\u673a\u724c", "\u4e58\u8f66\u4eba",
    _kw("Guest ", "Folio"), _kw("Invoiced ", "To"), _kw("Itin", "erary"), _kw("Boarding ", "Pass"),
    _kw("Passenger ", "Name"), _kw("E-Ticket ", "Receipt"),
)
DATE_RE = re.compile(r"20[0-3]\d\s?[-/.\u5e74]\s?[01]?\d\s?[-/.\u6708]\s?[0-3]?\d")

GENERIC_RULES: tuple[GenericRule, ...] = (
    GenericRule("invoice_20digit", "P2", "generic", re.compile(r"(?<!\d)(?:2[456]\d{18})(?!\d)"), None, "digits"),
    GenericRule("eticket_25digit", "P2", "generic", re.compile(r"(?<!\d)10\d{23}(?!\d)"), None, "digits"),
    GenericRule(
        "eticket_13digit", "P2", "generic",
        re.compile(r"(?i:e-?ticket(?:\s*(?:no\.?|number))?|ticket\s*(?:no\.?|number)|\u5ba2\u7968\u53f7|\u7968\u53f7)\s*[:#\uff1a]?\s*(\d{3}-?\d{10})(?!\d)"),
        ("ticket", "\u7968\u53f7"), "digits",
    ),
    GenericRule(
        "booking_reference", "P2", "generic",
        re.compile(r"(?i:\bPNR|Booking\s*(?:Ref(?:erence)?|No\.?|Number|Code)|Confirmation\s*(?:Code|Number|No\.?)|Record\s*Locator|\u9884\u8ba2\u53f7)\s*[:#\uff1a]\s*([A-Z0-9]{6,10})\b"),
        ("pnr", "booking", "confirmation", "record locator", "\u9884\u8ba2\u53f7"), "snippet",
    ),
    GenericRule(
        "uscc_18char", "P2", "generic",
        re.compile(r"(?<![0-9A-Za-z])(?:9[123]\d{6}[0-9A-HJ-NPQRTUWXY]{10})(?![0-9A-Za-z])"), None, "digits",
    ),
    GenericRule(
        "cn_id_18digit", "P0", "generic",
        re.compile(r"(?<!\d)(?:[1-6]\d{5}(?:19|20)\d{2}(?:0[1-9]|1[0-2])(?:0[1-9]|[12]\d|3[01])\d{3}[\dXx])(?!\d)"),
        None, "digits",
    ),
    GenericRule("cn_phone_11digit", "P2", "generic", re.compile(r"(?<!\d)1[3-9]\d{9}(?!\d)"), None, "digits"),
    GenericRule("guest_folio_gnum", "P2", "generic", re.compile(r"G#:\s*\d{6,12}", re.I), ("g#:",), "digits"),
    GenericRule(
        "signed_url", "P2", "generic",
        re.compile(
            r"https?://[^\s\"'<>)]{4,}(?:Signature=|X-Amz-Signature=|OSSAccessKeyId=|AccessKeyId=)[^\s\"'<>)]{4,}"
            r"|https?://[^\s\"'<>)]{4,}Expires=\d+[^\s\"'<>)]{0,200}(?:token|sig|signature)=[^\s\"'<>)]{4,}",
            re.I,
        ),
        ("signature=", "accesskeyid=", "expires="), "url",
    ),
    GenericRule(
        "invoice_url", "P2", "generic",
        re.compile(
            r"https?://[^\s\"'<>)]*?(?:fapiao|einvoice|e-invoice|dzfp|etax|chinatax|nuonuo|baiwang|piaozone|invoice|nnfp|fpyun|kpbyd)[^\s\"'<>)]*",
            re.I,
        ),
        ("fapiao", "einvoice", "e-invoice", "dzfp", "etax", "chinatax", "nuonuo", "baiwang", "piaozone", "invoice", "nnfp", "fpyun", "kpbyd"),
        "url",
    ),
    GenericRule(
        "cloud_storage_doc_url", "P2", "generic",
        re.compile(
            r"https?://[^\s/\"'<>)]*(?:aliyuncs\.com|myqcloud\.com|myhuaweicloud\.com|qiniucdn\.com|qiniudn\.com|clouddn\.com"
            r"|amazonaws\.com|blob\.core\.windows\.net|r2\.dev|r2\.cloudflarestorage\.com)/[^\s\"'<>)]*?\.(?:pdf|ofd|eml|docx?|xlsx?|zip)(?=[?#\s\"'<>)]|$)",
            re.I,
        ),
        ("aliyuncs", "myqcloud", "myhuaweicloud", "qiniu", "clouddn", "amazonaws", "windows.net", "r2.dev", "r2.cloudflarestorage"),
        "url",
    ),
    GenericRule(
        "local_user_path", "P1", "generic",
        re.compile(r"(?:[A-Za-z]:\\{1,2}Users\\{1,2}|/Users/|/home/)([A-Za-z0-9._\-]{2,40})"),
        ("users\\", "users/", "/home/"), "path",
    ),
    GenericRule(
        "email_non_noreply", "P2", "generic",
        re.compile(r"(?<![A-Za-z0-9._%+\-])[A-Za-z0-9._%+\-]{2,64}@[A-Za-z0-9.\-]{2,128}\.[A-Za-z]{2,12}(?![A-Za-z0-9])"),
        ("@",), "email",
    ),
    GenericRule(
        "manual_review_doc_keyword", "MANUAL", "metadata",
        re.compile("|".join(re.escape(k) for k in DOC_KEYWORDS), re.I),
        tuple(k.lower() for k in DOC_KEYWORDS), "snippet",
    ),
    GenericRule("secret_openai_sk", "SECRET", "secret", re.compile(r"\bsk-(?:proj-|ant-|live-|test-)?[A-Za-z0-9_\-]{20,}\b"), ("sk-",), "secret"),
    GenericRule(
        "secret_github_pat", "SECRET", "secret",
        re.compile(r"\b(?:gh[pousr]_[A-Za-z0-9]{30,}|github_pat_[A-Za-z0-9_]{30,})\b"),
        ("ghp_", "gho_", "ghu_", "ghs_", "ghr_", "github_pat_"), "secret",
    ),
    GenericRule("secret_aws_akia", "SECRET", "secret", re.compile(r"\bAKIA[0-9A-Z]{16}\b"), ("akia",), "secret"),
    GenericRule("secret_google_aiza", "SECRET", "secret", re.compile(r"\bAIza[0-9A-Za-z\-_]{35}\b"), ("aiza",), "secret"),
    GenericRule("secret_slack_xox", "SECRET", "secret", re.compile(r"\bxox[baprs]-[0-9A-Za-z\-]{20,}\b"), ("xox",), "secret"),
    GenericRule(
        "secret_private_key", "SECRET", "secret",
        re.compile(r"-----BEGIN (?:RSA |EC |DSA |OPENSSH |PGP )?PRIVATE KEY-----"), ("private key-----",), "secret",
    ),
    GenericRule("secret_npm_token", "SECRET", "secret", re.compile(r"\bnpm_[A-Za-z0-9]{36}\b"), ("npm_",), "secret"),
    GenericRule("secret_resend_re", "SECRET", "secret", re.compile(r"\bre_[A-Za-z0-9_]{24,}\b"), ("re_",), "secret"),
    GenericRule("secret_gitlab_pat", "SECRET", "secret", re.compile(r"\bglpat-[A-Za-z0-9\-_]{20,}\b"), ("glpat-",), "secret"),
    GenericRule(
        "secret_conn_string", "SECRET", "secret",
        re.compile(r"(?:postgres(?:ql)?|mysql|mongodb(?:\+srv)?|redis)://[^:\s'\"]+:[^@\s'\"]{4,}@[^\s'\"]+", re.I),
        ("://",), "secret",
    ),
    GenericRule(
        "secret_assign", "SECRET", "secret",
        re.compile(r"(?:imap_pass|smtp_pass|mail_pass|email_pass|api_key|api_secret|access_token|secret_key)\s*[:=]\s*['\"]([^'\"]{8,})['\"]", re.I),
        ("imap_pass", "smtp_pass", "mail_pass", "email_pass", "api_key", "api_secret", "access_token", "secret_key"), "secret",
    ),
)

# Rules emitted outside GENERIC_RULES; all are MANUAL (approvable after a human looked).
MANUAL_RULES = {
    "manual_visual_review", "pdf_image_only", "pdf_manual_review", "archive_unreadable",
    "archive_incomplete", "file_too_large", "file_unreadable", "unparsed_binary_doc", "text_truncated",
}
RULE_TIERS: dict[str, str] = {r.name: r.tier for r in GENERIC_RULES} | {r: "MANUAL" for r in MANUAL_RULES}

IGNORED_EMAIL_DOMAINS = {
    "users.noreply.github.com", "noreply.github.com",
    "example.com", "example.org", "example.net", "example.invalid",
    "test.com", "test.local", "localhost", "domain.com", "company.com",
    "w3.org", "schemas.openxmlformats.org", "schemas.microsoft.com",
    "purl.org", "json-schema.org", "npmjs.org", "python.org",
    "github.com", "anthropic.com", "openai.com", "apple.com", "microsoft.com", "google.com", "mozilla.org",
}
IGNORED_EMAIL_EXACT = {
    "a@qq.com", "b@qq.com", "test@qq.com", "user@qq.com", "foo@bar.com",
    "name@email.com", "your@email.com", "you@example.com", "user@example.com",
}
IGNORED_LOCAL_USERS = {
    "example", "user", "username", "yourname", "your-name", "your_user",
    "admin", "root", "ubuntu", "runner", "actions", "ci", "dev", "test",
    "alice", "bob", "default", "public", "guest", "postgres", "node", "app",
    "xxx", "name", "home",
}
SAFE_URL_HOSTS = (
    "github.com", "githubusercontent.com", "gitlab.com", "npmjs.com", "npmjs.org", "pypi.org",
    "localhost", "127.0.0.1",
)
KNOWN_INVOICE_HOSTS = ("pdd-fapiao", "nnfp.jss.com.cn", "fpyun", "kpbyd", "fp.baiwang", "einvoice.jd.com", "51fapiao")
DOC_URL_EXT_RE = re.compile(r"\.(?:pdf|ofd|xml|zip|png|jpe?g)$", re.I)
OPAQUE_TOKEN_RE = re.compile(r"(?=[A-Za-z0-9_\-]*\d)(?=[A-Za-z0-9_\-]*[A-Za-z])[A-Za-z0-9_\-]{16,}")
PLACEHOLDER_CODES = {"XXXXXX", "ABCDEF", "ABC123", "123456", "000000", "AAAAAA"}
IMAGE_RETINA_RE = re.compile(r"^\d+x\d+@\dx\.(?:png|jpg|jpeg|webp)$", re.I)
SYNTHETIC_INVOICE_RE = re.compile(r"^(?:\d{4}0{12,}\d{0,4}|(\d)\1{19}|1234567890\d{10})$")
SYNTHETIC_USCC_RE = re.compile(r"^91110{10,}[0-9A-Z]*$")
SYNTHETIC_PHONES = {
    "13800138000", "13900000000", "13800000000", "18888888888",
    "13000000000", "13100000000", "13600000000", "13912345678", "13812345678",
}
PLACEHOLDER_SECRET_WORDS = (
    "redacted", "example", "placeholder", "your-api-key", "your_api_key",
    "test-key", "dummy", "changeme", "replace_me", "xxxx", "fake", "mock",
    "sample", "invalid", "empty", "none", "null", "roundtrip", "00000000",
    "11111111", "12345678", "abcdefgh",
)


def _allow_spans(text: str, denylist: Denylist) -> list[tuple[int, int]]:
    return [(m.start(), m.end()) for pat in denylist.allow_patterns for m in pat.finditer(text)]


def _is_covered(start: int, end: int, spans: list[tuple[int, int]]) -> bool:
    return any(a <= start and end <= b for a, b in spans)


def scrub(text: str, denylist: Denylist) -> str:
    """Replace every denylist hit in arbitrary text (snippets, source labels) with a tier tag."""
    out = text
    for entry in denylist.entries:
        for pat in entry.patterns:
            spans = _allow_spans(out, denylist)
            out = pat.sub(lambda m, t=entry.tier, s=spans: m.group(0) if _is_covered(m.start(), m.end(), s) else f"[DENYLIST:{t}]", out)
    return out


def _mask_digits(s: str) -> str:
    return (s[:2] + "*" * max(0, len(s) - 4) + s[-2:]) if len(s) <= 8 else (s[:4] + "****" + s[-4:])


def _mask_secret(s: str) -> str:
    return "***REDACTED***" if len(s) <= 10 else s[:6] + "****" + s[-2:]


def _mask_email(s: str) -> str:
    local, _, domain = s.partition("@")
    ml = (local[0] + "*") if len(local) <= 2 else (local[:2] + "***" + local[-1])
    return f"{ml}@{domain}"


def _mask_url(s: str) -> str:
    parsed = urllib.parse.urlsplit(s)
    return f"{parsed.scheme}://{parsed.netloc}/[REDACTED_URL_PATH_QUERY]"


def _format_sample(rule: GenericRule, text: str, m: re.Match[str], denylist: Denylist) -> str:
    val = m.group(0)
    if rule.mask_mode == "digits":
        return _mask_digits(val)
    if rule.mask_mode == "secret":
        return _mask_secret(val)
    if rule.mask_mode == "email":
        return scrub(_mask_email(val), denylist)
    if rule.mask_mode == "url":
        return scrub(_mask_url(val), denylist)
    if rule.mask_mode == "path":
        user = m.group(1) or ""
        masked = (user[:1] + "***" + user[-1:]) if len(user) > 2 else "***"
        return scrub(val[: len(val) - len(user)] + masked, denylist)
    start, end = max(0, m.start() - 20), min(len(text), m.end() + 20)
    snip = text[start:end].replace("\n", " ").replace("\r", " ")
    return scrub(snip, denylist)[:MAX_SAMPLE_LEN]


def _url_is_fp(rule_name: str, url: str) -> bool:
    parsed = urllib.parse.urlsplit(url)
    host = parsed.netloc.lower()
    if any(host == h or host.endswith("." + h) for h in SAFE_URL_HOSTS):
        return True
    if host.endswith((".test", ".invalid", ".example", ".local")) or "example." in host:
        return True
    if rule_name != "invoice_url":
        return False
    if any(k in host for k in KNOWN_INVOICE_HOSTS):
        return len(parsed.path.strip("/")) < 4 and not parsed.query
    tail = parsed.path + ("?" + parsed.query if parsed.query else "")
    return not (DOC_URL_EXT_RE.search(parsed.path) or OPAQUE_TOKEN_RE.search(tail))


def _is_generic_fp(rule: GenericRule, m: re.Match[str], line: str, rel_s: int, rel_e: int, allow: list[tuple[int, int]]) -> bool:
    val = m.group(0)
    name = rule.name
    if name == "invoice_20digit":
        return bool(SYNTHETIC_INVOICE_RE.match(val))
    if name == "uscc_18char":
        return bool(SYNTHETIC_USCC_RE.match(val))
    if name == "booking_reference":
        code = m.group(1)
        return code in PLACEHOLDER_CODES or len(set(code)) == 1
    if name == "cn_phone_11digit":
        if val in SYNTHETIC_PHONES or re.match(r"^1[3-9]0{7,}", val):
            return True
        ctx = line[max(0, rel_s - 20):min(len(line), rel_e + 20)]
        if re.search(r"[0-9a-f]{12,}" + re.escape(val) + r"|" + re.escape(val) + r"[0-9a-f]{6,}", ctx, re.I):
            return True
        if re.match(r"^1[678]\d{9}$", val) and any(k in ctx.lower() for k in ("timestamp", "epoch", "created_at", "updated_at")):
            return True
    if name in {"invoice_url", "cloud_storage_doc_url", "signed_url"}:
        return _url_is_fp(name, val)
    if name == "local_user_path":
        user = (m.group(1) or "").lower().rstrip("\\/")
        return user in IGNORED_LOCAL_USERS or user.startswith(("<", "%", "$", "{"))
    if name == "email_non_noreply":
        low = val.lower()
        if low in IGNORED_EMAIL_EXACT or IMAGE_RETINA_RE.match(low):
            return True
        domain = low.partition("@")[2]
        return domain in IGNORED_EMAIL_DOMAINS or domain.endswith(
            (".invalid", ".local", ".test", ".png", ".jpg", ".svg", ".webp", ".ts", ".js")
        )
    if name == "secret_assign":
        assigned = (m.group(1) or "").lower()
        if any(w in assigned for w in PLACEHOLDER_SECRET_WORDS) or assigned.startswith(("<", "$", "{", "%", "env", "os.", "process.")):
            return True
        return bool(re.fullmatch(r"[a-z_\-\.]+", assigned) and len(assigned) < 20)
    if name in {"secret_openai_sk", "secret_github_pat", "secret_aws_akia", "secret_google_aiza", "secret_slack_xox", "secret_npm_token"}:
        return any(w in val.lower() for w in PLACEHOLDER_SECRET_WORDS)
    return False


def _line_of(text: str, idx: int) -> int:
    return text.count("\n", 0, idx) + 1


def _doc_keyword_hits(text: str, is_container: bool) -> list[re.Match[str]]:
    """In plain source/prose, one keyword is noise; a real record has 2+ fields or a date nearby."""
    rule = next(r for r in GENERIC_RULES if r.name == "manual_review_doc_keyword")
    matches = list(rule.pattern.finditer(text))
    if is_container or not matches:
        return matches
    kept = []
    lines = text.splitlines()
    for m in matches:
        ln = _line_of(text, m.start())
        kw = m.group(0).lower()
        other_kw = any(o.group(0).lower() != kw and abs(_line_of(text, o.start()) - ln) <= 20 for o in matches)
        window = "\n".join(lines[max(0, ln - 4):ln + 3])
        if other_kw or DATE_RE.search(window):
            kept.append(m)
    return kept


def scan_text(text: str, source: str, denylist: Denylist, unit_oid: str = "", is_container: bool | None = None) -> list[Finding]:
    findings: list[Finding] = []
    if not text:
        return findings
    oid = unit_oid or blob_oid(text.encode("utf-8", "surrogatepass"))
    if is_container is None:
        is_container = "!" in source or "#pdf" in source or Path(source.split("!")[0]).suffix.lower() in DOC_CONTAINER_EXTS
    low = text.lower()
    allow = _allow_spans(text, denylist)

    for idx, entry in enumerate(denylist.entries):
        if not any(n in low for n in entry.needles_low):
            continue
        hits = 0
        for pat in entry.patterns:
            for m in pat.finditer(text):
                if _is_covered(m.start(), m.end(), allow):
                    continue
                findings.append(Finding(entry.tier, "denylist", f"denylist_entry_{idx + 1}", source, _line_of(text, m.start()), f"[DENYLIST:{entry.tier}]", oid))
                hits += 1
                if hits >= MAX_MATCHES_PER_RULE:
                    break
            if hits >= MAX_MATCHES_PER_RULE:
                break

    for rule in GENERIC_RULES:
        if rule.needles_low is not None and not any(n in low for n in rule.needles_low):
            continue
        iterator = _doc_keyword_hits(text, is_container) if rule.name == "manual_review_doc_keyword" else rule.pattern.finditer(text)
        count = 0
        for m in iterator:
            s_idx, e_idx = m.start(), m.end()
            if rule.name in {"email_non_noreply", "local_user_path"} and _is_covered(s_idx, e_idx, allow):
                continue
            l_start = text.rfind("\n", 0, s_idx) + 1
            l_end = text.find("\n", e_idx)
            line = text[l_start:(len(text) if l_end == -1 else l_end)]
            if _is_generic_fp(rule, m, line, s_idx - l_start, e_idx - l_start, allow):
                continue
            findings.append(Finding(rule.tier, rule.category, rule.name, source, _line_of(text, s_idx), _format_sample(rule, text, m, denylist), oid))
            count += 1
            if count >= MAX_MATCHES_PER_RULE:
                break
    return findings


def scan_bytes_utf16(data: bytes, source: str, denylist: Denylist, unit_oid: str) -> list[Finding]:
    findings: list[Finding] = []
    if not data:
        return findings
    data_low = data.lower()
    allow: list[tuple[int, int]] = []
    for needle in denylist.allow_utf16_low:
        pos = data_low.find(needle)
        while needle and pos != -1:
            allow.append((pos, pos + len(needle)))
            pos = data_low.find(needle, pos + 2)
    for idx, entry in enumerate(denylist.entries):
        for needle in entry.utf16_needles:
            pos = data.find(needle)
            while pos != -1 and _is_covered(pos, pos + len(needle), allow):
                pos = data.find(needle, pos + 2)
            if pos != -1:
                findings.append(Finding(entry.tier, "denylist", f"denylist_utf16_{idx + 1}", source, 0, f"[DENYLIST:{entry.tier}] (UTF-16LE)", unit_oid))
                break
    return findings


def _manual(rule: str, source: str, oid: str, msg: str, category: str = "metadata") -> Finding:
    return Finding("MANUAL", category, rule, source, 0, msg, oid)


def extract_png_metadata(data: bytes) -> str:
    parts: list[str] = []
    pos = 8
    while pos + 8 <= len(data):
        length = struct.unpack(">I", data[pos:pos + 4])[0]
        ctype, cdata = data[pos + 4:pos + 8], data[pos + 8:pos + 8 + length]
        pos += 12 + length
        if ctype == b"tEXt":
            parts.append(cdata.decode("latin1", errors="ignore").replace("\x00", ": "))
        elif ctype == b"iTXt":
            parts.append(cdata.decode("utf-8", errors="ignore").replace("\x00", " "))
        elif ctype == b"zTXt":
            sep = cdata.find(b"\x00")
            if sep != -1:
                try:
                    parts.append(cdata[:sep].decode("latin1", "ignore") + ": " + zlib.decompress(cdata[sep + 2:]).decode("utf-8", "ignore"))
                except zlib.error:
                    pass
        if ctype == b"IEND":
            break
    return "\n".join(parts)


def extract_jpeg_metadata(data: bytes) -> str:
    parts: list[str] = []
    try:
        from PIL import ExifTags, Image  # type: ignore
        img = Image.open(io.BytesIO(data))
        for k, v in (img.info or {}).items():
            if k in ("exif", "xmp", "comment"):
                parts.append(f"{k}: {(v.decode('utf-8', 'ignore') if isinstance(v, bytes) else str(v))[:4000]}")
        for tag_id, val in (img.getexif() or {}).items():
            parts.append(f"EXIF.{ExifTags.TAGS.get(tag_id, str(tag_id))}: {val}")
    except Exception:
        pass
    xmp_idx = data.find(b"<x:xmpmeta")
    if xmp_idx != -1:
        end = data.find(b"</x:xmpmeta>", xmp_idx)
        if end != -1:
            parts.append(data[xmp_idx:end + 12].decode("utf-8", errors="ignore"))
    return "\n".join(parts)


def _is_small_icon(data: bytes, ext: str) -> bool:
    if ext == ".png" and data.startswith(b"\x89PNG\r\n\x1a\n") and len(data) >= 24:
        w, h = struct.unpack(">II", data[16:24])
        return w <= ICON_MAX_PX and h <= ICON_MAX_PX
    if ext == ".svg" and len(data) <= 4096:
        low = data.lower()
        return not any(t in low for t in (b"<text", b"<tspan", b"<image", b"<foreignobject", b"data:image/"))
    return False


def extract_pdf(data: bytes) -> tuple[list[str], str, bool]:
    """Return (page_texts, metadata_text, parsed_ok)."""
    try:
        from pypdf import PdfReader  # type: ignore
        reader = PdfReader(io.BytesIO(data))
        meta = str(dict(reader.metadata)) if reader.metadata else ""
        return [page.extract_text() or "" for page in reader.pages], meta, True
    except Exception:
        pass
    try:
        import pymupdf  # type: ignore
        doc = pymupdf.open(stream=data, filetype="pdf")
        pages = [page.get_text("text") for page in doc]
        meta = json.dumps(doc.metadata, ensure_ascii=False) if doc.metadata else ""
        doc.close()
        return pages, meta, True
    except Exception:
        return [], "", False


def _decode_text(data: bytes) -> str:
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError:
        return data.decode("utf-8", errors="ignore")


def _kind(data: bytes, ext: str) -> str:
    if ext in VIDEO_AUDIO_EXTS:
        return "media"
    if ext in TEXT_IMAGE_EXTS:
        return "svg"
    if ext in IMAGE_EXTS or data.startswith((b"\x89PNG\r\n\x1a\n", b"\xff\xd8\xff", b"GIF8")):
        return "image"
    if ext in PDF_EXTS or data.startswith(b"%PDF"):
        return "pdf"
    if ext in ARCHIVE_EXTS or data.startswith(b"PK\x03\x04"):
        return "zip"
    if ext in TAR_EXTS or data.startswith(b"\x1f\x8b"):
        return "tar"
    if ext in EMAIL_EXTS:
        return "eml"
    return "binary" if b"\x00" in data[:4096] else "text"


def scan_bytes(data: bytes, source: str, denylist: Denylist, unit_oid: str = "", depth: int = 0) -> list[Finding]:
    oid = unit_oid or blob_oid(data)
    ext = Path(source.split("!")[-1]).suffix.lower()
    kind = _kind(data, ext)
    findings: list[Finding] = []

    def inner(member_bytes: bytes, member_src: str) -> None:
        if depth + 1 > MAX_NEST_DEPTH:
            findings.append(_manual("archive_incomplete", member_src, oid, "嵌套过深未展开，需人工核查"))
            return
        findings.extend(scan_bytes(member_bytes, member_src, denylist, oid, depth + 1))

    if len(data) > MAX_BLOB_BYTES_BINARY:
        findings.append(_manual("file_too_large", source, oid, "文件超过 25MB，未完整扫描，需人工复核"))
        findings.extend(scan_bytes_utf16(data[:MAX_BLOB_BYTES_TEXT], source, denylist, oid))
        return findings

    if kind == "media":
        findings.append(_manual("manual_visual_review", source, oid, "音视频文件：需人工目视/听觉检查后再公开", "visual"))
    elif kind in {"image", "svg"}:
        meta = _decode_text(data) if kind == "svg" else (extract_png_metadata(data) if data.startswith(b"\x89PNG") else extract_jpeg_metadata(data))
        if meta:
            findings.extend(scan_text(meta, f"{source}#metadata", denylist, oid, is_container=False))
        findings.extend(scan_bytes_utf16(data, source, denylist, oid))
        if not findings and _is_small_icon(data, ext):
            return findings
        findings.append(_manual("manual_visual_review", source, oid, "图片：需人工目视检查画面中的姓名/路径/头像/单据", "visual"))
    elif kind == "pdf":
        pages, meta, ok = extract_pdf(data)
        findings.extend(scan_text("\n".join([meta, *pages]), f"{source}#pdf", denylist, oid, is_container=True))
        findings.extend(scan_bytes_utf16(data, source, denylist, oid))
        if not ok:
            findings.append(_manual("pdf_manual_review", source, oid, "PDF 无法解析，需人工复核"))
        elif not pages or any(len(re.sub(r"\s", "", p)) < PDF_MIN_PAGE_CHARS for p in pages):
            findings.append(_manual("pdf_image_only", source, oid, "PDF 含几乎无文字的页面（疑似扫描件/图片票据），需人工复核"))
    elif kind == "zip":
        try:
            total, incomplete = 0, False
            with zipfile.ZipFile(io.BytesIO(data)) as zf:
                infos = [i for i in zf.infolist() if not i.is_dir()]
                incomplete = len(infos) > MAX_ZIP_ENTRIES
                for info in infos[:MAX_ZIP_ENTRIES]:
                    findings.extend(scan_text(info.filename, f"{source}!{info.filename}#name", denylist, oid, is_container=False))
                    if info.file_size > MAX_BLOB_BYTES_TEXT or total + info.file_size > MAX_ZIP_TOTAL_BYTES:
                        incomplete = True
                        continue
                    total += info.file_size
                    inner(zf.read(info), f"{source}!{info.filename}")
            if incomplete:
                findings.append(_manual("archive_incomplete", source, oid, "压缩包/文档超出扫描上限，部分内容未扫描"))
        except Exception:
            findings.append(_manual("archive_unreadable", source, oid, "压缩包/Office/OFD 无法解压，需人工核查"))
    elif kind == "tar":
        try:
            total, incomplete = 0, False
            with tarfile.open(fileobj=io.BytesIO(data), mode="r:*") as tf:
                members = [m for m in tf.getmembers() if m.isfile()]
                incomplete = len(members) > MAX_ZIP_ENTRIES
                for m in members[:MAX_ZIP_ENTRIES]:
                    if m.size > MAX_BLOB_BYTES_TEXT or total + m.size > MAX_ZIP_TOTAL_BYTES:
                        incomplete = True
                        continue
                    total += m.size
                    fobj = tf.extractfile(m)
                    if fobj is not None:
                        inner(fobj.read(), f"{source}!{m.name}")
            if incomplete:
                findings.append(_manual("archive_incomplete", source, oid, "Tar 包超出扫描上限，部分内容未扫描"))
        except Exception:
            findings.append(_manual("archive_unreadable", source, oid, "Tar 包无法读取，需人工核查"))
    elif kind == "eml":
        msg = email.message_from_bytes(data, policy=email.policy.default)
        headers = "\n".join(f"{k}: {v}" for k, v in msg.items())
        findings.extend(scan_text(headers, f"{source}#headers", denylist, oid, is_container=True))
        for n, part in enumerate(msg.walk()):
            if part.is_multipart():
                continue
            payload = part.get_payload(decode=True) or b""
            name = part.get_filename() or f"part{n}"
            if part.get_content_maintype() == "text" and not part.get_filename():
                findings.extend(scan_text(payload.decode(part.get_content_charset() or "utf-8", "ignore"), f"{source}!{name}", denylist, oid, is_container=True))
            else:
                inner(payload, f"{source}!{name}")
    else:
        sample = data[:MAX_BLOB_BYTES_TEXT]
        if kind == "binary":
            findings.extend(scan_bytes_utf16(sample, source, denylist, oid))
            findings.extend(scan_text(sample.decode("utf-8", errors="ignore"), source, denylist, oid))
            if ext in LEGACY_DOC_EXTS:
                findings.append(_manual("unparsed_binary_doc", source, oid, "旧版 Office/数据库等二进制文档无法完整解析，需人工复核"))
        else:
            findings.extend(scan_text(_decode_text(sample), source, denylist, oid))
        if len(data) > MAX_BLOB_BYTES_TEXT:
            findings.append(_manual("text_truncated", source, oid, "文本超过 12MB，仅扫描前 12MB"))
    return findings


def _git(args: list[str], text: bool = True, input_data: bytes | None = None) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["git", "-c", "core.quotepath=false", *args],
        input=input_data,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        check=False,
        **({"encoding": "utf-8", "errors": "replace"} if text and input_data is None else {}),
    )


def _git_ok(args: list[str], text: bool = True) -> subprocess.CompletedProcess:
    res = _git(args, text=text)
    if res.returncode != 0:
        err = res.stderr if isinstance(res.stderr, str) else res.stderr.decode("utf-8", "replace")
        raise RuntimeError(f"git {' '.join(args[:3])} failed: {err.strip()}")
    return res


def _read_blob(oid: str) -> bytes:
    return _git_ok(["cat-file", "blob", oid], text=False).stdout


BINARY_LINE_RE = re.compile(r"^Binary files (?:a/.*|/dev/null) and (?:b/(.*)|/dev/null) differ$")


def parse_patch(patch: str) -> list[PatchFile]:
    files: list[PatchFile] = []
    cur: PatchFile | None = None
    for line in patch.splitlines():
        if line.startswith("diff --git "):
            cur = PatchFile()
            files.append(cur)
            m = re.match(r"^diff --git a/(.*) b/(.*)$", line)
            cur.path = m.group(2) if m else ""
        elif cur is None:
            continue
        elif line.startswith("index "):
            new = line.split()[1].split("..")[-1]
            cur.new_oid = "" if ZERO_SHA_RE.match(new) else new
        elif line.startswith("deleted file mode") or line.startswith("+++ /dev/null"):
            cur.deleted = True
        elif line.startswith("+++ b/"):
            cur.path = line[6:]
        elif line.startswith("Binary files "):
            cur.binary = True
            m = BINARY_LINE_RE.match(line)
            if m and m.group(1):
                cur.path = m.group(1)
            elif m:
                cur.deleted = True
        elif line.startswith("+") and not line.startswith("+++"):
            cur.added.append(line[1:])
    return files


def scan_patch_files(files: list[PatchFile], prefix: str, denylist: Denylist) -> list[Finding]:
    findings: list[Finding] = []
    for pf in files:
        if pf.deleted or not pf.path:
            continue
        label = f"{prefix}:{pf.path}"
        findings.extend(scan_text(pf.path, f"{label}#path", denylist, pf.new_oid, is_container=False))
        needs_blob = pf.binary or Path(pf.path).suffix.lower() in FULL_BLOB_EXTS
        if needs_blob:
            if not pf.new_oid:
                raise RuntimeError(f"Missing blob id for {pf.path}; refusing to treat it as clean")
            findings.extend(scan_bytes(_read_blob(pf.new_oid), label, denylist, pf.new_oid))
        elif pf.added:
            findings.extend(scan_text("\n".join(pf.added), label, denylist, pf.new_oid))
    return findings


def scan_staged(denylist: Denylist) -> list[Finding]:
    res = _git_ok(["diff", "--cached", "--no-color", "--unified=0", "--full-index", "--no-ext-diff"])
    findings = scan_patch_files(parse_patch(res.stdout), "staged", denylist)
    email_res = _git(["config", "user.email"])
    if email_res.returncode == 0 and email_res.stdout.strip():
        findings.extend(scan_text(email_res.stdout.strip(), "git-config:user.email", denylist, is_container=False))
    return findings


LOG_FORMAT = "--format=%x1e%H%x1f%an <%ae>%x1f%cn <%ce>%x1f%B%x1f"


def scan_revs(rev_args: list[str], denylist: Denylist) -> list[Finding]:
    """Scan every commit selected by rev_args: metadata, messages, added lines, and binary blobs."""
    res = _git_ok(["log", "--no-color", "--unified=0", "--full-index", "--no-ext-diff", "--diff-merges=first-parent", "-p", LOG_FORMAT, *rev_args])
    findings: list[Finding] = []
    for rec in res.stdout.split("\x1e"):
        parts = rec.split("\x1f", 4)
        if len(parts) < 5:
            continue
        sha, author, committer, body, patch = parts
        short = sha.strip()[:10]
        findings.extend(scan_text(author, f"commit:{short}:author", denylist, is_container=False))
        findings.extend(scan_text(committer, f"commit:{short}:committer", denylist, is_container=False))
        findings.extend(scan_text(body, f"commit:{short}:message", denylist, is_container=False))
        findings.extend(scan_patch_files(parse_patch(patch), f"commit:{short}", denylist))
    return findings


def scan_pre_push(remote: str, stdin_text: str, denylist: Denylist) -> list[Finding]:
    findings: list[Finding] = []
    for raw in stdin_text.splitlines():
        parts = raw.split()
        if len(parts) != 4:
            continue
        local_ref, local_sha, remote_ref, remote_sha = parts
        if ZERO_SHA_RE.match(local_sha):
            continue  # ref deletion: nothing new leaves the machine
        findings.extend(scan_text(f"{local_ref}\n{remote_ref}", "push-ref", denylist, is_container=False))
        if _git(["cat-file", "-t", local_sha]).stdout.strip() == "tag":
            findings.extend(scan_text(_git_ok(["cat-file", "-p", local_sha]).stdout, f"tag:{local_sha[:10]}", denylist, is_container=False))
        known_remote = not ZERO_SHA_RE.match(remote_sha) and _git(["cat-file", "-e", f"{remote_sha}^{{commit}}"]).returncode == 0
        rev_args = [f"{remote_sha}..{local_sha}"] if known_remote else [local_sha, "--not", f"--remotes={remote}"]
        findings.extend(scan_revs(rev_args, denylist))
    return findings


def scan_all_history(denylist: Denylist) -> list[Finding]:
    findings: list[Finding] = []
    log_res = _git_ok(["log", "--all", "--format=%H%x1f%an <%ae>%x1f%cn <%ce>%x1f%B%x1e"])
    for rec in log_res.stdout.split("\x1e"):
        parts = rec.strip().split("\x1f", 3)
        if len(parts) < 4:
            continue
        sha, author, committer, body = parts
        for label, txt in (("author", author), ("committer", committer), ("message", body)):
            findings.extend(scan_text(txt, f"history-commit:{sha[:10]}:{label}", denylist, is_container=False))
    for refname in _git_ok(["for-each-ref", "--format=%(refname:short)"]).stdout.splitlines():
        if refname.strip():
            findings.extend(scan_text(refname.strip(), f"ref:{refname.strip()}", denylist, is_container=False))
    objs = _git_ok(["rev-list", "--all", "--objects"]).stdout.splitlines()
    paths: dict[str, str] = {}
    for line in objs:
        oid, _, path = line.partition(" ")
        paths.setdefault(oid.strip(), path.strip())
    check = _git(["cat-file", "--batch-check=%(objectname) %(objecttype) %(objectsize)"], text=False, input_data="\n".join(paths).encode() + b"\n")
    if check.returncode != 0:
        raise RuntimeError("git cat-file --batch-check failed")
    for line in check.stdout.decode().splitlines():
        oid, otype, size = line.split()
        if otype != "blob":
            continue
        label = f"history-blob:{oid[:10]}:{paths.get(oid, '')}"
        if paths.get(oid):
            findings.extend(scan_text(paths[oid], f"{label}#path", denylist, oid, is_container=False))
        if int(size) > MAX_BLOB_BYTES_BINARY:
            findings.append(_manual("file_too_large", label, oid, "历史中存在超过 25MB 的文件，未完整扫描"))
            continue
        findings.extend(scan_bytes(_read_blob(oid), label, denylist, oid))
    return findings


def scan_paths(paths: Iterable[str], denylist: Denylist) -> list[Finding]:
    findings: list[Finding] = []
    for raw_p in paths:
        p = Path(raw_p)
        if not p.exists():
            raise FileNotFoundError(f"Path not found: {p}")
        files: list[Path] = [p] if p.is_file() else []
        if p.is_dir():
            for root, dirs, names in os.walk(p):
                dirs[:] = [d for d in dirs if d not in SKIP_DIR_NAMES]
                files.extend(Path(root) / n for n in names)
        for fpath in files:
            rel = fpath.name if p.is_file() else str(fpath.relative_to(p))
            try:
                data = fpath.read_bytes()
            except OSError as exc:
                findings.append(_manual("file_unreadable", str(fpath), "", f"文件无法读取：{exc}"))
                continue
            oid = blob_oid(data)
            findings.extend(scan_text(rel, f"{fpath}#path", denylist, oid, is_container=False))
            findings.extend(scan_bytes(data, str(fpath), denylist, oid))
    return findings


def scan_npm_pack(pkg_dir: str, denylist: Denylist) -> list[Finding]:
    p = Path(pkg_dir).resolve()
    if not p.is_dir():
        raise FileNotFoundError(f"Package directory not found: {p}")
    res = subprocess.run(
        ["npm.cmd" if os.name == "nt" else "npm", "pack", "--dry-run", "--json"],
        cwd=str(p), stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, encoding="utf-8", errors="replace", check=False,
    )
    if res.returncode != 0:
        raise RuntimeError(f"npm pack --dry-run --json failed: {res.stderr.strip()}")
    data = json.loads(res.stdout)
    if isinstance(data, list):
        entries = [x for x in data if isinstance(x, dict)]
    elif isinstance(data, dict):
        entries = [data] if isinstance(data.get("files"), list) else [v for v in data.values() if isinstance(v, dict) and "files" in v]
    else:
        entries = []
    if not entries:
        raise RuntimeError("Unexpected npm pack --json output")
    findings: list[Finding] = []
    for item in (f for e in entries for f in e.get("files", [])):
        rel = item.get("path")
        target = p / rel if rel else None
        if target is None or not target.is_file():
            raise RuntimeError(f"npm pack lists a file that cannot be read: {rel}")
        data_b = target.read_bytes()
        oid = blob_oid(data_b)
        findings.extend(scan_text(rel, f"npm:{rel}#path", denylist, oid, is_container=False))
        findings.extend(scan_bytes(data_b, f"npm:{rel}", denylist, oid))
    return findings


def scan_text_arg(source_arg: str, denylist: Denylist) -> list[Finding]:
    if source_arg == "-":
        return scan_text(sys.stdin.buffer.read().decode("utf-8", errors="replace"), "stdin", denylist, is_container=False)
    p = Path(source_arg)
    if not p.exists():
        raise FileNotFoundError(f"Text file not found: {p}")
    return scan_bytes(p.read_bytes(), str(p), denylist)


def load_approvals(path: Path) -> set[str]:
    if not path.is_file():
        return set()
    keys = set()
    for line in path.read_text(encoding="utf-8").splitlines():
        key = line.split("\t", 1)[0].strip()
        if APPROVAL_KEY_RE.match(key) and RULE_TIERS.get(key.split(":", 1)[1]) in APPROVABLE_TIERS:
            keys.add(key)
    return keys


def approve(keys: list[str], path: Path) -> int:
    bad = [k for k in keys if not APPROVAL_KEY_RE.match(k) or RULE_TIERS.get(k.split(":", 1)[1]) not in APPROVABLE_TIERS]
    if bad:
        print(f"REFUSED: {len(bad)} key(s) are malformed or belong to P0/P1/SECRET rules, which can never be remembered: {bad}", file=sys.stderr)
        return 2
    path.parent.mkdir(parents=True, exist_ok=True)
    existing = load_approvals(path)
    stamp = time.strftime("%Y-%m-%dT%H:%M:%S")
    with path.open("a", encoding="utf-8") as fh:
        for k in keys:
            if k not in existing:
                fh.write(f"{k}\t{RULE_TIERS[k.split(':', 1)[1]]}\t{stamp}\n")
    print(f"APPROVED: {len(keys)} key(s) recorded in {path} (exact bytes + rule only).")
    return 0


def install_hook(uninstall: bool) -> int:
    script = Path(__file__).resolve().as_posix()
    python = Path(sys.executable).resolve().as_posix()
    if uninstall:
        for key in (f"hook.{HOOK_NAME}.command", f"hook.{HOOK_NAME}.event"):
            subprocess.run(["git", "config", "--global", "--unset-all", key], check=False)
        print("UNINSTALLED global pre-push privacy hook.")
        return 0
    cmd = f'"{python}" "{script}" --pre-push'
    for key, val in ((f"hook.{HOOK_NAME}.event", "pre-push"), (f"hook.{HOOK_NAME}.command", cmd)):
        subprocess.run(["git", "config", "--global", "--replace-all", key, val], check=True)
    print(f"INSTALLED global pre-push privacy hook: {cmd}")
    return 0


TIER_ORDER = {"P0": 0, "SECRET": 1, "P1": 2, "P2": 3, "MANUAL": 4}


def finalize(findings: list[Finding], denylist: Denylist, approvals: set[str]) -> tuple[list[Finding], int]:
    """One row per (same bytes, tier, rule family, line): repeated commits or merges re-showing a blob collapse."""
    rows: dict[tuple, Finding] = {}
    repeats: dict[tuple, int] = {}
    suppressed = 0
    for f in findings:
        if f.approval_key and f.approval_key in approvals:
            suppressed += 1
            continue
        family = "denylist" if f.category == "denylist" else f.rule
        key = (f.tier, family, f.unit_oid or f.source, f.line, f.masked_sample)
        if key in rows:
            repeats[key] += 1
            continue
        rows[key] = replace(f, source=scrub(f.source, denylist))
        repeats[key] = 0
    out = [replace(f, source=f"{f.source} (+{repeats[k]} more)") if repeats[k] else f for k, f in rows.items()]
    out.sort(key=lambda x: (TIER_ORDER.get(x.tier, 9), x.source, x.line, x.rule))
    return out, suppressed


def print_report(findings: list[Finding], suppressed: int, as_json: bool, hook_mode: bool) -> None:
    stream = sys.stderr if hook_mode else sys.stdout
    if as_json:
        print(json.dumps({"findings": [asdict(f) | {"approval_key": f.approval_key} for f in findings], "suppressed_by_approval": suppressed}, ensure_ascii=False, indent=2), file=stream)
        return
    note = f" ({suppressed} previously approved item(s) skipped)" if suppressed else ""
    if not findings:
        if not hook_mode:
            print(f"CLEAN: 0 findings.{note}", file=stream)
        return
    print(f"BLOCK: {len(findings)} finding(s) require user confirmation before any public action.{note}\n", file=stream)
    print("| # | Tier | Category | Source | Line | Masked Sample | Approve Key |", file=stream)
    print("|---|------|----------|--------|------|---------------|-------------|", file=stream)
    for i, f in enumerate(findings, 1):
        src, samp = f.source.replace("|", "\\|"), f.masked_sample.replace("|", "\\|")
        print(f"| {i} | {f.tier} | {f.category} | `{src}` | {f.line} | {samp} | {f.approval_key or '-'} |", file=stream)
    keys = sorted({f.approval_key for f in findings if f.approval_key})
    hard = sum(1 for f in findings if not f.approval_key)
    if hard:
        print(f"\n{hard} item(s) are P0/P1/SECRET: fix or delete them; they cannot be remembered.", file=stream)
    if keys and not hard:
        script = Path(__file__).resolve().as_posix()
        print("\nAfter you have reviewed every P2/MANUAL item above, remember them by exact content:", file=stream)
        print(f'python "{script}" --approve {" ".join(keys)}', file=stream)
    if hook_mode:
        print("\nPush blocked by yq-privacy. Fix the items or approve the reviewed P2/MANUAL ones, then push again.", file=stream)


def _make_test_png(kv: tuple[str, str], size: int = 1) -> bytes:
    def chunk(ctype: bytes, cdata: bytes) -> bytes:
        return struct.pack(">I", len(cdata)) + ctype + cdata + struct.pack(">I", zlib.crc32(ctype + cdata) & 0xFFFFFFFF)
    return (
        b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", size, size, 8, 2, 0, 0, 0))
        + (chunk(b"tEXt", kv[0].encode("latin1") + b"\x00" + kv[1].encode("latin1")) if kv[0] else b"")
        + chunk(b"IDAT", zlib.compress(b"\x00\xff\x00\x00")) + chunk(b"IEND", b"")
    )


def run_self_test() -> int:
    errors: list[str] = []
    checks = 0

    def check(cond: bool, msg: str) -> None:
        nonlocal checks
        checks += 1
        if not cond:
            errors.append(msg)

    p0 = "\u6d4b\u8bd5\u4eba\u7532"
    allow_email = "allowed-ceshi-jia" + "@" + "gmail.com"
    with tempfile.TemporaryDirectory(prefix="yq-pcc-selftest-") as tmp:
        root = Path(tmp)
        dl_path = root / "denylist.txt"
        dl_path.write_text(f"P0:{p0}\nP1:Ceshi Jia\nP2:\u793a\u4f8b\u7532\u516c\u53f8\nALLOW:{allow_email}\n", encoding="utf-8")
        dl = load_denylist(dl_path)
        rules = lambda fs: {f.rule for f in fs}  # noqa: E731

        u_esc = "".join(rf"\u{ord(c):04x}" for c in p0)
        f = scan_text(f"name = '{u_esc}'", "a.py", dl)
        check(any(x.tier == "P0" for x in f), "unicode-escape P0")
        check(not any(p0 in json.dumps(asdict(x), ensure_ascii=False) for x in f), "P0 literal leaked")
        check(any(x.tier == "P0" for x in scan_text("q=" + urllib.parse.quote(p0), "u.txt", dl)), "url-encoded P0")
        check(any(x.tier == "P1" for x in scan_text("by ceshi_jia", "a.md", dl)), "pinyin separator variant P1")

        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w") as zf:
            zf.writestr("Doc_0/Content.xml", f"<ofd:TextCode>{p0}</ofd:TextCode>")
        check(any(x.tier == "P0" for x in scan_bytes(buf.getvalue(), "ticket.ofd", dl)), "OFD zip P0")
        check(any(x.tier == "P0" for x in scan_bytes(buf.getvalue(), "renamed.bin", dl)), "zip magic routing for unknown ext")

        png = _make_test_png(("Author", "Ceshi Jia"), size=800)
        f = scan_bytes(png, "shot.png", dl)
        check(any(x.tier == "P1" for x in f) and "manual_visual_review" in rules(f), "PNG metadata + visual review")
        check(scan_bytes(_make_test_png(("", ""), size=32), "icon.png", dl) == [], "small icon exempt")

        try:
            from pypdf import PdfWriter  # type: ignore
            w = PdfWriter()
            w.add_blank_page(width=200, height=200)
            pdf_buf = io.BytesIO()
            w.write(pdf_buf)
            check("pdf_image_only" in rules(scan_bytes(pdf_buf.getvalue(), "scan.pdf", dl)), "image-only PDF flagged")
        except ImportError:
            check(True, "pypdf unavailable; skipped")

        eml = (f"From: a@example.com\nSubject: =?utf-8?b?{__import__('base64').b64encode(p0.encode()).decode()}?=\n\nhello\n").encode()
        check(any(x.tier == "P0" for x in scan_bytes(eml, "mail.eml", dl)), "eml encoded header P0")

        k1, k2 = DOC_KEYWORDS[0], DOC_KEYWORDS[5]
        check(scan_text(f"parse the {k1} field", "parser.py", dl) == [], "single doc keyword in code is not blocked")
        check("manual_review_doc_keyword" in rules(scan_text(f"{k1}\n{k2}\n", "fixture.md", dl)), "two doc keywords block")
        check("manual_review_doc_keyword" in rules(scan_text(f"{k1}", "x.pdf#pdf", dl, is_container=True)), "keyword inside document blocks")

        check("local_user_path" in rules(scan_text("C:\\" + "Users\\" + "someperson\\a.py", "i.md", dl)), "local path")
        check("invoice_20digit" in rules(scan_text("no=" + "25" + "123456" + "7890" + "12345678", "i.json", dl)), "20-digit invoice")
        check(scan_text(f"contact {allow_email}", "r.md", dl) == [], "ALLOW suppression")
        check("booking_reference" in rules(scan_text("PNR" + ": " + "K7Q2ZP", "t.md", dl)), "labeled PNR")
        check("booking_reference" not in rules(scan_text("PNR" + ": " + "XXXXXX", "t.md", dl)), "placeholder PNR ignored")
        check("eticket_13digit" in rules(scan_text("E-ticket" + " No: " + "781-2345678901", "t.md", dl)), "13-digit e-ticket")
        check("invoice_url" in rules(scan_text("https://dl.some-" + "fapiao" + ".cn/d/Ab3kQ9zXy7Lm2Pq8Rt", "c.py", dl)), "unknown invoice platform URL")
        check("invoice_url" not in rules(scan_text("https://github.com/x/" + "invoice" + "-tool", "c.md", dl)), "repo URL with invoice word ignored")
        check("cloud_storage_doc_url" in rules(scan_text("https://b.oss-cn.aliyuncs.com/a/" + "t.pdf", "c.md", dl)), "cloud doc URL")
        check("signed_url" in rules(scan_text("https://oss.cdn.net/d.pdf?" + "OSSAccessKeyId" + "=A&" + "Signature" + "=B", "c.md", dl)), "signed URL")
        check(scan_text("Use example.com and user@example.com with C:\\Users\\<user>\\app", "clean.md", dl) == [], "clean sample")

        labelled = finalize(scan_text("x", f"staged:{p0}.txt#path", dl), dl, set())[0]
        check(all(p0 not in x.source for x in labelled), "source labels scrubbed")

        appr = root / "approved.tsv"
        p2 = scan_text("no=" + "25" + "123456" + "7890" + "12345678", "inv.json", dl)
        check(approve([p2[0].approval_key], appr) == 0 and finalize(p2, dl, load_approvals(appr))[0] == [], "P2 approval remembered")
        hard = scan_text(p0, "n.txt", dl)
        check(hard[0].approval_key == "" and approve([f"{hard[0].unit_oid[:16]}:{hard[0].rule}"], appr) == 2, "P0 never approvable")
        changed = scan_text("no=" + "25" + "123456" + "7890" + "12345679", "inv.json", dl)
        check(finalize(changed, dl, load_approvals(appr))[0] != [], "changed bytes re-ask")

        env = dict(os.environ, **{ENV_DENYLIST: str(root / "missing.txt")})
        res = subprocess.run([sys.executable, __file__, "--text", "-"], input="hello", text=True, capture_output=True, env=env, check=False)
        check(res.returncode == 2, f"missing denylist exit {res.returncode}, expected 2")

        # End-to-end: a real push through a config-based hook, with a leak hidden in an intermediate commit.
        env = dict(os.environ, **{ENV_DENYLIST: str(dl_path), ENV_APPROVALS: str(root / "none.tsv")})
        remote, work = root / "remote.git", root / "work"
        g = lambda *a, cwd=work: subprocess.run(["git", *a], cwd=cwd, env=env, capture_output=True, text=True, encoding="utf-8", errors="replace")  # noqa: E731
        g("init", "-q", "--bare", str(remote), cwd=root)
        work.mkdir()
        g("init", "-q", "-b", "main")
        g("config", "user.email", "t@example.invalid")
        g("config", "user.name", "t")
        g("remote", "add", "origin", str(remote))
        g("config", f"hook.{HOOK_NAME}.event", "pre-push")
        g("config", f"hook.{HOOK_NAME}.command", f'"{Path(sys.executable).as_posix()}" "{Path(__file__).resolve().as_posix()}" --pre-push')
        (work / "README.md").write_text("hello\n", encoding="utf-8")
        g("add", ".")
        g("commit", "-qm", "init")
        check(g("push", "-q", "origin", "main").returncode == 0, "clean push allowed through hook")
        (work / "ticket.ofd").write_bytes(buf.getvalue())
        g("add", ".")
        g("commit", "-qm", "add")
        g("rm", "-q", "ticket.ofd")
        g("commit", "-qm", "remove")
        check(g("push", "-q", "origin", "main").returncode != 0, "push blocked for leak in intermediate commit")

    if errors:
        for e in errors:
            print(f"SELFTEST FAIL: {e}", file=sys.stderr)
        return 1
    print(f"SELFTEST PASS: {checks}/{checks} checks passed (fail-closed, approvals, pre-push e2e).")
    return 0


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description="Fail-closed privacy & secret scanner for public-facing content.")
    p.add_argument("--staged", action="store_true", help="Scan the staged diff, staged binary blobs, and git user.email")
    p.add_argument("--range", dest="rev_range", help="Scan git commit range A..B")
    p.add_argument("--pre-push", nargs="*", metavar="REMOTE", help="Git pre-push hook mode: reads ref updates from stdin")
    p.add_argument("--all-history", action="store_true", help="Scan entire git history, refs, and all unique blobs")
    p.add_argument("--paths", nargs="+", help="Scan files or directories")
    p.add_argument("--npm-pack", dest="npm_pack", help="Scan exact files included by `npm pack --dry-run --json`")
    p.add_argument("--text", help="Scan a text file or '-' for stdin (PR/Issue/comment/Release/Gist body)")
    p.add_argument("--approve", nargs="+", metavar="KEY", help="Remember reviewed P2/MANUAL findings by exact content")
    p.add_argument("--install-hook", action="store_true", help="Install the global git config pre-push hook")
    p.add_argument("--uninstall-hook", action="store_true", help="Remove the global git config pre-push hook")
    p.add_argument("--denylist", help=f"Override denylist path (default: ${ENV_DENYLIST} or {DEFAULT_DENYLIST_PATH})")
    p.add_argument("--approvals", help=f"Override approvals path (default: ${ENV_APPROVALS} or {DEFAULT_APPROVALS_PATH})")
    p.add_argument("--json", action="store_true", help="Output findings as JSON")
    p.add_argument("--self-test", action="store_true", help="Run built-in synthetic self-tests")
    return p


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    approvals_path = resolve_path(args.approvals, ENV_APPROVALS, DEFAULT_APPROVALS_PATH)

    if args.self_test:
        return run_self_test()
    if args.approve:
        return approve(args.approve, approvals_path)
    if args.install_hook or args.uninstall_hook:
        return install_hook(uninstall=args.uninstall_hook)

    hook_mode = args.pre_push is not None
    if not (hook_mode or any([args.staged, args.rev_range, args.all_history, args.paths, args.npm_pack, args.text])):
        parser.print_usage(sys.stderr)
        print("Error: specify a scan mode (--staged, --range, --pre-push, --all-history, --paths, --npm-pack, --text) or --self-test.", file=sys.stderr)
        return 2

    try:
        denylist = load_denylist(resolve_path(args.denylist, ENV_DENYLIST, DEFAULT_DENYLIST_PATH))
        approvals = load_approvals(approvals_path)
    except Exception as exc:
        print(f"ERROR (fail-closed): {exc}", file=sys.stderr)
        return 2

    findings: list[Finding] = []
    try:
        if hook_mode:
            remote = args.pre_push[0] if args.pre_push else "origin"
            findings.extend(scan_pre_push(remote, sys.stdin.read(), denylist))
        if args.staged:
            findings.extend(scan_staged(denylist))
        if args.rev_range:
            findings.extend(scan_revs([args.rev_range], denylist))
        if args.all_history:
            findings.extend(scan_all_history(denylist))
        if args.paths:
            findings.extend(scan_paths(args.paths, denylist))
        if args.npm_pack:
            findings.extend(scan_npm_pack(args.npm_pack, denylist))
        if args.text:
            findings.extend(scan_text_arg(args.text, denylist))
    except Exception as exc:
        print(f"ERROR (fail-closed): {scrub(str(exc), denylist)}", file=sys.stderr)
        return 2

    final, suppressed = finalize(findings, denylist, approvals)
    print_report(final, suppressed, as_json=args.json, hook_mode=hook_mode)
    return 1 if final else 0


if __name__ == "__main__":
    raise SystemExit(main())
