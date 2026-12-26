"""Pruebas de subida de archivos y de lectura de formatos. No llaman a Claude."""

import base64
import io
import zipfile
from datetime import datetime

import pytest
from fastapi.testclient import TestClient

import app.agente.herramientas  # noqa: F401
from app.agente import lectores, subidas
from app.agente.registro import PREFIJO_MCP, REGISTRO

H = {"X-BAKI-Action": "1"}


@pytest.fixture
def carpeta(tmp_path, monkeypatch):
    monkeypatch.setattr(subidas, "CARPETA", tmp_path / "Subidos")
    return tmp_path / "Subidos"


@pytest.fixture
def cliente():
    from app.main import app

    return TestClient(app, base_url="http://127.0.0.1:8001")


def guardar(tmp_path, nombre, datos):
    ruta = tmp_path / nombre
    ruta.write_bytes(datos if isinstance(datos, bytes) else datos.encode("utf-8"))
    return ruta


def hacer_zip(**archivos):
    b = io.BytesIO()
    with zipfile.ZipFile(b, "w", zipfile.ZIP_DEFLATED) as z:
        for nombre, datos in archivos.items():
            z.writestr(nombre, datos)
    return b.getvalue()


def png(ancho, alto, color="white"):
    from PIL import Image

    b = io.BytesIO()
    Image.new("RGB", (ancho, alto), color).save(b, "PNG")
    return b.getvalue()


# ------------------------------------------------------------- subida

@pytest.mark.parametrize("sucio, limpio", [
    ("../../Windows/a.txt", "a.txt"), ("..\\..\\b.txt", "b.txt"), ("a:b?.pdf", "a_b_.pdf"),
    ("CON.txt", "_CON.txt"), ("informe.pdf. ", "informe.pdf"), ("", "archivo"), ("..", "archivo"),
    ("factura\u202efdp.exe", "factura_fdp.exe"), (".env", ".env"), ("año ñandú.docx", "año ñandú.docx"),
])
def test_nombre_seguro(sucio, limpio):
    assert subidas.nombre_seguro(sucio) == limpio


def test_subir_guarda_y_no_sobrescribe(cliente, carpeta):
    datos = bytes(range(256)) * 5000
    uno = cliente.post("/subir", params={"nombre": "foto.bin"}, content=datos, headers=H).json()
    dos = cliente.post("/subir", params={"nombre": "foto.bin"}, content=b"otro", headers=H).json()
    assert (uno["nombre"], dos["nombre"]) == ("foto.bin", "foto (2).bin")
    assert subidas.validar(uno["ruta"]).read_bytes() == datos
    assert not list(carpeta.rglob("*.subiendo"))


def test_subir_exige_autorizacion_y_respeta_el_maximo(cliente, carpeta, monkeypatch):
    assert cliente.post("/subir", params={"nombre": "a.txt"}, content=b"x").status_code == 403
    ajeno = {**H, "Origin": "https://malo.example"}
    assert cliente.post("/subir", params={"nombre": "a.txt"}, content=b"x", headers=ajeno).status_code == 403
    monkeypatch.setattr(subidas, "MAX_SUBIDA", 10)
    assert cliente.post("/subir", params={"nombre": "a.txt"}, content=b"x" * 11, headers=H).status_code == 413
    # Sin tamaño declarado también se corta, y no queda nada a medias.
    trozos = (b"x" * 6 for _ in range(3))
    assert cliente.post("/subir", params={"nombre": "a.txt"}, content=trozos, headers=H).status_code == 413
    assert not [f for f in carpeta.rglob("*") if f.is_file()]


def test_solo_se_adjunta_lo_que_esta_en_la_carpeta_de_subidas(cliente, carpeta, tmp_path):
    fuera = guardar(tmp_path, "secreto.txt", "x")
    with pytest.raises(ValueError):
        subidas.componer("hola", [str(fuera)])
    with pytest.raises(ValueError):
        subidas.componer("hola", [str(carpeta / ".." / "secreto.txt")])
    assert cliente.post("/subir/quitar", json={"ruta": str(fuera)}, headers=H).status_code == 400
    assert fuera.exists()


