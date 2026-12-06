# ricebox roadmap

ricebox is a **read-only personal data gateway and index**. It returns evidence
with provenance and never writes to the source, stores notes, or replaces agent
memory. The chat agent reasons; ricebox retrieves.

Tracking:

- Milestone `v0.3 - Local search`
- Milestone `v0.4 - Protocol and sources`

## v0.1 — shipped

- Multi-account Gmail: OAuth `gmail.readonly` and IMAP app-password fallback.
- Google Photos Takeout index: SQLite, EXIF, sidecar timestamps.
- CLI: `auth`, `gmail`, `photos`; every row tagged with its alias.
- OpenBot skill at `skills/google-multi/SKILL.md`.

## v0.2 — in progress

Goal: adding an account is one login, not one app password.

- OAuth-first onboarding: one Desktop client serves every Google account.
- Registry v2: one `provider` per alias, reads v1 files, writes v2.
- `accounts list` and `auth status --check` (real read-only probe).
- Docs for production vs testing token lifetime.
- 26 unit tests.

Exit criteria: an account can be added with `auth login` alone; status reports
`ok`; no secret is stored in the repo.

## v0.3 — local search

Goal: answer cross-account questions without calling Google for every query.

- [#1](https://gitlab.com/oatricedev/ricebox/-/work_items/1) GitLab CI for tests
  and syntax checks.
- [#2](https://gitlab.com/oatricedev/ricebox/-/work_items/2) Local Gmail index
  with SQLite FTS5 and incremental sync.
- [#3](https://gitlab.com/oatricedev/ricebox/-/work_items/3) Attachment metadata
  index for receipts and invoices.
- [x] [#4](https://gitlab.com/oatricedev/ricebox/-/work_items/4) Incremental Photos
  index with content hashes and moved-file handling.
- [x] [#5](https://gitlab.com/oatricedev/ricebox/-/work_items/5) `doctor` command for
  credentials, databases, permissions, and disk.

Exit criteria:

- `gmail search --local --account all --query ...` works offline.
- Re-running `index sync` and `photos index` is idempotent.
- `doctor` gives one redacted health report.
- CI is green on `main`.

## v0.4 — protocol and sources

Goal: let MCP clients use the same backend, and cover the next personal source.

- [#6](https://gitlab.com/oatricedev/ricebox/-/work_items/6) Read-only
  `ricebox mcp` stdio server.
- [x] [#7](https://gitlab.com/oatricedev/ricebox/-/work_items/7) Read-only Google
  Drive adapter: `drive search|index|get`, `drive.sqlite`, opt-in
  `auth login --source drive`.

Exit criteria:

- An MCP client can search mail and photos with account attribution.
- Drive search works with `drive.readonly` and does not widen existing Gmail
  scopes.
- The CLI remains the source of truth; the MCP layer is a thin adapter.

## Later / optional

- Calendar and Contacts adapters.
- Unified `search --source all`.
- Local embeddings for semantic search (no cloud calls).
- Encrypted config directory that survives a host rebuild.

## Non-goals

- Sending, deleting, labelling, or uploading anything.
- Notes, work logs, ideas, or a second brain — that is Cerebro.
- Chat memory or preferences — that is OpenBot memory.
- Multi-user or SaaS operation.
- Scraping arbitrary websites or holding browser sessions.
- Acting as a gateway for Cerebro; notes stay direct between the agent and the
  Cerebro repo.
