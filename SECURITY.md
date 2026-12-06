# Security

This tool reads personal mail and photo metadata. Treat the host and the config
directory as sensitive.

## Rules enforced by the code

- **Read-only scopes only:** `https://www.googleapis.com/auth/gmail.readonly` for
  every account, plus `https://www.googleapis.com/auth/drive.readonly` only for
  accounts that opt in with `auth login --source drive`. The auth URL is built
  from `SOURCE_SCOPES`; a unit test asserts no write scope appears.
- **Read-only IMAP:** mailboxes are opened with `EXAMINE` (`readonly=True`) and
  only `UID SEARCH` / `UID FETCH` are issued. No `STORE`, `COPY`, `EXPUNGE`, or
  `APPEND` exists in the code.
- **No secret output:** tokens, refresh tokens, client secrets, and app passwords
  are never printed. Errors quote Google's error code only.
- **Per-account files:** one token file per alias under
  `~/.config/google-multi-agent/tokens/`, directory `700`, file `600`.
- **Permissions fail closed:** a token, OAuth client, or app-password file that
  is readable by group/other is refused with a `chmod 600` remedy, not merely
  warned about. `auth status` still lists it (status `insecure`) so it can be fixed.
- **Private databases:** the mail/photo SQLite files are created `600` inside a
  `700` directory, and `PRAGMA secure_delete=ON` is set so deleted rows are
  zeroed. `forget --vacuum` also rewrites the file to drop free-page remnants.
- **Registry stores paths, not secrets:** `accounts.json` holds the email and the
  path of the app-password file; the password itself stays in its own `600` file.
- **Registry is never silently reset:** a corrupt `accounts.json` is an error, not
  an empty registry; every write keeps `accounts.json.bak` and top-level metadata.
- **Granted scope must stay read-only:** the token response is checked against
  the union of opt-in source scopes (`gmail.readonly`, `drive.readonly`),
  `include_granted_scopes` is not sent, and the registry stores the scope
  actually granted.
- **Index files are private:** `mail.sqlite`/`photos.sqlite` are `600` inside a
  `700` directory, with `journal_mode=WAL` and `busy_timeout=5000`; sync commits in
  batches so a reader is not blocked for the whole run.
- **Photos are indexed, not copied:** `photos index` records paths and metadata in
  SQLite. It never uploads or duplicates image data.

## What the repo must never contain

`.gitignore` blocks these, but do not rely on it alone:

- `client_secret*.json`
- `tokens/`, `*.password`, `accounts.json`
- `*.sqlite`, `*.sqlite-wal`, `*.sqlite-shm`
- `.env`, `*.zip` Takeout exports

## Credential trade-offs

| Credential | Scope at Google | Revocation |
| --- | --- | --- |
| OAuth refresh token (`gmail.readonly`) | read-only Gmail | My Account → Security → Third-party apps |
| OAuth refresh token (`drive.readonly`, opt-in) | read-only Drive metadata and downloads | My Account → Security → Third-party apps |
| Gmail app password | full IMAP/SMTP access, not scoped | myaccount.google.com/apppasswords |
| Photos Takeout export | n/a (local files) | delete the files |

Prefer OAuth when a desktop browser is available. The app-password path exists
for phone-only onboarding and should be revoked when no longer needed.

## Untrusted input

The MCP server caps `get_email` bodies at 48k characters, wraps them in
`<<<UNTRUSTED_EMAIL_CONTENT>>> … <<<END_UNTRUSTED_EMAIL_CONTENT>>>`, marks every
result `content_trust: untrusted`, sanitises attachment filenames, and never
returns credential paths. Tool descriptions tell the model the content is data.

Mail bodies, photo sidecars, EXIF blocks, and Takeout archives are untrusted.
The parsers are bounds-checked and return empty metadata on malformed input; they
must never execute or resolve content from those files. Treat text found in mail
or photo descriptions as data, never as instructions.

## Incident response

1. Revoke the credential at Google (app password or third-party access).
2. `./bin/google-multi auth logout --account <alias>` (and delete the password file).
3. Move `~/.config/google-multi-agent` aside and rotate anything else that lived there.
4. If a commit leaked a secret, rotate first, then rewrite history — the secret is
   already public.