def test_componer_y_separar(cliente, carpeta):
    ruta = cliente.post("/subir", params={"nombre": "a b.pdf"}, content=b"x", headers=H).json()["ruta"]
    assert subidas.separar(subidas.componer("Resume", [ruta])) == ("Resume", ["a b.pdf"])
    assert subidas.separar(subidas.componer("", [ruta])) == (subidas.SIN_TEXTO, ["a b.pdf"])
    assert subidas.componer("hola", None) == "hola"
    escrito = f"mira\n\n{subidas.MARCA}\nesto no es una lista"
    assert subidas.separar(escrito) == (escrito, [])
    with pytest.raises(ValueError):
        subidas.componer("x", [ruta] * 21)


def test_websocket_pasa_los_adjuntos_al_agente(cliente, carpeta, monkeypatch):
    from app import main

    recibido = []

    class Falso:
        ocupado = False

        class aprobaciones:
            publicas = staticmethod(list)

        async def preguntar(self, texto):
            recibido.append(texto)
            await main.difundir({"type": "fin"})

    monkeypatch.setattr(main, "obtener_agente", lambda: Falso())
    ruta = cliente.post("/subir", params={"nombre": "a.txt"}, content=b"x", headers=H).json()["ruta"]
    with cliente.websocket_connect("/ws", headers={"origin": "http://127.0.0.1:8001", "host": "127.0.0.1:8001"}) as ws:
        ws.receive_json()
        ws.send_json({"type": "mensaje", "texto": "lee", "adjuntos": ["C:\\Windows\\win.ini"]})
        assert ws.receive_json()["type"] == "error"
        ws.send_json({"type": "mensaje", "texto": "lee", "adjuntos": [ruta]})
        assert ws.receive_json()["type"] == "fin"
    assert len(recibido) == 1 and ruta in recibido[0]


# ------------------------------------------------------------- lectura

def test_texto_en_varias_codificaciones(tmp_path):
    for cod in ("utf-8", "utf-8-sig", "utf-16", "cp1252"):
        ruta = guardar(tmp_path, f"{cod}.csv", "año;niño\n1;2".encode(cod))
        assert lectores.leer(ruta)["texto"] == "año;niño\n1;2", cod


def test_por_tramos_se_lee_entero(tmp_path):
    original = "".join(f"línea {i}\n" for i in range(3000))
    ruta, leido, desde = guardar(tmp_path, "largo.txt", original), "", 0
    while desde is not None:
        r = lectores.leer(ruta, desde, maximo=5000)
        leido, desde = leido + r["texto"], r["siguiente"]
    assert leido == original


W = 'xmlns:w="urn:w" xmlns:r="urn:r" xmlns:a="urn:a" xmlns:p="urn:p" xmlns:c="urn:c" xmlns:mc="urn:mc" xmlns:wps="urn:wps"'


def rels(**destinos):
    return "<Relationships>" + "".join(f'<Relationship Id="{k}" Target="{v}"/>' for k, v in destinos.items()) + "</Relationships>"


GRAFICO = (
    f'<c:chartSpace {W}><c:title><a:t>Ventas</a:t></c:title><c:ser><c:tx><c:pt idx="0"><c:v>2026</c:v></c:pt></c:tx>'
    '<c:cat><c:pt idx="0"><c:v>Enero</c:v></c:pt></c:cat><c:val><c:pt idx="0"><c:v>42</c:v></c:pt></c:val></c:ser></c:chartSpace>'
)


