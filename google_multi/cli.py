#!/usr/bin/env python3
"""google-multi - read-only, per-account Google CLI (stdlib only).

Design rules:
- Only the gmail.readonly scope is requested.
- Tokens live outside any repo, one file per alias, mode 600.
- Tokens and client secrets are never printed.
- Every command takes --account <alias> or --account all; results carry the alias.
"""

from __future__ import annotations

import argparse
import base64
import contextlib
import email
import email.header
import email.utils
import hashlib
import html
import imaplib
import ipaddress
import json
import os
import re
import secrets
import socket
import sqlite3
import stat
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import webbrowser
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from typing import Any, Iterable

from . import drive, mailindex, photos

try:  # POSIX only; registry locking degrades to no-op elsewhere
    import fcntl
except ImportError:  # pragma: no cover
    fcntl = None  # type: ignore[assignment]

APP = "google-multi"
CONFIG_DIR = Path(os.environ.get("GOOGLE_MULTI_CONFIG", Path.home() / ".config" / "google-multi-agent"))
TOKENS_DIR = CONFIG_DIR / "tokens"
PENDING_DIR = CONFIG_DIR / "pending"
DEFAULT_CLIENT = CONFIG_DIR / "client_secret.json"

AUTH_URL = "https://accounts.google.com/o/oauth2/v2/auth"
TOKEN_URL = "https://oauth2.googleapis.com/token"
GMAIL_API = "https://gmail.googleapis.com/gmail/v1/users/me"
DRIVE_API = "https://www.googleapis.com/drive/v3"
SCOPE = "https://www.googleapis.com/auth/gmail.readonly"
DRIVE_SCOPE = "https://www.googleapis.com/auth/drive.readonly"
SCOPES = [SCOPE]

# What each opt-in source asks for. `--source gmail` stays exactly as before:
# an existing account is never widened by a plain re-login.
SOURCE_SCOPES = {
    "gmail": [SCOPE],
    "drive": [SCOPE, DRIVE_SCOPE],
}
ALLOWED_SCOPES = sorted({scope for scopes in SOURCE_SCOPES.values() for scope in scopes})

IMAP_HOST = "imap.gmail.com"
IMAP_PORT = 993
ACCOUNTS_FILE = CONFIG_DIR / "accounts.json"
REGISTRY_VERSION = 2

# One registry for every credential type. A new email source is a new provider
# name here plus a backend entry in EMAIL_BACKENDS.
PROVIDER_OAUTH = "gmail-oauth"
PROVIDER_IMAP = "gmail-imap"
KNOWN_PROVIDERS = (PROVIDER_OAUTH, PROVIDER_IMAP)

ALIAS_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{0,63}$")
HEADER_WANTED = ("From", "To", "Cc", "Date", "Subject", "Message-ID")


class CliError(Exception):
    """A user-facing error. Never contains token material."""


# --------------------------------------------------------------------------
# small helpers


def _atomic_write(path: Path, data: str, mode: int) -> None:
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    try:
        os.chmod(path.parent, 0o700)
    except OSError:
        pass
    tmp = path.with_name(path.name + ".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, mode)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(data)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, path)
    finally:
        if tmp.exists():
            try:
                tmp.unlink()
            except OSError:
                pass
    os.chmod(path, mode)


def _read_json(path: Path) -> dict[str, Any]:
    try:
        with path.open(encoding="utf-8") as fh:
            return json.load(fh)
    except FileNotFoundError:
        raise CliError(f"ไม่พบไฟล์: {path}") from None
    except json.JSONDecodeError as exc:
        raise CliError(f"ไฟล์ JSON เสียหาย: {path} ({exc.msg})") from None


def _mode_ok(path: Path) -> bool:
    try:
        return stat.S_IMODE(path.stat().st_mode) == 0o600
    except OSError:
        return False


def _require_private(path: Path, label: str) -> None:
    """Fail closed when a secret file is readable by group or other."""
    try:
        mode = stat.S_IMODE(path.stat().st_mode)
    except OSError:
        return
    if mode & 0o077:
        raise CliError(
            f"{label} สิทธิ์หลวม (mode {oct(mode)}) — ปฏิเสธการอ่านเพื่อความปลอดภัย: chmod 600 {path}"
        )


def _check_alias(alias: str) -> str:
    if alias == "all":
        return alias
    if not ALIAS_RE.match(alias):
        raise CliError("alias ต้องเป็น a-z, 0-9, จุด, ขีดกลาง หรือขีดล่าง และเริ่มด้วย a-z/0-9")
    return alias


# --------------------------------------------------------------------------
# OAuth client + token store


def load_client(path: str | None) -> dict[str, str]:
    candidate = Path(path).expanduser() if path else Path(os.environ.get("GOOGLE_MULTI_CLIENT", DEFAULT_CLIENT))
    if not candidate.exists():
        raise CliError(
            f"ไม่พบ OAuth client ที่ {candidate}\n"
            "สร้าง Desktop OAuth client ใน Google Cloud แล้ววางไฟล์ JSON ที่ path นี้ "
            "หรือส่ง path ด้วย --client-secret"
        )
    _require_private(candidate, "OAuth client")
    raw = _read_json(candidate)
    block = raw.get("installed") or raw.get("web") or raw
    client_id = block.get("client_id")
    client_secret = block.get("client_secret")
    if not client_id or not client_secret:
        raise CliError(f"ไฟล์ {candidate} ไม่มี client_id/client_secret")
    if "web" in raw:
        raise CliError("ไฟล์นี้เป็น Web application client; ต้องใช้ประเภท Desktop app")
    return {"client_id": client_id, "client_secret": client_secret, "path": str(candidate)}


def token_path(alias: str) -> Path:
    return TOKENS_DIR / f"{alias}.json"


def load_token(alias: str) -> dict[str, Any]:
    path = token_path(alias)
    if not path.exists():
        raise CliError(f"ยังไม่ได้ login บัญชี '{alias}' — รัน: google-multi auth login --account {alias}")
    _require_private(path, f"token ของ '{alias}'")
    tok = _read_json(path)
    if not tok.get("refresh_token") and not tok.get("access_token"):
        raise CliError(f"token ของ '{alias}' ไม่สมบูรณ์ — login ใหม่")
    return tok


def save_token(alias: str, tok: dict[str, Any]) -> Path:
    CONFIG_DIR.mkdir(parents=True, exist_ok=True, mode=0o700)
    try:
        os.chmod(CONFIG_DIR, 0o700)
    except OSError:
        pass
    path = token_path(alias)
    _atomic_write(path, json.dumps(tok, indent=2, ensure_ascii=False) + "\n", 0o600)
    return path


def load_registry() -> dict[str, dict[str, Any]]:
    """Read the account registry, accepting both the v1 flat file and v2.

    A corrupt registry raises instead of returning `{}`: the old fallback let
    the next `register_account` rewrite the file with a single account, losing
    every other login.
    """
    if not ACCOUNTS_FILE.exists():
        return {}
    raw = _read_json(ACCOUNTS_FILE)
    if not isinstance(raw, dict):
        raise CliError(f"ทะเบียนบัญชีไม่ใช่ JSON object: {ACCOUNTS_FILE}")
    if isinstance(raw.get("accounts"), dict):
        return {k: v for k, v in raw["accounts"].items() if isinstance(v, dict)}
    # v1 wrote alias -> entry directly.
    return {k: v for k, v in raw.items() if isinstance(v, dict) and k != "version"}


def save_registry(reg: dict[str, dict[str, Any]]) -> None:
    """Write the registry atomically, keeping a .bak and top-level metadata.

    Refuses to overwrite a file it cannot parse, so a hand edit never destroys
    the accounts silently.
    """
    CONFIG_DIR.mkdir(parents=True, exist_ok=True, mode=0o700)
    try:
        os.chmod(CONFIG_DIR, 0o700)
    except OSError:
        pass
    metadata: dict[str, Any] = {}
    if ACCOUNTS_FILE.exists():
        try:
            existing_text = ACCOUNTS_FILE.read_text(encoding="utf-8")
            existing = json.loads(existing_text)
        except (OSError, json.JSONDecodeError) as exc:
            raise CliError(
                f"ทะเบียนเดิมอ่านไม่ได้ ({type(exc).__name__}) — ยังไม่เขียนทับ: {ACCOUNTS_FILE}. "
                "แก้ JSON หรือย้ายไฟล์ออกก่อน"
            ) from None
        if isinstance(existing, dict):
            metadata = {k: v for k, v in existing.items() if k not in ("version", "accounts")}
        backup = ACCOUNTS_FILE.with_name(ACCOUNTS_FILE.name + ".bak")
        _atomic_write(backup, existing_text, 0o600)
    payload = {**metadata, "version": REGISTRY_VERSION, "accounts": {k: reg[k] for k in sorted(reg)}}
    _atomic_write(ACCOUNTS_FILE, json.dumps(payload, indent=2, ensure_ascii=False) + "\n", 0o600)


@contextlib.contextmanager
def _registry_lock():
    """Serialise registry read-modify-write across processes and threads.

    `accounts.lock` stays on disk after the lock is released on purpose: creating
    and deleting it every time would race another process opening the same path.
    It is 600 and holds no lock once this context exits.
    """
    CONFIG_DIR.mkdir(parents=True, exist_ok=True, mode=0o700)
    lock_path = CONFIG_DIR / "accounts.lock"
    fd = os.open(lock_path, os.O_RDWR | os.O_CREAT, 0o600)
    try:
        if fcntl is not None:
            fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        if fcntl is not None:
            fcntl.flock(fd, fcntl.LOCK_UN)
        os.close(fd)


def _mutate_registry(mutator) -> Any:
    """Read-modify-write the registry under one exclusive lock.

    Every mutator goes through here so a login, logout, or app-password setup
    cannot race another one and lose an account.
    """
    with _registry_lock():
        registry = load_registry()
        result, changed = mutator(registry)
        if changed:
            save_registry(registry)
        return result


def register_account(alias: str, provider: str, email: str = "", **extra: Any) -> dict[str, Any]:
    """Add or update an account without ever storing token/password material."""
    if provider not in KNOWN_PROVIDERS:
        raise CliError(f"provider ไม่รู้จัก: {provider} (รองรับ: {', '.join(KNOWN_PROVIDERS)})")
    def apply(registry: dict[str, dict[str, Any]]) -> tuple[dict[str, Any], bool]:
        entry = registry.setdefault(alias, {})
        entry.update(extra)
        entry["provider"] = provider
        if email:
            entry["email"] = email
        entry.setdefault("addedAt", time.time())
        entry["updatedAt"] = time.time()
        if provider == PROVIDER_IMAP:
            entry["transport"] = "imap"
        return entry, True

    return _mutate_registry(apply)


def configured_aliases() -> list[str]:
    aliases: set[str] = set()
    if TOKENS_DIR.exists():
        aliases.update(p.stem for p in TOKENS_DIR.glob("*.json") if p.is_file())
    aliases.update(load_registry())
    return sorted(aliases)


def account_provider(alias: str) -> str:
    entry = load_registry().get(alias, {})
    provider = str(entry.get("provider") or "")
    if provider in KNOWN_PROVIDERS:
        return provider
    if entry.get("transport") == "imap":
        return PROVIDER_IMAP
    return PROVIDER_OAUTH


def account_transport(alias: str) -> str:
    """Kept for callers that only need to know OAuth vs IMAP."""
    return "imap" if account_provider(alias) == PROVIDER_IMAP else "oauth"


def resolve_accounts(account: str) -> list[str]:
    account = _check_alias(account)
    if account != "all":
        return [account]
    aliases = configured_aliases()
    if not aliases:
        raise CliError("ยังไม่มีบัญชีที่ login — รัน auth login ก่อน")
    return aliases


# --------------------------------------------------------------------------
# PKCE + OAuth


def _pkce() -> tuple[str, str]:
    verifier = base64.urlsafe_b64encode(secrets.token_bytes(48)).decode().rstrip("=")
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).decode().rstrip("=")
    return verifier, challenge


