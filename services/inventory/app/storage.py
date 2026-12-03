"""In-memory inventory storage, pre-filled with a few sample items.

Data is reset when the service restarts. This is intentional for Phase 1;
PostgreSQL replaces this module in a later phase without changing the routes.
"""

from app.models import InventoryItem, StockUpdate

SAMPLE_ITEMS = [
    InventoryItem(item_id="item-001", name="Keyboard", quantity=50),
    InventoryItem(item_id="item-002", name="Mouse", quantity=120),
    InventoryItem(item_id="item-003", name="Monitor", quantity=15),
]


class InventoryStore:
    def __init__(self) -> None:
        self._items: dict[str, InventoryItem] = {
            item.item_id: item.model_copy() for item in SAMPLE_ITEMS
        }

    def get(self, item_id: str) -> InventoryItem | None:
        return self._items.get(item_id)

    def list_all(self) -> list[InventoryItem]:
        return list(self._items.values())

    def upsert(self, item_id: str, update: StockUpdate) -> InventoryItem:
        """Create the item, or replace it if it already exists."""
        item = InventoryItem(item_id=item_id, **update.model_dump())
        self._items[item_id] = item
        return item


_store = InventoryStore()


def get_store() -> InventoryStore:
    """FastAPI dependency. Tests replace this to get a fresh store."""
    return _store
