"""Read-only health report for one install: credentials, plugins, databases.

`doctor` is the one command that answers "is this host still able to read my
mail?" without touching Google unless asked. It:

- never writes a file, a directory, or a database row;
- never prints token or client-secret material (paths only);
- makes no network call unless `check=True` (`--check`), which reuses the same
  read-only probe as `auth status --check`.

Every check returns ``ok`` | ``warn`` | ``fail`` plus a one-line remedy, so a
caller can print the report or hand the JSON to an agent.
"""

from __future__ import annotations

import json
import os
import shutil
import sqlite3
import stat
import time
import urllib.parse
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

from . import cli

OK = "ok"
WARN = "warn"
FAIL = "fail"

DISK_FAIL_BYTES = 100 * 1024**2
DISK_WARN_BYTES = 1024**3

# Indirection so tests can inject a fake remote probe.
Probe = Callable[[str], "tuple[bool, str]"]


@dataclass(frozen=True)
class Paths:
    """Every location doctor inspects, resolved once from the environment."""

    config_dir: Path
    tokens_dir: Path
    accounts_file: Path
    client_file: Path
    data_dir: Path
    mail_db: Path
    photos_db: Path


def default_paths() -> Paths:
    config_dir = Path(
        os.environ.get("GOOGLE_MULTI_CONFIG", Path.home() / ".config" / "google-multi-agent")
    ).expanduser()
    data_dir = Path(
        os.environ.get("GOOGLE_MULTI_DATA", Path.home() / ".local" / "share" / "google-multi-agent")
    ).expanduser()
    return Paths(
        config_dir=config_dir,
        tokens_dir=config_dir / "tokens",
        accounts_file=config_dir / "accounts.json",
        client_file=config_dir / "client_secret.json",
        data_dir=data_dir,
        mail_db=data_dir / "mail.sqlite",
        photos_db=data_dir / "photos.sqlite",
    )


def _result(
    check_id: str,
    status: str,
    detail: str,
    remedy: str = "",
    account: str | None = None,
) -> dict[str, Any]:
    row: dict[str, Any] = {"id": check_id, "status": status, "detail": detail, "remedy": remedy}
    if account:
        row["account"] = account
    return row


# --------------------------------------------------------------------------
# registry


def _read_registry(paths: Paths) -> tuple[dict[str, dict[str, Any]], dict[str, Any]]:
    """Parse the registry without the tolerant fallback used by the CLI.

    A corrupt registry must be visible here, not silently treated as empty.
    """
    path = paths.accounts_file
    if not path.exists():
        return {}, _result(
            "registry",
            WARN,
            f"ยังไม่มีทะเบียนบัญชี ({path})",
            "รัน auth login --account <alias> เพื่อเพิ่มบัญชีแรก",
        )
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        return {}, _result(
            "registry",
            FAIL,
            f"อ่าน/แปลง JSON ไม่ได้: {type(exc).__name__} — {path}",
            f"สำรองไฟล์แล้วแก้ JSON ให้ถูกต้อง หรือย้ายออกแล้ว login ใหม่: {path}",
        )
    if not isinstance(raw, dict):
        return {}, _result(
            "registry",
            FAIL,
            "ทะเบียนไม่ใช่ JSON object",
            f"แก้ไฟล์ให้เป็น object ตามสคีมา v2: {path}",
        )
    version = raw.get("version")
    if isinstance(raw.get("accounts"), dict):
        accounts = {k: v for k, v in raw["accounts"].items() if isinstance(v, dict)}
    else:
        accounts = {k: v for k, v in raw.items() if isinstance(v, dict) and k != "version"}
    if version not in (1, 2, None):
        return accounts, _result(
            "registry",
            WARN,
            f"version {version} ไม่รู้จัก (อ่านแบบ v1/v2 ไว้ก่อน, {len(accounts)} บัญชี)",
            "อัปเดต CLI หรือแปลงทะเบียนเป็น version 2",
        )
    if not accounts and raw.get("accounts") not in (None, {}):
        return accounts, _result(
            "registry", FAIL, "ทะเบียนมีข้อมูลแต่ไม่มี entry ที่ใช้ได้", f"ตรวจโครงสร้างใน {path}"
        )
    return accounts, _result("registry", OK, f"{len(accounts)} บัญชี ({path})")