def build_auth_url(client: dict[str, str], redirect_uri: str, state: str, challenge: str, scopes: list[str] | None = None) -> str:
    params = {
        "client_id": client["client_id"],
        "redirect_uri": redirect_uri,
        "response_type": "code",
        "scope": " ".join(scopes or SCOPES),
        "code_challenge": challenge,
        "code_challenge_method": "S256",
        "state": state,
        "access_type": "offline",
        "prompt": "select_account consent",
        # No include_granted_scopes: a new login must not inherit a broader
        # consent from another app and report it as read-only.
    }
    return f"{AUTH_URL}?{urllib.parse.urlencode(params)}"


def granted_scopes(tok: dict[str, Any]) -> list[str]:
    return [scope for scope in str(tok.get("scope") or "").split() if scope]


def check_readonly_scope(tok: dict[str, Any]) -> list[str]:
    """Require every granted scope to be one this tool may request.

    The allow-list is the union over the opt-in sources (`gmail`,
    `drive`), so a Drive login can hold both scopes while a Gmail-only
    account keeps exactly one. A token with no recorded scope fails closed:
    a legacy token may hold a broader grant and there is no way to prove
    otherwise from the file.
    """
    granted = granted_scopes(tok)
    if not granted:
        raise CliError(
            "token ไม่มีข้อมูล scope จึงยืนยัน read-only ไม่ได้ — "
            "login ใหม่: auth login --account <alias>"
        )
    extra = [scope for scope in granted if scope not in ALLOWED_SCOPES]
    if extra:
        raise CliError(
            "token ได้สิทธิ์เกิน read-only: "
            + ", ".join(extra)
            + " — เพิกถอนสิทธิ์ที่ Google แล้ว login ใหม่ (ต้องมีแค่ gmail.readonly / drive.readonly)"
        )
    return granted


def token_sources(tok: dict[str, Any]) -> list[str]:
    """Which opt-in sources this token can serve."""
    granted = set(granted_scopes(tok))
    return [name for name, scopes in SOURCE_SCOPES.items() if set(scopes).issubset(granted)]


def require_source(alias: str, source: str) -> None:
    """Fail with a remedy when an account was logged in without `source`."""
    tok = load_token(alias)
    granted = set(granted_scopes(tok))
    missing = [scope for scope in SOURCE_SCOPES[source] if scope not in granted]
    if missing:
        raise CliError(
            f"บัญชี '{alias}' ยังไม่ได้ให้สิทธิ์ {source} — "
            f"รัน: auth login --account {alias} --source {source}"
        )


def _post_token(data: dict[str, str]) -> dict[str, Any]:
    body = urllib.parse.urlencode(data).encode()
    req = urllib.request.Request(TOKEN_URL, data=body, headers={"Content-Type": "application/x-www-form-urlencoded"})
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            return json.loads(resp.read().decode())
    except urllib.error.HTTPError as exc:
        payload: dict[str, Any] = {}
        try:
            payload = json.loads(exc.read().decode())
        except Exception:
            pass
        err = payload.get("error", f"http_{exc.code}")
        if err == "invalid_grant":
            raise CliError(
                "Google ปฏิเสธ token (invalid_grant): refresh token หมดอายุ/ถูกเพิกถอน "
                "หรือบัญชีถูกถอดจาก Test users — โหมด Testing ให้ token อายุ 7 วัน; "
                "รัน auth login --account <alias> ใหม่"
            ) from None
        msg = payload.get("error_description") or err
        raise CliError(f"แลก token ไม่สำเร็จ: {msg}") from None
    except urllib.error.URLError as exc:
        raise CliError(f"เชื่อมต่อ Google ไม่ได้: {exc.reason}") from None


def exchange_code(client: dict[str, str], code: str, redirect_uri: str, verifier: str) -> dict[str, Any]:
    return _post_token(
        {
            "client_id": client["client_id"],
            "client_secret": client["client_secret"],
            "code": code,
            "code_verifier": verifier,
            "grant_type": "authorization_code",
            "redirect_uri": redirect_uri,
        }
    )


def refresh_access_token(client: dict[str, str], tok: dict[str, Any]) -> dict[str, Any]:
    refreshed = _post_token(
        {
            "client_id": client["client_id"],
            "client_secret": client["client_secret"],
            "refresh_token": tok["refresh_token"],
            "grant_type": "refresh_token",
        }
    )
    tok.update(
        {
            "access_token": refreshed["access_token"],
            "expiry": time.time() + int(refreshed.get("expires_in", 3600)),
            "scope": refreshed.get("scope", tok.get("scope", " ".join(SCOPES))),
        }
    )
    if refreshed.get("refresh_token"):
        tok["refresh_token"] = refreshed["refresh_token"]
    return tok


def access_token_for(alias: str, client: dict[str, str] | None = None, save: bool = True) -> str:
    tok = load_token(alias)
    check_readonly_scope(tok)
    if tok.get("access_token") and float(tok.get("expiry") or 0) > time.time() + 60:
        return tok["access_token"]
    if not tok.get("refresh_token"):
        raise CliError(f"token ของ '{alias}' หมดอายุและไม่มี refresh token — login ใหม่")
    client = client or load_client(None)
    tok = refresh_access_token(client, tok)
    check_readonly_scope(tok)
    if save:
        save_token(alias, tok)
    return tok["access_token"]


# --------------------------------------------------------------------------
# HTTP / Gmail


def _api_error(exc: urllib.error.HTTPError) -> CliError:
    detail = ""
    reason = ""
    try:
        payload = json.loads(exc.read().decode())
        err = payload.get("error", {})
        detail = err.get("message", "")
        errors = err.get("errors") or []
        if errors:
            reason = errors[0].get("reason", "")
    except Exception:
        pass
    if exc.code == 401:
        return CliError("Google ตอบ 401: token ใช้ไม่ได้ — login ใหม่")
    if exc.code == 403 and reason in {"accessNotConfigured", "SERVICE_DISABLED"}:
        return CliError("Gmail API ยังไม่เปิดในโปรเจกต์ — เปิดที่ APIs & Services > Library")
    if exc.code == 403:
        return CliError(f"Google ตอบ 403: {detail or 'ไม่มีสิทธิ์ (ตรวจ scope/Test users)'}")
    if exc.code == 404:
        return CliError("ไม่พบข้อความ/เธรดนี้ในบัญชีที่เลือก")
    if exc.code == 429:
        return CliError("ชน quota ชั่วคราว (429) — ลองใหม่ภายหลัง")
    if exc.code >= 500:
        return CliError(f"Google ผิดพลาดชั่วคราว ({exc.code}) — ลองใหม่")
    return CliError(f"Google API error {exc.code}: {detail or 'unknown'}")


