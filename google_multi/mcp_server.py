"""Read-only MCP adapter for ricebox.

The CLI stays the source of truth. This module only exposes the same functions
as MCP tools for clients that cannot run shell commands. No tool can send,
delete, label, or upload anything.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from . import mailindex, photos


def search_email(
    account: str = "all",
    query: str = "",
    max_results: int = 20,
    local: bool = False,
) -> dict[str, Any]:
    """Search Gmail across one account or all accounts (read-only)."""
    from . import cli

    limit = max(1, min(int(max_results), 500))
    if local:
        accounts = None if account == "all" else [cli._check_alias(account)]
        conn = mailindex.connect()
        try:
            rows = mailindex.search(conn, accounts, query, limit)
        finally:
            conn.close()
        return {"results": rows, "source": "local", "count": len(rows)}

    aliases = cli.resolve_accounts(account)
    rows: list[dict[str, Any]] = []
    for alias in aliases:
        backend = cli.email_backend(alias)
        rows.extend(backend["search"](alias, query, limit))
    rows.sort(key=lambda row: row.get("date", ""), reverse=True)
    rows = rows[:limit]
    for row in rows:
        row.setdefault("source", "remote")
    return {"results": rows, "source": "remote", "count": len(rows)}


def get_email(account: str, message_id: str) -> dict[str, Any]:
    """Read one message with headers, body, and attachment metadata."""
    from . import cli

    def fetch(alias: str) -> dict[str, Any]:
        if cli.account_provider(alias) == cli.PROVIDER_IMAP:
            return cli.imap_get(alias, message_id)
        return cli.gmail_get(alias, message_id)

    data = cli._find_in_all(account, fetch)
    return data


def search_photos(
    account: str = "all",
    query: str | None = None,
    camera: str | None = None,
    date_from: str | None = None,
    date_to: str | None = None,
    limit: int = 50,
) -> dict[str, Any]:
    """Search the local Google Photos Takeout index (no Google credentials)."""
    from . import cli

    accounts = None if account == "all" else [cli._check_alias(account)]
    conn = photos.connect()
    try:
        rows = photos.search(
            conn,
            accounts,
            query=query,
            camera=camera,
            date_from=date_from,
            date_to=date_to,
            limit=max(1, min(int(limit), 500)),
        )
    finally:
        conn.close()
    return {"results": rows, "count": len(rows)}


def accounts_status(check: bool = False) -> dict[str, Any]:
    """Show configured accounts, providers, and whether the credential exists."""
    from . import cli

    rows: list[dict[str, Any]] = []
    for alias in cli.configured_aliases():
        provider = cli.account_provider(alias)
        entry = cli.load_registry().get(alias, {})
        path = cli.token_path(alias) if provider == cli.PROVIDER_OAUTH else None
        if path is None:
            path = Path(str(entry.get("passwordFile", ""))).expanduser()
        row = {
            "account": alias,
            "email": entry.get("email", ""),
            "provider": provider,
            "credential": str(path),
            "ready": path.exists(),
        }
        if check and path.exists():
            ok, detail = cli._check_credential(alias)
            row["status"] = "ok" if ok else "reauth"
            row["detail"] = detail
        rows.append(row)
    return {"accounts": rows, "count": len(rows)}


def index_status(account: str = "all") -> dict[str, Any]:
    """Summarize the local mail cache and attachment count."""
    from . import cli

    accounts = None if account == "all" else [cli._check_alias(account)]
    conn = mailindex.connect()
    try:
        data = mailindex.stats(conn, accounts)
    finally:
        conn.close()
    return data


def build_server():
    """Create the MCP server. Imported lazily so the CLI works without `mcp`."""
    try:
        # MCP SDK 1.x
        from mcp.server.fastmcp import FastMCP as _Server
    except ImportError:
        try:
            # MCP SDK 2.x renamed FastMCP to MCPServer
            from mcp.server.mcpserver import MCPServer as _Server
        except ImportError as exc:  # pragma: no cover - depends on optional install
            raise RuntimeError(
                "ยังไม่ได้ติดตั้ง MCP SDK — ติดตั้งด้วย: uv tool install '.[mcp]' "
                "หรือ pip install 'mcp>=1.0'"
            ) from exc

    server = _Server("ricebox")
    server.tool()(search_email)
    server.tool()(get_email)
    server.tool()(search_photos)
    server.tool()(accounts_status)
    server.tool()(index_status)
    return server


def run() -> None:
    build_server().run()
