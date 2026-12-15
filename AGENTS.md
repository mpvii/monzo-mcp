# AGENTS.md — monzo-mcp

An MCP server over the Monzo Developer API: read tools for accounts, balance,
pots, transactions, spending, webhooks and receipts, plus gated write tools for
the API's write surface (pot moves, transaction metadata, feed items, webhooks,
receipts, attachments), using one person's own token.

## Rules

1. **Writes are gated.** Reads use `client.get()`. Mutating verbs
   (`post_form`, `put_form`, `patch_form`, `put_json`, `delete`) are a closed
   set of named methods — never a generic `request` — and are called only by
   the write plans in `writes.py`, each through `write_gate.run(..., confirm=...)`.
   Every write tool is a dry-run preview unless `confirm=true` is literally
   passed; a preview must not perform a non-GET request, and a confirmed write
   reads the record back where the API lets it. There is no payment endpoint in
   the Developer API; do not invent one. `attach_file` only uploads an allowed
   image/PDF and must never read a file the user did not choose.
2. **Money is minor units.** Monzo returns 64-bit integers in the currency's
   minor unit (pence for GBP); debits are negative. Every money value is
   returned as `<name>_minor` plus `<name>_formatted` and the ISO currency —
   never a bare float. Do not divide by 100 into an unlabelled number.
3. **Times are RFC 3339 UTC.** The tool boundary accepts `YYYY-MM-DD` (midnight
   UTC; the next midnight for an exclusive `until`/`before` end). A bare
   timestamp without a timezone is refused — never assumed local.
4. **Don't guess an account.** `account_id` is optional only when there is
   exactly one open account; with several open accounts the error names every
   choice. `default_account_id` is null unless exactly one account is open.
5. **Secrets live in the Keychain only.** The token blob (access token, refresh
   token, confidential client id/secret, expiry) is one macOS generic-password
   item (`monzo-mcp` / `token`). No token in the repo, a log, a summary or a
   tool response. `status` reports metadata only. `MONZO_ACCESS_TOKEN` is a
   process-only override that stores nothing.
6. **Refresh is one-time.** Monzo invalidates the old access token when it
   mints a new one, so a refresh writes the rotated pair back to the Keychain
   immediately. Refresh only when within 60s of expiry.
7. **OAuth needs a confidential client.** Only confidential clients get a
   refresh token; the redirect URI must be localhost http so the CLI's callback
   listener can catch it. Non-localhost URIs are refused with a clear message.
8. **Curated shapes.** `shape.py` returns the fields an assistant needs, not the
   raw response; unknown fields are dropped. `spending` excludes declined
   transactions from spend and top-up loads from received, and reports
   `truncated: true` if it hit the 2,000-transaction page cap.
9. **Errors are values at the tool boundary.** `_guarded` turns missing/expired
   auth, API errors and bad arguments into `{"error": ...}` (with a `hint` and
   HTTP `status` where useful) rather than raising through the MCP client.
10. **Tests never touch the network or the real Keychain.** `httpx.MockTransport`
    serves fixture responses; an in-memory Keychain fixture shadows the module
    functions. No real account ids, tokens or transaction data in the repo.

## Layout

```
src/monzo_mcp/server.py    tools (bare suffixes under MCPServer("monzo")) and CLI
src/monzo_mcp/service.py   GET operations, account resolution, spending aggregation
src/monzo_mcp/writes.py    gated write plans (preview by default, confirm=true applies)
src/monzo_mcp/write_gate.py the preview/confirm shape every write tool follows
src/monzo_mcp/shape.py     money/time helpers and curated shapes
src/monzo_mcp/client.py    client with named read/write verbs and error types
src/monzo_mcp/auth.py      OAuth flow, stored blob, refresh, playground token
src/monzo_mcp/keychain.py  macOS Keychain access
tests/                     unit tests for shape, client, service, auth, writes, tools
```

## Checks

```sh
uv run ruff check . && uv run ruff format --check . && uv run pytest
```