def gmail_request(alias: str, path: str, params: dict[str, Any] | None = None, retries: int = 2) -> dict[str, Any]:
    client = load_client(None)
    url = f"{GMAIL_API}{path}"
    if params:
        url += "?" + urllib.parse.urlencode({k: v for k, v in params.items() if v is not None})
    last: Exception | None = None
    for attempt in range(retries + 1):
        token = access_token_for(alias, client)
        req = urllib.request.Request(url, headers={"Authorization": f"Bearer {token}", "Accept": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=45) as resp:
                return json.loads(resp.read().decode())
        except urllib.error.HTTPError as exc:
            if exc.code == 401 and attempt == 0:
                # force one refresh and retry
                tok = load_token(alias)
                if tok.get("refresh_token"):
                    tok["expiry"] = 0
                    refreshed = refresh_access_token(client, tok)
                    check_readonly_scope(refreshed)
                    save_token(alias, refreshed)
                    continue
            if exc.code == 429 and attempt < retries:
                time.sleep(1.5 * (attempt + 1))
                last = exc
                continue
            raise _api_error(exc) from None
        except urllib.error.URLError as exc:
            if attempt < retries:
                time.sleep(1.0 * (attempt + 1))
                last = exc
                continue
            raise CliError(f"เชื่อมต่อ Gmail ไม่ได้: {exc.reason}") from None
    raise CliError(f"เรียก Gmail ไม่สำเร็จหลังลองซ้ำ: {last}")


# --------------------------------------------------------------------------
# Google Drive (read-only)


def _drive_error(exc: urllib.error.HTTPError) -> CliError:
    detail = ""
    reason = ""
    try:
        payload = json.loads(exc.read().decode())
        err = payload.get("error", {})
        detail = err.get("message", "")
        errors = err.get("errors") or []
        if errors:
            reason = errors[0].get("reason", "")
    except Exception:
        pass
    if exc.code == 401:
        return CliError("Google ตอบ 401: token ใช้ไม่ได้ — login ใหม่")
    if exc.code == 403 and reason in {"accessNotConfigured", "SERVICE_DISABLED"}:
        return CliError("Drive API ยังไม่เปิดในโปรเจกต์ — เปิดที่ APIs & Services > Library")
    if exc.code == 403 and reason in {"insufficientPermissions", "insufficientFilePermissions"}:
        return CliError(
            "token ไม่มีสิทธิ์ drive.readonly — "
            "login ใหม่ด้วย: auth login --account <alias> --source drive"
        )
    if exc.code == 403:
        return CliError(f"Google ตอบ 403: {detail or 'ไม่มีสิทธิ์ (ตรวจ scope/Test users)'}")
    if exc.code == 404:
        return CliError("ไม่พบไฟล์นี้ในบัญชีที่เลือก")
    if exc.code == 429:
        return CliError("ชน quota ชั่วคราว (429) — ลองใหม่ภายหลัง")
    if exc.code >= 500:
        return CliError(f"Google ผิดพลาดชั่วคราว ({exc.code}) — ลองใหม่")
    return CliError(f"Drive API error {exc.code}: {detail or 'unknown'}")


def _drive_open(alias: str, path: str, params: dict[str, Any] | None, client: dict[str, str], retries: int, raw: bool) -> Any:
    url = f"{DRIVE_API}{path}"
    if params:
        url += "?" + urllib.parse.urlencode({k: v for k, v in params.items() if v is not None})
    last: Exception | None = None
    for attempt in range(retries + 1):
        token = access_token_for(alias, client)
        req = urllib.request.Request(
            url,
            headers={"Authorization": f"Bearer {token}", "Accept": "*/*" if raw else "application/json"},
        )
        try:
            with urllib.request.urlopen(req, timeout=60) as resp:
                return resp.read() if raw else json.loads(resp.read().decode())
        except urllib.error.HTTPError as exc:
            if exc.code == 401 and attempt == 0:
                tok = load_token(alias)
                if tok.get("refresh_token"):
                    tok["expiry"] = 0
                    refreshed = refresh_access_token(client, tok)
                    check_readonly_scope(refreshed)
                    save_token(alias, refreshed)
                    continue
            if exc.code == 429 and attempt < retries:
                time.sleep(1.5 * (attempt + 1))
                last = exc
                continue
            raise _drive_error(exc) from None
        except urllib.error.URLError as exc:
            if attempt < retries:
                time.sleep(1.0 * (attempt + 1))
                last = exc
                continue
            raise CliError(f"เชื่อมต่อ Drive ไม่ได้: {exc.reason}") from None
    raise CliError(f"เรียก Drive ไม่สำเร็จหลังลองซ้ำ: {last}")


def drive_request(alias: str, path: str, params: dict[str, Any] | None = None, retries: int = 2) -> dict[str, Any]:
    """GET a Drive JSON resource. Read-only by construction: no method but GET."""
    return _drive_open(alias, path, params, load_client(None), retries, raw=False)


def drive_download(alias: str, path: str, params: dict[str, Any] | None = None) -> bytes:
    """GET file bytes (or an export). Read-only by construction."""
    return _drive_open(alias, path, params, load_client(None), 2, raw=True)


DRIVE_FIELDS = "files(id,name,mimeType,size,owners(emailAddress),modifiedTime,parents,webViewLink),nextPageToken"


def _drive_time(value: str | None, end: bool = False) -> str:
    if not value:
        return ""
    raw = value.strip()
    if len(raw) == 10:  # YYYY-MM-DD
        return raw + ("T23:59:59" if end else "T00:00:00")
    return raw


def _drive_quote(value: str) -> str:
    return value.replace("\\", "\\\\").replace("'", "\\'")


def build_drive_query(
    name: str | None = None,
    mime: str | None = None,
    since: str | None = None,
    until: str | None = None,
) -> str:
    """Translate CLI filters into a Drive `files.list` q string.

    The API only supports `name contains`, so a glob is narrowed by its literal
    stem here and matched exactly with fnmatch after the response.
    """
    parts = ["trashed = false"]
    if name:
        stem = name.replace("*", "").replace("?", "").replace("[", "").strip()
        stem = stem.rsplit("/", 1)[-1]
        if stem:
            parts.append(f"name contains '{_drive_quote(stem)}'")
    if mime and not any(ch in mime for ch in "*?["):
        parts.append(f"mimeType = '{_drive_quote(mime)}'")
    since_bound = _drive_time(since)
    if since_bound:
        parts.append(f"modifiedTime >= '{_drive_quote(since_bound)}'")
    until_bound = _drive_time(until, end=True)
    if until_bound:
        parts.append(f"modifiedTime <= '{_drive_quote(until_bound)}'")
    return " and ".join(parts)


def drive_matches(row: dict[str, Any], name: str | None, mime: str | None) -> bool:
    if not drive.matches(str(row.get("name") or ""), name):
        return False
    if mime and any(ch in mime for ch in "*?["):
        return drive.matches(str(row.get("mime") or ""), mime)
    if mime:
        return str(row.get("mime") or "") == mime
    return True


def drive_list(
    alias: str,
    name: str | None,
    mime: str | None,
    since: str | None,
    until: str | None,
    limit: int,
    max_pages: int = 10,
) -> list[dict[str, Any]]:
    """Page through `files.list` until enough matches or the API is exhausted."""
    query = build_drive_query(name, mime, since, until)
    out: list[dict[str, Any]] = []
    page_token: str | None = None
    page = 0
    while len(out) < limit and page < max_pages:
        data = drive_request(
            alias,
            "/files",
            {
                "q": query,
                "fields": DRIVE_FIELDS,
                "pageSize": min(1000, max(100, limit)),
                "orderBy": "modifiedTime desc",
                "pageToken": page_token,
            },
        )
        for item in data.get("files") or []:
            row = drive.row_from_api(alias, item)
            if not drive_matches(row, name, mime):
                continue
            out.append(row)
            if len(out) >= limit:
                break
        page_token = data.get("nextPageToken") or None
        page += 1
        if not page_token:
            break
    return out




def _headers(payload: dict[str, Any]) -> dict[str, str]:
    out: dict[str, str] = {}
    for h in payload.get("headers", []) or []:
        name = h.get("name", "")
        if name in HEADER_WANTED and name not in out:
            out[name] = h.get("value", "")
    return out


def _gmail_attachments(payload: dict[str, Any]) -> list[dict[str, Any]]:
    """Collect attachment metadata from a Gmail MIME payload (no bodies)."""
    out: list[dict[str, Any]] = []

    def walk(part: dict[str, Any]) -> None:
        filename = part.get("filename") or ""
        body = part.get("body", {}) or {}
        if filename:
            disposition = ""
            for header in part.get("headers", []) or []:
                if header.get("name", "").lower() == "content-disposition":
                    disposition = header.get("value", "").lower()
            out.append(
                {
                    "part_id": str(part.get("partId") or filename),
                    "filename": filename,
                    "mime": part.get("mimeType", ""),
                    "size": int(body.get("size") or 0),
                    "inline": 1 if disposition.startswith("inline") else 0,
                }
            )
        for child in part.get("parts") or []:
            walk(child)

    walk(payload or {})
    return out


def _imap_attachments(msg: email.message.Message) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for index, part in enumerate(msg.walk()):
        filename = part.get_filename()
        if not filename:
            continue
        payload = part.get_payload(decode=True) or b""
        disposition = (part.get("Content-Disposition") or "").strip().lower()
        out.append(
            {
                "part_id": str(index),
                "filename": _hdr_text(filename),
                "mime": part.get_content_type(),
                "size": len(payload),
                "inline": 1 if disposition.startswith("inline") else 0,
            }
        )
    return out


def _b64(data: str) -> str:
    return base64.urlsafe_b64decode(data + "=" * (-len(data) % 4)).decode("utf-8", "replace")


def _plain_parts(payload: dict[str, Any]) -> Iterable[str]:
    mime = payload.get("mimeType", "")
    body = payload.get("body", {}) or {}
    if mime.startswith("text/plain") and body.get("data"):
        yield _b64(body["data"])
    for part in payload.get("parts") or []:
        yield from _plain_parts(part)


def _html_to_text(raw: str) -> str:
    raw = re.sub(r"(?is)<(script|style)[^>]*>.*?</\1>", " ", raw)
    raw = re.sub(r"(?i)<br\s*/?>", "\n", raw)
    raw = re.sub(r"(?i)</p\s*>", "\n\n", raw)
    raw = re.sub(r"<[^>]+>", " ", raw)
    raw = html.unescape(raw)
    raw = re.sub(r"[ \t]+", " ", raw)
    return re.sub(r"\n{3,}", "\n\n", raw).strip()


def _body_text(payload: dict[str, Any]) -> str:
    texts = [t for t in _plain_parts(payload) if t.strip()]
    if texts:
        return "\n\n".join(texts).strip()
    for part in [payload] + list(payload.get("parts") or []):
        body = part.get("body", {}) or {}
        if part.get("mimeType", "").startswith("text/html") and body.get("data"):
            return _html_to_text(_b64(body["data"]))
    return ""


def _iso(ms: str | int | None) -> str:
    if not ms:
        return ""
    try:
        return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(int(ms) / 1000))
    except (TypeError, ValueError, OverflowError):
        return ""


def _summary(alias: str, msg: dict[str, Any]) -> dict[str, Any]:
    payload = msg.get("payload", {}) or {}
    h = _headers(payload)
    return {
        "account": alias,
        "id": msg.get("id", ""),
        "threadId": msg.get("threadId", ""),
        "date": _iso(msg.get("internalDate")),
        "from": h.get("From", ""),
        "to": h.get("To", ""),
        "subject": h.get("Subject", ""),
        "snippet": msg.get("snippet", ""),
    }


def gmail_search(alias: str, query: str, max_results: int) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    page_token: str | None = None
    while len(rows) < max_results:
        page = gmail_request(alias, "/messages", {"q": query, "maxResults": min(100, max_results - len(rows)), "pageToken": page_token})
        ids = page.get("messages") or []
        for item in ids:
            if len(rows) >= max_results:
                break
            full = gmail_request(
                alias,
                f"/messages/{item['id']}",
                {"format": "metadata", "metadataHeaders": list(HEADER_WANTED)},
            )
            rows.append(_summary(alias, full))
        page_token = page.get("nextPageToken")
        if not page_token or not ids:
            break
    return rows


def gmail_get(alias: str, message_id: str) -> dict[str, Any]:
    safe_id = urllib.parse.quote(str(message_id), safe="")
    msg = gmail_request(alias, f"/messages/{safe_id}", {"format": "full"})
    out = _summary(alias, msg)
    payload = msg.get("payload", {}) or {}
    out["headers"] = _headers(payload)
    out["body"] = _body_text(payload)
    out["attachments"] = _gmail_attachments(payload)
    return out


def gmail_thread(alias: str, thread_id: str) -> dict[str, Any]:
    thread = gmail_request(alias, f"/threads/{thread_id}", {"format": "full"})
    msgs = sorted(thread.get("messages") or [], key=lambda m: int(m.get("internalDate", 0)))
    out_msgs = []
    for m in msgs:
        item = _summary(alias, m)
        item["body"] = _body_text(m.get("payload", {}) or {})
        out_msgs.append(item)
    return {"account": alias, "id": thread.get("id", thread_id), "messages": out_msgs}


