"""
Importa as receitas de criação (craft) do Guia de Criações da wiki Hero Saga.

Gera ``data/craft_recipes.json`` usado pela aba "Lucro por Craft".

Uso:
    python tools/import_wiki_crafts.py
    python tools/import_wiki_crafts.py --dry-run
    python tools/import_wiki_crafts.py --html arquivo_salvo.html
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sys
from html import unescape
from html.parser import HTMLParser
from typing import Dict, List, Optional

import requests

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_OUT = os.path.join(_ROOT, "data", "craft_recipes.json")
WIKI_URL = "https://wiki.rpgherosaga.com/guias/guia-de-criacoes"

_ICON_ID_RE = re.compile(r"processicon[^\"'\s]*?id=(\d+)", re.I)

# Premissas por habilidade (o rendimento e a chance dependem dos atributos do
# personagem — a wiki não traz um número fixo). São valores conservadores que o
# usuário pode sobrescrever por receita na UI.
#   yield  = itens produzidos por tentativa (média conservadora)
#   chance = probabilidade de sucesso por tentativa
#   extra  = consumíveis da habilidade fora da tabela [(item_id, qtd, nome)]
SKILL_DEFAULTS: Dict[str, dict] = {
    "Preparar Poção": {"yield": 1, "chance": 0.7, "extra": [[7134, 1, "Vasilha de Mistura"]]},
    "Farmacologia Avançada": {"yield": 6, "chance": 1.0, "extra": []},
    "Culinária Avançada": {"yield": 1, "chance": 0.9, "extra": []},
    "Bionic Pharmacy": {"yield": 11, "chance": 1.0, "extra": []},
    "Perícia em Runas": {"yield": 1, "chance": 0.5, "extra": []},
    "Criar Toxina": {"yield": 1, "chance": 0.5, "extra": []},
    "Análise Elemental": {"yield": 1, "chance": 0.9, "extra": []},
    "Criar Conversor Elemental": {"yield": 1, "chance": 1.0, "extra": []},
}


_PRODUCT_HEADERS = {"Produto", "Item", "Prato", "Runa", "Toxina", "Pedra Elemental", "Conversor"}


class _Node:
    __slots__ = ("tag", "attrs", "children", "text")

    def __init__(self, tag: str, attrs: dict):
        self.tag = tag
        self.attrs = attrs
        self.children: List["_Node"] = []
        self.text: List[str] = []


class _TreeParser(HTMLParser):
    """Árvore mínima: só o necessário para títulos (h2/h3) e tabelas."""

    _VOID = {"img", "br", "hr", "input", "meta", "link", "source", "col", "wbr"}

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.root = _Node("root", {})
        self.stack = [self.root]

    # A wiki (HTML minificado) omite </tr>, </td>, </th>: fecha implicitamente.
    _IMPLICIT = {"tr": ("tr",), "td": ("td", "th"), "th": ("td", "th")}

    def handle_starttag(self, tag, attrs):
        closes = self._IMPLICIT.get(tag)
        if closes:
            for i in range(len(self.stack) - 1, 0, -1):
                t = self.stack[i].tag
                if t in closes:
                    del self.stack[i:]
                    break
                if t == "table" or (tag != "tr" and t == "tr"):
                    break
        node = _Node(tag, dict(attrs))
        self.stack[-1].children.append(node)
        if tag not in self._VOID:
            self.stack.append(node)

    def handle_endtag(self, tag):
        for i in range(len(self.stack) - 1, 0, -1):
            if self.stack[i].tag == tag:
                del self.stack[i:]
                return

    def handle_data(self, data):
        self.stack[-1].children.append(data)


def _text(node) -> str:
    if isinstance(node, str):
        return node
    if node.tag == "img":
        return ""
    return "".join(_text(c) for c in node.children)


def _clean(s: str) -> str:
    return re.sub(r"\s+", " ", unescape(s or "").replace("​", "")).strip()


def _cell_items(node) -> List[dict]:
    """Itens de uma célula: sequência ``[qtd] <img id> Nome``."""
    out: List[dict] = []
    pending_qty: Optional[int] = None
    current: Optional[dict] = None
    last_split: Optional[dict] = None  # item cujo número final virou qtd do próximo

    def walk(n):
        nonlocal pending_qty, current, last_split
        if isinstance(n, str):
            t = _clean(n)
            if not t:
                return
            m = re.match(r"^(\d+)$", t)
            if m and current is None:
                pending_qty = int(m.group(1))
                return
            if current is not None:
                m2 = re.match(r"^(.*?)\s+(\d+)$", t)
                if m2:  # "Nome 5" → nome do atual + qtd do próximo
                    current["name"] = _clean(current["name"] + " " + m2.group(1))
                    out.append(current)
                    last_split = current
                    current = None
                    pending_qty = int(m2.group(2))
                    return
                current["name"] = _clean(current["name"] + " " + t)
            else:
                m3 = re.match(r"^(\d+)\s*$", t)
                if m3:
                    pending_qty = int(m3.group(1))
            return
        if n.tag == "img":
            m = _ICON_ID_RE.search(n.attrs.get("src") or "")
            if m:
                if current is not None:
                    out.append(current)
                current = {"id": int(m.group(1)), "qty": pending_qty, "name": ""}
                pending_qty = None
                last_split = None
            return
        for c in n.children:
            walk(c)

    walk(node)
    if current is not None:
        out.append(current)
    elif last_split is not None and pending_qty is not None:
        last_split["name"] = f"{last_split['name']} {pending_qty}"  # ex.: "Poção Vitata 500"
    return out


def _expand_table(table: _Node) -> List[List[Optional[_Node]]]:
    """Linhas da tabela com ``rowspan``/``colspan`` expandidos."""
    rows: List[_Node] = []

    def find_rows(n):
        for c in n.children:
            if isinstance(c, str):
                continue
            if c.tag == "tr":
                rows.append(c)
            elif c.tag != "table":
                find_rows(c)

    find_rows(table)
    grid: List[List[Optional[_Node]]] = []
    carry: Dict[int, List] = {}  # col → [node, linhas restantes]
    for tr in rows:
        cells = [c for c in tr.children if not isinstance(c, str) and c.tag in ("td", "th")]
        line: List[Optional[_Node]] = []
        col = 0
        it = iter(cells)
        while True:
            if col in carry:
                node, left = carry[col]
                line.append(node)
                if left <= 1:
                    del carry[col]
                else:
                    carry[col][1] = left - 1
                col += 1
                continue
            c = next(it, None)
            if c is None:
                break
            span = int(c.attrs.get("rowspan") or 1)
            for _ in range(int(c.attrs.get("colspan") or 1)):
                line.append(c)
                if span > 1:
                    carry[col] = [c, span - 1]
                col += 1
        while col in carry:  # rowspans à direita sem células novas na linha
            node, left = carry[col]
            line.append(node)
            if left <= 1:
                del carry[col]
            else:
                carry[col][1] = left - 1
            col += 1
        grid.append(line)
    return grid


def parse_recipes(html: str) -> List[dict]:
    p = _TreeParser()
    p.feed(html)
    recipes: List[dict] = []
    section = ""
    seen = set()

    def visit(n):
        nonlocal section
        if isinstance(n, str):
            return
        if n.tag in ("h2", "h3"):
            title = _clean(_text(n))
            if title in SKILL_DEFAULTS:
                section = title
            elif n.tag == "h2":
                section = ""
            return
        if n.tag == "table":
            if section:
                _parse_table(n, section)
            return
        for c in n.children:
            visit(c)

    def _parse_table(table, skill):
        grid = _expand_table(table)
        if not grid:
            return
        header = [_clean(_text(c)) if c is not None else "" for c in grid[0]]
        pcol = next((i for i, h in enumerate(header) if h in _PRODUCT_HEADERS), 0)
        for line in grid[1:]:  # 1ª linha = cabeçalho
            if len(line) <= pcol or line[pcol] is None:
                continue
            product = _cell_items(line[pcol])
            if len(product) != 1:
                continue
            prod = product[0]
            ingredients: List[dict] = []
            for i, cell in enumerate(line):
                if i == pcol or cell is None or (i > 0 and cell is line[i - 1]):
                    continue
                for it in _cell_items(cell):
                    if it["qty"]:  # sem quantidade = manual/livro (não é consumido)
                        ingredients.append({"id": it["id"], "qty": it["qty"], "name": it["name"]})
            if not ingredients:
                continue
            key = (skill, prod["id"])
            if key in seen:
                continue
            seen.add(key)
            d = SKILL_DEFAULTS[skill]
            for eid, eqty, ename in d["extra"]:
                ingredients.append({"id": eid, "qty": eqty, "name": ename})
            recipes.append({
                "skill": skill,
                "product_id": prod["id"],
                "product_name": prod["name"],
                "ingredients": ingredients,
                "yield": d["yield"],
                "chance": d["chance"],
            })

    visit(p.root)
    return recipes


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--html", help="usar HTML salvo em vez de baixar a página")
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args(argv)
    if args.html:
        with open(args.html, encoding="utf-8") as f:
            html = f.read()
    else:
        resp = requests.get(WIKI_URL, timeout=30, headers={"User-Agent": "Mozilla/5.0"})
        resp.raise_for_status()
        html = resp.text
    recipes = parse_recipes(html)
    by_skill: Dict[str, int] = {}
    for r in recipes:
        by_skill[r["skill"]] = by_skill.get(r["skill"], 0) + 1
    for k, v in by_skill.items():
        print(f"  {k}: {v} receitas")
    print(f"Total: {len(recipes)} receitas")
    if args.dry_run:
        return 0
    with open(_OUT, "w", encoding="utf-8") as f:
        json.dump({"source": WIKI_URL, "recipes": recipes}, f, ensure_ascii=False, indent=1)
    print(f"Gravado em {_OUT}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
