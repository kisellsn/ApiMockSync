# STATEFUL_STORE
class _MockStore:
    """In-memory collections for stateful mock behaviour (reset: POST /__mock/reset)."""

    def __init__(self) -> None:
        self.reset()

    def reset(self) -> None:
        self._items: dict[str, dict[str, dict]] = {}
        self._seq: dict[str, int] = {}

    def list(self, coll: str) -> list:
        return list(self._items.get(coll, {}).values())

    def create(self, coll: str, data: dict) -> dict:
        items = self._items.setdefault(coll, {})
        item = dict(data)
        if "id" not in item:
            n = self._seq.get(coll, 0) + 1
            while str(n) in items:
                n += 1
            self._seq[coll] = n
            item["id"] = n
        items[str(item["id"])] = item
        return item

    def get(self, coll: str, key: str) -> dict:
        item = self._items.get(coll, {}).get(key)
        if item is None:
            raise HTTPException(status_code=404, detail="Not found")
        return item

    def update(self, coll: str, key: str, data: dict) -> dict:
        item = self.get(coll, key)
        item.update(data)
        return item

    def delete(self, coll: str, key: str) -> None:
        self.get(coll, key)
        del self._items[coll][key]


store = _MockStore()


@app.post("/__mock/reset", status_code=204, include_in_schema=False)
async def _mock_reset() -> Response:
    store.reset()
    return Response(status_code=204)
