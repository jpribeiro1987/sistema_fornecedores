"""Junta todos os documentos de um fornecedor em um único PDF."""
import base64
import io
import os
import re
from datetime import datetime
from xml.sax.saxutils import escape

from PIL import Image, ImageOps
from pypdf import PdfReader, PdfWriter
from reportlab.lib import colors
from reportlab.lib.pagesizes import A4
from reportlab.lib.styles import getSampleStyleSheet, ParagraphStyle
from reportlab.lib.units import mm
from reportlab.lib.utils import ImageReader
from reportlab.pdfgen import canvas
from reportlab.platypus import SimpleDocTemplate, Paragraph, Spacer, Table, TableStyle



LADO_MAXIMO = 2000   # pixels: suficiente para leitura e impressão em A4
_PRONTOS = {}        # PDFs já gerados, por fornecedor


def _data_br(texto):
    try:
        return datetime.strptime(texto, "%Y-%m-%d").strftime("%d/%m/%Y")
    except (TypeError, ValueError):
        return texto or "-"


def _imagem_para_pdf(caminho):
    """Coloca uma imagem JPG/PNG centralizada em uma página A4."""
    img = Image.open(caminho)
    img.draft("RGB", (LADO_MAXIMO, LADO_MAXIMO))   # abre JPG grande bem mais rápido
    img = ImageOps.exif_transpose(img)             # corrige foto de celular virada
    img.thumbnail((LADO_MAXIMO, LADO_MAXIMO))      # reduz fotos grandes
    img = img.convert("RGBA")
    fundo = Image.new("RGB", img.size, "white")
    fundo.paste(img, mask=img.getchannel("A"))

    foto = io.BytesIO()
    fundo.save(foto, "JPEG", quality=85)
    foto.seek(0)

    buffer = io.BytesIO()
    largura, altura = A4
    margem = 10 * mm
    c = canvas.Canvas(buffer, pagesize=A4)
    c.drawImage(ImageReader(foto), margem, margem, largura - 2 * margem, altura - 2 * margem,
                preserveAspectRatio=True, anchor="c")
    c.save()
    buffer.seek(0)
    return buffer


def _abrir_como_pdf(caminho):
    if caminho.lower().endswith(".pdf"):
        leitor = PdfReader(caminho)
        if leitor.is_encrypted:
            leitor.decrypt("")
    else:
        leitor = PdfReader(_imagem_para_pdf(caminho))
    len(leitor.pages)   # gera erro aqui se o arquivo não puder ser lido
    return leitor


AZUL_ESCURO = colors.HexColor("#0a4a5b")
AZUL_CLARO = colors.HexColor("#6bb8c9")
FUNDO = colors.HexColor("#f0f8fa")
TELA = os.path.join(os.path.dirname(os.path.abspath(__file__)), "templates", "index.html")


def _logo():
    """Usa a mesma logo da tela (a maior imagem embutida no index.html)."""
    try:
        with open(TELA, encoding="utf-8") as f:
            imagens = re.findall(r"data:image/png;base64,([A-Za-z0-9+/=]+)", f.read())
        return ImageReader(io.BytesIO(base64.b64decode(max(imagens, key=len))))
    except Exception as e:
        print(f"[Dossiê] Logo não carregada: {e}")
        return None


