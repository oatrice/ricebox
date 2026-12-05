# Design — personal Google bot

Status: v0.2. Decisions here are meant to survive a host rebuild.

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
  accounts.json          # alias -> {email, transport, passwordFile}
  tokens/<alias>.json    # OAuth: refresh + access token
  <alias>.password       # IMAP app password (its own 600 file)
~/.local/share/google-multi-agent/
  photos.sqlite          # index keyed by (account, source, member)
```

`alias` is a stable label (`oatrice-dev`, `anirut-311`, `main`). One account can
have exactly one transport at a time; logging out removes only that alias.

Why a registry instead of discovering accounts: the tool must never touch an
account the owner did not add, and a file per alias makes revocation obvious.

## Gmail transports

| | OAuth | IMAP + app password |
| --- | --- | --- |
| Scope at Google | `gmail.readonly` only | full mailbox (unscoped) |
| Onboarding | Cloud project + Desktop client + consent | 3 taps on the phone |
| Token lifetime | 7 days in Testing mode, indefinite once published | until revoked |
| Works from a phone-only setup | only with a manual redirect-URL step | yes |
| Risk if leaked | read-only mail | read **and** send |

Default for a phone-only owner is IMAP; OAuth remains the compliant choice when
a browser is available. The CLI keeps both behind the same commands, so switching
an account is `auth logout` + the other login.

IMAP specifics: select `[Gmail]/All Mail` with `EXAMINE`; use `X-GM-RAW` for
Gmail query syntax, `X-GM-MSGID` as the stable message ID, `X-GM-THRID` for
threads. Non-ASCII queries go out as `CHARSET UTF-8`. `in:anywhere` is rejected:
UIDs are per mailbox, so silently fetching from the wrong folder would return the
wrong message.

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

## Failure modes

| Failure | Detection | Recovery |
| --- | --- | --- |
| OAuth refresh token expired (Testing, 7 days) | `invalid_grant` from token endpoint | `auth login` again |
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
