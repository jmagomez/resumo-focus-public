"""A cadeia decide pelo estado, não pelo calendário.

Semana de 30/11/2026: o agendador do GitHub atrasou as três execuções da
coleta em 13 a 27 horas. O primeiro passo de cada uma perguntava "hoje é o dia
de rodar?" com a data do runner (UTC), e as três responderam que não. A de
segunda começou às 01h59 UTC de terça (22h59 de segunda em Brasília), a de
terça rodou na quarta e a de quarta, na quinta. Tudo verde, nada coletado: a
edição de 27/11 não chegou ao painel nem ao e-mail, e só o vigia reclamou.

``pendente`` troca a pergunta por "há edição sem prosa / sem envio?", que não
depende de quando o job roda. E ``email`` passa a recusar o reenvio de uma
edição já enviada: a idempotência mora no efeito colateral, não só no
workflow que o chama.
"""

from pathlib import Path

import pytest

from focus import store
from focus.cli import main

RAIZ = Path(__file__).resolve().parent.parent
PROSA = "A mediana do IPCA para 2026 subiu para 5,20%.\n\n- IPCA (2026): 5,15 → 5,20.\n"


def _historico(caminho, *pares):
    store.mesclar(
        [
            store.Observacao(
                data=data,
                indicador="IPCA",
                horizonte="anual",
                referencia="2026",
                base_calculo=0,
                mediana=valor,
                media=valor,
                desvio_padrao=0.15,
                n_respondentes=147,
                fonte=store.FONTE_API,
            )
            for data, valor in pares
        ],
        caminho,
    )
    return caminho


@pytest.fixture
def ambiente(tmp_path, monkeypatch):
    saida = tmp_path / "output" / "focus"
    saida.mkdir(parents=True)
    monkeypatch.setattr("focus.cli.PASTA_SAIDA", saida)
    historico = _historico(tmp_path / "hist.csv", ("2026-11-19", 5.15), ("2026-11-27", 5.20))
    return saida, historico


@pytest.fixture
def correio(monkeypatch):
    enviados = []
    monkeypatch.setattr("focus.mail.destino_do_ambiente", lambda destinatarios=None: "destino")
    monkeypatch.setattr("focus.mail.montar", lambda assunto, *resto: assunto)
    monkeypatch.setattr("focus.mail.enviar", lambda mensagem, destino: enviados.append(mensagem))
    return enviados


def _pendente(etapa, historico):
    return main(["pendente", etapa, "--historico", str(historico)])


# ── pendente ────────────────────────────────────────────────────────────────


def test_edicao_nova_sem_prosa_pede_resumo_e_segura_o_envio(ambiente, capsys):
    """O estado de 04/12/2026: 27/11 no histórico, sem .md nem .html."""
    saida, historico = ambiente
    (saida / "focus_2026-11-19.md").write_text(PROSA, encoding="utf-8")
    (saida / "focus_2026-11-19.html").write_text("<html></html>", encoding="utf-8")

    assert _pendente("resumo", historico) == 0
    assert _pendente("envio", historico) == 1
    texto = capsys.readouterr().out
    assert "[pendente] A edição 2026-11-27" in texto
    assert "[aguardando]" in texto


def test_com_prosa_e_sem_html_pede_envio(ambiente):
    saida, historico = ambiente
    (saida / "focus_2026-11-27.md").write_text(PROSA, encoding="utf-8")

    assert _pendente("resumo", historico) == 1
    assert _pendente("envio", historico) == 0


def test_edicao_ja_enviada_esta_em_dia(ambiente, capsys):
    """Segunda de feriado, execução atrasada ou repetida: nada a fazer."""
    saida, historico = ambiente
    (saida / "focus_2026-11-27.md").write_text(PROSA, encoding="utf-8")
    (saida / "focus_2026-11-27.html").write_text("<html></html>", encoding="utf-8")

    assert _pendente("resumo", historico) == 1
    assert _pendente("envio", historico) == 1
    assert capsys.readouterr().out.count("[em dia]") == 2


def test_historico_vazio_nao_dispara_nada(tmp_path, monkeypatch):
    monkeypatch.setattr("focus.cli.PASTA_SAIDA", tmp_path)
    historico = tmp_path / "nao_existe.csv"

    assert _pendente("resumo", historico) == 1
    assert _pendente("envio", historico) == 1


# ── e-mail idempotente ──────────────────────────────────────────────────────


def test_email_recusa_reenviar_edicao_ja_enviada(ambiente, correio, capsys):
    saida, historico = ambiente
    (saida / "focus_2026-11-27.md").write_text(PROSA, encoding="utf-8")
    enviado = saida / "focus_2026-11-27.html"
    enviado.write_text("<html>enviado em 30/11</html>", encoding="utf-8")

    codigo = main(["email", "--historico", str(historico)])

    assert codigo == 1
    assert correio == []
    assert "já foi enviada" in capsys.readouterr().err
    assert enviado.read_text(encoding="utf-8") == "<html>enviado em 30/11</html>"


def test_reenviar_e_uma_decisao_explicita(ambiente, correio):
    saida, historico = ambiente
    (saida / "focus_2026-11-27.md").write_text(PROSA, encoding="utf-8")
    (saida / "focus_2026-11-27.html").write_text("<html></html>", encoding="utf-8")

    codigo = main(["email", "--historico", str(historico), "--reenviar"])

    assert codigo == 0
    assert correio == ["Boletim Focus — 2026-11-27"]


def test_primeiro_envio_continua_funcionando(ambiente, correio):
    saida, historico = ambiente
    (saida / "focus_2026-11-27.md").write_text(PROSA, encoding="utf-8")

    codigo = main(["email", "--historico", str(historico)])

    assert codigo == 0
    assert correio == ["Boletim Focus — 2026-11-27"]
    assert (saida / "focus_2026-11-27.html").exists()


# ── os workflows usam o critério novo ───────────────────────────────────────


@pytest.mark.parametrize(
    "arquivo, etapa",
    [("focus-resumo.yml", "resumo"), ("focus-enviar.yml", "envio")],
)
def test_workflows_da_cadeia_decidem_pelo_estado(arquivo, etapa):
    texto = (RAIZ / ".github" / "workflows" / arquivo).read_text(encoding="utf-8")

    assert f"python -m focus pendente {etapa}" in texto
    assert "python -m focus feriado" not in texto


def test_coleta_nao_tem_portao_de_calendario():
    """A coleta é barata e idempotente: tenta sempre, e só commita dado novo."""
    texto = (RAIZ / ".github" / "workflows" / "focus-semanal.yml").read_text(encoding="utf-8")

    assert "python -m focus feriado" not in texto
