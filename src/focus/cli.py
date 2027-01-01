"""Interface de linha de comando do pipeline.

    python -m focus feriado         # hoje é o dia de rodar a rotina? (pula senão)
    python -m focus baixar          # PDF do BCB → data/
    python -m focus extrair         # PDF → .txt
    python -m focus sincronizar     # API Olinda (+ PDF como reserva) → histórico
    python -m focus dashboard       # histórico → docs/index.html
    python -m focus email           # prosa do agente + números → e-mail
    python -m focus verificar       # diagnóstico de saúde do pipeline
    python -m focus pendente ETAPA  # há trabalho? ETAPA = resumo | envio

Todo comando devolve código de saída diferente de zero quando o passo falha,
para que o GitHub Actions interrompa a cadeia em vez de publicar dado velho.
``pendente`` e ``feriado`` também devolvem código diferente de zero de
propósito, sem que isso seja falha: "não há o que fazer". Os workflows usam
``pendente`` — decidem pelo estado do repositório, não pelo calendário. Ver
``cmd_pendente``.
"""

from __future__ import annotations

import argparse
import logging
import sys
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from pathlib import Path

from . import analytics as an
from . import api, calendario, dashboard, feriados, mail, pdf, report, store
from .parser import LayoutDesconhecidoError, parsear_arquivo

log = logging.getLogger("focus")

PASTA_DADOS = Path("data")
PASTA_SAIDA = Path("output/focus")

# A pergunta "o dado está velho?" mora em `calendario`: o Focus é semanal e
# nomeado pela sexta de coleta, então limiar fixo de dias não serve. Ver o
# docstring daquele módulo.


def _configurar_log(verboso: bool) -> None:
    logging.basicConfig(
        level=logging.DEBUG if verboso else logging.INFO,
        format="%(levelname)s %(message)s",
        stream=sys.stderr,
    )


def _txt_mais_recente(pasta: Path | None = None) -> Path | None:
    """Último ``.txt`` da pasta de dados.

    ``pasta=None`` resolve ``PASTA_DADOS`` **na chamada**, não na importação.
    Com o valor amarrado como argumento padrão (``pasta: Path = PASTA_DADOS``),
    trocar ``focus.cli.PASTA_DADOS`` não tinha efeito nenhum: os testes de
    diagnóstico apontavam para um ``tmp_path`` e liam, sem saber, a ``data/``
    real do repositório. Passavam pelo motivo errado — a edição versionada é
    recente e parseável, então nenhuma checagem de idade chegava a disparar.
    """
    alvo = PASTA_DADOS if pasta is None else pasta
    arquivos = sorted(alvo.glob("focus_*.txt"), reverse=True)
    return arquivos[0] if arquivos else None


def _data_do_nome(caminho: Path) -> date | None:
    try:
        return datetime.strptime(caminho.stem.split("_", 1)[1], "%Y-%m-%d").date()
    except (IndexError, ValueError):
        return None


def _erro(mensagem: str) -> None:
    """Escreve em stderr, depois de esvaziar o stdout.

    Nos workflows os dois streams caem no mesmo lugar (``> relatorio.txt 2>&1``,
    ou o log do Actions). ``stdout`` tem buffer e ``stderr`` não, então sem este
    flush as linhas de erro aparecem **antes** das linhas normais que as
    precederam — e a ordem muda de uma execução para outra, conforme o buffer
    enche.

    Dois casos reais: o e-mail do vigia (run 35136532569) chegou com o
    ``[FALHA]`` no topo e a evidência embaixo; o log do envio (run 35164311085)
    mostrou ``HTML gravado:`` **depois** do traceback que o interrompeu, o que
    sugere uma ordem de eventos que não aconteceu.
    """
    sys.stdout.flush()
    print(mensagem, file=sys.stderr)


# ── Comandos ──────────────────────────────────────────────────────────────────