def _capa(fornecedor, linhas):
    buffer = io.BytesIO()
    largura, altura = A4
    doc = SimpleDocTemplate(buffer, pagesize=A4, leftMargin=15 * mm, rightMargin=15 * mm,
                            topMargin=38 * mm, bottomMargin=22 * mm,
                            title=f"Documentação - {fornecedor['razao_social']}")
    base = getSampleStyleSheet()["BodyText"]
    celula = ParagraphStyle("celula", parent=base, fontSize=8.5, leading=11)
    cab = ParagraphStyle("cab", parent=celula, fontName="Helvetica-Bold", textColor=colors.white)
    secao = ParagraphStyle("secao", parent=base, fontName="Helvetica-Bold", fontSize=11,
                           textColor=AZUL_ESCURO, spaceAfter=6)

    def p(texto, estilo=celula):
        return Paragraph(escape(str(texto)), estilo)

    def rotulo(nome, valor):
        return Paragraph(f"<b>{nome}:</b> {escape(str(valor or '-'))}", celula)

    quadro = Table([
        [rotulo("Razão Social", fornecedor["razao_social"]), rotulo("CNPJ", fornecedor["cnpj"])],
        [rotulo("Categoria", fornecedor.get("categoria")),
         rotulo("Situação", (fornecedor.get("status") or "-").capitalize())],
    ], colWidths=[115 * mm, 65 * mm])
    quadro.setStyle(TableStyle([
        ("BACKGROUND", (0, 0), (-1, -1), FUNDO),
        ("LINEBEFORE", (0, 0), (0, -1), 3, AZUL_ESCURO),
        ("VALIGN", (0, 0), (-1, -1), "TOP"),
        ("TOPPADDING", (0, 0), (-1, -1), 5),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 5),
    ]))

    hoje = datetime.now().strftime("%Y-%m-%d")
    dados = [[p(t, cab) for t in ("Documento", "Vencimento", "Página")]]
    for d, pagina in linhas:
        vencimento = p(_data_br(d["data_vencimento"]))
        if d["data_vencimento"] < hoje:
            vencimento = Paragraph(
                f"<font color='#be123c'><b>{_data_br(d['data_vencimento'])}<br/>VENCIDO</b></font>", celula)
        dados.append([
            p(f"{d['doc_type_name'] or d['doc_type_code']} - {d['title']}"),
            vencimento,
            p(pagina),
        ])

    tabela = Table(dados, colWidths=[126 * mm, 30 * mm, 24 * mm], repeatRows=1)
    tabela.setStyle(TableStyle([
        ("BACKGROUND", (0, 0), (-1, 0), AZUL_ESCURO),
        ("ROWBACKGROUNDS", (0, 1), (-1, -1), [colors.white, FUNDO]),
        ("GRID", (0, 0), (-1, -1), 0.5, colors.HexColor("#c5d8de")),
        ("VALIGN", (0, 0), (-1, -1), "TOP"),
        ("TOPPADDING", (0, 0), (-1, -1), 5),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 5),
    ]))

    logo = _logo()
    emissao = datetime.now().strftime("%d/%m/%Y %H:%M")

    def moldura(c, d):
        c.saveState()
        if logo:
            c.drawImage(logo, 15 * mm, altura - 25 * mm, width=60 * mm, height=15 * mm,
                        preserveAspectRatio=True, anchor="w", mask="auto")
        c.setFillColor(AZUL_ESCURO)
        c.setFont("Helvetica-Bold", 13)
        c.drawRightString(largura - 15 * mm, altura - 16 * mm, "DOCUMENTAÇÃO DO FORNECEDOR")
        c.setFillColor(colors.HexColor("#64748b"))
        c.setFont("Helvetica", 8)
        c.drawRightString(largura - 15 * mm, altura - 21 * mm, f"Emitido em {emissao}")
        c.setStrokeColor(AZUL_CLARO)
        c.setLineWidth(2)
        c.line(15 * mm, altura - 29 * mm, largura - 15 * mm, altura - 29 * mm)
        c.setLineWidth(0.5)
        c.line(15 * mm, 17 * mm, largura - 15 * mm, 17 * mm)
        c.setFont("Helvetica", 7)
        c.drawString(15 * mm, 12 * mm,
                     "Hospital Santo Antônio - Pça. Dr. Márcio de Carvalho Lopes Filho, 501, Centro, Curvelo/MG")
        c.drawString(15 * mm, 8.5 * mm, "CNPJ: 19.989.904/0001-10")
        c.drawRightString(largura - 15 * mm, 12 * mm, f"Página {d.page}")
        c.restoreState()

    doc.build([quadro, Spacer(1, 7 * mm), p("Índice de documentos", secao), tabela],
              onFirstPage=moldura, onLaterPages=moldura)
    buffer.seek(0)
    return PdfReader(buffer)


def gerar_dossie(fornecedor, documentos, pasta_uploads) -> bytes:
    """Devolve o PDF pronto; só gera de novo se algo mudou (ou em um novo dia)."""
    arquivos = []
    for d in documentos:
        caminho = os.path.join(pasta_uploads, d["file_path"])
        arquivos.append(os.path.getmtime(caminho) if os.path.exists(caminho) else None)
    chave = repr((datetime.now().date(), fornecedor, documentos, arquivos))

    guardado = _PRONTOS.get(fornecedor.get("id"))
    if guardado and guardado[0] == chave:
        return guardado[1]

    pdf = _montar_dossie(fornecedor, documentos, pasta_uploads)
    if len(_PRONTOS) >= 20:                      # limita o uso de memória
        _PRONTOS.pop(next(iter(_PRONTOS)))
    _PRONTOS[fornecedor.get("id")] = (chave, pdf)
    return pdf


def _montar_dossie(fornecedor, documentos, pasta_uploads) -> bytes:
    """Devolve o PDF único: capa com índice seguida de todos os documentos."""
    abertos = []
    for d in documentos:
        try:
            abertos.append((d, _abrir_como_pdf(os.path.join(pasta_uploads, d["file_path"]))))
        except Exception as e:
            print(f"[Dossiê] Não foi possível incluir {d['file_path']}: {e}")
            abertos.append((d, None))

    def montar_linhas(paginas_capa):
        linhas, pagina = [], paginas_capa + 1
        for d, leitor in abertos:
            if leitor is None:
                linhas.append((d, "Não incluído"))
            else:
                linhas.append((d, pagina))
                pagina += len(leitor.pages)
        return linhas

    # A capa pode ter mais de uma página: calcula e refaz com a numeração certa
    capa = _capa(fornecedor, montar_linhas(1))
    if len(capa.pages) > 1:
        capa = _capa(fornecedor, montar_linhas(len(capa.pages)))

    saida = PdfWriter()
    saida.append(capa)
    for _, leitor in abertos:
        if leitor is not None:
            saida.append(leitor, import_outline=False)

    buffer = io.BytesIO()
    saida.write(buffer)
    return buffer.getvalue()