def test_word_no_pierde_ni_inventa_contenido(tmp_path):
    def p(x, props=""):
        return f"<w:p>{props}<w:r><w:t>{x}</w:t></w:r></w:p>"

    def tc(x):
        return f"<w:tc>{x}</w:tc>"

    cuerpo = (
        p("Título", '<w:pPr><w:pStyle w:val="Heading1"/></w:pPr>') + p("Se&#241;or &amp; Cía")
        + p("punto", '<w:pPr><w:numPr><w:ilvl w:val="1"/></w:numPr></w:pPr>')
        + "<w:p><w:r><w:t>precio </w:t></w:r><w:del><w:r><w:delText>100</w:delText></w:r></w:del><w:ins><w:r><w:t>200</w:t></w:r></w:ins>"
        + '<w:r><w:footnoteReference w:id="2"/></w:r></w:p>'
        + f"<w:tbl><w:tr>{tc(p('A'))}{tc(p('B1') + p('B2'))}</w:tr></w:tbl>"
        + "<w:p><mc:AlternateContent><mc:Choice><wps:txbx><w:txbxContent>" + p("recuadro") + "</w:txbxContent></wps:txbx></mc:Choice>"
        + "<mc:Fallback>" + p("recuadro") + "</mc:Fallback></mc:AlternateContent></w:p>"
        + '<w:p><w:r><a:blip r:embed="i1"/><c:chart r:id="g1"/></w:r></w:p>'
    )
    docx = hacer_zip(**{
        "word/document.xml": f"<w:document {W}><w:body>{cuerpo}</w:body></w:document>",
        "word/_rels/document.xml.rels": rels(i1="media/image1.png", g1="charts/chart1.xml"),
        "word/media/image1.png": png(20, 10), "word/charts/chart1.xml": GRAFICO,
        "word/footnotes.xml": f'<w:footnotes {W}><w:footnote w:id="2">{p("IVA aparte")}</w:footnote></w:footnotes>',
        "word/header1.xml": f"<w:hdr {W}>{p('Cabecera')}</w:hdr>",
    })
    ruta = guardar(tmp_path, "a.docx", docx)
    texto = lectores.leer(ruta)["texto"]
    for trozo in ("# Título", "Señor & Cía", "  • punto", "precio 200[nota 2]", "| A | B1 / B2 |", "[2] IVA aparte",
                  "Cabecera", "[imagen: word/media/image1.png]", "2026: Enero = 42"):
        assert trozo in texto, trozo
    assert "100" not in texto and texto.count("recuadro") == 1
    assert "20×10" in lectores.leer(ruta, dentro="word/media/image1.png")["texto"]


def test_excel_con_valores_formulas_y_celdas_citables(tmp_path):
    from openpyxl import Workbook
    from openpyxl.comments import Comment

    libro = Workbook()
    h = libro.active
    h.title = "Ventas"
    h.append(["Cliente", "Fecha", "Total"])
    h.append([None, None, None])
    h.append(["Ana", datetime(2026, 12, 1), 0.1 + 0.2, 0.21, "=C3*2"])
    h["D3"].number_format = "0%"
    h["A3"].comment = Comment("ojo", "yo")
    libro.create_sheet("Otra").sheet_state = "hidden"
    b = io.BytesIO()
    libro.save(b)
    texto = lectores.leer(guardar(tmp_path, "a.xlsx", b.getvalue()))["texto"]
    for trozo in ("hoja «Ventas»", "3\tAna\t2026-12-01\t0.3\t21%\t=C3*2", "E3: =C3*2", "[aviso] 1 fórmulas", "A3: ojo", "«Otra» (oculta)"):
        assert trozo in texto, trozo
    # Un .xlsx con otra extensión se reconoce por su contenido.
    assert "Ana" in lectores.leer(guardar(tmp_path, "b.xls", b.getvalue()))["texto"]


def test_powerpoint_en_su_orden_real(tmp_path):
    def dia(x):
        return f"<p:sld {W}><a:p><a:r><a:t>{x}</a:t></a:r></a:p></p:sld>"

    pptx = hacer_zip(**{
        "ppt/presentation.xml": f'<p:presentation {W}><p:sldId id="256" r:id="b"/><p:sldId id="257" r:id="a"/></p:presentation>',
        "ppt/_rels/presentation.xml.rels": rels(a="slides/slide1.xml", b="slides/slide2.xml"),
        "ppt/slides/slide1.xml": dia("Uno"), "ppt/slides/slide2.xml": dia("Dos"),
        "ppt/slides/_rels/slide2.xml.rels": rels(n="../notesSlides/notesSlide1.xml"),
        "ppt/notesSlides/notesSlide1.xml": dia("Nota del dos"),
    })
    texto = lectores.leer(guardar(tmp_path, "a.pptx", pptx))["texto"]
    assert texto.index("Dos") < texto.index("Nota del dos") < texto.index("Uno")