def cmd_feriado(args: argparse.Namespace) -> int:
    """Hoje é o dia de rodar a cadeia semanal? Existe para os workflows
    pularem a rotina num feriado nacional — e rodarem no dia útil seguinte.

    O Focus só é publicado pelo BCB em dia útil. Numa segunda de feriado
    nacional, rodar a cadeia inteira não quebra nada sozinho (o downloader já
    reaproveita o PDF da sexta anterior), mas processa dado que não é novo e,
    pior, arrisca reenviar o e-mail da semana passada caso o agente regrave a
    mesma prosa e o `workflow_run` seguinte dispare sobre isso. Por isso os
    workflows agora também são agendados para terça e quarta: `feriados.
    dia_de_execucao` decide qual desses dias é o certo, e todo outro dia
    pula. Ver `feriados.py`.
    """
    hoje = args.data or date.today()
    if feriados.dia_de_execucao(hoje):
        print(f"[ok] {hoje.isoformat()} é o dia de rodar a rotina desta semana.")
        return 0

    nome = feriados.nome_feriado(hoje)
    if nome is not None:
        print(
            f"[feriado] {hoje.isoformat()} é feriado nacional ({nome}). "
            "Pular — a cadeia escorrega para o próximo dia útil."
        )
    else:
        print(
            f"[feriado] {hoje.isoformat()} não é o dia de recuperação desta semana "
            "(a segunda, ou o primeiro dia útil depois de um feriado de segunda, "
            "já rodou ou já deveria ter rodado). Pular."
        )
    return 1


def cmd_pendente(args: argparse.Namespace) -> int:
    """Há trabalho desta etapa por fazer? 0 = sim (rode), 1 = não (pule).

    É a pergunta que os workflows fazem antes de trabalhar, no lugar de
    ``feriado`` ("hoje é o dia de rodar?"). A troca vem de uma semana real: de
    30/11 a 03/12/2026 o agendador do GitHub atrasou as três execuções da
    coleta em 13 a 27 horas. Cada uma começou num dia que, pela data do runner
    (UTC), já não era "o dia de rodar", e as três pularam tudo com status
    verde. A edição de 27/11 nunca foi coletada, e só o vigia notou.

    Decidir pelo **estado** torna a cadeia indiferente a quando ela roda:

    * ``resumo``: a edição mais recente do histórico ainda não tem prosa;
    * ``envio``: tem prosa e ainda não tem o HTML enviado.

    Feriado deixa de precisar de modelo: numa segunda sem publicação, a coleta
    não acha edição nova, o histórico não muda e as duas etapas respondem "em
    dia". Execução atrasada, repetida ou manual também: o HTML enviado é a
    chave de idempotência do e-mail.
    """
    observacoes = store.carregar(args.historico)
    data = an.ultima_data(observacoes)
    if data is None:
        print("[em dia] Histórico vazio: nada a resumir nem a enviar.")
        return 1

    prosa = PASTA_SAIDA / f"focus_{data}.md"
    enviado = PASTA_SAIDA / f"focus_{data}.html"

    if args.etapa == "resumo":
        if prosa.exists():
            print(f"[em dia] A edição {data} já tem prosa ({prosa}).")
            return 1
        print(f"[pendente] A edição {data} ainda não tem prosa.")
        return 0

    if enviado.exists():
        print(f"[em dia] A edição {data} já foi enviada ({enviado}).")
        return 1
    if not prosa.exists():
        print(f"[aguardando] A edição {data} ainda não tem prosa: o envio espera o resumo.")
        return 1
    print(f"[pendente] A edição {data} tem prosa e ainda não foi enviada.")
    return 0


def cmd_baixar(args: argparse.Namespace) -> int:
    resultado = pdf.baixar(args.destino)
    print(f"{resultado.caminho}  ({resultado.tamanho_kb:.1f} KB)")
    if not args.sem_extrair:
        print(pdf.extrair_texto(resultado.caminho))
    return 0


def cmd_extrair(args: argparse.Namespace) -> int:
    caminho = args.pdf
    if caminho is None:
        pdfs = sorted(PASTA_DADOS.glob("focus_*.pdf"), reverse=True)
        if not pdfs:
            _erro("Nenhum PDF em data/. Rode antes: python -m focus baixar")
            return 1
        caminho = pdfs[0]
    print(pdf.extrair_texto(caminho, forcar=args.forcar))
    return 0