# --------------------------------------------------------------------------
# auth commands


# --------------------------------------------------------------------------
# IMAP backend (app password; read-only: EXAMINE + UID SEARCH/FETCH only)


def _imap_password(entry: dict[str, Any]) -> str:
    path = Path(str(entry.get("passwordFile", ""))).expanduser()
    if not path.exists():
        raise CliError(f"ไม่พบไฟล์ app password: {path} — ขอรหัสใหม่หรือ auth app-password ใหม่")
    _require_private(path, "ไฟล์ app password")
    value = path.read_text(encoding="utf-8").strip()
    if not value:
        raise CliError(f"ไฟล์ app password ว่าง: {path}")
    # Google shows app passwords with spaces; they are cosmetic.
    compact = re.sub(r"\s+", "", value)
    if len(compact) == 16 and compact.isalnum():
        return compact
    return value


def _imap_connect(entry: dict[str, Any]) -> imaplib.IMAP4_SSL:
    addr = str(entry.get("email", "")).strip()
    if not addr:
        raise CliError("บัญชีนี้ไม่มีอีเมลในทะเบียน — รัน auth app-password ใหม่")
    try:
        conn = imaplib.IMAP4_SSL(IMAP_HOST, IMAP_PORT, timeout=30)  # type: ignore[call-arg]
    except TypeError:
        conn = imaplib.IMAP4_SSL(IMAP_HOST, IMAP_PORT)
    try:
        conn.login(addr, _imap_password(entry))
    except imaplib.IMAP4.error as exc:
        raise CliError(
            f"ล็อกอิน IMAP ไม่สำเร็จสำหรับ {addr}: {exc}. "
            "ตรวจว่าใช้ App password (16 ตัว) ไม่ใช่รหัสผ่านปกติ และเปิด IMAP ใน Gmail Settings"
        ) from None
    return conn


def _imap_mailboxes(conn: imaplib.IMAP4_SSL) -> dict[str, str]:
    boxes: dict[str, str] = {}
    try:
        _typ, data = conn.list()
    except imaplib.IMAP4.error:
        data = []
    for raw in data or []:
        line = raw.decode("utf-8", "replace") if isinstance(raw, bytes) else str(raw)
        match = re.search(r'"((?:[^"\\]|\\.)*)"\s*$', line)
        if not match:
            continue
        name = match.group(1).replace('\\"', '"')
        if "\\All" in line:
            boxes["all"] = name
        elif "\\Junk" in line:
            boxes["spam"] = name
        elif "\\Trash" in line:
            boxes["trash"] = name
    boxes.setdefault("all", "[Gmail]/All Mail")
    return boxes


def _imap_select(conn: imaplib.IMAP4_SSL, mailbox: str) -> int:
    typ, data = conn.select(f'"{mailbox}"', readonly=True)
    if typ != "OK":
        raise CliError(f"เปิดโฟลเดอร์ {mailbox} แบบอ่านอย่างเดียวไม่ได้: {data!r}")
    try:
        return int(data[0] or 0)
    except (TypeError, ValueError, IndexError):
        return 0


def _imap_quote(value: str) -> str:
    return '"' + value.replace("\\", "\\\\").replace('"', '\\"') + '"'


def _imap_search(conn: imaplib.IMAP4_SSL, query: str) -> list[bytes]:
    if re.search(r"in:(anywhere|spam|trash)", query, re.I):
        raise CliError("ตัวกรอง in:anywhere/in:spam/in:trash ยังไม่รองรับกับ IMAP — ค้นใน All Mail แทน")
    if query.isascii():
        typ, data = conn.uid("SEARCH", "X-GM-RAW", _imap_quote(query))
    else:
        # X-GM-RAW only accepts non-ASCII (e.g. Thai) terms as an IMAP
        # literal: imaplib puts conn.literal after the command line and
        # waits for the server's continuation response.
        conn.literal = query.encode("utf-8")
        try:
            typ, data = conn.uid("SEARCH", "CHARSET", "UTF-8", "X-GM-RAW")
        finally:
            conn.literal = None
    if typ != "OK":
        raise CliError(f"ค้นหา IMAP ไม่สำเร็จ: {data!r}")
    return [u for u in (data[0] or b"").split() if u]


def _imap_literal(data: Any) -> list[bytes]:
    out: list[bytes] = []
    for item in data or []:
        if isinstance(item, tuple) and len(item) >= 2 and isinstance(item[1], (bytes, bytearray)):
            out.append(bytes(item[1]))
    return out


def _imap_scalars(data: Any) -> bytes:
    parts: list[bytes] = []
    for x in data or []:
        if isinstance(x, (bytes, bytearray)):
            parts.append(bytes(x))
        elif isinstance(x, tuple) and x and isinstance(x[0], (bytes, bytearray)):
            # FETCH puts the response line (INTERNALDATE, X-GM-MSGID, ...)
            # in front of its literal, as tuple[0].
            parts.append(bytes(x[0]))
    return b" ".join(parts)


_HEADER_LINE = re.compile(rb"(?im)^(from|to|subject|date|message-id):")


def _split_literals(literals: list[bytes]) -> tuple[bytes, bytes]:
    """Return (header_block, body_block) from FETCH literals in any order."""
    header, body = b"", b""
    for chunk in literals:
        if not header and _HEADER_LINE.search(chunk[:2000]):
            header = chunk
        elif not body:
            body = chunk
    return header, body


def _hdr_text(raw: str | bytes) -> str:
    text = raw.decode("utf-8", "replace") if isinstance(raw, (bytes, bytearray)) else str(raw)
    try:
        return str(email.header.make_header(email.header.decode_header(text)))
    except Exception:
        return text


def _msg_headers(msg: email.message.Message) -> dict[str, str]:
    out: dict[str, str] = {}
    for name in HEADER_WANTED:
        if msg.get(name):
            out[name] = _hdr_text(msg.get(name))
    return out


def _msg_text(msg: email.message.Message) -> str:
    plain: list[str] = []
    htmls: list[str] = []
    for part in msg.walk():
        ctype = part.get_content_type()
        if part.get_content_maintype() == "multipart" or part.get_filename():
            continue
        try:
            payload = part.get_payload(decode=True) or b""
        except Exception:
            continue
        charset = part.get_content_charset() or "utf-8"
        try:
            text = payload.decode(charset, "replace")
        except LookupError:
            text = payload.decode("utf-8", "replace")
        if ctype == "text/plain":
            plain.append(text)
        elif ctype == "text/html":
            htmls.append(text)
    if plain:
        return "\n\n".join(t.strip() for t in plain if t.strip()).strip()
    if htmls:
        return _html_to_text("\n".join(htmls)).strip()
    return ""


def _internaldate_iso(raw: str) -> str:
    try:
        from datetime import datetime, timezone

        return datetime.strptime(raw, "%d-%b-%Y %H:%M:%S %z").astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    except Exception:
        return ""


def _snippet_from(raw: bytes) -> str:
    text = raw.decode("utf-8", "replace")
    text = re.sub(r"(?is)<(script|style)[^>]*>.*?</\1>", " ", text)
    text = re.sub(r"<[^>]+>", " ", text)
    text = html.unescape(text)
    return re.sub(r"\s+", " ", text).strip()[:240]


def imap_search(alias: str, query: str, max_results: int) -> list[dict[str, Any]]:
    entry = load_registry()[alias]
    conn = _imap_connect(entry)
    try:
        boxes = _imap_mailboxes(conn)
        _imap_select(conn, boxes["all"])
        uids = _imap_search(conn, query)
        uids = uids[-max_results:]
        rows: list[dict[str, Any]] = []
        for uid in reversed(uids):
            typ, data = conn.uid(
                "FETCH",
                uid,
                "(INTERNALDATE X-GM-MSGID X-GM-THRID "
                "BODY.PEEK[HEADER.FIELDS (FROM TO SUBJECT DATE MESSAGE-ID)] BODY.PEEK[TEXT]<0.2048>)",
            )
            if typ != "OK":
                continue
            scalars = _imap_scalars(data).decode("utf-8", "replace")
            literals = _imap_literal(data)
            hdr_raw, body_raw = _split_literals(literals)
            headers = {}
            if hdr_raw:
                try:
                    headers = _msg_headers(email.message_from_bytes(hdr_raw))
                except Exception:
                    headers = {}
            msgid = re.search(r"X-GM-MSGID (\d+)", scalars)
            thrid = re.search(r"X-GM-THRID (\d+)", scalars)
            idate = re.search(r'INTERNALDATE "([^"]+)"', scalars)
            rows.append(
                {
                    "account": alias,
                    "id": msgid.group(1) if msgid else uid.decode(),
                    "threadId": thrid.group(1) if thrid else "",
                    "date": _internaldate_iso(idate.group(1)) if idate else "",
                    "from": headers.get("From", ""),
                    "to": headers.get("To", ""),
                    "subject": headers.get("Subject", ""),
                    "snippet": _snippet_from(body_raw) if body_raw else "",
                }
            )
        return rows
    finally:
        try:
            conn.logout()
        except Exception:
            pass


def imap_get(alias: str, msgid: str) -> dict[str, Any]:
    entry = load_registry()[alias]
    conn = _imap_connect(entry)
    try:
        boxes = _imap_mailboxes(conn)
        for key in ("all", "spam", "trash"):
            mailbox = boxes.get(key)
            if not mailbox:
                continue
            _imap_select(conn, mailbox)
            typ, data = conn.uid("SEARCH", "X-GM-MSGID", str(int(msgid)))
            if typ != "OK" or not (data and data[0]):
                continue
            uid = (data[0] or b"").split()[0]
            typ, data = conn.uid("FETCH", uid, "(BODY.PEEK[])")
            literals = _imap_literal(data)
            if typ != "OK" or not literals:
                continue
            msg = email.message_from_bytes(literals[0])
            out = {
                "account": alias,
                "id": msgid,
                "threadId": str(int(msg.get("X-GM-THRID", "0") or 0)) if msg.get("X-GM-THRID") else "",
                "date": _internaldate_iso("") or _hdr_text(msg.get("Date", "")),
                "from": _msg_headers(msg).get("From", ""),
                "to": _msg_headers(msg).get("To", ""),
                "subject": _msg_headers(msg).get("Subject", ""),
                "mailbox": mailbox,
                "headers": _msg_headers(msg),
                "body": _msg_text(msg),
                "attachments": _imap_attachments(msg),
            }
            return out
        raise CliError("ไม่พบข้อความนี้ในบัญชีที่เลือก")
    finally:
        try:
            conn.logout()
        except Exception:
            pass


