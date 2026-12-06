# Design — personal Google bot

Status: v0.3. Decisions here are meant to survive a host rebuild.

## Goal

One agent on a headless Linux host can answer questions that span **every Google
account the owner holds**: search Gmail, read threads, and find photos by date,
camera model, or description — with the account tagged on every result.

Non-goals: sending mail, writing labels, deleting messages, uploading photos,
managing the Google account, or acting as an OAuth broker for other users.

## Constraints that shaped the design

1. **The host has no desktop browser** (data-center IP; Google blocks sign-in
   from it). Onboarding must be possible from the owner's phone.
2. **The owner may have no computer at all.** Any step that needs a file on the
   host must be reachable through a phone, or must be deferrable.
3. **Google removed full-library read from the Photos API (March 2025).**
   `photoslibrary.readonly` is gone; only the Picker API remains.
4. **The VM can be lost.** Code must live in a Git remote; secrets must not.

## Account model

```
~/.config/google-multi-agent/
  accounts.json          # registry v2: alias -> {provider, email, credential hint}
  tokens/<alias>.json    # gmail-oauth: refresh + access token
  <alias>.password       # gmail-imap: app password (its own 600 file)
~/.local/share/google-multi-agent/
  photos.sqlite          # index keyed by (account, source, member)
  drive.sqlite           # Drive metadata keyed by (account, id)
```

`alias` is a stable label (`oatrice-dev`, `anirut-311`, `main`). Every alias has
exactly one `provider`; `--account all` reads the registry, so a new account
appears everywhere as soon as it is registered. Tokens and passwords are never
copied into the registry — only the provider, email and credential path.

Registry v1 (flat `alias -> entry`) is still read; any write upgrades it to v2.

## Gmail providers

| | `gmail-oauth` (recommended) | `gmail-imap` (fallback) |
| --- | --- | --- |
| Scope at Google | `gmail.readonly` only | full mailbox (unscoped) |
| Onboarding | one Cloud project + Desktop client, then one login per account | one app password per account |
| Token lifetime | durable once published to production; 7 days in Testing | until revoked |
| Works from a phone-only setup | yes, via `--no-wait` + pasted redirect URL | yes |
| Risk if leaked | read-only mail | read **and** send |

**Decision: OAuth is the default; app passwords are only a bootstrap.** One
OAuth client serves any number of accounts, and adding an account is a single
`auth login`. The app must be published to **In production** (unverified is
fine for a personal app under 100 users): in Testing, Google expires every
refresh token after 7 days, which is strictly more friction than an app
password. Publishing has a one-time unverified-app warning and keeps the
100-user lifetime cap; lifting either needs Google verification and a yearly
CASA assessment, which this tool does not need.

IMAP specifics: select `[Gmail]/All Mail` with `EXAMINE`; use `X-GM-RAW` for
Gmail query syntax, `X-GM-MSGID` as the stable message ID, `X-GM-THRID` for
threads. Non-ASCII queries go out as `CHARSET UTF-8`. `in:anywhere` is rejected:
UIDs are per mailbox, so silently fetching from the wrong folder would return the
wrong message.

## Adding a source

Email commands dispatch through `EMAIL_BACKENDS[provider]`; each backend supplies
`search`, `get`, and `thread` with the same row shape. A new email source is a
provider name plus those three functions; the registry, `--account all`, status,
and error handling stay unchanged. Photos already works this way: any Takeout
directory or zip can be indexed under any alias with no new code.

## Photos

Two legal paths, and they answer different questions:

- **Takeout index (implemented).** Export Google Photos from the phone, copy the
  zip to the host, index metadata + EXIF. Answers "when did I first shoot with
  the Canon EOS RP", "photos in Kyoto in 2019", "which account has this album".
  Cost: storage for the export, a manual step per refresh.
- **Picker API (not implemented).** Opens a picker URL; the owner selects items
  per session. Answers "read these photos I picked", not "search everything".
  Needs OAuth with `photospicker.mediaitems.readonly`.

The index stores `(account, source, member)` so the same export can be re-indexed
idempotently and two accounts can hold files with identical names.

EXIF is parsed with a small bounds-checked reader (JPEG APP1): Make, Model,
DateTimeOriginal, pixel size. HEIC/video files are indexed by sidecar time and
size, without camera metadata.

## Drive

Invoices that were never emailed live as PDFs in Drive, so Drive is metadata
first, bytes second:

- **Scope.** `drive.readonly` only, requested as an opt-in delta by
  `auth login --source drive`. A plain `auth login` keeps the single
  `gmail.readonly` scope, so no existing account is widened by accident.
  `check_readonly_scope` checks against the union of source scopes, and
  `require_source` fails with the exact re-login command when an account lacks
  Drive.
- **Search.** `files.list` with `q` built from `trashed = false`, a literal
  `name contains` stem, exact `mimeType`, and `modifiedTime` bounds. Globs are
  matched client-side because the API has no glob operator. Pages are followed
  with `nextPageToken`, capped so one query cannot walk an entire Drive.
- **Index.** `drive.sqlite` keyed on `(account, id)`; upsert updates name,
  parent and link, so re-indexing is idempotent and moved files do not duplicate.
- **Download.** `drive get` is the only byte path: `files.get?alt=media`, or
  `files.export` for Google-native docs, written to a caller-chosen path with
  mode 600 and refused if the file exists unless `--force`.
- **No write endpoints.** Nothing in the module builds a non-GET request.

## Failure modes

| Failure | Detection | Recovery |
| --- | --- | --- |
| OAuth refresh token expired (Testing, 7 days) | `auth status --check` → `invalid_grant` | publish app to production, then `auth login` again |
| Unverified production app hits 100-user cap | consent screen refuses a new account | verify the app (CASA) or keep using the accounts already added |
| App password revoked | IMAP `AUTHENTICATIONFAILED` | create a new app password |
| IMAP disabled in Gmail settings | `NO [ALERT] IMAP access is disabled` | enable it in Gmail settings |
| Gmail API not enabled | 403 `accessNotConfigured` | enable the API in the project |
| Host lost | n/a | clone repo, re-add accounts, re-index Takeout |
| Quota | 429 / `NO [LIMIT]` | backoff, retry |

## Portability

- Code: Git remote only.
- Secrets: never committed. On a new host the owner re-authenticates; the alias
  names and commands are unchanged.
- Index: rebuildable from the Takeout export at any time (`photos index` is
  idempotent).
- Optional: point `GOOGLE_MULTI_CONFIG` at an encrypted volume so credentials
  survive the VM, while the repo stays clean.

## Open decisions

1. Photos Picker API — worth building only if the owner wants per-session access
   without exporting; it needs an OAuth client.
2. MCP wrapper — defer until an agent needs tool-call semantics; the CLI already
   returns JSON with `--json`.
3. Multi-user — out of scope; the registry assumes a single owner.