def cmd_sincronizar(args: argparse.Namespace) -> int:
    """Atualiza o histórico. A API é a fonte; o PDF é a reserva."""
    desde = date.today() - timedelta(days=args.dias)
    novas: list[store.Observacao] = []

    try:
        registros = api.sincronizar(desde=desde)
        novas = store.de_api(registros)
        log.info("API de Expectativas: %d registro(s) desde %s", len(novas), desde)
    except api.ApiExpectativasError as exc:
        log.warning("API de Expectativas indisponível (%s). Usando o PDF como reserva.", exc)
        if args.exigir_api:
            _erro(f"ERRO: {exc}")
            return 2

    txt = _txt_mais_recente()
    if txt is not None:
        try:
            novas += store.de_boletim(parsear_arquivo(txt))
        except LayoutDesconhecidoError as exc:
            log.error("Falha ao ler %s: %s", txt.name, exc)
            if not novas:
                _erro(f"ERRO: {exc}")
                return 2

    if not novas:
        _erro("ERRO: nem a API nem o PDF forneceram dados. Histórico não alterado.")
        return 2

    resultado = store.mesclar(novas, args.historico)
    print(f"Histórico: {resultado}")
    return 0


def cmd_dashboard(args: argparse.Namespace) -> int:
    observacoes = store.carregar(args.historico)
    if not observacoes:
        _erro("Histórico vazio. Rode antes: python -m focus sincronizar")
        return 1
    destino = dashboard.construir(observacoes, destino=args.destino)
    print(destino)
    return 0


def _prosa_da_edicao(args: argparse.Namespace, data: str) -> report.Prosa | None:
    """A prosa de ``data``; vazia no --dry-run sem prosa; None se falta para enviar."""
    # A prosa é obrigatória para ENVIAR e dispensável para o --dry-run.
    #
    # Não é conveniência: é o que torna a cadeia possível. O agente escreve a
    # prosa lendo os números desta saída — CLAUDE.md diz, literalmente, que
    # todo valor citado tem de aparecer em `email --dry-run`. Enquanto o
    # --dry-run exigia a prosa para rodar, o agente precisava do arquivo que
    # ele ainda ia escrever, e a etapa era impossível de cumprir. Foi assim
    # que o elo do meio nunca saiu do papel e o pipeline passou seis semanas
    # coletando sem publicar.
    #
    # O caminho default tem de ser o .md desta EDIÇÃO (`focus_{data}.md`),
    # nunca "o .md mais recente que existir". `sorted(glob(...), reverse=True)`
    # parecia equivalente e não é: quando o agente ainda não escreveu a prosa
    # da semana (ou o workflow que o chama falha), o glob caía para o .md da
    # edição anterior e o e-mail saía com a narrativa de uma semana colada no
    # quadro-resumo de outra -- sem nenhum número inventado, mas com números
    # novos descrevendo uma história velha. É o run #10 de `focus-resumo` em
    # 19/10/2026: a coleta trouxe 2026-10-16, não havia focus_2026-10-16.md, e
    # o glob teria devolvido focus_2026-10-09.md se o agente tivesse chamado
    # `email` de verdade em vez de só `--dry-run`.
    caminho_prosa = args.prosa
    if caminho_prosa is None:
        candidato = PASTA_SAIDA / f"focus_{data}.md"
        caminho_prosa = candidato if candidato.exists() else None

    if caminho_prosa is None:
        prosa = report.Prosa(resumo="", revisoes=[])
    else:
        prosa = report.carregar_prosa(caminho_prosa)

    if not prosa.resumo and not args.dry_run:
        origem = caminho_prosa or "output/focus/*.md"
        _erro(
            f"ERRO: sem prosa da semana ({origem}). O agente de resumo precisa "
            "rodar antes do envio — veja `.claude/commands/gerar-resumo.md`."
        )
        return None

    if not prosa.resumo:
        _erro(
            "AVISO: nenhuma prosa encontrada. Mostrando só os números, que é o "
            "que o agente usa para escrevê-la."
        )
    return prosa


def _errata_da_edicao(data: str) -> report.Prosa | None:
    """O texto da correção, ou None (com o erro já impresso) quando ele não existe.

    Existe por causa do e-mail de 19/11/2026: o quadro-resumo saiu com 16 de 24
    variações comparadas com o dia errado (sexta-feira feriado). Reenviar o boletim
    igual, com o mesmo assunto, não serve — o leitor não sabe que é uma correção nem
    o que mudou. O texto é escrito à parte, em `errata_{data}.md`, no mesmo formato
    da prosa (parágrafo + lista).
    """
    caminho = PASTA_SAIDA / f"errata_{data}.md"
    errata = report.carregar_prosa(caminho) if caminho.exists() else None
    if errata is None or not errata.resumo:
        _erro(f"ERRO: --errata exige o texto da correção em {caminho}.")
        return None
    return errata


