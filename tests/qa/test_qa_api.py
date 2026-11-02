"""QA ponta a ponta da camada Api (o que a UI chama), isolado de disco real e rede."""
from conftest import assert_steps


def test_fluxos_de_todas_as_paginas(run_scenario):
    assert_steps(run_scenario("smoke"))


def test_edicoes_durante_atualizacao_longa_nao_se_perdem(run_scenario):
    # Regressão: refresh_prices/my_shops_refresh regravavam o arquivo inteiro
    # após minutos de rede, apagando edições feitas nesse intervalo.
    assert_steps(run_scenario("concurrency"))


def test_minhas_lojas_seguem_personagem_apos_reinicio(run_scenario):
    # Regressão: o reinício do servidor troca o ID da loja e o tracking parava.
    assert_steps(run_scenario("my_shops_relink"))


def test_grade_do_comercio_chega_a_ui(run_scenario):
    assert_steps(run_scenario("item_grade"))


def test_historico_de_anuncios_e_lucro_por_craft(run_scenario):
    """Anúncios guardados aparecem no detalhe sem vendas do site; aba craft coleta, calcula e aceita ajustes."""
    assert_steps(run_scenario("listings_and_craft"))

