"""
Histórico de preços ANUNCIADOS (lojas abertas) — substitui o histórico de vendas
que o site deixou de expor.

Cada vez que o app consulta as lojas de um item, guarda uma "foto" resumida por
moeda: menor preço, mediana, maior, nº de anúncios e quantidade total à venda.
Fotos muito próximas (``MIN_GAP_MINUTES``) substituem a anterior, para não
inflar o banco quando a mesma tela é atualizada várias vezes.
"""
from __future__ import annotations

import logging
from datetime import datetime, timedelta
from statistics import median
from typing import Dict, List, Optional

from gdz_monitor.adapters import persistence

logger = logging.getLogger(__name__)

MIN_GAP_MINUTES = 15
RETENTION_DAYS = 90
CURRENCIES = ("zeny", "rmt", "hero_points")


def listing_currency(sale_type) -> str:
    st = str(sale_type or "zeny").lower()
    if "rmt" in st:
        return "rmt"
    if "rops" in st or ("hero" in st and "point" in st) or st == "hp":
        return "hero_points"
    return "zeny"


def _num(v, default=0.0) -> float:
    try:
        return float(v)
    except (TypeError, ValueError):
        return default


def snapshot_from_stores(stores: List[dict], now: Optional[datetime] = None) -> dict:
    """Resumo por moeda dos anúncios. Itens +refino/com carta são ignorados
    quando há anúncios do item "limpo" (senão distorcem a mediana)."""
    by_cur: Dict[str, List[dict]] = {}
    for s in stores or []:
        price = _num(s.get("price"))
        if price <= 0:
            continue
        by_cur.setdefault(listing_currency(s.get("sale_type")), []).append(s)

    out: Dict[str, dict] = {}
    for cur, rows in by_cur.items():
        base = [r for r in rows if int(_num(r.get("refinement"))) == 0 and int(_num(r.get("cards"))) == 0]
        rows = base or rows
        prices = sorted(_num(r.get("price")) for r in rows)
        qty = sum(max(1, int(_num(r.get("quantity") or r.get("amount"), 1))) for r in rows)
        out[cur] = {
            "min": prices[0],
            "med": float(median(prices)),
            "max": prices[-1],
            "n": len(prices),
            "q": qty,
        }
    ts = (now or datetime.now()).isoformat(timespec="seconds")
    return {"t": ts, "c": out}


def _parse_ts(s) -> Optional[datetime]:
    try:
        return datetime.fromisoformat(str(s))
    except (TypeError, ValueError):
        return None


def append_snapshot(
    snaps: List[dict],
    snap: dict,
    *,
    min_gap_minutes: int = MIN_GAP_MINUTES,
    retention_days: int = RETENTION_DAYS,
) -> List[dict]:
    out = [s for s in (snaps or []) if isinstance(s, dict) and _parse_ts(s.get("t"))]
    new_t = _parse_ts(snap.get("t")) or datetime.now()
    if out:
        last_t = _parse_ts(out[-1]["t"])
        if last_t and abs((new_t - last_t).total_seconds()) < min_gap_minutes * 60:
            out[-1] = snap
        else:
            out.append(snap)
    else:
        out.append(snap)
    cutoff = new_t - timedelta(days=retention_days)
    return [s for s in out if _parse_ts(s["t"]) >= cutoff]


def record_listing_snapshot(item_id, stores: List[dict]) -> None:
    """Grava a foto atual das lojas do item (sem lojas = nada gravado: pode ser falha)."""
    try:
        iid = int(item_id)
    except (TypeError, ValueError):
        return
    if iid <= 0 or not stores:
        return
    snap = snapshot_from_stores(stores)
    if not snap["c"]:
        return
    try:
        persistence.update_listing_history(iid, lambda cur: append_snapshot(cur, snap))
    except Exception:  # noqa: BLE001 — histórico nunca derruba a consulta de lojas
        logger.exception("Falha ao gravar histórico de anúncios do item %s", iid)


def listing_history_payload(snaps: List[dict]) -> dict:
    """Formato da UI: por moeda, entradas (mais recente primeiro) com menor preço,
    mediana, maior, nº de anúncios e quantidade."""
    currencies: Dict[str, dict] = {}
    for cur in CURRENCIES:
        entries = []
        for s in snaps or []:
            c = (s.get("c") or {}).get(cur)
            if not c:
                continue
            entries.append({
                "date": str(s.get("t") or ""),
                "price": _num(c.get("min")),
                "med": _num(c.get("med")),
                "max": _num(c.get("max")),
                "n": int(_num(c.get("n"))),
                "qty": int(_num(c.get("q"))),
            })
        entries.sort(key=lambda e: e["date"], reverse=True)
        currencies[cur] = {"entries": entries, "count": len(entries)}
    return {"currencies": currencies}


def load_listing_payload(item_id) -> dict:
    try:
        iid = int(item_id)
    except (TypeError, ValueError):
        return listing_history_payload([])
    return listing_history_payload(persistence.load_listing_history(iid))