def cmd_email(args: argparse.Namespace) -> int:
    observacoes = store.carregar(args.historico)
    if not observacoes:
        _erro("Histórico vazio. Rode antes: python -m focus sincronizar")
        return 1

    data = an.ultima_data(observacoes)
    assert data is not None

    prosa = _prosa_da_edicao(args, data)
    if prosa is None:
        return 1

    # --errata: reenvia a edição com um aviso de correção no topo.
    errata = _errata_da_edicao(data) if args.errata else None
    if args.errata and errata is None:
        return 1

    # Idempotência no ponto do efeito colateral. `focus_{data}.html` só existe
    # depois de um envio real; com ele no disco, mandar de novo é duplicar o
    # e-mail para a lista inteira. Os workflows já perguntam `pendente envio`
    # antes, mas a regra mora aqui também: nenhuma execução manual, atrasada ou
    # repetida reenvia por engano.
    ja_enviado = PASTA_SAIDA / f"focus_{data}.html"
    if not args.dry_run and errata is None and not args.reenviar and ja_enviado.exists():
        _erro(
            f"ERRO: a edição {data} já foi enviada ({ja_enviado}). Use --reenviar "
            "para mandar de novo, ou --errata para uma correção."
        )
        return 1

    revs = an.revisoes(observacoes, data=data)
    html = report.construir(revs, prosa, data=data, url_dashboard=args.url_dashboard, errata=errata)
    texto = report.texto_alternativo(html)
    assunto = f"Boletim Focus — {date.fromisoformat(data[:10]):%d/%m/%Y}"
    if errata is not None:
        assunto = f"ERRATA — {assunto}"

    # --dry-run: mostra os números sem gravar HTML nem enviar e-mail.
    #
    # O HTML só é gravado no envio real, não aqui. Quando o dry-run escrevia
    # o HTML como efeito colateral, o agente de resumo via "HTML gravado:" na
    # saída e podia interpretar que a tarefa estava concluída — e parar sem
    # escrever o .md. O dry-run exibe os números para o agente ler e escrever
    # a prosa; gravar o HTML é responsabilidade do `focus-enviar.yml`.
    if args.dry_run:
        print("--- DRY-RUN: e-mail não enviado ---")
        print(texto)
        return 0

    # A errata grava em arquivo próprio: o `focus_{data}.html` é o registro do
    # que foi enviado na primeira vez e não pode ser sobrescrito. O nome também
    # não começa com `focus_`, para o vigia (que procura `focus_*.html`) não
    # confundir a errata com uma edição nova.
    nome_html = f"errata_{data}.html" if errata is not None else f"focus_{data}.html"
    destino_html = PASTA_SAIDA / nome_html
    destino = mail.destino_do_ambiente(destinatarios=args.dest)
    mail.enviar(mail.montar(assunto, html, texto, destino), destino)

    # Só depois do envio: este arquivo é o registro de que a edição saiu. Gravado
    # antes, uma recusa do Gmail deixava a edição marcada como enviada.
    destino_html.parent.mkdir(parents=True, exist_ok=True)
    destino_html.write_text(html, encoding="utf-8")
    print(f"HTML gravado: {destino_html}")
    return 0


# ── Ensaio do alerta ──────────────────────────────────────────────────────────

# O vigia existe porque a falha anterior foi silenciosa: seis semanas baixando
# PDF sem publicar resumo, e o unico alerta configurado cobria o download, que
# estava funcionando. Um alerta que nunca foi exercitado repete esse risco em
# outro lugar: ninguem sabe se o envio ainda funciona ate o dia em que ele
# precisa funcionar -- e, nesse dia, a evidencia de que nao funcionou e NAO
# receber nada. Dai este ensaio: um jeito de fazer o vigia reprovar de
# proposito, sem tocar em dado publicado e sem editar o workflow.
NOME_DO_ENSAIO = "ENSAIO_DO_ALERTA"