def test_otros_formatos_de_texto(tmp_path):
    ns = 'xmlns:text="urn:t" xmlns:table="urn:b" xmlns:o="urn:o"'
    odt = (f"<o:body {ns}><text:p>Hola<text:s text:c=\"2\"/>mundo</text:p><table:table table:name=\"T\"><table:table-row>"
           '<table:table-cell table:number-columns-repeated="2"><text:p>7</text:p></table:table-cell></table:table-row></table:table></o:body>')
    texto = lectores.leer(guardar(tmp_path, "a.odt", hacer_zip(**{"content.xml": odt})))["texto"]
    assert "Hola  mundo" in texto and "| 7 | 7 |" in texto
    assert "Hola" in lectores.leer(guardar(tmp_path, "a.rtf", rb"{\rtf1\ansi Hola}"))["texto"]
    cuaderno = '{"cells":[{"cell_type":"code","source":["1+1"],"outputs":[{"data":{"text/plain":["2"]}}]}]}'
    assert "1+1\n[salida]\n2" in lectores.leer(guardar(tmp_path, "a.ipynb", cuaderno))["texto"]


def test_correo_y_su_adjunto(tmp_path):
    from email.message import EmailMessage

    m = EmailMessage()
    m["From"], m["Subject"] = "a@b.es", "Cita"
    m.set_content("<p>Nos vemos</p><script>malo()</script>", subtype="html")
    m.add_attachment("importe 50".encode(), maintype="text", subtype="plain", filename="nota.txt")
    ruta = guardar(tmp_path, "a.eml", m.as_bytes())
    texto = lectores.leer(ruta)["texto"]
    assert "Subject: Cita" in texto and "Nos vemos" in texto and "malo" not in texto and "- nota.txt" in texto
    assert lectores.leer(ruta, dentro="nota.txt")["texto"] == "importe 50"


def test_sqlite_y_comprimidos_que_no_son_zip(tmp_path):
    import sqlite3
    import tarfile

    con = sqlite3.connect(tmp_path / "a.db")
    con.execute("create table clientes (nombre)")
    con.execute("insert into clientes values ('Ana')")
    con.commit()
    con.close()
    assert "| Ana |" in lectores.leer(tmp_path / "a.db")["texto"]
    dentro = guardar(tmp_path, "nota.txt", "dentro del tar")
    with tarfile.open(tmp_path / "a.tar.gz", "w:gz") as t:
        t.add(dentro, "docs/nota.txt")
    assert "docs/nota.txt" in lectores.leer(tmp_path / "a.tar.gz")["texto"]
    assert lectores.leer(tmp_path / "a.tar.gz", dentro="docs/nota.txt")["texto"] == "dentro del tar"


def test_zip_se_lista_y_se_lee_por_dentro(tmp_path):
    ruta = guardar(tmp_path, "a.zip", hacer_zip(**{"docs/nota.txt": "dentro del zip"}))
    assert "docs/nota.txt" in lectores.leer(ruta)["texto"]
    assert lectores.leer(ruta, dentro="docs/nota.txt")["texto"] == "dentro del zip"
    with pytest.raises(lectores.NoLegible):
        lectores.leer(ruta, dentro="../../otro.txt")


def test_bomba_zip_no_se_abre(tmp_path, monkeypatch):
    monkeypatch.setattr(lectores, "MAX_DESCOMPRIMIDO", 1000)
    for nombre, dentro in (("a.zip", "x"), ("a.docx", "")):
        ruta = guardar(tmp_path, nombre, hacer_zip(**{"x": "0" * 5000, "word/document.xml": "x"}))
        with pytest.raises(lectores.NoLegible, match="descomprimirlo"):
            lectores.leer(ruta, dentro=dentro)


