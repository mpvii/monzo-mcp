"""MCP server and CLI for Monzo.

Read tools (GET only): accounts, balance, pots, transactions, spending,
webhooks and receipts. Write tools cover the Monzo Developer API's write
surface — pot deposit/withdraw, transaction annotation, feed item, webhook
register/delete, receipt create/delete, attachment upload/register/deregister.
Every write tool is a dry-run preview until the same call repeats with
``confirm=true``; there is no payment endpoint in the Developer API, so nothing
here can move money out of the account. Only ``monzo-mcp login`` / ``token`` /
``logout`` change local state (the macOS Keychain item), and those are CLI
commands, not MCP tools.
"""

from __future__ import annotations

import argparse
import getpass
import json
import sys
from collections.abc import Callable
from typing import Any

from mcp.server import MCPServer

from . import __version__, auth, keychain, service, writes
from .client import MonzoClient, MonzoError, NotAuthorized

INSTRUCTIONS = """\
Access to the signed-in user's Monzo accounts through the Monzo Developer API.

- Money is minor units: every amount carries `_minor` (integer pence for GBP)
  and `_formatted` plus the currency. Debits are negative. Never re-round it
  by hand.
- Call `monzo_status` (flat name: `status`) first. If it reports
  `signed_in: false`, tell the user to run `monzo-mcp login` (OAuth, refreshable)
  or `monzo-mcp token <api-playground-access-token>` in a terminal.
- `account_id` is optional when the user has exactly one open account; with
  several open accounts the error lists them so the user can choose.
- Times accept `YYYY-MM-DD` (whole day, UTC) or RFC 3339 with a timezone.
- Read tools: status, whoami, accounts, balance, transactions, transaction,
  pots, spending, webhooks_list, receipt_get.
- Write tools: pot_deposit, pot_withdraw, annotate_transaction, create_feed_item,
  register_webhook, delete_webhook, create_receipt, delete_receipt,
  register_attachment, deregister_attachment, attach_file.
- EVERY write tool is dry-run by default: the first call returns
  `{dry_run: true, would_<verb>: {...}, note: ...}` and writes nothing. Only
  repeat the same call with `confirm=true` after the user has agreed to the
  exact payload shown in the preview. Re-read the result after a confirmed
  write rather than assuming it; failure comes back as `{error: ...}`.
- The Developer API has no outbound payment or bank-transfer endpoint. Pot
  moves only move between the user's own account and pots. Attaching a local
  file uploads it to Monzo; pass only a file the user chose.
"""

mcp = MCPServer("monzo", version=__version__, instructions=INSTRUCTIONS)


def _client() -> MonzoClient:
    return MonzoClient(auth.access_token())


def _guarded(fn: Callable[..., dict[str, Any]], *args: Any, **kwargs: Any) -> dict[str, Any]:
    try:
        with _client() as client:
            return fn(client, *args, **kwargs)
    except auth.NotSignedIn as exc:
        return {
            "error": str(exc),
            "hint": (
                "run `monzo-mcp login` (OAuth, refreshable) or "
                "`monzo-mcp token <api-playground-access-token>` and retry"
            ),
        }
    except auth.AuthError as exc:
        return {"error": str(exc), "hint": "run `monzo-mcp login` and retry"}
    except NotAuthorized as exc:
        return {
            "error": str(exc),
            "hint": ("run `monzo-mcp login` (or `monzo-mcp token <access-token>`) and retry"),
        }
    except MonzoError as exc:
        out: dict[str, Any] = {"error": str(exc)}
        if exc.status is not None:
            out["status"] = exc.status
        return out
    except (keychain.KeychainError, ValueError) as exc:
        return {"error": str(exc)}


# --------------------------------------------------------------------------- #
# MCP tools (bare suffixes: OpenCode reads `monzo.status`, a flat client
# reads `monzo_status`, never a doubled prefix)
# --------------------------------------------------------------------------- #


