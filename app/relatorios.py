"""
Geração de relatórios em PDF para o Hospital Santo Antônio.
Requer a biblioteca reportlab:  pip install reportlab
"""
import glob
import io
import os
from datetime import datetime
from xml.sax.saxutils import escape

from reportlab.lib import colors
from reportlab.lib.pagesizes import A4, landscape
from reportlab.lib.styles import ParagraphStyle
from reportlab.lib.units import mm
from reportlab.platypus import SimpleDocTemplate, Paragraph, Spacer, Table, TableStyle, Image

STATUS_LABELS = {
    "regular": ("Regular", "#047857"),
    "irregular": ("Irregular", "#be123c"),
    "pendente": ("Pendente", "#b45309"),
    "inativo": ("Inativo", "#475569"),
}

AZUL = colors.HexColor("#0c4a6e")
CINZA = colors.HexColor("#475569")
MARGEM = 12 * mm
LARGURA_UTIL = landscape(A4)[0] - 2 * MARGEM


# ----------------------------------------------------------------------
# Peças compartilhadas pelos relatórios
# ----------------------------------------------------------------------
def _achar_logo():
    """Procura o arquivo da logo (Logo_HSA*.png) na pasta app, na pasta do projeto ou em app/static.
    Retorna o caminho encontrado, ou None se não existir."""
    pasta_app = os.path.dirname(os.path.abspath(__file__))
    pasta_projeto = os.path.dirname(pasta_app)
    for pasta in (pasta_app, pasta_projeto, os.path.join(pasta_app, "static")):
        achados = sorted(glob.glob(os.path.join(pasta, "Logo_HSA*.png")))
        if achados:
            return achados[0]
    return None


def _estilos():
    base = ParagraphStyle("base", fontName="Helvetica", fontSize=8,
                          textColor=colors.HexColor("#0f172a"), leading=10)
    titulo = ParagraphStyle("titulo", fontName="Helvetica-Bold", fontSize=15, textColor=AZUL, leading=18)
    sub = ParagraphStyle("sub", fontName="Helvetica", fontSize=9, textColor=CINZA, leading=12)
    return {
        "titulo": titulo,
        "titulo_dir": ParagraphStyle("titulo_dir", parent=titulo, alignment=2),
        "sub": sub,
        "sub_dir": ParagraphStyle("sub_dir", parent=sub, alignment=2),
        "cab": ParagraphStyle("cab", parent=base, fontName="Helvetica-Bold", textColor=colors.white),
        "cel": base,
        "cel_b": ParagraphStyle("cel_b", parent=base, fontName="Helvetica-Bold"),
    }


def _p(texto, estilo):
    return Paragraph(escape(str(texto or "—")), estilo)


def _cabecalho(titulo_relatorio, agora, gerado_por, linha_total, est):
    """Logo à esquerda; título, data, usuário e total à direita."""
    textos = [
        Paragraph(escape(titulo_relatorio), est["titulo_dir"]),
        Spacer(1, 1.5 * mm),
        Paragraph(f"Gerado em {agora.strftime('%d/%m/%Y às %H:%M')} por {escape(gerado_por or 'Sistema')}", est["sub_dir"]),
        Paragraph(linha_total, est["sub_dir"]),
    ]
    logo_path = _achar_logo()
    if logo_path:
        logo_w = 62 * mm
        logo = Image(logo_path, width=logo_w, height=logo_w * 270 / 1080, mask="auto")  # proporção 4:1
        cab = Table([[logo, textos]], colWidths=[logo_w + 4 * mm, LARGURA_UTIL - logo_w - 4 * mm])
    else:
        cab = Table([[Paragraph("HOSPITAL SANTO ANTÔNIO", est["titulo"]), textos]],
                    colWidths=[LARGURA_UTIL * 0.5, LARGURA_UTIL * 0.5])
    cab.setStyle(TableStyle([
        ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
        ("LEFTPADDING", (0, 0), (-1, -1), 0),
        ("RIGHTPADDING", (0, 0), (-1, -1), 0),
        ("LINEBELOW", (0, 0), (-1, 0), 1.2, AZUL),
        ("BOTTOMPADDING", (0, 0), (-1, 0), 4),
    ]))
    return cab