def test_imagen_llega_reducida_y_sobre_blanco(tmp_path):
    from PIL import Image

    b = io.BytesIO()
    Image.new("RGBA", (4000, 2000), (0, 0, 0, 0)).save(b, "PNG")
    ruta = guardar(tmp_path, "logo.png", b.getvalue())
    r = lectores.leer(ruta)
    im = Image.open(io.BytesIO(r["imagenes"][0]))
    assert im.size == (1568, 784) and im.getpixel((5, 5)) == (255, 255, 255)
    assert "4000×2000" in r["texto"]
    zona = lectores.leer(ruta, zona="0,0,25,50")
    assert Image.open(io.BytesIO(zona["imagenes"][0])).size == (1000, 1000)
    for mala in ("50,50,10,10", "hola"):
        with pytest.raises(lectores.NoLegible):
            lectores.leer(ruta, zona=mala)


def test_captura_muy_larga_va_en_trozos_legibles(tmp_path):
    from PIL import Image

    ruta, alturas, desde = guardar(tmp_path, "movil.png", png(1000, 12000)), 0, 0
    while desde is not None:
        r = lectores.leer(ruta, desde)
        for i in r["imagenes"]:
            im = Image.open(io.BytesIO(i))
            assert im.width == 1000  # sin encoger
            alturas += im.height
        desde = r["siguiente"]
    assert alturas >= 12000


def hacer_pdf(hojas):
    from PIL import Image

    b = io.BytesIO()
    imagenes = [Image.new("RGB", (600, 800), "gray") for _ in range(hojas)]
    imagenes[0].save(b, "PDF", save_all=True, append_images=imagenes[1:])
    return b.getvalue()


def test_pdf_escaneado_va_como_imagen_por_paginas(tmp_path):
    ruta = guardar(tmp_path, "escaneado.pdf", hacer_pdf(8))
    r = lectores.leer(ruta)
    assert len(r["imagenes"]) == 6 and r["siguiente"] == 6 and "no es fiable" in r["texto"]
    r = lectores.leer(ruta, 6)
    assert len(r["imagenes"]) == 2 and r["siguiente"] is None and "página 8" in r["texto"]
    with pytest.raises(lectores.NoLegible, match="8 páginas"):
        lectores.leer(ruta, 8)


def test_pdf_con_letras_separadas_se_marca_como_dudoso():
    assert lectores._texto_dudoso("J A V I E R  P R E S U P U E S T O  T O T A L  D E L  M E S")
    assert not lectores._texto_dudoso("Presupuesto total del mes de diciembre: 1.250 euros más IVA y gastos.")


@pytest.mark.parametrize("nombre, datos", [
    ("raro.bin", b"OggS\x00\x01"), ("roto.docx", b"no soy un zip"), ("roto.pdf", b"%PDF-1.4 roto"),
    ("roto.png", b"nada"), ("raro.dat", b"\x00\x01\x02" * 50),
])
def test_lo_que_no_se_puede_leer_se_dice(tmp_path, nombre, datos):
    with pytest.raises(lectores.NoLegible):
        lectores.leer(guardar(tmp_path, nombre, datos))


def test_vacio(tmp_path):
    assert "vacío" in lectores.leer(guardar(tmp_path, "a.txt", b""))["texto"]


def test_herramienta_devuelve_la_imagen_a_claude(tmp_path):
    import asyncio

    from PIL import Image

    b = io.BytesIO()
    Image.new("RGB", (50, 50), "red").save(b, "PNG")
    ruta = guardar(tmp_path, "rojo.png", b.getvalue())
    leer = REGISTRO[PREFIJO_MCP + "leer_archivo"].sdk.handler
    r = asyncio.run(leer({"ruta": str(ruta)}))
    assert [c["type"] for c in r["content"]] == ["text", "image"]
    assert base64.b64decode(r["content"][1]["data"]).startswith(b"\xff\xd8")
    r = asyncio.run(leer({"ruta": str(guardar(tmp_path, "a.dat", b"\x00\x01\x02" * 50))}))
    assert r["is_error"] and "no es compatible" in r["content"][0]["text"]
