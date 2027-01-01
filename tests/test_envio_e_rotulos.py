"""Defeitos achados na revisão de 01/01/2027: envio, texto puro e eixo de dois anos."""

import smtplib
from typing import ClassVar

import pytest

from focus import cli, dashboard, mail, report, store

DESTINO = mail.Destino(remetente="a@b.com", para=["c@d.com"], bcc=[])


class _Smtp:
    """Servidor falso: cada conexão consome uma resposta do roteiro."""

    roteiro: ClassVar[list[Exception | None]] = []
    enviados = 0

    def __init__(self, *args, **kwargs):
        assert kwargs.get("timeout"), "sem prazo, uma conexão presa segura o job"

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def login(self, *args):
        pass

    def send_message(self, *args, **kwargs):
        resposta = type(self).roteiro.pop(0)
        if resposta is not None:
            raise resposta
        type(self).enviados += 1


@pytest.fixture
def smtp(monkeypatch):
    _Smtp.roteiro, _Smtp.enviados = [], 0
    monkeypatch.setattr(mail.smtplib, "SMTP_SSL", _Smtp)
    monkeypatch.setattr(mail.time, "sleep", lambda s: None)
    monkeypatch.setenv("FOCUS_SMTP_APP_PASSWORD", "abcdefghijklmnop")
    monkeypatch.setenv("FOCUS_SMTP_USER", "a@b.com")
    monkeypatch.setenv("FOCUS_EMAIL_DEST", "c@d.com")
    return _Smtp


def _mensagem():
    return mail.montar("assunto", "<p>x</p>", "x", DESTINO)


def test_recusa_transitoria_tenta_de_novo(smtp):
    smtp.roteiro = [smtplib.SMTPDataError(451, b"tente depois"), None]
    mail.enviar(_mensagem(), DESTINO)
    assert smtp.enviados == 1


@pytest.mark.parametrize("erro", [smtplib.SMTPDataError(550, b"nao"), ConnectionResetError()])
def test_recusa_definitiva_ou_duvidosa_nao_repete(smtp, erro):
    """Queda durante o envio: o Gmail pode já ter aceitado, e repetir duplicaria."""
    smtp.roteiro = [erro, None]
    with pytest.raises(OSError):
        mail.enviar(_mensagem(), DESTINO)
    assert smtp.enviados == 0


def test_envio_recusado_nao_marca_a_edicao_como_enviada(smtp, monkeypatch, tmp_path):
    historico = tmp_path / "h.csv"
    store.gravar(
        [
            store.Observacao(d, "IPCA", "anual", "2027", 0, 5.0)
            for d in ("2026-12-18", "2026-12-24")
        ],
        historico,
    )
    monkeypatch.setattr(cli, "PASTA_SAIDA", tmp_path)
    (tmp_path / "focus_2026-12-24.md").write_text("Resumo.\n\n- item\n", encoding="utf-8")
    registro = tmp_path / "focus_2026-12-24.html"

    smtp.roteiro = [smtplib.SMTPDataError(550, b"nao")]
    with pytest.raises(smtplib.SMTPDataError):
        cli.main(["email", "--historico", str(historico)])
    assert not registro.exists()

    smtp.roteiro = [None]
    assert cli.main(["email", "--historico", str(historico)]) == 0
    assert registro.exists()


def test_texto_puro_nao_traz_entidades_do_html():
    html = report.construir([], report.Prosa('recuou para "4,90" & parou', []), data="2026-12-24")
    assert 'recuou para "4,90" & parou' in report.texto_alternativo(html)


def test_eixo_de_dois_anos_mostra_o_ano():
    """O eixo ia de 27/12 a 24/12, sem dizer que eram anos diferentes."""
    obs = [
        store.Observacao(d, "IPCA", "mensal", "infl12m", 0, 4.0 + i / 10)
        for i, d in enumerate(("2024-12-27", "2025-12-26", "2026-12-24"))
    ]
    secao = dashboard._secao_meta_continua(obs, "2026-12-24")
    assert ">27/12/24<" in secao and ">24/12/26<" in secao


def test_expectativa_abaixo_do_piso_nao_fala_em_teto():
    obs = [
        store.Observacao(d, "IPCA", "mensal", "infl12m", 0, 1.2)
        for d in ("2026-12-18", "2026-12-24")
    ]
    secao = dashboard._secao_meta_continua(obs, "2026-12-24")
    assert "1,20% contra um piso de 1,50%, uma distância de 0,30 p.p." in secao