def imap_thread(alias: str, thread_id: str) -> dict[str, Any]:
    entry = load_registry()[alias]
    conn = _imap_connect(entry)
    try:
        boxes = _imap_mailboxes(conn)
        _imap_select(conn, boxes["all"])
        typ, data = conn.uid("SEARCH", "X-GM-THRID", str(int(thread_id)))
        uids = [u for u in (data[0] or b"").split()] if typ == "OK" else []
        messages = []
        for uid in uids:
            typ, data = conn.uid("FETCH", uid, "(BODY.PEEK[])")
            literals = _imap_literal(data)
            if typ != "OK" or not literals:
                continue
            msg = email.message_from_bytes(literals[0])
            headers = _msg_headers(msg)
            messages.append(
                {
                    "account": alias,
                    "id": str(msg.get("X-GM-MSGID", "")),
                    "threadId": str(thread_id),
                    "date": _hdr_text(msg.get("Date", "")),
                    "from": headers.get("From", ""),
                    "to": headers.get("To", ""),
                    "subject": headers.get("Subject", ""),
                    "body": _msg_text(msg),
                }
            )
        if not messages:
            raise CliError("ไม่พบเธรดนี้ในบัญชีที่เลือก")
        messages.sort(key=lambda m: m.get("date", ""))
        return {"account": alias, "id": thread_id, "messages": messages}
    finally:
        try:
            conn.logout()
        except Exception:
            pass


# --------------------------------------------------------------------------
# backend dispatch: add a provider name + three functions to support a new
# email source (the registry, --account all and the CLI stay unchanged).

EMAIL_BACKENDS = {
    PROVIDER_OAUTH: {"search": gmail_search, "get": gmail_get, "thread": gmail_thread},
    PROVIDER_IMAP: {"search": imap_search, "get": imap_get, "thread": imap_thread},
}


def _require_configured(alias: str) -> None:
    """A read command on an unknown alias must say so, not blame the client file."""
    if alias not in configured_aliases():
        raise CliError(f"ยังไม่ได้ตั้งค่าบัญชี '{alias}' — รัน auth login --account {alias} ก่อน")


def email_backend(alias: str) -> dict[str, Any]:
    provider = account_provider(alias)
    if provider not in EMAIL_BACKENDS:
        raise CliError(f"ยังไม่มี backend สำหรับ provider '{provider}'")
    return EMAIL_BACKENDS[provider]


# --------------------------------------------------------------------------
# auth commands


def _identity(alias: str) -> str:
    try:
        prof = gmail_request(alias, "/profile")
        return prof.get("emailAddress", "")
    except CliError:
        return ""


def _safe_identity(alias: str) -> str:
    try:
        return _identity(alias)
    except Exception:
        return ""


def cmd_auth_login(args: argparse.Namespace) -> int:
    alias = _check_alias(args.account)
    if alias == "all":
        raise CliError("--account all ใช้กับการอ่านเท่านั้น; login ต้องระบุ alias")
    source = getattr(args, "source", "gmail") or "gmail"
    scopes = SOURCE_SCOPES[source]
    client = load_client(args.client_secret)
    verifier, challenge = _pkce()
    state = secrets.token_urlsafe(24)

    if args.no_wait:
        redirect_uri = f"http://127.0.0.1:{args.port}/"
        url = build_auth_url(client, redirect_uri, state, challenge, scopes)
        _atomic_write(
            PENDING_DIR / f"{alias}.json",
            json.dumps(
                {
                    "state": state,
                    "verifier": verifier,
                    "redirect_uri": redirect_uri,
                    "scopes": scopes,
                    "source": source,
                    "created": time.time(),
                }
            )
            + "\n",
            0o600,
        )
        print(
            "เปิด URL นี้บนมือถือหรือเบราว์เซอร์ใดก็ได้ (ไม่ต้องใช้เครื่องนี้):\n\n"
            f"{url}\n"
        )
        print(
            "หลังกดอนุญาต หน้าเว็บจะเด้งไป 127.0.0.1 ซึ่งเปิดไม่ได้บนมือถือ — "
            "คัดลอก URL ทั้งหมดจาก address bar กลับมา แล้วรัน:\n"
            f"  google-multi auth complete --account {alias} --url '<URL จาก address bar>'"
        )
        return 0

    with socket.socket() as probe:
        probe.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        probe.bind(("127.0.0.1", args.port))
        # Read the port while the socket is open: a closed socket raises EBADF.
        port = probe.getsockname()[1]
    redirect_uri = f"http://127.0.0.1:{port}/"
    url = build_auth_url(client, redirect_uri, state, challenge, scopes)
    result: dict[str, str] = {}

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_: Any) -> None:  # silence
            return

        def do_GET(self) -> None:  # noqa: N802
            qs = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
            if qs.get("state", [""])[0] != state:
                self.send_response(400)
                self.end_headers()
                self.wfile.write(b"state mismatch")
                return
            result["code"] = qs.get("code", [""])[0]
            result["error"] = qs.get("error", [""])[0]
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.end_headers()
            self.wfile.write("<h2>เชื่อมต่อบัญชีแล้ว — ปิดหน้านี้ได้</h2>".encode())

    server = HTTPServer(("127.0.0.1", port), Handler)
    server.timeout = args.timeout
    print(f"เปิด URL นี้เพื่ออนุญาต (รอสูงสุด {args.timeout} วินาที):\n\n{url}\n")
    if args.open:
        webbrowser.open(url)
    deadline = time.time() + args.timeout
    while not result and time.time() < deadline:
        server.handle_request()
    if not result:
        raise CliError("หมดเวลารอการอนุญาต — ลองใหม่ (หรือใช้ --no-wait)")
    if result.get("error"):
        raise CliError(f"Google คืน error: {result['error']}")
    if not result.get("code"):
        raise CliError("ไม่ได้รับ authorization code")

    tok = exchange_code(client, result["code"], redirect_uri, verifier)
    granted = check_readonly_scope(tok)
    tok["expiry"] = time.time() + int(tok.get("expires_in", 3600))
    tok["alias"] = alias
    tok["email"] = ""
    tok["scope"] = " ".join(granted)
    save_token(alias, tok)
    email = _safe_identity(alias)
    tok["email"] = email
    save_token(alias, tok)
    register_account(alias, PROVIDER_OAUTH, email, scopes=granted, sources=token_sources(tok), auth="oauth-desktop")
    if args.expect_email and email and email.lower() != args.expect_email.lower():
        print(f"คำเตือน: alias '{alias}' ผูกกับ {email} ไม่ตรงกับ --expect-email", file=sys.stderr)
    print(f"เชื่อมต่อแล้ว: {alias} ({email or 'ไม่ทราบอีเมล'}) — token ที่ {token_path(alias)}")
    print(f"แหล่งข้อมูลที่ใช้ได้: {', '.join(token_sources(tok))}")
    print("เพิ่มบัญชีถัดไปได้ทันที: google-multi auth login --account <alias> (ใช้ OAuth client ตัวเดิม)")
    return 0


def cmd_auth_complete(args: argparse.Namespace) -> int:
    alias = _check_alias(args.account)
    pending_path = PENDING_DIR / f"{alias}.json"
    pending = _read_json(pending_path)
    parsed = urllib.parse.urlparse(args.url)
    qs = urllib.parse.parse_qs(parsed.query)
    if qs.get("state", [""])[0] != pending.get("state"):
        raise CliError("state ไม่ตรงกับที่เริ่มไว้ — เริ่ม auth login ใหม่")
    if qs.get("error"):
        raise CliError(f"Google คืน error: {qs['error'][0]}")
    code = qs.get("code", [""])[0]
    if not code:
        raise CliError("URL ไม่มี authorization code")
    client = load_client(args.client_secret)
    tok = exchange_code(client, code, pending["redirect_uri"], pending["verifier"])
    granted = check_readonly_scope(tok)
    tok["expiry"] = time.time() + int(tok.get("expires_in", 3600))
    tok["alias"] = alias
    tok["scope"] = " ".join(granted)
    save_token(alias, tok)
    email = _safe_identity(alias)
    tok["email"] = email
    save_token(alias, tok)
    register_account(alias, PROVIDER_OAUTH, email, scopes=granted, sources=token_sources(tok), auth="oauth-desktop")
    try:
        pending_path.unlink()
    except OSError:
        pass
    print(f"เชื่อมต่อแล้ว: {alias} ({email or 'ไม่ทราบอีเมล'}) — token ที่ {token_path(alias)}")
    print(f"แหล่งข้อมูลที่ใช้ได้: {', '.join(token_sources(tok))}")
    print("เพิ่มบัญชีถัดไปได้ทันที: google-multi auth login --account <alias> (ใช้ OAuth client ตัวเดิม)")
    return 0


def cmd_auth_app_password(args: argparse.Namespace) -> int:
    """Register an IMAP account using a Gmail app password kept outside the repo."""
    alias = _check_alias(args.account)
    if alias == "all":
        raise CliError("--account all ใช้กับการอ่านเท่านั้น; ลงทะเบียนต้องระบุ alias")
    if not args.email:
        raise CliError("ต้องระบุ --email ของบัญชีนี้")
    path = Path(args.password_file).expanduser()
    if not path.exists():
        raise CliError(f"ไม่พบไฟล์รหัสผ่าน: {path}")
    entry = {
        "provider": PROVIDER_IMAP,
        "transport": "imap",
        "email": args.email.strip(),
        "passwordFile": str(path),
        "created": time.time(),
        "addedAt": time.time(),
        "updatedAt": time.time(),
    }
    token = _imap_connect(entry)
    try:
        boxes = _imap_mailboxes(token)
        count = _imap_select(token, boxes["all"])
    finally:
        try:
            token.logout()
        except Exception:
            pass
    def put(registry: dict[str, dict[str, Any]]) -> tuple[None, bool]:
        registry[alias] = entry
        return None, True

    _mutate_registry(put)
    print(f"เชื่อมต่อ IMAP แล้ว: {alias} ({entry['email']}) — All Mail {count} ข้อความ, อ่านอย่างเดียว")
    print(f"ทะเบียน: {ACCOUNTS_FILE} (เก็บแค่ path ของรหัสผ่าน ไม่คัดลอกตัวรหัส)")
    return 0