@mcp.tool()
def status() -> dict[str, Any]:
    """Whether a Monzo token is stored, when it expires and if it can refresh.

    Also makes a best-effort /ping/whoami call so `authenticated` reflects the
    live API, not just the local file. Reports no token material.
    """
    out = auth.status()
    if out.get("signed_in"):
        try:
            with _client() as client:
                out = {**out, "authenticated": True, "whoami": service.whoami(client)}
        except Exception as exc:  # noqa: BLE001 - status must never crash a client
            out = {**out, "authenticated": False, "whoami_error": str(exc)}
    return out


@mcp.tool()
def whoami() -> dict[str, Any]:
    """Monzo /ping/whoami: which user and OAuth client this token belongs to."""
    return _guarded(service.whoami)


@mcp.tool()
def accounts() -> dict[str, Any]:
    """The user's Monzo accounts (id, description, type, currency, closed).

    When exactly one account is open it is reported as `default_account_id`;
    with several open accounts that is null and `account_id` must be passed to
    the tools that need one.
    """
    return _guarded(service.accounts)


@mcp.tool()
def balance(account_id: str | None = None) -> dict[str, Any]:
    """Available balance, total balance (including pots) and spend today.

    `account_id` defaults to the only open account.
    """
    return _guarded(service.balance, account_id)


@mcp.tool()
def transactions(
    account_id: str | None = None,
    since: str | None = None,
    before: str | None = None,
    limit: int = 25,
) -> dict[str, Any]:
    """List transactions, newest first as Monzo returns them.

    `since` is an RFC 3339 timestamp, `YYYY-MM-DD`, or a transaction id;
    `before` is a timestamp or date (exclusive). `limit` is 1-100. Amounts are
    minor units with debits negative. Merchant details are expanded inline.
    Monzo only allows history older than 90 days if fetched within 5 minutes of
    authorising the token (a reconnect fixes a 403).
    """
    return _guarded(service.transactions, account_id, since, before, limit)


@mcp.tool()
def transaction(transaction_id: str) -> dict[str, Any]:
    """One transaction by id (`tx_...`), with the merchant expanded."""
    return _guarded(service.transaction, transaction_id)


@mcp.tool()
def pots(account_id: str | None = None, include_deleted: bool = False) -> dict[str, Any]:
    """Savings pots for the account (name, balance, and goal when set).

    Deleted pots are hidden unless `include_deleted=true`.
    """
    return _guarded(service.pots, account_id, include_deleted)


@mcp.tool()
def spending(
    since: str,
    until: str | None = None,
    account_id: str | None = None,
) -> dict[str, Any]:
    """Spend summary for a window: total spent/received/net and by category.

    `since` and `until` accept `YYYY-MM-DD` or RFC 3339; a date `until` covers
    that whole day. Declined transactions are counted separately and excluded
    from spend; top-up loads are excluded from received. Computed from the
    transactions endpoint (up to 2,000 in the window; `truncated` says so).
    """
    return _guarded(service.spending, since, until, account_id)


# --------------------------------------------------------------------------- #
# Write tools (preview by default; confirm=true applies)
# --------------------------------------------------------------------------- #


@mcp.tool()
def pot_deposit(
    pot_id: str,
    amount_minor: int,
    source_account_id: str | None = None,
    dedupe_id: str | None = None,
    confirm: bool = False,
) -> dict[str, Any]:
    """Move money from the account into a savings pot. Dry-run unless confirm=true.

    `amount_minor` is a positive integer in pence. The preview shows the pot,
    its current balance and the exact PUT request. Reuse `dedupe_id` to make a
    retry idempotent; one is generated and shown if omitted.
    """
    return _guarded(writes.pot_deposit, pot_id, amount_minor, source_account_id, dedupe_id, confirm)


@mcp.tool()
def pot_withdraw(
    pot_id: str,
    amount_minor: int,
    destination_account_id: str | None = None,
    dedupe_id: str | None = None,
    confirm: bool = False,
) -> dict[str, Any]:
    """Move money from a savings pot back to the account. Dry-run unless confirm=true.

    `amount_minor` is a positive integer in pence. Pots with added security
    cannot be withdrawn through the API. The preview shows the pot, its current
    balance and the exact PUT request.
    """
    return _guarded(
        writes.pot_withdraw, pot_id, amount_minor, destination_account_id, dedupe_id, confirm
    )


