"""O alerta que nunca foi exercitado — e o ensaio que o exercita.

Em 22/12/2026 o `dawidd6/action-send-mail` deste repositório saiu da v6 para a
v24, junto com a troca de runtime node20 -> node24 das demais ações. O modo de
falha de um passo de e-mail é silencioso: se ele quebrar, a evidência é NÃO
receber nada — e o que se deixa de receber é justamente o aviso de que algo
quebrou. O vigia nasceu de uma falha silenciosa de seis semanas; um alerta
nunca testado é a mesma doença mudada de lugar.

O ensaio faz o vigia reprovar de propósito, sem tocar em dado publicado e sem
editar o workflow — que o GitHub App deste conector não pode escrever.
"""

from __future__ import annotations

from datetime import date

import pytest

from focus.cli import NOME_DO_ENSAIO, ensaio_de_alerta


@pytest.fixture
def pasta(tmp_path):
    d = tmp_path / "data"
    d.mkdir()
    return d


def _escrever(pasta, texto: str):
    (pasta / NOME_DO_ENSAIO).write_text(texto, encoding="utf-8")


# ── O caminho normal: sem arquivo, nada acontece ──────────────────────────────


def test_pasta_sem_o_arquivo(pasta):
    """O estado de todo dia. Se isto quebrar, o vigia passa a gritar sozinho."""
    assert ensaio_de_alerta(date(2026, 12, 22), pasta) == (None, None)


def test_pasta_padrao_e_resolvida_na_chamada(pasta, monkeypatch):
    """Contrato de `pasta=None`, igual ao de `_txt_mais_recente`.

    Com o valor amarrado no argumento padrao, trocar PASTA_DADOS no teste (ou
    rodar de outro diretorio) nao teria efeito, e o ensaio procuraria o arquivo
    no lugar errado -- falhando em silencio, que e o pecado que este workflow
    inteiro existe para evitar.
    """
    monkeypatch.setattr("focus.cli.PASTA_DADOS", pasta)
    _escrever(pasta, "ate: 2026-12-24\n")
    problema, _ = ensaio_de_alerta(date(2026, 12, 22))
    assert problema is not None


# ── Ensaio dentro do prazo: reprova, e diz que é ensaio ───────────────────────


def test_dentro_do_prazo_reprova_e_se_identifica(pasta):
    _escrever(pasta, "ate: 2026-12-24\n")
    problema, aviso = ensaio_de_alerta(date(2026, 12, 22), pasta)
    assert aviso is None
    assert problema is not None
    # O texto precisa desarmar o susto na PRIMEIRA linha do e-mail.
    assert "NAO E UMA FALHA REAL" in problema
    assert "2026-12-24" in problema
    assert NOME_DO_ENSAIO in problema


def test_ultimo_dia_do_prazo_ainda_vale(pasta):
    """Fronteira: `hoje == prazo` é dia válido, não vencido."""
    _escrever(pasta, "ate: 2026-12-24\n")
    problema, aviso = ensaio_de_alerta(date(2026, 12, 24), pasta)
    assert problema is not None and aviso is None


# ── Ensaio vencido: para de reprovar sozinho ─────────────────────────────────


def test_vencido_nao_reprova_mais_e_pede_para_apagar(pasta):
    """A parte que impede o ensaio de virar alarme permanente.

    Um vigia que grita todo dia é um vigia que ninguém lê — e foi ninguém ler
    que custou seis semanas de pipeline parado.
    """
    _escrever(pasta, "ate: 2026-12-24\n")
    problema, aviso = ensaio_de_alerta(date(2026, 12, 25), pasta)
    assert problema is None
    assert aviso is not None and "vencido" in aviso


def test_sem_prazo_e_ignorado_em_vez_de_reprovar_para_sempre(pasta):
    _escrever(pasta, "simular falha\n")
    problema, aviso = ensaio_de_alerta(date(2026, 12, 22), pasta)
    assert problema is None
    assert aviso is not None and "nao declara um prazo valido" in aviso


def test_prazo_ilegivel_tambem_e_ignorado(pasta):
    """Data mal digitada não pode virar reprovação eterna."""
    _escrever(pasta, "ate: 24/12/2026\n")
    problema, aviso = ensaio_de_alerta(date(2026, 12, 22), pasta)
    assert problema is None
    assert aviso is not None


def test_comentarios_e_espacos_nao_atrapalham(pasta):
    _escrever(pasta, "# por que este arquivo existe\n\n   ATE:  2026-12-24  \n")
    problema, _ = ensaio_de_alerta(date(2026, 12, 22), pasta)
    assert problema is not None