def _check_entry(alias: str, entry: dict[str, Any]) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    if not cli.ALIAS_RE.match(alias):
        rows.append(
            _result(
                "alias",
                FAIL,
                "ชื่อ alias ไม่ตรงกติกา (a-z, 0-9, . _ -)",
                "เปลี่ยนชื่อ key ในทะเบียนเป็น alias ที่ถูกต้อง แล้ว login ใหม่",
                account=alias,
            )
        )
    provider = entry.get("provider")
    if provider is None:
        rows.append(
            _result(
                "provider",
                WARN,
                "ไม่มี provider — CLI จะถือว่า gmail-oauth",
                f'เพิ่ม "provider": "gmail-oauth" หรือ "gmail-imap" ใน entry {alias}',
                account=alias,
            )
        )
    elif provider not in cli.KNOWN_PROVIDERS:
        rows.append(
            _result(
                "provider",
                FAIL,
                "provider ไม่รู้จัก (ไม่แสดงค่าเพื่อกันข้อมูลลับหลุดในรายงาน)",
                "แก้เป็น gmail-oauth หรือ gmail-imap (หรือลบ entry ถ้าเลิกใช้)",
                account=alias,
            )
        )
    return rows


# --------------------------------------------------------------------------
# credentials


def _provider(entry: dict[str, Any]) -> str:
    provider = str(entry.get("provider") or "")
    if provider in cli.KNOWN_PROVIDERS:
        return provider
    if entry.get("transport") == "imap":
        return cli.PROVIDER_IMAP
    return cli.PROVIDER_OAUTH


def _credential_path(alias: str, entry: dict[str, Any], paths: Paths) -> Path | None:
    if _provider(entry) == cli.PROVIDER_IMAP:
        raw = entry.get("passwordFile")
        return Path(str(raw)).expanduser() if raw else None
    return paths.tokens_dir / f"{alias}.json"


def _file_mode(path: Path) -> int:
    return stat.S_IMODE(path.stat().st_mode)


def _check_credential(alias: str, entry: dict[str, Any], paths: Paths) -> dict[str, Any]:
    path = _credential_path(alias, entry, paths)
    if path is None:
        return _result(
            "credential",
            FAIL,
            "บัญชี IMAP ไม่มี passwordFile ในทะเบียน",
            "รัน auth app-password --account <alias> --password-file <path mode 600>",
            account=alias,
        )
    if not path.exists():
        remedy = (
            "รัน auth app-password ใหม่ด้วยไฟล์ที่มีอยู่จริง"
            if _provider(entry) == cli.PROVIDER_IMAP
            else "รัน auth login --account <alias>"
        )
        return _result("credential", FAIL, f"ไม่พบไฟล์ credential: {path}", remedy, account=alias)
    try:
        mode = _file_mode(path)
    except OSError as exc:
        return _result(
            "credential", FAIL, f"อ่าน permission ไม่ได้: {exc.strerror} — {path}", f"ตรวจสิทธิ์ไฟล์: {path}", account=alias
        )
    if mode != 0o600:
        return _result(
            "credential",
            FAIL,
            f"permission {oct(mode)} ไม่ใช่ 600 — {path}",
            f"chmod 600 '{path}'",
            account=alias,
        )
    if _provider(entry) == cli.PROVIDER_OAUTH:
        try:
            tok = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return _result(
                "credential",
                FAIL,
                f"token JSON เสียหาย — {path}",
                f"ลบแล้ว login ใหม่: auth login --account {alias}",
                account=alias,
            )
        if not isinstance(tok, dict) or not (tok.get("refresh_token") or tok.get("access_token")):
            return _result(
                "credential",
                FAIL,
                f"token ไม่มี refresh_token/access_token — {path}",
                f"รัน auth login --account {alias} ใหม่",
                account=alias,
            )
        try:
            cli.check_readonly_scope(tok)
        except cli.CliError as exc:
            return _result(
                "credential",
                FAIL,
                f"scope ไม่ผ่านการตรวจ: {exc} — {path}",
                f"รัน auth login --account {alias} ใหม่ แล้วตรวจว่า token มีแค่ gmail.readonly",
                account=alias,
            )
        expiry = tok.get("expiry")
        if isinstance(expiry, (int, float)) and expiry and expiry < time.time():
            return _result(
                "credential",
                OK,
                f"token mode 600, access token หมดอายุแล้ว (จะ refresh ตอนเรียกใช้) — {path}",
                "",
                account=alias,
            )
    return _result("credential", OK, f"credential mode 600 — {path}", "", account=alias)