def ensaio_de_alerta(hoje: date, pasta: Path | None = None) -> tuple[str | None, str | None]:
    """Devolve (problema, aviso) do arquivo de ensaio. (None, None) se nao existe.

    O arquivo declara ``ate: AAAA-MM-DD``, e o prazo nao e burocracia: ensaio
    sem validade vira alarme permanente, e vigia que grita todo dia e vigia que
    ninguem le -- exatamente a doenca que este workflow foi criado para tratar.
    Passado o prazo, o ensaio para de reprovar sozinho e vira apenas um aviso
    para apagar o arquivo.

    ``pasta=None`` resolve ``PASTA_DADOS`` na chamada, e nao na importacao,
    pelo mesmo motivo de ``_txt_mais_recente``: os testes trocam a pasta.
    """
    caminho = (pasta or PASTA_DADOS) / NOME_DO_ENSAIO
    if not caminho.exists():
        return None, None

    prazo: date | None = None
    for linha in caminho.read_text(encoding="utf-8").splitlines():
        if linha.strip().lower().startswith("ate:"):
            try:
                prazo = datetime.strptime(linha.split(":", 1)[1].strip(), "%Y-%m-%d").date()
            except ValueError:
                prazo = None
            break

    if prazo is None:
        return None, (
            f"{caminho} existe mas nao declara um prazo valido (`ate: AAAA-MM-DD`). "
            "O ensaio foi IGNORADO de proposito: arquivo sem prazo viraria alarme "
            "permanente."
        )
    if hoje > prazo:
        return None, (
            f"ENSAIO DO ALERTA vencido em {prazo}: nada foi simulado nesta execucao. "
            f"Apague {caminho}."
        )
    return (
        "ENSAIO DO ALERTA -- ISTO NAO E UMA FALHA REAL DO PIPELINE. Reprovacao "
        f"simulada de proposito, valida ate {prazo}, para provar que o e-mail do "
        "vigia ainda chega. Se voce esta lendo isto num e-mail, o alerta funciona. "
        f"Para encerrar o ensaio, apague o arquivo {caminho}.",
        None,
    )


@dataclass
class Vereditos:
    """O que o diagnóstico apurou. Cada assunto reprova ou é aprovado, nunca os dois."""

    problemas: list[str] = field(default_factory=list)
    avisos: list[str] = field(default_factory=list)
    aprovados: list[str] = field(default_factory=list)

    def julgar(self, problemas: list[str], aprovado: str | None) -> None:
        if problemas:
            self.problemas.extend(problemas)
        elif aprovado:
            self.aprovados.append(aprovado)


def _verificar_coleta(hoje: date, v: Vereditos) -> date | None:
    """O último boletim extraído é atual e legível? Devolve a data dele."""
    txt = _txt_mais_recente()
    if txt is None:
        v.problemas.append("Nenhum .txt em data/ — o workflow de download não rodou.")
        return None

    locais: list[str] = []
    data_txt = _data_do_nome(txt)
    if data_txt is None:
        locais.append(f"Nome de arquivo fora do padrão: {txt.name}")
    elif calendario.esta_atrasado(data_txt, hoje):
        esperada = calendario.edicao_esperada(hoje)
        locais.append(
            f"Último boletim extraído é o de {data_txt}, mas a edição de "
            f"{esperada} já deveria estar publicada. Confira se a coleta "
            "semanal rodou de fato nesta semana, se o download quebrou ou se "
            "o BCB atrasou."
        )
    resumo: str | None = None
    try:
        boletim = parsear_arquivo(txt)
        resumo = (
            f"Parser: {txt.name} → anual {boletim.anual.periodos}, mensal {boletim.mensal.periodos}"
        )
    except LayoutDesconhecidoError as exc:
        locais.append(f"Parser falhou em {txt.name}: {exc}")

    v.julgar(locais, resumo)
    return data_txt


def _verificar_fonte(observacoes: list[store.Observacao], v: Vereditos) -> list[str]:
    """Saúde da FONTE, não só da entrega. Devolve os problemas; avisos vão direto.

    Existe por causa de uma execução real: o focus-semanal rodou, todos os
    passos deram verde, o commit saiu — e o histórico publicado tinha 120 linhas
    de uma única data, todas fonte=pdf, sem uma linha de dispersão. A API de
    Expectativas, que é a fonte PRIMÁRIA, não entregou nada, e nada no pipeline
    reclamou.

    `cmd_sincronizar` cai para o PDF de propósito, para o boletim de segunda não
    morrer por indisponibilidade momentânea do BCB. Mas "caiu para a reserva" é
    estado de exceção: se ninguém verifica, o projeto volta a ser um pipeline
    que roda, não falha, e publica menos do que deveria.
    """
    do_pdf = [o for o in observacoes if o.fonte != store.FONTE_API]
    if len(do_pdf) == len(observacoes):
        return [
            "Nenhuma observação veio da API de Expectativas — a fonte "
            "primária não entregou nada e o histórico está inteiro na "
            "reserva (PDF), sem dispersão. Rode "
            "`python -m focus sincronizar --exigir-api` para ver o erro."
        ]

    # Nem toda linha vinda do PDF é sintoma. A Selic mensal não existe na API de
    # Expectativas: só o quadro do PDF a publica. Contá-la como anomalia produzia
    # um `[aviso]` permanente, que aparecia em toda execução e nunca podia ser
    # resolvido. Alerta que não limpa ensina o dono a parar de ler os alertas.
    inesperadas = [
        o
        for o in do_pdf
        if o.fonte == store.FONTE_PDF and (o.indicador, o.horizonte) not in api.SEM_COBERTURA_NA_API
    ]
    if inesperadas:
        chaves = sorted({f"{o.indicador}/{o.horizonte}" for o in inesperadas})
        v.avisos.append(
            f"{len(inesperadas)} observação(ões) vieram do PDF sem que a API "
            f"devesse estar faltando: {', '.join(chaves)}. Essas linhas não "
            "têm dispersão."
        )
    return []


