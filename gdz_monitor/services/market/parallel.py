"""Consultas ao site em paralelo (atualização dos itens monitorados).

O número de consultas simultâneas vem da configuração ``refresh_workers``.
Com ``1`` tudo roda em sequência, exatamente como antes do paralelismo.
"""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from typing import Callable, Iterable, List, Optional, Tuple, Type, TypeVar

T = TypeVar("T")
R = TypeVar("R")

DEFAULT_REFRESH_WORKERS = 4
MAX_REFRESH_WORKERS = 8


def refresh_workers(settings: Optional[dict] = None) -> int:
    """Consultas simultâneas configuradas (1 = modo sequencial antigo)."""
    if settings is None:
        try:
            from gdz_monitor.core.settings import load_settings

            settings = load_settings()
        except Exception:  # noqa: BLE001 — sem configuração, usa o padrão
            settings = {}
    try:
        n = int(settings.get("refresh_workers", DEFAULT_REFRESH_WORKERS))
    except (TypeError, ValueError):
        n = DEFAULT_REFRESH_WORKERS
    return max(1, min(MAX_REFRESH_WORKERS, n))


def map_concurrently(
    fn: Callable[[T], R],
    items: Iterable[T],
    *,
    max_workers: int,
    propagate: Tuple[Type[BaseException], ...] = (),
) -> List[Optional[R]]:
    """Aplica ``fn`` a cada item com até ``max_workers`` threads, mantendo a ordem.

    Um item que falha vira ``None`` (não trava o lote). Exceções listadas em
    ``propagate`` (ex.: sessão Discord expirada) são relançadas depois que o
    lote termina — a primeira na ordem dos itens.
    """
    items = list(items)
    results: List[Optional[R]] = [None] * len(items)
    errors: List[Optional[BaseException]] = [None] * len(items)

    def run(i: int) -> None:
        try:
            results[i] = fn(items[i])
        except propagate as e:  # type: ignore[misc]
            errors[i] = e
        except Exception:  # noqa: BLE001 — falha num item não trava o lote
            results[i] = None

    workers = max(1, min(int(max_workers or 1), len(items) or 1))
    if workers == 1:
        for i in range(len(items)):
            run(i)
            if errors[i] is not None:
                break  # mesmo comportamento do laço sequencial antigo
    else:
        with ThreadPoolExecutor(max_workers=workers) as pool:
            list(pool.map(run, range(len(items))))

    for e in errors:
        if e is not None:
            raise e
    return results
