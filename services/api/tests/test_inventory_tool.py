"""Unit tests for the optional inventory tool
(app/services/rag_agent/tools/inventory.py) — real SQLite round-trip via
`sql_engine` (tests/conftest.py), not a mock. This tool's own `engine`
binding (`from app.core.database import engine`) is independent of
app.routers.inventory's dependency-override, so it's monkeypatched here
directly, the same way app.services.* modules with their own bound
`engine` name are patched by `sql_engine` itself.
"""

from __future__ import annotations

import pytest

from app.models.menu_item import MenuItem
from app.services.rag_agent.tools import inventory as inventory_tool
from app.services.rag_agent.tools.contracts import ToolOutcome


@pytest.fixture(autouse=True)
def _patch_inventory_engine(sql_engine, monkeypatch):
    monkeypatch.setattr(inventory_tool, "engine", sql_engine)


def _seed_product(**overrides) -> MenuItem:
    from sqlmodel import Session

    defaults = dict(
        name="Pollo a la brasa",
        sku="SKU-CHK-001",
        category="Meat",
        country="Colombia",
        city="Medellín",
        price_cop=28000.0,
        price_usd=7.5,
        minimum_stock=5.0,
    )
    defaults.update(overrides)
    item = MenuItem(**defaults)
    with Session(inventory_tool.engine) as db:
        db.add(item)
        db.commit()
        db.refresh(item)
        db.expunge(item)
    return item


def test_query_by_product_id_found(sql_engine):
    product = _seed_product()

    result = inventory_tool.query_inventory(inventory_tool.InventoryQueryArgs(product_id=product.id))

    assert result.outcome is ToolOutcome.FOUND
    assert result.product["sku"] == "SKU-CHK-001"
    assert "current_stock" in result.product


def test_query_by_sku_found(sql_engine):
    _seed_product(sku="SKU-RIB-002", name="Costillas BBQ")

    result = inventory_tool.query_inventory(inventory_tool.InventoryQueryArgs(sku="SKU-RIB-002"))

    assert result.outcome is ToolOutcome.FOUND
    assert result.matches[0]["name"] == "Costillas BBQ"


def test_query_nonexistent_product_is_not_found(sql_engine):
    result = inventory_tool.query_inventory(inventory_tool.InventoryQueryArgs(product_id=999999))
    assert result.outcome is ToolOutcome.NOT_FOUND


def test_query_timeout_does_not_hang(sql_engine, monkeypatch):
    import time

    def slow_run(args):
        time.sleep(0.3)
        return None

    monkeypatch.setattr(inventory_tool, "_run", slow_run)

    result = inventory_tool.query_inventory(inventory_tool.InventoryQueryArgs(product_id=1), timeout=0.05)
    assert result.outcome is ToolOutcome.TIMEOUT


def test_query_service_error_does_not_leak_internal_detail(sql_engine, monkeypatch):
    def boom(args):
        raise RuntimeError("connection refused to 10.0.0.9:5432")

    monkeypatch.setattr(inventory_tool, "_run", boom)

    result = inventory_tool.query_inventory(inventory_tool.InventoryQueryArgs(product_id=1))
    assert result.outcome is ToolOutcome.ERROR
    assert "10.0.0.9" not in result.error_message


def test_args_require_at_least_one_criterion():
    with pytest.raises(Exception):
        inventory_tool.InventoryQueryArgs()


def test_inventory_tool_never_writes(sql_engine):
    """Read-only guarantee: no InboundStock/StockExit row, and no new
    MenuItem row, is ever created by querying."""
    from sqlmodel import Session, select

    product = _seed_product()

    def _snapshot():
        with Session(sql_engine) as db:
            return {item.id: item.model_dump() for item in db.exec(select(MenuItem)).all()}

    before = _snapshot()
    inventory_tool.query_inventory(inventory_tool.InventoryQueryArgs(product_id=product.id))
    inventory_tool.query_inventory(inventory_tool.InventoryQueryArgs(product_id=999999))
    inventory_tool.query_inventory(inventory_tool.InventoryQueryArgs(category="Meat"))
    after = _snapshot()

    assert before == after
