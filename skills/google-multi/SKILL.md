---
name: google-multi
description: Search Gmail and a Google Photos Takeout index across several Google accounts with one CLI. Use when the user asks to find an email, receipt, purchase date, or photo across accounts (for example "when did I buy X" or "first photo with this camera"), or to check which accounts are connected.
---

# google-multi (read-first, multi-account)

One CLI for "find that email or photo, and say which account it came from".

## Tool

`/data/Software Project/google-multi/bin/google-multi` (repo copy). Credentials
live outside the repo: `~/.config/google-multi-agent/` (mode 600). Never print,
copy, or commit a token, app password, or client secret.

Accounts are aliases (`oatrice-dev`, `anirut-311`, `main`). The registry records
one provider per alias (`gmail-oauth` preferred, `gmail-imap` fallback).

## Commands

```bash
BIN="/data/Software Project/google-multi/bin/google-multi"

# who is connected (alias, email, provider, status)
"$BIN" accounts list
"$BIN" auth status --check       # real read-only call: ok or reauth

# Gmail: search one account or all; every row carries its alias
"$BIN" gmail search --account all --query 'Canon OR "EOS RP"' --max 20 --json
"$BIN" gmail get    --account <alias> --id <message-id> --json
"$BIN" gmail thread --account <alias> --id <thread-id> --json

# Photos (local Takeout index; no OAuth needed)
"$BIN" photos index  --account <alias> --source <folder-or-zip>
"$BIN" photos status --account all
"$BIN" photos search --account all --camera "EOS RP" --ascending --limit 5 --json
"$BIN" photos search --account all --query "birthday" --from 2019-01-01 --to 2019-12-31
```

Always pass `--json` when parsing. Keep `--max` small (20 finds a receipt).

## Adding an account

- **Recommended — OAuth:** one Desktop OAuth client at
  `~/.config/google-multi-agent/client_secret.json` serves every Google account.
  `auth login --account <alias> --expect-email <email>`; on a phone-only setup
  use `auth login --no-wait` then `auth complete --url '<redirect URL>'`.
  The Cloud app must be **In production** (unverified is fine for personal use);
  in **Testing** every refresh token dies after 7 days, and each account must be
  added as a test user first.
- **Fallback — app password:** only when no Cloud project is possible. It is
  full-mailbox access at Google even though the CLI only reads; say so.
  `auth app-password --account <alias> --email <email> --password-file <600 file>`.

## Rules

1. Read-only: the OAuth path requests `gmail.readonly` only; IMAP opens mailboxes
   with `EXAMINE` and never writes. Do not add scopes or mail-writing commands.
2. Label every answer with the source alias.
3. `invalid_grant` → refresh token expired (Testing mode) or revoked; log in
   again after publishing the app to production.
   `accessNotConfigured` → Gmail API is disabled in the Cloud project.
   IMAP `AUTHENTICATIONFAILED` → wrong/revoked app password.
4. Do not paste mail bodies or addresses into shared tables or other agents;
   give the user only what the request needs.