def _check_credential(alias: str, save: bool = True) -> tuple[bool, str]:
    """Make a real read-only call to prove the stored credential still works.

    `save=False` keeps the probe side-effect free: a refreshed access token is
    used in memory but never written back (used by `doctor --check`).
    """
    provider = account_provider(alias)
    try:
        if provider == PROVIDER_IMAP:
            entry = load_registry()[alias]
            conn = _imap_connect(entry)
            try:
                boxes = _imap_mailboxes(conn)
                _imap_select(conn, boxes["all"])
            finally:
                try:
                    conn.logout()
                except Exception:
                    pass
            return True, "อ่าน All Mail ได้"
        access_token_for(alias, save=save)
        return True, "token ใช้งานได้"
    except CliError as exc:
        return False, str(exc)


def cmd_auth_status(args: argparse.Namespace) -> int:
    aliases = configured_aliases() if args.account == "all" else resolve_accounts(args.account)
    rows = []
    for alias in aliases:
        provider = account_provider(alias)
        entry = load_registry().get(alias, {})
        if provider == PROVIDER_IMAP:
            pw = Path(str(entry.get("passwordFile", ""))).expanduser()
            rows.append(
                {
                    "account": alias,
                    "email": entry.get("email", ""),
                    "provider": provider,
                    "status": (
                        "insecure" if pw.exists() and not _mode_ok(pw) else ("ready" if pw.exists() else "missing-password")
                    ),
                    "credential": str(pw),
                    "mode": oct(stat.S_IMODE(pw.stat().st_mode)) if pw.exists() else "",
                    "private": _mode_ok(pw) if pw.exists() else False,
                    "expires": "never (app password)",
                }
            )
        else:
            path = token_path(alias)
            if not path.exists():
                rows.append(
                    {
                        "account": alias,
                        "email": entry.get("email", ""),
                        "provider": provider,
                        "status": "missing",
                        "credential": str(path),
                    }
                )
                continue
            try:
                tok = load_token(alias)
            except CliError as exc:
                # Status must still render when a token file is unsafe to read.
                rows.append(
                    {
                        "account": alias,
                        "email": entry.get("email", ""),
                        "provider": provider,
                        "status": "insecure",
                        "credential": str(path),
                        "mode": oct(stat.S_IMODE(path.stat().st_mode)),
                        "private": False,
                        "detail": str(exc),
                    }
                )
                continue
            expiry = float(tok.get("expiry") or 0)
            rows.append(
                {
                    "account": alias,
                    "email": tok.get("email", "") or entry.get("email", ""),
                    "provider": provider,
                    "status": "ready",
                    "scope": tok.get("scope", ""),
                    "credential": str(path),
                    "mode": oct(stat.S_IMODE(path.stat().st_mode)),
                    "private": _mode_ok(path),
                    "expires": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(expiry)) if expiry else "",
                }
            )
        if getattr(args, "check", False) and rows[-1]["status"] == "ready":
            ok, detail = _check_credential(alias)
            rows[-1]["status"] = "ok" if ok else "reauth"
            rows[-1]["detail"] = detail
    if args.json:
        print(json.dumps(rows, indent=2, ensure_ascii=False))
        return 0
    if not rows:
        print("ยังไม่มีบัญชี — รัน auth login --account <alias>")
        return 0
    print(f"{'account':<16} {'email':<30} {'provider':<12} {'status':<10} credential")
    for r in rows:
        print(f"{r['account']:<16} {r['email'] or '-':<30} {r['provider']:<12} {r['status']:<10} {r['credential']}")
        if r.get("detail") and r["status"] != "ok":
            print(f"    {r['detail']}")
    return 0


def cmd_accounts_list(args: argparse.Namespace) -> int:
    """List every alias and its credential, regardless of provider."""
    return cmd_auth_status(argparse.Namespace(account="all", json=args.json, check=args.check))


def cmd_doctor(args: argparse.Namespace) -> int:
    """One read-only health report: credentials, client, DBs, permissions, disk."""
    from . import doctor

    account = _check_alias(args.account)
    report = doctor.run_checks(account=account, check=args.check)
    if args.json:
        print(json.dumps(report, indent=2, ensure_ascii=False))
    else:
        print(doctor.render_text(report))
    return 0 if report["healthy"] else 1


def cmd_mcp(args: argparse.Namespace) -> int:
    """Run the read-only MCP server over stdio."""
    from . import mcp_server

    mcp_server.run()
    return 0


def cmd_auth_logout(args: argparse.Namespace) -> int:
    alias = _check_alias(args.account)
    if alias == "all":
        raise CliError("logout ต้องระบุ alias เดียว")
    provider = account_provider(alias)

    def drop(registry: dict[str, dict[str, Any]]) -> tuple[bool, bool]:
        removed = registry.pop(alias, None) is not None
        return removed, removed

    _mutate_registry(drop)
    if provider == PROVIDER_IMAP:
        print(f"ถอดบัญชี IMAP '{alias}' ออกจากทะเบียนแล้ว (ไฟล์รหัสผ่านยังอยู่ — ลบเองได้ถ้าต้องการ)")
        return 0
    path = token_path(alias)
    if not path.exists():
        print(f"ไม่มี token ของ '{alias}'")
        return 0
    path.unlink()
    print(f"ลบ token ของ '{alias}' แล้ว (ไม่ได้เพิกถอนที่ Google — ทำได้ที่ My Account > Security)")
    return 0


# --------------------------------------------------------------------------
# gmail commands


def cmd_gmail_search(args: argparse.Namespace) -> int:
    aliases = resolve_accounts(args.account)
    # --max is user input; cap it so one call cannot ask Gmail for everything.
    limit = max(1, min(int(args.max), 500))
    if getattr(args, "local", False):
        accounts = None if args.account == "all" else aliases
        conn = mailindex.connect(args.db, create=False)
        try:
            rows = mailindex.search(conn, accounts, args.query, limit)
        finally:
            conn.close()
        ignored = mailindex.unsupported_operators(args.query)
        if ignored:
            print(
                "คำเตือน: index ในเครื่องไม่รองรับ operator: "
                + ", ".join(ignored)
                + " (ใช้การค้นแบบ remote ถ้าต้องการ)",
                file=sys.stderr,
            )
    else:
        rows: list[dict[str, Any]] = []
        for alias in aliases:
            _require_configured(alias)
            backend = email_backend(alias)
            rows.extend(backend["search"](alias, args.query, limit))
        rows.sort(key=lambda r: r.get("date", ""), reverse=True)
        rows = rows[:limit]
    if args.json:
        print(json.dumps(rows, indent=2, ensure_ascii=False))
        return 0
    if not rows:
        print(f"ไม่พบข้อความสำหรับ: {args.query}")
        return 0
    for r in rows:
        print(f"[{r['account']}] {r['date'][:10]}  {r['subject'] or '(no subject)'}")
        print(f"    from: {r['from']}")
        print(f"    id: {r['id']}")
    return 0


def _find_in_all(account: str, fn) -> Any:
    aliases = resolve_accounts(account)
    last_error: CliError | None = None
    for alias in aliases:
        _require_configured(alias)
        try:
            return fn(alias)
        except CliError as exc:
            if "ไม่พบข้อความ" in str(exc):
                last_error = exc
                continue
            raise
    raise last_error or CliError("ไม่พบ")


def cmd_gmail_get(args: argparse.Namespace) -> int:
    def fetch(alias: str) -> dict[str, Any]:
        return email_backend(alias)["get"](alias, args.id)

    data = _find_in_all(args.account, fetch)
    if args.json:
        print(json.dumps(data, indent=2, ensure_ascii=False))
        return 0
    print(f"[{data['account']}] {data['date']}")
    print(f"From: {data['from']}\nTo: {data['to']}\nSubject: {data['subject']}\n")
    print(data["body"])
    return 0


def cmd_gmail_thread(args: argparse.Namespace) -> int:
    def fetch(alias: str) -> dict[str, Any]:
        return email_backend(alias)["thread"](alias, args.id)

    data = _find_in_all(args.account, fetch)
    if args.json:
        print(json.dumps(data, indent=2, ensure_ascii=False))
        return 0
    for m in data["messages"]:
        print(f"--- [{data['account']}] {m['date']}  {m['from']}")
        print(f"Subject: {m['subject']}\n")
        print(m["body"])
        print()
    return 0


# --------------------------------------------------------------------------
# Google Drive commands


def _human_size(value: Any) -> str:
    try:
        size = int(value or 0)
    except (TypeError, ValueError):
        return "?"
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if size < 1024 or unit == "TB":
            return f"{size:.0f} {unit}" if unit == "B" else f"{size:.1f} {unit}"
        size /= 1024
    return f"{size:.1f} TB"


def cmd_drive_search(args: argparse.Namespace) -> int:
    aliases = resolve_accounts(args.account)
    limit = max(1, min(int(args.max), 500))
    if args.local:
        conn = drive.connect(args.db, create=False)
        try:
            rows = drive.search(
                conn,
                None if args.account == "all" else aliases,
                args.name,
                args.mime,
                args.since,
                args.until,
                limit,
            )
        finally:
            conn.close()
    else:
        rows: list[dict[str, Any]] = []
        for alias in aliases:
            _require_configured(alias)
            require_source(alias, "drive")
            rows.extend(drive_list(alias, args.name, args.mime, args.since, args.until, limit))
        rows.sort(key=lambda r: r.get("modified", ""), reverse=True)
        rows = rows[:limit]
    if args.json:
        print(json.dumps(rows, indent=2, ensure_ascii=False))
        return 0
    if not rows:
        print("ไม่พบไฟล์ตามเงื่อนไข")
        return 0
    for r in rows:
        print(f"[{r['account']}] {r.get('modified', '')[:10]}  {r.get('name') or '(no name)'}")
        print(f"    mime: {r.get('mime', '')}  size: {_human_size(r.get('size'))}")
        print(f"    id: {r.get('id', '')}")
    return 0


def cmd_drive_index(args: argparse.Namespace) -> int:
    aliases = resolve_accounts(args.account)
    limit = max(1, min(int(args.max), 5000))
    conn = drive.connect(args.db)
    written = 0
    try:
        for alias in aliases:
            _require_configured(alias)
            require_source(alias, "drive")
            rows = drive_list(alias, args.name, args.mime, args.since, args.until, limit, max_pages=50)
            written += drive.upsert(conn, alias, rows)
            print(f"[{alias}] เพิ่ม/อัปเดต {len(rows)} ไฟล์")
    finally:
        conn.close()
    print(f"index แล้ว {written} แถว — {args.db or drive.default_db()}")
    return 0