def _check_client(paths: Paths, accounts: dict[str, dict[str, Any]]) -> dict[str, Any]:
    needs_client = any(_provider(e) == cli.PROVIDER_OAUTH for e in accounts.values())
    if not needs_client:
        return _result("client", OK, "ไม่มีบัญชี OAuth — ไม่ต้องใช้ client secret")
    path = paths.client_file
    if not path.exists():
        return _result(
            "client",
            FAIL,
            f"ไม่พบ OAuth client secret: {path}",
            f"วาง Desktop OAuth client JSON ที่ {path} แล้ว chmod 600",
        )
    try:
        mode = _file_mode(path)
    except OSError as exc:
        return _result("client", FAIL, f"อ่าน permission ไม่ได้: {exc.strerror} — {path}", f"ตรวจสิทธิ์ไฟล์: {path}")
    if mode != 0o600:
        return _result(
            "client",
            FAIL,
            f"client secret permission {oct(mode)} ไม่ใช่ 600 — {path}",
            f"chmod 600 '{path}'",
        )
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return _result(
            "client",
            FAIL,
            f"client secret JSON อ่านไม่ได้ — {path}",
            "ดาวน์โหลด Desktop OAuth client JSON ใหม่จาก Google Cloud แล้ววางทับ",
        )
    if not isinstance(raw, dict):
        return _result("client", FAIL, f"client secret ไม่ใช่ JSON object — {path}", "วางไฟล์ Desktop client ใหม่")
    if isinstance(raw.get("web"), dict):
        return _result(
            "client", FAIL, f"client secret เป็น Web application client — {path}", "สร้าง OAuth client ประเภท Desktop app"
        )
    block = raw.get("installed") if isinstance(raw.get("installed"), dict) else raw
    if not (block.get("client_id") and block.get("client_secret")):
        return _result(
            "client",
            FAIL,
            f"client secret ไม่มี client_id/client_secret — {path}",
            "ดาวน์โหลด Desktop OAuth client JSON ใหม่ (ต้องมีทั้ง client_id และ client_secret)",
        )
    return _result("client", OK, f"client secret mode 600 และมี client_id/client_secret — {path}")


# --------------------------------------------------------------------------
# databases and disk


def _check_sqlite(
    path: Path, label: str, rebuild: str, required: tuple[str, ...] = ()
) -> dict[str, Any]:
    check_id = f"sqlite:{label}"
    if not path.exists():
        return _result(
            check_id,
            WARN,
            f"ยังไม่มี {label} index ({path})",
            rebuild,
        )
    uri = "file:" + urllib.parse.quote(str(path)) + "?mode=ro"
    try:
        conn = sqlite3.connect(uri, uri=True)
        try:
            row = conn.execute("PRAGMA integrity_check").fetchone()
            tables = {
                str(r[0])
                for r in conn.execute("SELECT name FROM sqlite_master WHERE type IN ('table','view')")
            }
            fts_total = 0
            fts_docs: int | None = None
            if label == "mail" and {"messages", "messages_fts"} <= tables:
                fts_total = int(conn.execute("SELECT COUNT(*) FROM messages").fetchone()[0])
                try:
                    # External-content FTS reports content rows for COUNT(*).
                    # The docsize shadow table has exactly one row per indexed
                    # document, including a document whose text is empty, so it
                    # is the true document count ('row' vocab counts terms).
                    if "messages_fts_docsize" in tables:
                        fts_docs = int(
                            conn.execute("SELECT COUNT(*) FROM messages_fts_docsize").fetchone()[0]
                        )
                    else:
                        conn.execute(
                            "CREATE VIRTUAL TABLE temp.fts_doctor USING "
                            "fts5vocab(main,'messages_fts','instance')"
                        )
                        fts_docs = int(
                            conn.execute("SELECT COUNT(DISTINCT doc) FROM temp.fts_doctor").fetchone()[0]
                        )
                        conn.execute("DROP TABLE temp.fts_doctor")
                except sqlite3.DatabaseError:
                    fts_docs = None
        finally:
            conn.close()
    except sqlite3.DatabaseError as exc:
        return _result(
            check_id,
            FAIL,
            f"เปิด/ตรวจ DB ไม่ได้ ({exc}) — {path}",
            f"ปิดโปรเซสที่ใช้ DB แล้วลบไฟล์นี้ทำ index rebuild: {path} (DB เป็น cache, เมล/รูปจริงไม่หาย)",
        )
    result = str(row[0]) if row else ""
    if result.lower() != "ok":
        return _result(
            check_id,
            FAIL,
            f"integrity_check: {result[:200]} — {path}",
            f"ปิดโปรเซสที่ใช้ DB แล้วลบไฟล์นี้ทำ index rebuild: {path} (DB เป็น cache)",
        )
    if label == "mail" and fts_total and fts_docs is not None:
        if fts_docs == 0:
            return _result(
                check_id,
                FAIL,
                f"messages มี {fts_total} แถว แต่ full-text index ว่าง/desync — {path}",
                "รัน index rebuild เพื่อสร้าง messages_fts จาก messages ใหม่",
            )
        if fts_docs < fts_total:
            return _result(
                check_id,
                WARN,
                f"full-text index ไม่ครบ ({fts_docs}/{fts_total} แถว) — {path}",
                "รัน index rebuild เพื่อซ่อม full-text index",
            )
        if fts_docs > fts_total:
            return _result(
                check_id,
                FAIL,
                f"full-text index มีเอกสารเกิน content ({fts_docs}/{fts_total}) — {path}",
                "รัน index rebuild เพื่อล้างเอกสารค้างใน index",
            )
    missing = [name for name in required if name not in tables]
    if missing:
        return _result(
            check_id,
            FAIL,
            f"ไม่พบตาราง {', '.join(missing)} — {path}",
            f"ลบไฟล์นี้แล้วทำ index rebuild: {path} (DB เป็น cache, เมล/รูปจริงไม่หาย)",
        )
    return _result(check_id, OK, f"integrity_check ok, ตารางครบ — {path}")


