"""Read-only stock-lookup tool, backed by the real Inventory Manager
(app/routers/inventory.py / app/models/menu_item.py + inbound.py +
outbound.py) — the same computation `GET /inventory/products` and
`GET /inventory/products/{id}` use.

Optional extension (task section 6): this repo does have a real
inventory/stock manager, so this tool exists. It is independent of
incident_ticket.py — never mixes ticket and product lookups in one
contract or one call, per this package's README's "Tools" section.

Transport decision: in-process, same reasoning as incident_ticket.py —
this is the same `services/api` package, so no HTTP hop. `current_stock`
and `to_product_response` are imported straight from
app/routers/inventory.py (made public there for this reason) rather than
re-implemented — the stock formula (sum(inbound) - sum(outbound),
scoped to country/city) stays defined in exactly one place.

Only reads (`MenuItem` select, `current_stock`, `to_product_response`)
are imported — never `InboundStock`/`StockExit` inserts, so this tool
cannot register a delivery or a withdrawal.

Authorization: `GET /inventory/products`/`GET /inventory/products/{id}`
only require `require_any_user` (any authenticated user, see
app/routers/inventory.py) — no per-location or per-tenant restriction
exists for *reading* stock today (writes are more restricted: creating a
product or editing `minimum_stock` requires staff, but this tool never
calls those). Same `ToolOutcome.ACCESS_DENIED` forward-compatibility
note as incident_ticket.py applies here.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Any

from pydantic import BaseModel, ConfigDict, model_validator
from sqlmodel import Session, select

from app.core.database import engine
from app.models.menu_item import MenuItem
from app.routers.inventory import current_stock, to_product_response
from app.services.rag_agent.tools.contracts import ToolOutcome, ToolTimeoutError, run_with_timeout

logger = logging.getLogger(__name__)

MAX_SEARCH_RESULTS = 5


class InventoryQueryArgs(BaseModel):
    """Exactly the lookup `GET /inventory/products` supports: by `id`, or
    by the product's real, stored fields (`sku`/`name`/`category`/
    `country`/`city`). At least one must be given."""

    model_config = ConfigDict(str_strip_whitespace=True, extra="forbid")

    product_id: int | None = None
    sku: str | None = None
    name: str | None = None
    category: str | None = None
    country: str | None = None
    city: str | None = None

    @model_validator(mode="after")
    def _at_least_one_criterion(self) -> "InventoryQueryArgs":
        if not any(
            [self.product_id, self.sku, self.name, self.category, self.country, self.city]
        ):
            raise ValueError(
                "InventoryQueryArgs requires product_id or at least one filter "
                "(sku/name/category/country/city)"
            )
        return self


@dataclass(frozen=True, slots=True)
class InventoryQueryResult:
    outcome: ToolOutcome
    product: dict[str, Any] | None = None
    matches: list[dict[str, Any]] | None = None
    error_message: str | None = None


def _run(args: InventoryQueryArgs) -> InventoryQueryResult:
    with Session(engine) as db:
        if args.product_id is not None:
            item = db.get(MenuItem, args.product_id)
            if item is None:
                return InventoryQueryResult(outcome=ToolOutcome.NOT_FOUND)
            return InventoryQueryResult(
                outcome=ToolOutcome.FOUND, product=to_product_response(db, item).model_dump()
            )

        stmt = select(MenuItem)
        if args.sku:
            stmt = stmt.where(MenuItem.sku == args.sku)
        if args.name:
            stmt = stmt.where(MenuItem.name == args.name)
        if args.category:
            stmt = stmt.where(MenuItem.category == args.category)
        if args.country:
            stmt = stmt.where(MenuItem.country == args.country)
        if args.city:
            stmt = stmt.where(MenuItem.city == args.city)
        items = db.exec(stmt.limit(MAX_SEARCH_RESULTS)).all()

        if not items:
            return InventoryQueryResult(outcome=ToolOutcome.NOT_FOUND)
        matches = [to_product_response(db, item).model_dump() for item in items]
        return InventoryQueryResult(outcome=ToolOutcome.FOUND, matches=matches)


def query_inventory(args: InventoryQueryArgs, *, timeout: float | None = None) -> InventoryQueryResult:
    """Look up one product (or a short list of matches) with its computed
    current stock, through the real Inventory Manager. Never raises for
    "not found" or for an infrastructure failure."""
    try:
        return run_with_timeout(lambda: _run(args), timeout=timeout)
    except ToolTimeoutError:
        return InventoryQueryResult(outcome=ToolOutcome.TIMEOUT, error_message="Inventory lookup timed out")
    except PermissionError as exc:  # unreachable today — see module docstring
        return InventoryQueryResult(outcome=ToolOutcome.ACCESS_DENIED, error_message=str(exc))
    except Exception:
        logger.exception("query_inventory failed for args=%r", args.model_dump(exclude_none=True))
        return InventoryQueryResult(
            outcome=ToolOutcome.ERROR,
            error_message="The inventory system could not be reached right now",
        )
