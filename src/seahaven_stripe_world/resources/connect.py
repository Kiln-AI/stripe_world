"""The Connect reads a non-platform account answers (D-027, QUIRKS Q-04e).

This world is one standard account with no connected accounts, so the four Connect reads the
real MCP catalogues answer what a fresh sandbox answers (recorded, cassettes
q04e_connect_reads and d027_connect_retrieve): `GET /v1/accounts`, `/v1/transfers` and
`/v1/application_fees` are empty lists, and a transfer id is "No such transfer". Nothing is
stored; the filters are accepted and match nothing. `GetAccountsAccount` is not routed (see
`tools_dev/prune_spec.py` `CONNECT_READS`).
"""

from typing import Any

import seahaven

from seahaven_stripe_world.dispatch.params import Param, ParamSpec
from seahaven_stripe_world.dispatch.resource import page_embedded
from seahaven_stripe_world.dispatch.response import Request
from seahaven_stripe_world.stripe_errors import resource_missing

__all__ = [
    "ACCOUNTS_LIST",
    "APPLICATION_FEES_LIST",
    "TRANSFERS_LIST",
    "TRANSFER_RETRIEVE",
    "list_accounts",
    "list_application_fees",
    "list_transfers",
    "retrieve_transfer",
]

ACCOUNTS_LIST = ParamSpec(
    op_id="GetAccounts", paginated=True, body=(Param(name="created", kind="range"),)
)

APPLICATION_FEES_LIST = ParamSpec(
    op_id="GetApplicationFees",
    paginated=True,
    body=(
        Param(name="charge", kind="string", max_length=5_000),
        Param(name="created", kind="range"),
    ),
)

TRANSFERS_LIST = ParamSpec(
    op_id="GetTransfers",
    paginated=True,
    body=(
        Param(name="created", kind="range"),
        Param(name="destination", kind="string", max_length=5_000),
        Param(name="transfer_group", kind="string", max_length=5_000),
    ),
)

TRANSFER_RETRIEVE = ParamSpec(op_id="GetTransfersTransfer", path=("transfer",))


def _empty(req: Request, *, url: str, object_name: str) -> dict[str, Any]:
    if req.page is None:
        raise seahaven.WorldBug(f"{url} bound without a page")
    return page_embedded([], req.page, url=url, object_name=object_name)


def list_accounts(ctx: seahaven.Ctx, req: Request) -> dict[str, Any]:
    """`GET /v1/accounts`: a non-platform account has no connected accounts."""
    return _empty(req, url="/v1/accounts", object_name="account")


def list_application_fees(ctx: seahaven.Ctx, req: Request) -> dict[str, Any]:
    """`GET /v1/application_fees`: no platform, no fees collected."""
    return _empty(req, url="/v1/application_fees", object_name="application_fee")


def list_transfers(ctx: seahaven.Ctx, req: Request) -> dict[str, Any]:
    """`GET /v1/transfers`: no connected account to transfer to."""
    return _empty(req, url="/v1/transfers", object_name="transfer")


def retrieve_transfer(ctx: seahaven.Ctx, req: Request) -> dict[str, Any]:
    """`GET /v1/transfers/{transfer}`: recorded 404, `param: transfer`."""
    raise resource_missing("transfer", req.path_params["transfer"], param="transfer", status=404)
