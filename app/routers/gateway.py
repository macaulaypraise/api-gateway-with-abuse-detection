from typing import Any

from fastapi import APIRouter, HTTPException, Request

router = APIRouter(prefix="/gateway", tags=["gateway"])


@router.get("/proxy")
async def proxy(request: Request) -> dict[str, Any]:
    """
    Represents the upstream service endpoint.
    In production this would forward to real backend services.
    All abuse detection happens in middleware before reaching here.
    """
    client_id = getattr(request.state, "client_id", "anonymous")
    request_id = getattr(request.state, "request_id", "unknown")

    return {
        "message": "Request reached upstream service",
        "client_id": client_id,
        "request_id": request_id,
    }


# ── Demo catalog (v2) ─────────────────────────────────────────────────────────
# A stand-in upstream with a sparse id space, so the evaluation harness can
# model scraping honestly: enumerating ids hits missing items (404s) and
# rarely revisits, while people browse listings and popular items. Item
# existence is deterministic; nothing is stored.

CATALOG_SIZE = 50_000
MISSING_PERCENT = 12
PAGE_SIZE = 20


def item_exists(item_id: int) -> bool:
    if not 1 <= item_id <= CATALOG_SIZE:
        return False
    # Multiplicative hash spreads the gaps evenly across the id space
    return (item_id * 2654435761) % 4294967296 % 100 >= MISSING_PERCENT


@router.get("/items")
async def list_items(page: int = 1) -> dict[str, Any]:
    page = max(1, page)
    ids: list[int] = []
    candidate = 1 + (page - 1) * PAGE_SIZE * 2  # pages skip ahead; ids are sparse
    while len(ids) < PAGE_SIZE and candidate <= CATALOG_SIZE:
        if item_exists(candidate):
            ids.append(candidate)
        candidate += 1
    return {"page": page, "items": ids}


@router.get("/items/{item_id}")
async def get_item(item_id: int) -> dict[str, Any]:
    if not item_exists(item_id):
        raise HTTPException(status_code=404, detail="Item not found")
    return {"id": item_id, "name": f"item-{item_id}"}