@mcp.tool()
def annotate_transaction(
    transaction_id: str,
    metadata: dict[str, str],
    confirm: bool = False,
) -> dict[str, Any]:
    """Set metadata keys on a transaction (e.g. {"notes": "Dinner"}). Dry-run unless confirm=true.

    Values are strings; an empty string deletes a key. Setting the `notes` key
    updates the transaction's top-level notes. Confirmed calls read the
    transaction back and return its shaped record.
    """
    return _guarded(writes.annotate_transaction, transaction_id, metadata, confirm)


@mcp.tool()
def create_feed_item(
    title: str,
    image_url: str,
    body: str | None = None,
    url: str | None = None,
    account_id: str | None = None,
    confirm: bool = False,
) -> dict[str, Any]:
    """Post a basic card into the Monzo app feed. Dry-run unless confirm=true.

    `image_url` is required by the API for a basic feed item; `body` and `url`
    (the tap target) are optional.
    """
    return _guarded(writes.create_feed_item, title, image_url, body, url, account_id, confirm)


@mcp.tool()
def webhooks_list(account_id: str | None = None) -> dict[str, Any]:
    """Webhooks registered for the account (id, account_id, url)."""
    return _guarded(writes.webhooks_list, account_id)


@mcp.tool()
def register_webhook(
    url: str,
    account_id: str | None = None,
    confirm: bool = False,
) -> dict[str, Any]:
    """Register a webhook URL. Dry-run unless confirm=true.

    Monzo will POST every transaction.created event on the account to this URL.
    Confirmed calls read the webhook list back and return the registered hook.
    """
    return _guarded(writes.register_webhook, url, account_id, confirm)


@mcp.tool()
def delete_webhook(
    webhook_id: str,
    account_id: str | None = None,
    confirm: bool = False,
) -> dict[str, Any]:
    """Delete a webhook by id. Dry-run unless confirm=true."""
    return _guarded(writes.delete_webhook, webhook_id, account_id, confirm)


@mcp.tool()
def receipt_get(external_id: str) -> dict[str, Any]:
    """Retrieve a transaction receipt by its external_id."""
    return _guarded(writes.receipt_get, external_id)


@mcp.tool()
def create_receipt(
    transaction_id: str,
    external_id: str,
    total_minor: int,
    currency: str,
    items: list[dict[str, Any]],
    taxes: list[dict[str, Any]] | None = None,
    payments: list[dict[str, Any]] | None = None,
    merchant: dict[str, Any] | None = None,
    confirm: bool = False,
) -> dict[str, Any]:
    """Create or replace a receipt (itemised) on a transaction. Dry-run unless confirm=true.

    Amounts in `total_minor` and each item's `amount` are minor units (pence).
    Each item needs `description` and `amount` (optionally `quantity`, `unit`,
    `currency`, `tax`). `external_id` is the idempotency key: re-sending replaces
    the receipt. Confirmed calls read the receipt back.
    """
    return _guarded(
        writes.create_receipt,
        transaction_id,
        external_id,
        total_minor,
        currency,
        items,
        taxes,
        payments,
        merchant,
        confirm,
    )


@mcp.tool()
def delete_receipt(external_id: str, confirm: bool = False) -> dict[str, Any]:
    """Delete a receipt by its external_id. Dry-run unless confirm=true."""
    return _guarded(writes.delete_receipt, external_id, confirm)


@mcp.tool()
def register_attachment(
    transaction_id: str,
    file_url: str,
    file_type: str,
    confirm: bool = False,
) -> dict[str, Any]:
    """Register an already-uploaded file_url as an attachment on a transaction.

    Dry-run unless confirm=true. Use `attach_file` to upload a local file and
    register it in one step.
    """
    return _guarded(writes.register_attachment, transaction_id, file_url, file_type, confirm)


