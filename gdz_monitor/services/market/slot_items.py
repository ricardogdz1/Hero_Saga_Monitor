"""Nome e descrição das cartas/encantamentos que ocupam os slots de um item à venda."""
from __future__ import annotations

import threading
from typing import Callable, Dict, Optional

# A descrição de um item não muda durante o uso: cada ID é lido do site uma vez.
_info_cache: Dict[int, dict] = {}
_info_lock = threading.Lock()


def _fetch_details(item_id: int) -> dict:
    from gdz_monitor.services.market.stores_scraper import HerosagaScraper

    return HerosagaScraper().get_item_details(str(item_id))


def load_slot_item_info(
    item_id: int, *, fetch_details_fn: Optional[Callable[[int], dict]] = None
) -> dict:
    """``{"ok", "id", "name", "description"}``; falha não é guardada (tenta de novo depois)."""
    iid = int(item_id)
    with _info_lock:
        hit = _info_cache.get(iid)
    if hit:
        return dict(hit)
    details = (fetch_details_fn or _fetch_details)(iid) or {}
    name = str(details.get("item_card_title") or "").strip()
    description = str(details.get("item_description") or "").strip()
    if details.get("error") or not (name or description):
        return {"ok": False, "id": iid, "error": "Não foi possível carregar a descrição."}
    info = {"ok": True, "id": iid, "name": name or f"Item {iid}", "description": description}
    with _info_lock:
        _info_cache[iid] = info
    return dict(info)
