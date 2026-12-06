# google-multi

> Project name: **ricebox**. The CLI binary and Python package are still
> `google-multi`; renaming them is a separate change.
> Roadmap: [docs/ROADMAP.md](docs/ROADMAP.md).
> [![pipeline status](https://gitlab.com/oatricedev/ricebox/badges/main/pipeline.svg)](https://gitlab.com/oatricedev/ricebox/-/commits/main)

A personal, read-first Google bot for a headless host: one CLI that reads
**Gmail**, searches a **Google Photos** library, and finds **Drive** documents
across any number of Google accounts you own, with per-account isolation and no
secrets in the repo.

```
alias oatrice-dev  ──┐
alias anirut-311   ──┼──> google-multi gmail search --account all --query 'Canon OR "EOS RP"'
alias main         ──┘    google-multi photos search --account all --camera "EOS RP"
```

Every result row carries the alias that produced it, so an agent can answer
"which account, which date" without guessing.

## Design

| Layer | Choice | Why |
| --- | --- | --- |
| Interface | stdlib Python CLI + agent skill | No daemon, no Node, no dependency drift; the agent calls it through the shell |
| Accounts | alias registry (`accounts.json`) | One file per account, independent login/logout, `--account all` |
| Gmail | OAuth `gmail.readonly` (recommended) **or** IMAP + app password (fallback) | One OAuth client serves every account; IMAP remains for one-off bootstrap |
| Photos | local Takeout index (SQLite) | Google removed full-library read from the Photos API in March 2025; a local index is the only way to search all history |
| Drive | OAuth `drive.readonly` + metadata index | `files.list` is cheap and metadata-only; files are downloaded one at a time, on request |

The tool never writes to Google. The IMAP path opens mailboxes with `EXAMINE`
(read-only select) and issues only `UID SEARCH` / `UID FETCH`; the OAuth path
requests only `gmail.readonly`, plus `drive.readonly` for accounts that opt in
with `--source drive`.

## Install

No dependencies beyond Python 3.10+.

```bash
git clone <this repo> google-multi
cd google-multi
./bin/google-multi --help
python3 -m unittest discover -s tests -v     # 141 tests
```

Optional: `pipx install .` exposes `google-multi` on `PATH`.

## Add an account — OAuth (recommended, no app password per account)

One Google Cloud project and one **Desktop** OAuth client serve **every** Google
account you own. Adding an account later is one command; there is no per-account
password to create or revoke.

### One-time setup (about 5 minutes, works from a phone browser)

1. Open <https://console.cloud.google.com> and create a project (any name).
2. **APIs & Services → Library** → enable **Gmail API**.
3. **Google Auth Platform → Data Access** (older UI: **OAuth consent screen**):
   on first setup choose user type **External** (Workspace: **Internal**), then
   add scope `https://www.googleapis.com/auth/gmail.readonly`.
   Then **Audience → Publish app** so publishing status is **In production**.
   Stay unverified: a personal app with fewer than 100 users may keep using
   the unverified screen. This is what makes refresh tokens durable.
   Verification (and its yearly CASA assessment) is only needed to remove the
   warning or lift the 100-user cap. Workspace accounts can instead choose
   **Internal** and skip the warning and cap entirely.
4. **Google Auth Platform → Clients** (older UI: **Credentials**) →
   **Create client → Desktop app** → download the JSON.
5. Put the JSON on the host as `~/.config/google-multi-agent/client_secret.json`
   with mode `600` (never commit it).

If the app stays in **Testing**, every refresh token dies after 7 days and each
new account must first be added under **Test users**. Publishing to production
avoids both problems; the trade-off is a one-time “Google hasn't verified this
app” screen (Advanced → Go to app).

### Every account after that

```bash
BIN=./bin/google-multi

"$BIN" auth login --account anirut-311 --expect-email anirut.311@gmail.com
"$BIN" auth login --no-wait --account main       # phone-friendly: prints a URL
"$BIN" auth complete --account main --url '<URL from the address bar>'
```

`auth login` records the account in the registry automatically and requests one
scope, `gmail.readonly`. On a phone, the redirect to `127.0.0.1` will not load —
that is expected; copy the full URL from the address bar and run `auth complete`.

Check every account without guessing:

```bash
"$BIN" accounts list            # alias / email / provider / status
"$BIN" auth status --check      # real read-only call: ok or reauth
```

### Fallback — app password (only if you cannot create a Cloud project)

Use it for one account, not as the long-term model: an app password is not
scoped by Google and can also send mail, even though this tool only reads.

1. Turn on **2-Step Verification**, then open
   <https://myaccount.google.com/apppasswords> and create one.
2. Store it with mode 600 outside the repo and register:

```bash
install -m 600 /dev/null ~/.config/google-multi-agent/oatrice-dev.password
# put the 16 characters in that file, then:
./bin/google-multi auth app-password \
  --account oatrice-dev --email Oatrice.dev@gmail.com \
  --password-file ~/.config/google-multi-agent/oatrice-dev.password
```

## Read mail

```bash
BIN=./bin/google-multi

"$BIN" auth status
"$BIN" gmail search --account all --query 'Canon OR "EOS RP"' --max 20
"$BIN" gmail search --account anirut-311 --query 'has:attachment filename:pdf' --json
"$BIN" gmail get    --account oatrice-dev --id <message-id>
"$BIN" gmail thread --account oatrice-dev --id <thread-id> --json
```

Gmail search syntax works on both transports (`from:`, `subject:`, `after:`,
`OR`, quotes). `in:anywhere` is rejected on IMAP because message IDs are
per-mailbox; use the All Mail scope instead.

## Local search index

The index is a cache of read-only search results, not a mailbox mirror. It makes
repeat questions fast and works offline; every row keeps its account and message
id.

```bash
# Cache what matches a query (run once per range you care about)
"$BIN" index sync --account all --query 'after:2020/01/01' --limit 500
"$BIN" index sync --account oatrice-dev --query 'has:attachment' --limit 50 --full

# Search the cache; Gmail-style from:/to:/subject:/after:/before: work
"$BIN" gmail search --account all --local --query 'Canon EOS RP'
"$BIN" gmail search --account all --local --query 'from:bigcamera after:2023-01-01' --json

# Inspect the cache and attachments
"$BIN" index status --account all
"$BIN" index attachments --account all --name pdf
"$BIN" index forget --account oatrice-dev
```

`index rebuild` rebuilds the full-text index from the cached rows when a search
returns nothing but rows exist (for example after `delete-all` or a manual SQL
fix); `doctor` reports that state with the same remedy.

`--full` also fetches the body and attachment metadata (slower). Without it the
index stores headers and snippet. Thai queries fall back to a substring match
because FTS5 tokenisation does not split Thai text.

## Credential permissions and retention

The default data directory is created and kept `700`; a directory you pass with
`--db`/`GOOGLE_MULTI_DATA` is never re-moded — a loose mode only produces a
warning, because it may be shared on purpose.

A token, OAuth client, or app-password file that is readable by group/other is
refused with a `chmod 600` remedy; `auth status` still lists it as `insecure` so
you can fix it. A token with no recorded `scope` (from an older version) is not
trusted as read-only: run `auth login` again. `index forget --vacuum` /
`photos forget --vacuum` compact the SQLite file after deleting rows, so the
removed text does not linger in free pages.

## MCP server (optional)

MCP clients can use the same read-only backend without shell glue.

```bash
uv tool install '.[mcp]'      # or: pipx install '.[mcp]'
google-multi mcp              # stdio; Ctrl-C to stop
```

Client config:

```json
{
  "mcpServers": {
    "ricebox": {
      "command": "/absolute/path/to/google-multi",
      "args": ["mcp"],
      "env": {
        "GOOGLE_MULTI_CONFIG": "/home/you/.config/google-multi-agent",
        "GOOGLE_MULTI_DATA": "/home/you/.local/share/google-multi-agent"
      }
    }
  }
}
```

Tools: `search_email`, `get_email`, `search_photos`, `accounts_status`,
`index_status`. All are read-only; no tool can send, delete, label, or upload.

## Search photos (Takeout index)

```bash
# 1. On a phone or browser: takeout.google.com -> select only "Google Photos" -> export
# 2. Copy the .zip (or the extracted folder) to the host, then:
"$BIN" photos index  --account oatrice-dev --source ~/takeout/takeout-1.zip
"$BIN" photos status --account all
"$BIN" photos search --account all --camera "EOS RP" --ascending --limit 5
"$BIN" photos search --account all --query "birthday" --from 2019-01-01 --to 2019-12-31
```

`index` stores paths and metadata only (taken time, EXIF make/model, size,
description) in `~/.local/share/google-multi-agent/photos.sqlite`. Photos are
never copied or uploaded. `--account all` searches every account in the index.

### Incremental re-index

Re-running `photos index` on the same export is cheap and idempotent:

- A file whose size and mtime are unchanged is skipped without reading its
  content (0 added / 0 updated on a second run).
- A changed file is hashed with **streaming sha256** (1 MiB chunks, so a large
  video is never loaded into memory) and its row is updated in place.
- A file that moved inside the same export keeps its row: the hash matches and
  the old path is gone, so the path is updated instead of inserting a second
  row. Duplicate copies that both still exist stay separate (by design).
- Hashing cost is paid only for new or changed files; the fast path is size +
  mtime. Editing a `.json` sidecar without touching the media file is not
  picked up until that media file changes.

`--prune-missing` marks rows whose file disappeared (`missing_at`) instead of
deleting them; the default `photos search` hides those rows, and
`--include-missing` shows them again. A file that comes back is un-marked on the
next index run. Rows are never deleted automatically.

Existing `photos.sqlite` files from before this change are migrated on the next
`photos index`: the three new columns are added and rows are backfilled with a
hash as they are visited, with no data loss.

## Search Drive (read-only)

Drive holds the PDF invoices that never arrived by mail. The adapter only reads
metadata (`files.list`) and, on an explicit request, downloads one file.

```bash
# Add the Drive scope to one account. Existing Gmail-only accounts are never
# widened: this is an opt-in re-consent for that alias only.
"$BIN" auth login --account oatrice-dev --source drive

# Live search across accounts (name glob, MIME, modification date)
"$BIN" drive search --account all --name '*.pdf' --from 2026-01-01 --to 2026-12-31

# Cache metadata once, then search offline
"$BIN" drive index  --account oatrice-dev --name '*.pdf' --max 2000
"$BIN" drive search --account all --name 'invoice*' --local

# Download one file to an explicit path (600); refuses to overwrite
"$BIN" drive get --account oatrice-dev --id 1AbC... --export-to ~/tmp/invoice.pdf
```

The consent delta is exactly one scope, `drive.readonly`; `auth login` requests
Gmail plus Drive only when `--source drive` is passed. Search results always
carry the account alias. Rows live in `drive.sqlite` and are upserted on
`(account, id)`, so re-indexing updates renamed or moved files without
duplicating them. No upload, edit, share, or delete call exists in the code.

## Add another source (email provider or data type)

The account registry stores a `provider` per alias, and email commands dispatch
through `EMAIL_BACKENDS` in `google_multi/cli.py`. To add a new email provider:

1. Write `search(alias, query, max)`, `get(alias, message_id)` and
   `thread(alias, thread_id)` returning the same row shape (`account`, `id`,
   `date`, `from`, `to`, `subject`, `body`).
2. Register a provider name in `KNOWN_PROVIDERS` and the three functions in
   `EMAIL_BACKENDS`.
3. Store its credential outside the repo in its own 600 file and add a login
   command that calls `register_account(alias, <provider>, email)`.

`--account all`, status, and the CLI surface then work unchanged. Google Photos
is already source-agnostic: `photos index --source <dir|zip>` accepts any Takeout
export, so a new Google account needs no code at all — only a new export.

## Health check (`doctor`)

One read-only report instead of five separate commands. Nothing is created or
moved; only `--check` touches the network.

```bash
google-multi doctor                    # offline, ทุกบัญชี
google-multi doctor --account oatrice  # บัญชีเดียว
google-multi doctor --json             # สำหรับ agent
google-multi doctor --check            # ตรวจ Gmail จริงแบบ read-only (OAuth/IMAP)
```

ตรวจ: ทะเบียน alias/provider · ไฟล์ credential และ mode 600 · OAuth client
(ต้อง parse ได้และมี client_id/client_secret) · ตารางที่จำเป็นของ mail/photo
index + `PRAGMA integrity_check` + FTS/messages sync · สิทธิ์ config/tokens/data dir (700) · พื้นที่ดิสก์
· (เฉพาะ `--check`) การเรียก Gmail แบบอ่านเท่านั้น และไม่เขียน token ทับ

แต่ละรายการคืน `ok` / `warn` / `fail` พร้อม remedy หนึ่งบรรทัด; exit `0` เมื่อ
ไม่มี fail, `1` เมื่อมี fail, `2` เมื่อ argument ผิด. Output ไม่มี token,
password, หรือ client secret — แสดงแค่ path

## Where state lives

| Path | Content | Mode |
| --- | --- | --- |
| `~/.config/google-multi-agent/tokens/<alias>.json` | OAuth tokens | 600 |
| `~/.config/google-multi-agent/accounts.json` | registry v2: alias → provider, email, credential path | 600 |
| `~/.config/google-multi-agent/accounts.json.bak` | previous registry, written before every change | 600 |
| `~/.config/google-multi-agent/*.password` | app passwords | 600 |
| `~/.config/google-multi-agent/client_secret.json` | OAuth client | 600 |
| `~/.local/share/google-multi-agent/photos.sqlite` | photo index | user |
| `~/.local/share/google-multi-agent/drive.sqlite` | Drive file metadata index | user |

Override with `GOOGLE_MULTI_CONFIG` / `GOOGLE_MULTI_DATA` — useful when the config
lives on an encrypted volume that survives the host.

## Security

See [SECURITY.md](SECURITY.md). Short version: the repo contains code only; no
token, password, client secret, or personal data is ever committed. Logouts and
revocation are per alias.

## Deployment & rollback (local tool)

- **Flag strategy:** none. The tool is inert without credentials; deleting an
  alias's token or password file is the kill switch.
- **Compatibility:** standalone CLI, no API, DB, or shared contract changes.
- **Rollback:** stop calling it; move `~/.config/google-multi-agent` and
  `~/.local/share/google-multi-agent` aside. Nothing else on the host is touched.
