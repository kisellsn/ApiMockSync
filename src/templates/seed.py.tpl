@app.post("/__mock/seed", include_in_schema=False)
async def _mock_seed(data: dict[str, list[dict[str, Any]]]) -> dict:
    """Loads test data: {"/users": [{...}, {...}], "/orders": [...]}."""
    for coll, items in data.items():
        for item in items:
            store.create("/" + coll.strip("/"), item)
    return {coll: len(store.list("/" + coll.strip("/"))) for coll in data}