def _verificar_historico(observacoes: list[store.Observacao], hoje: date, v: Vereditos) -> None:
    if not observacoes:
        v.problemas.append("Histórico vazio — rode `python -m focus sincronizar`.")
        return

    locais: list[str] = []
    ultima = an.ultima_data(observacoes) or ""
    if calendario.esta_atrasado(ultima, hoje):
        esperada = calendario.edicao_esperada(hoje)
        locais.append(f"Histórico parado em {ultima}: a edição de {esperada} já deveria estar lá.")
    locais += _verificar_fonte(observacoes, v)

    # Uma só data no histórico significa que revisão, trajetória e
    # amplitude saem vazias — o painel abre e não diz nada.
    datas = an.datas_disponiveis(observacoes)
    if len(datas) < 2:
        locais.append(
            f"Histórico com {len(datas)} data(s) apenas. Sem ao menos duas "
            "edições não há revisão, trajetória nem amplitude: o dashboard "
            "sai vazio mesmo com o pipeline reportando sucesso."
        )
    v.julgar(locais, f"Histórico: {len(observacoes)} observações, última em {ultima}")


def _verificar_entrega(data_coletada: date | None, v: Vereditos) -> None:
    """O boletim saiu? Medido contra a COLETA, não contra o calendário.

    A falha que este vigia existe para pegar é "o download avança e o boletim
    não sai" — seis semanas disso passaram despercebidas. Ela aparece como
    entrega atrás da coleta, e assim é detectada já na primeira semana. Comparar
    com a data de hoje, como antes, acusava atraso sempre que o BCB simplesmente
    ainda não tinha publicado.
    """
    htmls = sorted(PASTA_SAIDA.glob("focus_*.html"), reverse=True)
    if not htmls:
        v.problemas.append("Nenhum resumo em output/focus/ — o agente nunca publicou.")
        return
    data_html = _data_do_nome(htmls[0])
    if data_html is None:
        return
    if data_coletada is not None and data_html < data_coletada:
        v.problemas.append(
            f"Coletamos a edição de {data_coletada} e o último resumo "
            f"publicado é o de {data_html}. O pipeline baixa dados mas "
            "não está entregando o boletim."
        )
    else:
        v.aprovados.append(f"Último resumo publicado: {htmls[0].name}")


def cmd_verificar(args: argparse.Namespace) -> int:
    """Diagnóstico: responde 'o pipeline está entregando?' com código de saída.

    Existe porque a falha real do projeto foi silenciosa: o download continuou
    rodando por seis semanas enquanto nenhum resumo era publicado, e o único
    alerta configurado cobria apenas a etapa de download.

    Contrato do relatório: cada assunto verificado produz **um** veredito. Um
    item que reprovou nunca aparece também como ``[ok]`` — quem lê o e-mail do
    vigia precisa poder contar os ``[ok]`` e confiar na conta.
    """
    hoje = args.hoje or date.today()
    v = Vereditos()

    # Primeiro de todos, para encabecar o relatorio: quem recebe o e-mail
    # precisa ler "ensaio" antes de ler "o pipeline parou".
    problema_do_ensaio, aviso_do_ensaio = ensaio_de_alerta(hoje)
    if problema_do_ensaio:
        v.problemas.append(problema_do_ensaio)
    if aviso_do_ensaio:
        v.avisos.append(aviso_do_ensaio)

    data_coletada = _verificar_coleta(hoje, v)
    _verificar_historico(store.carregar(args.historico), hoje, v)
    _verificar_entrega(data_coletada, v)

    for aprovado in v.aprovados:
        print(f"[ok] {aprovado}")
    for aviso in v.avisos:
        print(f"[aviso] {aviso}")
    for problema in v.problemas:
        _erro(f"[FALHA] {problema}")
    return 1 if v.problemas else 0