def cmd_drive_get(args: argparse.Namespace) -> int:
    alias = _check_alias(args.account)
    if alias == "all":
        raise CliError("drive get ต้องระบุ alias เดียว (ไฟล์ id ไม่ซ้ำข้ามบัญชี)")
    _require_configured(alias)
    require_source(alias, "drive")
    dest = Path(args.export_to).expanduser()
    if dest.exists() and not args.force:
        raise CliError(f"ไฟล์ปลายทางมีอยู่แล้ว: {dest} (ใช้ --force เพื่อเขียนทับ)")
    meta = drive_request(alias, f"/files/{urllib.parse.quote(args.id)}", {"fields": "id,name,mimeType,size"})
    mime = str(meta.get("mimeType") or "")
    if mime.startswith("application/vnd.google-apps."):
        export_mime = args.export_mime or (
            "text/csv" if "spreadsheet" in mime else "text/plain" if "document" in mime else "application/pdf"
        )
        payload = drive_download(alias, f"/files/{urllib.parse.quote(args.id)}/export", {"mimeType": export_mime})
    else:
        payload = drive_download(alias, f"/files/{urllib.parse.quote(args.id)}", {"alt": "media"})
    dest.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(dest, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "wb") as handle:
        handle.write(payload)
    print(f"บันทึกแล้ว: {dest} ({len(payload)} ไบต์) จาก {alias} — {meta.get('name', args.id)}")
    return 0


# --------------------------------------------------------------------------
# local mail index


def cmd_index_sync(args: argparse.Namespace) -> int:
    aliases = resolve_accounts(args.account)
    conn = mailindex.connect(args.db)
    try:
        total = {"fetched": 0, "added": 0, "updated": 0}
        for alias in aliases:
            stats = mailindex.sync_account(conn, alias, args.query, args.limit, args.full)
            for key in total:
                total[key] += stats[key]
            print(
                f"  {alias} [{stats['provider']}]: ดึง {stats['fetched']} ข้อความ "
                f"(ใหม่ {stats['added']}, อัปเดต {stats['updated']})"
            )
    finally:
        conn.close()
    print(f"รวม: {total['fetched']} ข้อความ (ใหม่ {total['added']}, อัปเดต {total['updated']}) — DB: {args.db or mailindex.default_db()}")
    return 0


def cmd_index_status(args: argparse.Namespace) -> int:
    accounts = None if args.account == "all" else [_check_alias(args.account)]
    conn = mailindex.connect(args.db, create=False)
    try:
        data = mailindex.stats(conn, accounts)
    finally:
        conn.close()
    if args.json:
        print(json.dumps(data, indent=2, ensure_ascii=False))
        return 0
    if not data["messages"]:
        print("ยังไม่มีข้อความใน index — ใช้ index sync ก่อน")
        return 0
    print(f"ข้อความ {data['messages']} รายการ, ไฟล์แนบ {data['attachments']} รายการ — DB: {args.db or mailindex.default_db()}")
    for row in data["accounts"]:
        print(f"  {row['account']:<16} {row['n']:>7}  {row['first'] or '-'} .. {row['last'] or '-'}")
    return 0


def cmd_index_attachments(args: argparse.Namespace) -> int:
    accounts = None if args.account == "all" else [_check_alias(args.account)]
    conn = mailindex.connect(args.db, create=False)
    try:
        rows = mailindex.search_attachments(conn, accounts, name=args.name, mime=args.mime, limit=args.limit)
    finally:
        conn.close()
    if args.json:
        print(json.dumps(rows, indent=2, ensure_ascii=False))
        return 0
    if not rows:
        print("ไม่พบไฟล์แนบตามเงื่อนไข")
        return 0
    for row in rows:
        size = f"{row['size'] / 1024:.0f} KB" if row["size"] else "-"
        print(f"[{row['account']}] {row['filename']}  ({row['mime'] or '?'}, {size})  id={row['message_id']}")
    return 0


def cmd_index_rebuild(args: argparse.Namespace) -> int:
    """Rebuild the full-text index from the cached messages (no remote call)."""
    conn = mailindex.connect(args.db)
    try:
        count = mailindex.rebuild_fts(conn)
    finally:
        conn.close()
    print(f"rebuild full-text index จาก {count} ข้อความ — DB: {args.db or mailindex.default_db()}")
    return 0


def cmd_index_forget(args: argparse.Namespace) -> int:
    alias = _check_alias(args.account)
    if alias == "all":
        raise CliError("index forget ต้องระบุ alias เดียว")
    conn = mailindex.connect(args.db, create=False, readonly=False)
    try:
        removed = mailindex.forget(conn, alias, vacuum=getattr(args, "vacuum", False))
    finally:
        conn.close()
    print(f"ลบ index ของ '{alias}' แล้ว {removed} ข้อความ (เมลจริงไม่ถูกแตะ)")
    return 0


# --------------------------------------------------------------------------
# photos placeholder


def _photo_accounts(account: str) -> list[str] | None:
    """None means every account present in the local index."""
    if account == "all":
        return None
    return [_check_alias(account)]


def cmd_photos_index(args: argparse.Namespace) -> int:
    alias = _check_alias(args.account)
    if alias == "all":
        raise CliError("index ต้องระบุ alias เดียว (แท็กว่า export นี้เป็นของบัญชีไหน)")
    conn = photos.connect(args.db)
    try:
        total = {"media": 0, "added": 0, "updated": 0, "moved": 0, "skipped": 0, "with_exif": 0}
        if args.prune_missing:
            total["missing"] = 0
        for source in args.source:
            stats = photos.index_source(conn, alias, source, prune_missing=args.prune_missing)
            for key in total:
                total[key] += stats.get(key, 0)
            print(
                f"  {source}: {stats['media']} ไฟล์ (ใหม่ {stats['added']}, อัปเดต {stats['updated']}, "
                f"ย้าย {stats['moved']}, ข้าม {stats['skipped']}, มี EXIF รุ่นกล้อง {stats['with_exif']})"
            )
            if args.prune_missing:
                print(f"    mark missing: {stats['missing']} ไฟล์ (ไม่ลบจริง)")
    finally:
        conn.close()
    print(
        f"รวม: {total['media']} ไฟล์ (ใหม่ {total['added']}, อัปเดต {total['updated']}, "
        f"ย้าย {total['moved']}, ข้าม {total['skipped']}) — DB: {args.db or photos.default_db()}"
    )
    return 0


def cmd_photos_search(args: argparse.Namespace) -> int:
    accounts = _photo_accounts(args.account)
    conn = photos.connect(args.db, create=False)
    try:
        rows = photos.search(
            conn,
            accounts,
            query=args.query,
            camera=args.camera,
            date_from=args.date_from,
            date_to=args.date_to,
            limit=args.limit,
            ascending=args.ascending,
            include_missing=args.include_missing,
        )
    finally:
        conn.close()
    if args.json:
        print(json.dumps(rows, indent=2, ensure_ascii=False))
        return 0
    if not rows:
        print("ไม่พบรูปตามเงื่อนไข")
        return 0
    for r in rows:
        camera = r["model"] or r["make"] or "-"
        if r["make"] and r["model"] and not r["model"].lower().startswith(r["make"].lower()):
            camera = f"{r['make']} {r['model']}"
        when = r["taken_at"][:10] or "ไม่ทราบวันที่"
        print(f"[{r['account']}] {when}  {r['filename']}  ({camera})")
        if r["description"]:
            print(f"    note: {r['description'][:120]}")
        print(f"    path: {r['source']}!{r['member']}" if r["source"].endswith(".zip") else f"    path: {r['source']}/{r['member']}")
    return 0


def cmd_photos_stats(args: argparse.Namespace) -> int:
    accounts = _photo_accounts(args.account)
    conn = photos.connect(args.db, create=False)
    try:
        data = photos.stats(conn, accounts)
    finally:
        conn.close()
    if args.json:
        print(json.dumps(data, indent=2, ensure_ascii=False))
        return 0
    if not data["accounts"]:
        print("ยังไม่มีรูปใน index — ใช้ photos index ก่อน")
        return 0
    for row in data["accounts"]:
        print(f"{row['account']:<16} {row['n']:>7} รูป  {row['first'] or '-'} .. {row['last'] or '-'}")
    if data["top_cameras"]:
        print("กล้องที่พบบ่อย:")
        for row in data["top_cameras"][:8]:
            print(f"  [{row['account']}] {row['model']} — {row['n']}")
    return 0


def cmd_photos_forget(args: argparse.Namespace) -> int:
    alias = _check_alias(args.account)
    if alias == "all":
        raise CliError("forget ต้องระบุ alias เดียว")
    conn = photos.connect(args.db, create=False, readonly=False)
    try:
        removed = photos.forget(conn, alias, vacuum=getattr(args, "vacuum", False))
    finally:
        conn.close()
    print(f"ลบ index ของ '{alias}' แล้ว {removed} แถว (ไฟล์รูปไม่ถูกแตะ)")
    return 0