def _estilo_tabela():
    return TableStyle([
        ("BACKGROUND", (0, 0), (-1, 0), AZUL),
        ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
        ("ROWBACKGROUNDS", (0, 1), (-1, -1), [colors.white, colors.HexColor("#f1f5f9")]),
        ("LINEBELOW", (0, 0), (-1, -1), 0.25, colors.HexColor("#cbd5e1")),
        ("TOPPADDING", (0, 0), (-1, -1), 4),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 4),
        ("LEFTPADDING", (0, 0), (-1, -1), 5),
        ("RIGHTPADDING", (0, 0), (-1, -1), 5),
    ])


def _rodape(canvas, doc_):
    canvas.saveState()
    canvas.setFont("Helvetica", 7)
    canvas.setFillColor(colors.HexColor("#64748b"))
    canvas.drawString(MARGEM, 9 * mm, "Hospital Santo Antônio • Curvelo/MG")
    canvas.drawRightString(landscape(A4)[0] - MARGEM, 9 * mm, f"Página {doc_.page}")
    canvas.setFont("Helvetica-Oblique", 7)
    canvas.drawString(MARGEM, 5.5 * mm, "Sistema desenvolvido por Júlia Santos")
    canvas.restoreState()


def _novo_documento(buffer, titulo_pdf):
    return SimpleDocTemplate(
        buffer, pagesize=landscape(A4),
        leftMargin=MARGEM, rightMargin=MARGEM, topMargin=12 * mm, bottomMargin=14 * mm,
        title=titulo_pdf, author="Sistema de Fornecedores HSA",
    )


def _fmt_data(iso):
    """'2026-11-01' -> '01/11/2026'"""
    try:
        return datetime.strptime(str(iso), "%Y-%m-%d").strftime("%d/%m/%Y")
    except Exception:
        return str(iso or "—")


# ----------------------------------------------------------------------
# Relatório 1: Fornecedores
# ----------------------------------------------------------------------
def gerar_pdf_fornecedores(rows, gerado_por: str) -> bytes:
    """rows: lista de registros (sqlite3.Row ou dict) da tabela suppliers."""
    buffer = io.BytesIO()
    agora = datetime.now()
    est = _estilos()
    doc = _novo_documento(buffer, "Relatório de Fornecedores - Hospital Santo Antônio")

    contagem = {}
    for r in rows:
        contagem[r["status"]] = contagem.get(r["status"], 0) + 1
    ordem = [k for k in STATUS_LABELS if k in contagem] + [k for k in contagem if k not in STATUS_LABELS]
    resumo = " &nbsp;•&nbsp; ".join(
        f"{STATUS_LABELS.get(k, (k, ''))[0]}: <b>{contagem[k]}</b>" for k in ordem
    )

    elementos = [
        _cabecalho("Relatório de Fornecedores", agora, gerado_por,
                   f"Total: <b>{len(rows)}</b> fornecedor(es)", est),
        Spacer(1, 3 * mm),
        Paragraph(resumo or "Nenhum fornecedor cadastrado.", est["sub"]),
        Spacer(1, 4 * mm),
    ]

    dados = [[Paragraph(t, est["cab"]) for t in
              ["Fornecedor / Razão Social", "CNPJ", "Categoria", "Contato", "Telefone", "Situação"]]]
    for r in rows:
        rotulo, cor = STATUS_LABELS.get(r["status"], (r["status"], "#0f172a"))
        status_style = ParagraphStyle("st", parent=est["cel_b"], textColor=colors.HexColor(cor))
        fornecedor = Paragraph(
            f"<b>{escape(str(r['razao_social'] or '—'))}</b>"
            + (f"<br/><font size=7 color='#64748b'>{escape(str(r['nome_fantasia']))}</font>" if r["nome_fantasia"] else ""),
            est["cel"])
        contato = Paragraph(
            escape(str(r["contato_responsavel"] or "—"))
            + (f"<br/><font size=7 color='#64748b'>{escape(str(r['email']))}</font>" if r["email"] else ""),
            est["cel"])
        dados.append([fornecedor, _p(r["cnpj"], est["cel"]), _p(r["categoria"], est["cel"]),
                      contato, _p(r["telefone"], est["cel"]), Paragraph(escape(rotulo), status_style)])

    proporcoes = [0.28, 0.13, 0.19, 0.20, 0.10, 0.10]
    tabela = Table(dados, colWidths=[LARGURA_UTIL * p for p in proporcoes], repeatRows=1)
    tabela.setStyle(_estilo_tabela())
    elementos.append(tabela)

    doc.build(elementos, onFirstPage=_rodape, onLaterPages=_rodape)
    return buffer.getvalue()