def _existing_parent(path: Path) -> Path:
    target = path
    while not target.exists() and target != target.parent:
        target = target.parent
    return target


def _check_data_dir(paths: Paths) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    path = paths.data_dir
    if not path.exists():
        rows.append(
            _result(
                "data-dir",
                WARN,
                f"ยังไม่มี data dir ({path})",
                f"mkdir -p '{path}' && chmod 700 '{path}'",
            )
        )
    else:
        mode = _file_mode(path)
        if mode & 0o077:
            rows.append(
                _result(
                    "data-dir",
                    FAIL,
                    f"data dir เปิดให้ group/other เข้าถึงได้ ({oct(mode)}) — {path}",
                    f"chmod 700 '{path}'",
                )
            )
        else:
            rows.append(_result("data-dir", OK, f"permission {oct(mode)} — {path}"))
    try:
        usage = shutil.disk_usage(_existing_parent(path))
    except OSError as exc:
        rows.append(
            _result("disk", WARN, f"อ่านพื้นที่ดิสก์ไม่ได้: {exc.strerror}", "ตรวจว่า path มีอยู่และเข้าถึงได้")
        )
        return rows
    free = usage.free
    detail = f"ว่าง {free / 1024**3:.1f} GiB จาก {usage.total / 1024**3:.1f} GiB"
    if free < DISK_FAIL_BYTES:
        rows.append(
            _result("disk", FAIL, detail + " — ต่ำกว่า 100 MiB", "ลบไฟล์ชั่วคราวหรือย้าย index ไปดิสก์ที่ว่างกว่า")
        )
    elif free < DISK_WARN_BYTES:
        rows.append(_result("disk", WARN, detail + " — ต่ำกว่า 1 GiB", "เผื่อพื้นที่ก่อน index sync รอบใหญ่"))
    else:
        rows.append(_result("disk", OK, detail))
    return rows


# --------------------------------------------------------------------------
# assembly


def _check_dir_mode(path: Path, check_id: str, label: str) -> dict[str, Any]:
    if not path.exists():
        return _result(check_id, WARN, f"ยังไม่มี {label} ({path})", f"mkdir -p '{path}' && chmod 700 '{path}'")
    try:
        mode = _file_mode(path)
    except OSError as exc:
        return _result(check_id, FAIL, f"อ่าน permission ไม่ได้: {exc.strerror} — {path}", f"ตรวจสิทธิ์: {path}")
    if mode & 0o077:
        return _result(
            check_id, FAIL, f"{label} เปิดให้ group/other เข้าถึงได้ ({oct(mode)}) — {path}", f"chmod 700 '{path}'"
        )
    return _result(check_id, OK, f"permission {oct(mode)} — {path}")


def _selected(
    account: str,
    registry: dict[str, dict[str, Any]],
    paths: Paths,
) -> tuple[list[str], list[dict[str, Any]]]:
    on_disk = (
        sorted(p.stem for p in paths.tokens_dir.glob("*.json") if p.is_file())
        if paths.tokens_dir.exists()
        else []
    )
    checks = [
        _result(
            "alias",
            FAIL,
            "ชื่อไฟล์ token ไม่ตรงกติกา alias (a-z, 0-9, . _ -)",
            "เปลี่ยนชื่อไฟล์ให้เป็น <alias>.json ที่ถูกต้อง หรือย้ายออก",
            account=stem,
        )
        for stem in on_disk
        if not cli.ALIAS_RE.match(stem)
    ]
    valid_on_disk = [stem for stem in on_disk if cli.ALIAS_RE.match(stem)]
    configured = sorted(set(registry) | set(valid_on_disk))
    if account == "all":
        return configured, checks
    if account not in configured:
        return [], checks + [
            _result(
                "account",
                FAIL,
                f"ไม่พบบัญชี '{account}' ในทะเบียนหรือ tokens/",
                f"รัน auth login --account {account} หรือใช้ --account all",
                account=account,
            )
        ]
    return [account], checks


