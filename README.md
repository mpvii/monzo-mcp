# monzo-mcp

Read and gated-write access to your **Monzo** accounts — balance, pots,
transactions, spending, plus the Developer API's write surface — through an MCP
server, so an agent can answer "what did I spend this month?" without you
opening the app, or annotate a transaction / move money between your own pots
when you explicitly confirm it.

> **Unofficial.** Monzo publishes no MCP server. This speaks Monzo's own
> Developer API (`https://api.monzo.com`) with a token you authorise yourself.
> It is for your own account (Monzo's Developer API is explicitly personal-use
> and whitelisted), not a public app, and is not endorsed by Monzo.

## Writes are gated: preview, then confirm

Read tools are GET-only. Every write tool is a **dry run by default**: the first
call validates the plan against the current state, returns it as
`{dry_run: true, would_<verb>: {...}, note: ...}` and touches nothing. Only
repeating the same call with **`confirm=true`** performs the write, and it then
reads the record back where the API allows it.

The client exposes only named verbs (`get`, `post_form`, `put_form`,
`patch_form`, `put_json`, `delete`) — no generic request escape hatch — and the
mutating verbs are called only by the gated write plans in `writes.py`. A test
asserts a write tool's default call makes no non-GET request.

What the Monzo Developer API lets you write, and therefore what this server can:

- **Pots** — `pot_deposit`, `pot_withdraw` between your own account and pot
  (positive integer pence, idempotent `dedupe_id`). Pots with added security
  cannot be withdrawn via the API.
- **Transactions** — `annotate_transaction` (string metadata, e.g. `notes`;
  empty string deletes a key).
- **Feed** — `create_feed_item` (a card in the Monzo app feed).
- **Webhooks** — `webhooks_list`, `register_webhook`, `delete_webhook`.
- **Receipts** — `receipt_get`, `create_receipt` (idempotent on `external_id`),
  `delete_receipt`.
