"""Respawn do servidor Hero Saga que difere do Divine Pride."""
from gdz_monitor.core import database
from gdz_monitor.services import mvp_timer

LIMACINA = 21537


def test_ultra_limacina_respawn_4h_no_catalogo_empacotado():
    item = next(x for x in mvp_timer.load_mvp_catalog_cache() if x["id"] == LIMACINA)
    assert item["respawn_seconds"] == 4 * 3600


def test_catalogo_antigo_no_banco_e_corrigido_na_leitura():
    mvp_timer.save_mvp_catalog_cache([{"id": LIMACINA, "name": "Ultra Limacina", "respawn_seconds": 21600}])
    item = next(x for x in mvp_timer.load_mvp_catalog_cache() if x["id"] == LIMACINA)
    assert item["respawn_seconds"] == 4 * 3600


def test_registro_novo_usa_4h_mesmo_com_api_dizendo_6h():
    mobj = {"id": LIMACINA, "name": "Ultra Limacina", "stats": {"mvp": 1},
            "spawn": [{"mapname": "jor_back3", "respawnTime": 21600000}]}
    assert mvp_timer.summarize_monster_for_timer(mobj)["respawn_seconds"] == 4 * 3600


def test_timer_ja_registrado_migra_mas_edicao_manual_fica():
    antigo = mvp_timer.new_timer_entry(LIMACINA, "Ultra Limacina", ["jor_back3"], 21600)
    manual = mvp_timer.new_timer_entry(LIMACINA, "Ultra Limacina", ["jor_back3"], 5 * 3600)
    outro = mvp_timer.new_timer_entry(1038, "Osiris", ["moc_pryd04"], 21600)
    database.set_document(database.DOC_MVP_TIMERS, {"version": 1, "entries": [antigo, manual, outro]})
    secs = [e["respawn_seconds"] for e in mvp_timer.load_mvp_storage()["entries"]]
    assert secs == [4 * 3600, 5 * 3600, 21600]