@mcp.tool()
def deregister_attachment(attachment_id: str, confirm: bool = False) -> dict[str, Any]:
    """Deregister an attachment by its id. Dry-run unless confirm=true."""
    return _guarded(writes.deregister_attachment, attachment_id, confirm)


@mcp.tool()
def attach_file(
    file_path: str,
    transaction_id: str,
    file_type: str | None = None,
    confirm: bool = False,
) -> dict[str, Any]:
    """Upload a local receipt image/PDF to Monzo and attach it to a transaction.

    Dry-run unless confirm=true. The file must exist and be one of png, jpeg,
    gif, webp or pdf; the type is guessed from the extension unless given. A
    confirmed call uploads to Monzo's storage, registers the attachment and
    returns the attachment. Only pass a file the user chose.
    """
    return _guarded(writes.attach_file, file_path, transaction_id, file_type, confirm)


# --------------------------------------------------------------------------- #
# CLI
# --------------------------------------------------------------------------- #


def _print(data: Any) -> None:
    print(json.dumps(data, indent=2, ensure_ascii=False))


def _read_token(args: argparse.Namespace) -> str:
    if args.access_token and not args.stdin:
        return args.access_token
    if sys.stdin.isatty():
        return getpass.getpass("Monzo access token: ")
    return sys.stdin.readline().strip()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="monzo-mcp",
        description="Monzo MCP server: accounts, pots, transactions and gated writes on stdio.",
    )
    sub = parser.add_subparsers(dest="command")

    sub.add_parser("serve", help="run the MCP server on stdio (default)")

    p_login = sub.add_parser("login", help="OAuth redirect sign-in (refreshable token)")
    p_login.add_argument("--client-id", default=None)
    p_login.add_argument("--client-secret", default=None)
    p_login.add_argument("--redirect-uri", default=None)
    p_login.add_argument("--timeout", type=int, default=300)
    p_login.add_argument("--no-browser", action="store_true", help="print the URL only")

    p_token = sub.add_parser(
        "token", help="store an API playground access token (no refresh, expires in hours)"
    )
    p_token.add_argument("access_token", nargs="?", default=None)
    p_token.add_argument("--stdin", action="store_true", help="read the token from stdin")

    sub.add_parser("status", help="show the stored token state (no secret)")
    sub.add_parser("logout", help="remove the stored token from the Keychain")

    args = parser.parse_args(argv)

    if args.command in (None, "serve"):
        mcp.run(transport="stdio")
        return 0

    if args.command == "login":

        def show_url(url: str) -> None:
            print("Open this URL, sign in to Monzo and approve the request in the app:")
            print(url)
            sys.stdout.flush()

        try:
            result = auth.login(
                client_id=args.client_id,
                client_secret=args.client_secret,
                redirect_uri=args.redirect_uri,
                timeout=float(args.timeout),
                open_browser=not args.no_browser,
                on_url=show_url,
            )
        except (auth.AuthError, auth.NotSignedIn, keychain.KeychainError) as exc:
            print(f"monzo-mcp login: {exc}", file=sys.stderr)
            return 1
        _print(result)
        return 0

    if args.command == "token":
        token = _read_token(args)
        try:
            result = auth.store_access_token(token)
        except (auth.AuthError, keychain.KeychainError) as exc:
            print(f"monzo-mcp token: {exc}", file=sys.stderr)
            return 1
        _print(result)
        return 0

    if args.command == "status":
        out = auth.status()
        _print(out)
        if out.get("signed_in") and out.get("source") == "keychain":
            try:
                with _client() as client:
                    _print({"whoami": service.whoami(client)})
            except Exception as exc:  # noqa: BLE001 - status is informative only
                _print({"whoami_error": str(exc)})
        return 0

    if args.command == "logout":
        try:
            removed = auth.logout()
        except keychain.KeychainError as exc:
            print(f"monzo-mcp logout: {exc}", file=sys.stderr)
            return 1
        _print({"removed": removed})
        return 0

    return 0


if __name__ == "__main__":
    sys.exit(main())