# --------------------------------------------------------------------------
# parser


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="google-multi", description="Read-only multi-account Gmail CLI")
    sub = p.add_subparsers(dest="command", required=True)

    auth = sub.add_parser("auth", help="จัดการ OAuth ต่อบัญชี")
    asub = auth.add_subparsers(dest="auth_cmd", required=True)

    login = asub.add_parser("login", help="เริ่ม OAuth (read-only)")
    login.add_argument("--account", required=True)
    login.add_argument("--client-secret", help="path ของ Desktop OAuth client JSON")
    login.add_argument("--port", type=int, default=8765)
    login.add_argument("--timeout", type=int, default=300)
    login.add_argument("--no-wait", action="store_true", help="พิมพ์ URL แล้วรอ complete แยก")
    login.add_argument("--open", action="store_true", help="เปิดเบราว์เซอร์อัตโนมัติ")
    login.add_argument("--expect-email", help="เตือนถ้าบัญชีที่ login ไม่ตรง")
    login.add_argument(
        "--source",
        choices=sorted(SOURCE_SCOPES),
        default="gmail",
        help="แหล่งที่ต้องการ: gmail (เดิม) หรือ drive (gmail + drive.readonly)",
    )
    login.set_defaults(func=cmd_auth_login)

    app_pw = asub.add_parser("app-password", help="เชื่อมบัญชีด้วย Gmail App password (IMAP อ่านอย่างเดียว)")
    app_pw.add_argument("--account", required=True)
    app_pw.add_argument("--email", required=True, help="อีเมลของบัญชีนี้")
    app_pw.add_argument("--password-file", required=True, help="path ของไฟล์ที่มี app password (mode 600)")
    app_pw.set_defaults(func=cmd_auth_app_password)

    complete = asub.add_parser("complete", help="จบ OAuth ด้วย URL ที่ redirect กลับ")
    complete.add_argument("--account", required=True)
    complete.add_argument("--url", required=True)
    complete.add_argument("--client-secret")
    complete.set_defaults(func=cmd_auth_complete)

    status = asub.add_parser("status", help="ดูสถานะ token/credential ทุกบัญชี")
    status.add_argument("--account", default="all")
    status.add_argument("--json", action="store_true")
    status.add_argument("--check", action="store_true", help="ยิงเช็กกับผู้ให้บริการจริง (read-only) ว่า credential ยังใช้ได้")
    status.set_defaults(func=cmd_auth_status)

    logout = asub.add_parser("logout", help="ลบ token ของ alias")
    logout.add_argument("--account", required=True)
    logout.set_defaults(func=cmd_auth_logout)

    accounts = sub.add_parser("accounts", help="ดูบัญชีทั้งหมดที่เพิ่มไว้ (ทุก provider)")
    acct_sub = accounts.add_subparsers(dest="accounts_cmd", required=True)
    alist = acct_sub.add_parser("list", help="ตาราง alias / email / provider / สถานะ")
    alist.add_argument("--json", action="store_true")
    alist.add_argument("--check", action="store_true", help="ยิงเช็กกับผู้ให้บริการจริง (read-only)")
    alist.set_defaults(func=cmd_accounts_list)

    mcp = sub.add_parser("mcp", help="เริ่ม MCP server แบบ stdio (อ่านอย่างเดียว)")
    mcp.set_defaults(func=cmd_mcp)

    doctor_p = sub.add_parser("doctor", help="ตรวจสุขภาพแบบ read-only: credential, DB, สิทธิ์ไฟล์, ดิสก์")
    doctor_p.add_argument("--account", default="all", help="alias เดียว หรือ all (ค่าเริ่มต้น)")
    doctor_p.add_argument("--json", action="store_true", help="ผลเป็น JSON")
    doctor_p.add_argument("--check", action="store_true", help="ยิงตรวจ Gmail แบบ read-only ด้วย (ปกติเป็น offline)")
    doctor_p.set_defaults(func=cmd_doctor)

    drv = sub.add_parser("drive", help="อ่าน Google Drive (read-only): ค้น metadata และดาวน์โหลดที่ระบุ")
    dsub = drv.add_subparsers(dest="drive_cmd", required=True)

    dsearch = dsub.add_parser("search", help="ค้นไฟล์จาก Drive หรือ index ในเครื่อง")
    dsearch.add_argument("--account", required=True)
    dsearch.add_argument("--name", help="glob ของชื่อไฟล์ เช่น *.pdf")
    dsearch.add_argument("--mime", help="mime type หรือ glob เช่น application/pdf")
    dsearch.add_argument("--from", dest="since", help="วันที่แก้ไขตั้งแต่ (YYYY-MM-DD)")
    dsearch.add_argument("--to", dest="until", help="วันที่แก้ไขถึง (YYYY-MM-DD)")
    dsearch.add_argument("--max", type=int, default=50)
    dsearch.add_argument("--local", action="store_true", help="ค้นจาก index ในเครื่องแทนการยิง remote")
    dsearch.add_argument("--db", help="path ของ drive.sqlite")
    dsearch.add_argument("--json", action="store_true")
    dsearch.set_defaults(func=cmd_drive_search)

    dindex = dsub.add_parser("index", help="เก็บ metadata ของไฟล์ลง SQLite (incremental, idempotent)")
    dindex.add_argument("--account", required=True)
    dindex.add_argument("--name")
    dindex.add_argument("--mime")
    dindex.add_argument("--from", dest="since")
    dindex.add_argument("--to", dest="until")
    dindex.add_argument("--max", type=int, default=500)
    dindex.add_argument("--db", help="path ของ drive.sqlite")
    dindex.set_defaults(func=cmd_drive_index)

    dget = dsub.add_parser("get", help="ดาวน์โหลดไฟล์เดียว (ต้องระบุปลายทางชัดเจน)")
    dget.add_argument("--account", required=True)
    dget.add_argument("--id", required=True)
    dget.add_argument("--export-to", required=True, dest="export_to", help="path ปลายทาง")
    dget.add_argument("--export-mime", dest="export_mime", help="mime สำหรับ Google Docs export")
    dget.add_argument("--force", action="store_true", help="เขียนทับถ้ามีไฟล์ปลายทางอยู่แล้ว")
    dget.set_defaults(func=cmd_drive_get)

    gmail = sub.add_parser("gmail", help="อ่าน Gmail (read-only)")
    gsub = gmail.add_subparsers(dest="gmail_cmd", required=True)

    search = gsub.add_parser("search", help="ค้นด้วย Gmail syntax")
    search.add_argument("--account", required=True)
    search.add_argument("--query", required=True)
    search.add_argument("--max", type=int, default=20)
    search.add_argument("--json", action="store_true")
    search.add_argument("--local", action="store_true", help="ค้นจาก index ในเครื่องแทนการยิง remote")
    search.add_argument("--db", help="path ของ mail.sqlite")
    search.set_defaults(func=cmd_gmail_search)

    get = gsub.add_parser("get", help="อ่านข้อความเดียว")
    get.add_argument("--account", required=True)
    get.add_argument("--id", required=True)
    get.add_argument("--json", action="store_true")
    get.set_defaults(func=cmd_gmail_get)

    thread = gsub.add_parser("thread", help="อ่านทั้ง thread ตามเวลา")
    thread.add_argument("--account", required=True)
    thread.add_argument("--id", required=True)
    thread.add_argument("--json", action="store_true")
    thread.set_defaults(func=cmd_gmail_thread)

    index_p = sub.add_parser("index", help="index เมลในเครื่อง (SQLite FTS5)")
    isub = index_p.add_subparsers(dest="index_cmd", required=True)

    isync = isub.add_parser("sync", help="ดึงผลค้นจาก remote มาเก็บใน index")
    isync.add_argument("--account", required=True)
    isync.add_argument("--query", default="", help="Gmail query (ว่าง = ทั้งหมดเท่าที่ limit ไหว)")
    isync.add_argument("--limit", type=int, default=500)
    isync.add_argument("--full", action="store_true", help="ดึงเนื้อหาและไฟล์แนบเต็ม (ช้ากว่า)")
    isync.add_argument("--db")
    isync.set_defaults(func=cmd_index_sync)

    istatus = isub.add_parser("status", help="สรุปจำนวนข้อความ/ไฟล์แนบใน index")
    istatus.add_argument("--account", default="all")
    istatus.add_argument("--json", action="store_true")
    istatus.add_argument("--db")
    istatus.set_defaults(func=cmd_index_status)

    iatt = isub.add_parser("attachments", help="ค้นไฟล์แนบใน index")
    iatt.add_argument("--account", default="all")
    iatt.add_argument("--name", help="ชื่อไฟล์บางส่วน")
    iatt.add_argument("--mime", help="เช่น application/pdf")
    iatt.add_argument("--limit", type=int, default=50)
    iatt.add_argument("--json", action="store_true")
    iatt.add_argument("--db")
    iatt.set_defaults(func=cmd_index_attachments)

    irebuild = isub.add_parser("rebuild", help="สร้าง full-text index ใหม่จาก messages ที่ cache ไว้")
    irebuild.add_argument("--db")
    irebuild.set_defaults(func=cmd_index_rebuild)

    iforget = isub.add_parser("forget", help="ลบ index ของบัญชี")
    iforget.add_argument("--account", required=True)
    iforget.add_argument("--db")
    iforget.add_argument("--vacuum", action="store_true", help="VACUUM หลังลบ ให้ข้อความเดิมไม่ค้างในไฟล์")
    iforget.set_defaults(func=cmd_index_forget)

    photos_p = sub.add_parser("photos", help="Google Photos จาก Takeout export (offline index)")
    psub = photos_p.add_subparsers(dest="photos_cmd", required=True)

    pindex = psub.add_parser("index", help="นำเข้าโฟลเดอร์/zip ของ Takeout ลง SQLite")
    pindex.add_argument("--account", required=True, help="alias ของบัญชีเจ้าของ export")
    pindex.add_argument("--source", required=True, action="append", help="โฟลเดอร์ที่แตกแล้ว หรือ .zip (ใช้ซ้ำได้)")
    pindex.add_argument("--db", help="path ของ SQLite (ค่าเริ่มต้นใน ~/.local/share)")
    pindex.add_argument(
        "--prune-missing",
        action="store_true",
        help="mark ไฟล์ที่หายไปว่า missing (ไม่ลบ) และซ่อนจากผลค้นหา",
    )
    pindex.set_defaults(func=cmd_photos_index)

    psearch = psub.add_parser("search", help="ค้นรูปจาก index")
    psearch.add_argument("--account", required=True)
    psearch.add_argument("--query", help="คำค้นในชื่อไฟล์/คำอธิบาย/รุ่นกล้อง")
    psearch.add_argument("--camera", help="กรองรุ่น/ยี่ห้อกล้อง เช่น 'EOS RP'")
    psearch.add_argument("--from", dest="date_from", help="YYYY-MM-DD")
    psearch.add_argument("--to", dest="date_to", help="YYYY-MM-DD")
    psearch.add_argument("--limit", type=int, default=50)
    psearch.add_argument("--ascending", action="store_true", help="เรียงเก่าไปใหม่ (หา 'ครั้งแรก')")
    psearch.add_argument("--include-missing", action="store_true", help="รวมไฟล์ที่ถูก mark ว่า missing")
    psearch.add_argument("--json", action="store_true")
    psearch.add_argument("--db")
    psearch.set_defaults(func=cmd_photos_search)

    pstats = psub.add_parser("status", help="สรุปจำนวนรูป/กล้องใน index")
    pstats.add_argument("--account", default="all")
    pstats.add_argument("--json", action="store_true")
    pstats.add_argument("--db")
    pstats.set_defaults(func=cmd_photos_stats)

    pforget = psub.add_parser("forget", help="ลบ index ของบัญชี (ไม่แตะไฟล์รูป)")
    pforget.add_argument("--account", required=True)
    pforget.add_argument("--db")
    pforget.add_argument("--vacuum", action="store_true", help="VACUUM หลังลบ ให้ข้อมูลเดิมไม่ค้างในไฟล์")
    pforget.set_defaults(func=cmd_photos_forget)

    return p


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return int(args.func(args))
    except CliError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    except (sqlite3.Error, OSError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    except KeyboardInterrupt:
        print("ยกเลิก", file=sys.stderr)
        return 130


if __name__ == "__main__":
    raise SystemExit(main())