# ── Argumentos ────────────────────────────────────────────────────────────────


def _parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="focus", description=__doc__)
    p.add_argument("-v", "--verboso", action="store_true", help="log em nível DEBUG")
    sub = p.add_subparsers(dest="comando", required=True)

    fe = sub.add_parser(
        "feriado",
        help="diz se hoje é feriado nacional (os workflows pulam a rotina quando é)",
    )
    fe.add_argument(
        "--data",
        type=lambda s: datetime.strptime(s, "%Y-%m-%d").date(),
        default=None,
        help="sobrescreve a data de hoje (para testes)",
    )
    fe.set_defaults(func=cmd_feriado)

    pe = sub.add_parser(
        "pendente",
        help="há trabalho desta etapa? 0 = sim, 1 = em dia (os workflows pulam)",
    )
    pe.add_argument("etapa", choices=("resumo", "envio"))
    pe.add_argument("--historico", type=Path, default=store.CAMINHO_PADRAO)
    pe.set_defaults(func=cmd_pendente)

    b = sub.add_parser("baixar", help="baixa o PDF mais recente do Focus")
    b.add_argument("--destino", type=Path, default=PASTA_DADOS)
    b.add_argument("--sem-extrair", action="store_true", help="não extrai o texto depois")
    b.set_defaults(func=cmd_baixar)

    e = sub.add_parser("extrair", help="extrai o texto de um PDF")
    e.add_argument("--pdf", type=Path, default=None)
    e.add_argument("--forcar", action="store_true", help="reextrai mesmo se o .txt existir")
    e.set_defaults(func=cmd_extrair)

    s = sub.add_parser("sincronizar", help="atualiza o histórico de expectativas")
    s.add_argument("--historico", type=Path, default=store.CAMINHO_PADRAO)
    s.add_argument("--dias", type=int, default=730, help="janela retroativa (padrão: 730)")
    s.add_argument(
        "--exigir-api",
        action="store_true",
        help="falha se a API do BCB estiver indisponível, em vez de cair para o PDF",
    )
    s.set_defaults(func=cmd_sincronizar)

    d = sub.add_parser("dashboard", help="gera o dashboard estático")
    d.add_argument("--historico", type=Path, default=store.CAMINHO_PADRAO)
    d.add_argument("--destino", type=Path, default=dashboard.DESTINO_PADRAO)
    d.set_defaults(func=cmd_dashboard)

    m = sub.add_parser("email", help="monta e envia o e-mail semanal")
    m.add_argument("--historico", type=Path, default=store.CAMINHO_PADRAO)
    m.add_argument("--prosa", type=Path, default=None, help="Markdown escrito pelo agente")
    m.add_argument("--dest", default=None, help="destinatários (padrão: FOCUS_EMAIL_DEST)")
    m.add_argument("--url-dashboard", default=None)
    m.add_argument("--dry-run", action="store_true", help="monta sem enviar")
    m.add_argument(
        "--errata",
        action="store_true",
        help="reenvia a edição como errata, com o texto de output/focus/errata_AAAA-MM-DD.md",
    )
    m.add_argument(
        "--reenviar",
        action="store_true",
        help="envia mesmo que output/focus/focus_AAAA-MM-DD.html já exista",
    )
    m.set_defaults(func=cmd_email)

    v = sub.add_parser("verificar", help="diagnóstico de saúde do pipeline")
    v.add_argument("--historico", type=Path, default=store.CAMINHO_PADRAO)
    v.add_argument(
        "--hoje",
        type=lambda s: datetime.strptime(s, "%Y-%m-%d").date(),
        default=None,
        help="sobrescreve a data de hoje (para testes)",
    )
    v.set_defaults(func=cmd_verificar)

    return p


def main(argv: list[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    _configurar_log(args.verboso)
    try:
        return args.func(args)
    except (
        pdf.FocusIndisponivelError,
        LayoutDesconhecidoError,
        api.ApiExpectativasError,
        mail.CredenciaisAusentesError,
    ) as exc:
        _erro(f"ERRO: {exc}")
        return 2


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