# ----------------------------------------------------------------------
# Relatório 2: Repositório Digital de Documentos (com os filtros aplicados)
# ----------------------------------------------------------------------
def gerar_pdf_documentos(rows, filtros, gerado_por: str) -> bytes:
    """rows: documentos já na ordem desejada (registros com title, doc_type_name, razao_social, cnpj,
    data_emissao, data_vencimento).
    filtros: lista de textos dos filtros ativos (lista vazia = sem filtro)."""
    buffer = io.BytesIO()
    agora = datetime.now()
    hoje = agora.date()
    est = _estilos()
    doc = _novo_documento(buffer, "Relatório do Repositório de Documentos - Hospital Santo Antônio")

    def dias_para_vencer(r):
        try:
            return (datetime.strptime(r["data_vencimento"], "%Y-%m-%d").date() - hoje).days
        except Exception:
            return None

    vencidos = sum(1 for r in rows if (dias_para_vencer(r) is not None and dias_para_vencer(r) < 0))
    a_vencer = sum(1 for r in rows if (dias_para_vencer(r) is not None and 0 <= dias_para_vencer(r) <= 30))
    resumo = f"Vencidos: <b>{vencidos}</b> &nbsp;•&nbsp; Vencem em até 30 dias: <b>{a_vencer}</b>"

    # Caixa com os filtros aplicados
    if filtros:
        texto_filtros = " &nbsp;•&nbsp; ".join(escape(str(f)) for f in filtros)
    else:
        texto_filtros = "Nenhum filtro aplicado (todos os documentos)"
    caixa_filtros = Table(
        [[Paragraph(f"<b>Filtros aplicados:</b> {texto_filtros}", est["cel"])]],
        colWidths=[LARGURA_UTIL])
    caixa_filtros.setStyle(TableStyle([
        ("BACKGROUND", (0, 0), (-1, -1), colors.HexColor("#e0f2fe")),
        ("BOX", (0, 0), (-1, -1), 0.5, colors.HexColor("#7dd3fc")),
        ("LEFTPADDING", (0, 0), (-1, -1), 8), ("RIGHTPADDING", (0, 0), (-1, -1), 8),
        ("TOPPADDING", (0, 0), (-1, -1), 5), ("BOTTOMPADDING", (0, 0), (-1, -1), 5),
    ]))

    elementos = [
        _cabecalho("Relatório do Repositório de Documentos", agora, gerado_por,
                   f"Total: <b>{len(rows)}</b> documento(s)", est),
        Spacer(1, 3 * mm),
        caixa_filtros,
        Spacer(1, 2.5 * mm),
        Paragraph(resumo, est["sub"]),
        Spacer(1, 4 * mm),
    ]

    dados = [[Paragraph(t, est["cab"]) for t in
              ["Documento / Tipo", "Fornecedor", "Emissão", "Vencimento", "Prazo / Vigência"]]]
    for r in rows:
        dias = dias_para_vencer(r)
        if dias is None:
            prazo_txt, prazo_cor = "—", "#0f172a"
        elif dias < 0:
            prazo_txt, prazo_cor = f"Vencido há {abs(dias)} dia(s)", "#be123c"
        elif dias <= 30:
            prazo_txt, prazo_cor = f"Vence em {dias} dia(s)", "#b45309"
        else:
            prazo_txt, prazo_cor = f"Válido ({dias} dias)", "#047857"

        documento = Paragraph(
            f"<b>{escape(str(r['title'] or '—'))}</b>"
            + (f"<br/><font size=7 color='#64748b'>{escape(str(r['doc_type_name']))}</font>" if r["doc_type_name"] else ""),
            est["cel"])
        fornecedor = Paragraph(
            f"<b>{escape(str(r['razao_social'] or '—'))}</b>"
            + (f"<br/><font size=7 color='#64748b'>{escape(str(r['cnpj']))}</font>" if r["cnpj"] else ""),
            est["cel"])
        dados.append([
            documento, fornecedor,
            _p(_fmt_data(r["data_emissao"]), est["cel"]),
            _p(_fmt_data(r["data_vencimento"]), est["cel_b"]),
            Paragraph(escape(prazo_txt), ParagraphStyle("pz", parent=est["cel_b"], textColor=colors.HexColor(prazo_cor))),
        ])

    proporcoes = [0.31, 0.29, 0.10, 0.11, 0.19]
    tabela = Table(dados, colWidths=[LARGURA_UTIL * p for p in proporcoes], repeatRows=1)
    tabela.setStyle(_estilo_tabela())
    elementos.append(tabela)

    doc.build(elementos, onFirstPage=_rodape, onLaterPages=_rodape)
    return buffer.getvalue()