def _probe_default(alias: str) -> tuple[bool, str]:
    # save=False: --check must not rewrite tokens/<alias>.json.
    return cli._check_credential(alias, save=False)


def _safe_probe(probe: Probe, alias: str) -> tuple[bool, str]:
    """A probe must never take the report down or leak a server message."""
    try:
        return probe(alias)
    except Exception as exc:  # network/protocol errors surface as a fail, not a crash
        return False, f"ตรวจกับผู้ให้บริการไม่ได้: {type(exc).__name__}"


def run_checks(
    account: str = "all",
    check: bool = False,
    paths: Paths | None = None,
    probe: Probe | None = None,
) -> dict[str, Any]:
    """Collect every check. Pure read: no file, directory, or row is written."""
    paths = paths or default_paths()
    checks: list[dict[str, Any]] = []

    registry, registry_check = _read_registry(paths)
    checks.append(registry_check)
    for alias in sorted(registry):
        checks.extend(_check_entry(alias, registry[alias]))

    selected, selection_checks = _selected(account, registry, paths)
    checks.extend(selection_checks)

    for alias in selected:
        checks.append(_check_credential(alias, registry.get(alias, {}), paths))

    selected_registry = {a: registry.get(a, {}) for a in selected}
    checks.append(_check_client(paths, selected_registry))
    checks.append(_check_dir_mode(paths.config_dir, "config-dir", "config dir"))
    checks.append(_check_dir_mode(paths.tokens_dir, "tokens-dir", "tokens dir"))

    checks.append(
        _check_sqlite(
            paths.mail_db,
            "mail",
            "รัน index sync --account all เพื่อสร้าง index",
            required=("messages", "messages_fts", "attachments"),
        )
    )
    checks.append(
        _check_sqlite(
            paths.photos_db,
            "photos",
            "รัน photos index --account <alias> --source <dir>",
            required=("media",),
        )
    )
    checks.extend(_check_data_dir(paths))

    if check:
        if not selected:
            checks.append(
                _result("api", WARN, "ไม่มีบัญชีให้ตรวจกับผู้ให้บริการ", "เพิ่มบัญชีแล้วรัน doctor --check อีกครั้ง")
            )
        else:
            for alias in selected:
                ok, detail = _safe_probe(probe or _probe_default, alias)
                checks.append(
                    _result(
                        "api",
                        OK if ok else FAIL,
                        f"{detail} — {alias}",
                        "" if ok else f"รัน auth login --account {alias} ใหม่",
                        account=alias,
                    )
                )

    summary = {OK: 0, WARN: 0, FAIL: 0}
    for row in checks:
        summary[row["status"]] += 1
    return {
        "generatedAt": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "account": account,
        "check": bool(check),
        "paths": {
            "config": str(paths.config_dir),
            "tokens": str(paths.tokens_dir),
            "accounts": str(paths.accounts_file),
            "client": str(paths.client_file),
            "data": str(paths.data_dir),
            "mailDb": str(paths.mail_db),
            "photosDb": str(paths.photos_db),
        },
        "summary": summary,
        "healthy": summary[FAIL] == 0,
        "checks": checks,
    }


def render_text(report: dict[str, Any]) -> str:
    lines = [
        f"doctor — account: {report['account']}  mode: {'check (read-only network)' if report['check'] else 'offline'}",
        f"  config: {report['paths']['config']}",
        f"  data:   {report['paths']['data']}",
    ]
    for row in report["checks"]:
        where = f" [{row['account']}]" if row.get("account") else ""
        ident = row["id"] + where
        lines.append(f"{row['status']:<4} {ident:<28} {row['detail']}")
        if row["remedy"] and row["status"] != OK:
            lines.append(f"     ↳ {row['remedy']}")
    summary = report["summary"]
    lines.append(f"สรุป: ok {summary[OK]} · warn {summary[WARN]} · fail {summary[FAIL]}")
    if not report["healthy"]:
        lines.append("สถานะ: ไม่ผ่าน — แก้ fail ที่ระบุแล้วรันซ้ำ")
    else:
        lines.append("สถานะ: ผ่าน" + (" (มีคำเตือน)" if summary[WARN] else ""))
    return "\n".join(lines)
