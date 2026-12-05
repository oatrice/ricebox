# google-multi

A personal, read-first Google bot for a headless host: one CLI that reads
**Gmail** and searches a **Google Photos** library across any number of Google
accounts you own, with per-account isolation and no secrets in the repo.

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
| Gmail | OAuth `gmail.readonly` **or** IMAP + app password | OAuth is truly read-only; IMAP is the only path that onboards from a phone without Cloud Console |
| Photos | local Takeout index (SQLite) | Google removed full-library read from the Photos API in March 2025; a local index is the only way to search all history |

The tool never writes to Google. The IMAP path opens mailboxes with `EXAMINE`
(read-only select) and issues only `UID SEARCH` / `UID FETCH`; the OAuth path
requests one scope, `https://www.googleapis.com/auth/gmail.readonly`.

## Install

No dependencies beyond Python 3.10+.

```bash
git clone <this repo> google-multi
cd google-multi
./bin/google-multi --help
python3 -m unittest discover -s tests -v     # 21 tests
```

Optional: `pipx install .` exposes `google-multi` on `PATH`.

## Add an account

### Option 1 — app password (works from a phone, no Cloud project)

1. In the Google app, open **Security → 2-Step Verification** and turn it on.
2. Open <https://myaccount.google.com/apppasswords>, name the app `google-multi`,
   and copy the 16-character password.
3. Store it with mode 600 outside the repo, then register:

```bash
install -m 600 /dev/null ~/.config/google-multi-agent/oatrice-dev.password
# put the 16 characters in that file (editor of your choice), then:
./bin/google-multi auth app-password \
  --account oatrice-dev --email Oatrice.dev@gmail.com \
  --password-file ~/.config/google-multi-agent/oatrice-dev.password
```

Caveat: an app password is not scoped by Google — it can also send mail, even
though this tool only reads. Revoke it any time from the same page.

### Option 2 — OAuth `gmail.readonly` (true read-only)

Create one **Desktop** OAuth client (Google Cloud → enable Gmail API → consent
screen *Testing* with the `gmail.readonly` scope and your addresses as test
users → download JSON) and save it as
`~/.config/google-multi-agent/client_secret.json` (mode 600). Then:

```bash
./bin/google-multi auth login --account oatrice-dev --expect-email Oatrice.dev@gmail.com
```

On a phone or another machine, start the flow without a listener, approve in the
browser, and paste the redirect URL back on the host:

```bash
./bin/google-multi auth login --no-wait --account oatrice-dev
./bin/google-multi auth complete --account oatrice-dev --url '<redirect URL>'
```

Testing-mode refresh tokens expire every 7 days.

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

## Where state lives

| Path | Content | Mode |
| --- | --- | --- |
| `~/.config/google-multi-agent/tokens/<alias>.json` | OAuth tokens | 600 |
| `~/.config/google-multi-agent/accounts.json` | alias → email + app-password file path | 600 |
| `~/.config/google-multi-agent/*.password` | app passwords | 600 |
| `~/.config/google-multi-agent/client_secret.json` | OAuth client | 600 |
| `~/.local/share/google-multi-agent/photos.sqlite` | photo index | user |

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
