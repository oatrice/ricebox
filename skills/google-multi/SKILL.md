---
name: google-multi
description: Search Gmail and a Google Photos Takeout index across several Google accounts with one CLI. Use when the user asks to find an email, receipt, purchase date, or photo across accounts (for example "when did I buy X" or "first photo with this camera"), or to check which accounts are connected.
---

# google-multi (read-first, multi-account)

One CLI for "find that email or photo, and say which account it came from".

## Tool

`/data/Software Project/google-multi/bin/google-multi` (repo copy; the older
workspace copy at `.../agent-.../google-multi` is the same tool before the repo
move — prefer the repo path once it is pushed).

Accounts are aliases (`oatrice-dev`, `anirut-311`, `main`). Credentials live
outside the repo: `~/.config/google-multi-agent/` (mode 600). Never print, copy,
or commit a token, app password, or client secret.

## Commands

```bash
BIN="/data/Software Project/google-multi/bin/google-multi"

# who is connected (transport, email, file mode)
"$BIN" auth status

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

- **Phone-only:** Gmail App password (needs 2-Step Verification) →
  `auth app-password --account <alias> --email <email> --password-file <600 file>`.
  This is full-mailbox access at Google even though the CLI only reads; say so.
- **With a browser:** Desktop OAuth client at
  `~/.config/google-multi-agent/client_secret.json`, then
  `auth login --account <alias>`. On a remote host use `--no-wait` + `auth complete --url`.

## Rules

1. Read-only: the OAuth path requests `gmail.readonly` only; IMAP opens mailboxes
   with `EXAMINE` and never writes. Do not add scopes or mail-writing commands.
2. Label every answer with the source alias.
3. `invalid_grant` → the Testing-mode token (7 days) expired; log in again.
   `accessNotConfigured` → Gmail API is disabled in the Cloud project.
   IMAP `AUTHENTICATIONFAILED` → wrong/revoked app password, or IMAP disabled.
4. Do not paste mail bodies or addresses into shared tables or other agents;
   give the user only what the request needs.
5. A purchase date is evidence, not a guess: cite the receipt date and the
   account, and say when only a photo date bounds it.

## Verify

`auth status` shows alias, email, transport, and private-file mode. A smoke test
is `gmail search --account all` (every row must carry the right alias) plus
`photos status --account all`.