- **Attachments** — `attach_file` (uploads a local png/jpeg/gif/webp/pdf to
  Monzo's storage and registers it on a transaction), `register_attachment`,
  `deregister_attachment`.

There is **no outbound payment or bank-transfer endpoint** in this API: nothing
here can move money out of your account. Pot moves only move between your own
account and your own pots.

The only other things that change state are CLI commands that touch this Mac's
Keychain (`login`, `token`, `logout`).

## Tools

| Tool (OpenCode: `monzo.<name>`) | What it returns |
| --- | --- |
| `status` | signed in? token expiry, whether it can refresh, live `/ping/whoami` |
| `whoami` | user id and OAuth client id |
| `accounts` | accounts (id, description, type, currency, closed) and `default_account_id` when there is exactly one open one |
| `balance` | available balance, total balance (includes pots), spend today |
| `transactions` | list, newest first, `since`/`before`/`limit` (1–100), merchant expanded |
| `transaction` | one transaction by `tx_...` id |
| `pots` | savings pots with balances (and goals where set); deleted hidden by default |
| `spending` | totals spent/received/net and by category for a window, declined excluded |
| `webhooks_list` | webhooks registered on the account |
| `receipt_get` | a receipt by `external_id` |
| `pot_deposit` | **gated** move account → pot (`amount_minor`, optional `dedupe_id`) |
| `pot_withdraw` | **gated** move pot → account |
| `annotate_transaction` | **gated** set string metadata keys on a transaction |
| `create_feed_item` | **gated** basic card in the Monzo app feed |
| `register_webhook` | **gated** register a webhook URL (Monzo POSTs every transaction event) |
| `delete_webhook` | **gated** delete a webhook by id |
| `create_receipt` | **gated** create/replace a receipt (minor-unit totals and items) |
| `delete_receipt` | **gated** delete a receipt by `external_id` |
| `register_attachment` | **gated** register an already-uploaded `file_url` on a transaction |
| `deregister_attachment` | **gated** deregister an attachment by id |
| `attach_file` | **gated** upload a local image/PDF to Monzo and attach it to a transaction |

`account_id` is optional when you have one open account; with several open
accounts the tool refuses to guess and lists the choices.

**Money is minor units.** Every amount is returned as `<name>_minor` (an
integer; pence for GBP) plus `<name>_formatted` and the ISO currency. Debits are
negative.

**Times** accept `YYYY-MM-DD` (whole day, UTC) or RFC 3339 with a timezone. A
date `until`/`before` covers that whole day.

## Sign in

Two ways:

### 1. OAuth (recommended — refreshable)

Create a **confidential** client at <https://developers.monzo.com> with the
redirect URL `http://localhost:8766/callback`. Then:

```sh
uv run monzo-mcp login --client-id <CLIENT_ID> --client-secret <CLIENT_SECRET>
```

A browser opens at `auth.monzo.com`; sign in and approve the request in the
Monzo app (Strong Customer Authentication sends a push). The CLI catches the
callback on `localhost:8766`, exchanges the code, and stores the access token,
refresh token and client credentials in the **macOS Keychain**. The refresh
token is rotated and re-saved whenever the access token is about to expire.

`--redirect-uri` / `MONZO_REDIRECT_URI` lets you use a different localhost port
(match it in the developer console). `MONZO_CLIENT_ID` / `MONZO_CLIENT_SECRET`
are the env equivalents of the flags.

### 2. API playground token (quick, expires in hours)

Grab an access token from the API playground at
<https://developers.monzo.com> and store it:

```sh
uv run monzo-mcp token <ACCESS_TOKEN>     # or: monzo-mcp token --stdin
```

It is verified against `/ping/whoami` and stored in the Keychain. It expires
after a few hours and cannot be refreshed — re-run `token` or switch to OAuth.

```sh
uv run monzo-mcp status     # signed in? expiry? can it refresh?
uv run monzo-mcp logout     # remove the Keychain item
```

`MONZO_ACCESS_TOKEN` overrides the Keychain for a one-off smoke test and stores
nothing.

## Install

```sh
uv sync
```

Requires macOS (Keychain) and Python 3.11+. The package installs the
`monzo-mcp` console script; the MCP server runs on stdio by default
(`monzo-mcp serve`). Register it in your MCP client as:

```json
{
  "mcp": {
    "monzo": {
      "type": "local",
      "command": ["/path/to/monzo-mcp/.venv/bin/monzo-mcp"]
    }
  }
}
```

## Notes and limits

- **90-day history window.** After you authorise, Monzo lets a client fetch the
  full transaction history for 5 minutes; after that only the last 90 days.
  `spending` over an older window may therefore come back empty or short — the
  API's own behaviour, not this server.
- **Pagination.** `spending` pages back through `/transactions` by `before`
  timestamp, up to 2,000 transactions (20 pages); it reports
  `truncated: true` if it stopped at the cap.
- **Rate limits.** Monzo answers 429 when you overdo it; the tool surfaces that
  as `{"error": ..., "status": 429}`.
- **No secrets in output.** `status` and every tool response report no token
  material; the Keychain item is the only place a token is stored.
- **`attach_file` uploads to Monzo's storage.** It only accepts png/jpeg/gif/
  webp/pdf, and a confirmed call sends the bytes to the URL Monzo hands back.
  Pass only a file the user chose.
- **Preview is not a lock.** The confirm gate is enforced by the tool boundary
  (`confirm` must be exactly `true`), but a model that ignores the preview can
  still confirm its own call. Read the preview before saying yes.

## Layout

```
src/monzo_mcp/server.py    MCP tool definitions and CLI (serve/login/token/status/logout)
src/monzo_mcp/service.py   read operations over the client: accounts, balance, pots, transactions, spending
src/monzo_mcp/writes.py    gated write plans: preview by default, apply on confirm=true
src/monzo_mcp/write_gate.py the preview/confirm shape every write tool follows
src/monzo_mcp/shape.py     minor-unit money, UTC time normalising, curated object shapes
src/monzo_mcp/client.py    Monzo API client with a small closed set of named verbs
src/monzo_mcp/auth.py      OAuth redirect flow, token store, refresh, playground token
src/monzo_mcp/keychain.py  macOS Keychain item for the token blob
tests/                     shape, client, service, auth and tool tests (no live API, no real Keychain)
```
