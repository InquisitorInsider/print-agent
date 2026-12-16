"""Render de trabajos de impresión y envío a la impresora por smbclient.

El agente es genérico. Un trabajo puede venir de dos formas:

1) Documento por bloques (recomendado): el sistema describe el ticket con una
   lista de bloques y el agente los convierte a ESC/POS (o a texto plano si la
   impresora usa driver de fabricante). El sistema NO necesita conocer ESC/POS.

       {
         "blocks": [
           {"type": "text",    "text": "RUTA80", "align": "center",
                                "bold": true, "size": "double"},
           {"type": "line"},
           {"type": "row",     "left": "2 x Pollo", "right": "37.80", "bold": true},
           {"type": "text",    "text": "   > con ají"},
           {"type": "qr",      "data": "https://...", "size": 6},
           {"type": "barcode", "data": "123456789", "symbology": "CODE128"},
           {"type": "feed",    "lines": 2},
           {"type": "cut"},
           {"type": "drawer"}
         ]
       }

   Tipos de bloque:
     text     -> text, align(left|center|right), bold, underline,
                 size(normal|double|double_h|double_w)
     row      -> left, right (justificados al ancho), bold
     line     -> char (por defecto "-"), full width
     feed     -> lines (n saltos de línea)
     cut      -> corte de papel (mode: partial|full)
     drawer   -> pulso para cajón de dinero
     qr       -> data, size(1-16)
     barcode  -> data, symbology(CODE128|CODE39|EAN13), height, hri(bool)
     image    -> base64 (PNG/JPG), width_dots (opcional): imagen DENTRO del
                 mismo trabajo, sin corte propio (12 nov 2026: ticket del
                 sorteo pegado a la hoja de delivery). En texto plano se omite.

2) Crudo (raw): el sistema manda contenido ya formateado.
       {"raw": {"text": "....."}}                 # texto plano
       {"raw": {"escpos_base64": "G1.../..="}}    # bytes ESC/POS en base64

3) Imagen (solo por /print-image, más lento que 1 y 2 por el rasterizado):
       {"image": {"base64": "iVBORw0...", "width_dots": 576,
                  "cut": true, "feed_after": 1}}
   Requiere una impresora en modo "escpos" (no aplica a print_mode=text).
"""
from __future__ import annotations

import base64
import io
import os
import socket
import subprocess
import tempfile
import textwrap

from PIL import Image

# --- Comandos ESC/POS ---
ESC = b"\x1b"
GS = b"\x1d"
INIT = ESC + b"@"
ALIGN = {"left": ESC + b"a\x00", "center": ESC + b"a\x01", "right": ESC + b"a\x02"}
BOLD_ON, BOLD_OFF = ESC + b"E\x01", ESC + b"E\x00"
UL_ON, UL_OFF = ESC + b"-\x01", ESC + b"-\x00"
SIZE = {
    "normal": GS + b"!\x00",
    "double": GS + b"!\x11",     # alto + ancho doble
    "double_h": GS + b"!\x01",   # solo alto doble
    "double_w": GS + b"!\x10",   # solo ancho doble
}
FEED = b"\n"
CUT_PARTIAL = GS + b"V\x42\x00"
CUT_FULL = GS + b"V\x41\x00"
DRAWER = ESC + b"p\x00\x19\xfa"

# Mapa codepage -> tabla ESC/POS (comando ESC t n) para que el HARDWARE
# interprete bien los acentos. cp850 es lo habitual en español.
_CODEPAGE_TABLE = {
    "cp437": 0, "cp850": 2, "cp860": 3, "cp863": 4, "cp865": 5,
    "cp858": 19, "cp852": 18, "cp1252": 16, "windows-1252": 16,
}


# ----------------------------- helpers -----------------------------
def _enc(text: str, codepage: str) -> bytes:
    try:
        return str(text).encode(codepage, errors="replace")
    except LookupError:
        return str(text).encode("ascii", errors="replace")


def _wrap(text: str, width: int) -> list[str]:
    out: list[str] = []
    for line in str(text).split("\n"):
        out.extend(textwrap.wrap(line, width=width) or [""])
    return out


def _row(left: str, right: str, width: int) -> str:
    left, right = str(left), str(right)
    if len(left) + 1 + len(right) <= width:
        return left + right.rjust(width - len(left))
    # no cabe en una línea: izquierda envuelta y derecha alineada abajo
    lines = _wrap(left, width)
    if right:
        lines.append(right.rjust(width))
    return "\n".join(lines)


def _codepage_select(codepage: str) -> bytes:
    n = _CODEPAGE_TABLE.get((codepage or "").lower())
    return ESC + b"t" + bytes([n]) if n is not None else b""


# ----------------------------- QR y código de barras -----------------------------
def _qr(data: str, size: int = 6) -> bytes:
    raw = data.encode("utf-8", errors="replace")
    size = max(1, min(16, int(size or 6)))
    store_len = len(raw) + 3
    pl, ph = store_len & 0xFF, (store_len >> 8) & 0xFF
    out = bytearray()
    out += GS + b"(k\x04\x00\x31\x41\x32\x00"          # modelo 2
    out += GS + b"(k\x03\x00\x31\x43" + bytes([size])   # tamaño del módulo
    out += GS + b"(k\x03\x00\x31\x45\x30"               # corrección de errores L
    out += GS + b"(k" + bytes([pl, ph]) + b"\x31\x50\x30" + raw  # datos
    out += GS + b"(k\x03\x00\x31\x51\x30"               # imprimir
    return bytes(out)


def _barcode(data: str, symbology: str = "CODE128", height: int = 80, hri: bool = True) -> bytes:
    out = bytearray()
    out += GS + b"h" + bytes([max(1, min(255, int(height or 80)))])  # altura
    out += GS + b"w\x02"                                             # ancho módulo
    out += GS + b"H" + (b"\x02" if hri else b"\x00")                 # HRI debajo
    sym = (symbology or "CODE128").upper()
    if sym == "CODE128":
        payload = b"{B" + data.encode("ascii", errors="replace")
        out += GS + b"k\x49" + bytes([len(payload)]) + payload
    elif sym == "CODE39":
        payload = data.encode("ascii", errors="replace")
        out += GS + b"k\x04" + payload + b"\x00"
    elif sym == "EAN13":
        payload = data.encode("ascii", errors="replace")
        out += GS + b"k\x02" + payload + b"\x00"
    else:
        payload = b"{B" + data.encode("ascii", errors="replace")
        out += GS + b"k\x49" + bytes([len(payload)]) + payload
    return bytes(out)


# ----------------------------- render por bloques -----------------------------
def render_blocks_escpos(blocks: list, printer_cfg: dict) -> bytes:
    width = int(printer_cfg.get("paper_width_chars") or 48)
    codepage = printer_cfg.get("codepage") or "cp850"
    out = bytearray()
    out += INIT
    out += _codepage_select(codepage)

    for b in blocks or []:
        if isinstance(b, str):
            b = {"type": "text", "text": b}
        t = (b.get("type") or "text").lower()

        if t == "text":
            out += ALIGN.get(b.get("align", "left"), ALIGN["left"])
            if b.get("bold"):
                out += BOLD_ON
            if b.get("underline"):
                out += UL_ON
            size = b.get("size", "normal")
            out += SIZE.get(size, SIZE["normal"])
            # Con ancho doble caben la mitad de caracteres por línea: se parte
            # por palabras a ese ancho, si no la impresora corta a mitad de
            # palabra (direcciones largas en la hoja de delivery, 4 oct 2026).
            ancho = width // 2 if size in ("double", "double_w") else width
            for line in _wrap(b.get("text", ""), ancho):
                out += _enc(line, codepage) + FEED
            out += SIZE["normal"]
            if b.get("underline"):
                out += UL_OFF
            if b.get("bold"):
                out += BOLD_OFF
            out += ALIGN["left"]

        elif t == "row":
            if b.get("bold"):
                out += BOLD_ON
            for line in _row(b.get("left", ""), b.get("right", ""), width).split("\n"):
                out += _enc(line, codepage) + FEED
            if b.get("bold"):
                out += BOLD_OFF

        elif t in ("line", "divider"):
            ch = (b.get("char") or "-")[:1]
            out += _enc(ch * width, codepage) + FEED

        elif t == "feed":
            out += FEED * max(1, int(b.get("lines", 1)))

        elif t == "qr":
            out += ALIGN.get(b.get("align", "center"), ALIGN["center"])
            out += _qr(b.get("data", ""), b.get("size", 6))
            out += FEED + ALIGN["left"]

        elif t == "barcode":
            out += ALIGN.get(b.get("align", "center"), ALIGN["center"])
            out += _barcode(b.get("data", ""), b.get("symbology", "CODE128"),
                            b.get("height", 80), b.get("hri", True))
            out += FEED + ALIGN["left"]

        elif t == "image":
            out += ALIGN["center"]
            out += _imagen_a_raster(b.get("base64") or "", b.get("width_dots"), printer_cfg)
            out += ALIGN["left"]
            # tras GS v 0 se reinicia el estado (alineación/página de códigos)
            out += _codepage_select(codepage)

        elif t == "cut":
            out += CUT_FULL if (b.get("mode") == "full") else CUT_PARTIAL

        elif t == "drawer":
            out += DRAWER

    return bytes(out)


def render_blocks_text(blocks: list, printer_cfg: dict) -> bytes:
    """Versión texto plano (colas con driver de fabricante). Ignora ESC/POS."""
    width = int(printer_cfg.get("paper_width_chars") or 48)
    codepage = printer_cfg.get("codepage") or "cp850"
    lines: list[str] = []
    for b in blocks or []:
        if isinstance(b, str):
            b = {"type": "text", "text": b}
        t = (b.get("type") or "text").lower()
        if t == "text":
            for line in _wrap(b.get("text", ""), width):
                align = b.get("align", "left")
                lines.append(line.center(width) if align == "center"
                             else line.rjust(width) if align == "right" else line)
        elif t == "row":
            lines.extend(_row(b.get("left", ""), b.get("right", ""), width).split("\n"))
        elif t in ("line", "divider"):
            lines.append((b.get("char") or "-")[:1] * width)
        elif t == "feed":
            lines.extend([""] * max(1, int(b.get("lines", 1))))
        # qr/barcode/cut/drawer no aplican en texto plano
    return _enc("\n".join(lines) + "\n\n\n\n", codepage)


# ----------------------------- render raw -----------------------------
def render_raw(raw: dict, printer_cfg: dict) -> bytes:
    if "escpos_base64" in raw:
        return base64.b64decode(raw["escpos_base64"])
    text = raw.get("text", "")
    codepage = printer_cfg.get("codepage") or "cp850"
    payload = bytearray(INIT + _codepage_select(codepage))
    payload += _enc(text, codepage)
    if not text.endswith("\n"):
        payload += FEED
    if raw.get("cut", True) and (printer_cfg.get("print_mode") or "escpos") == "escpos":
        payload += FEED * 2 + CUT_PARTIAL
    return bytes(payload)


# ----------------------------- render de imagen (GS v 0) -----------------------------
def _default_image_width(printer_cfg: dict) -> int:
    """58mm -> 384 puntos, 80mm -> 576 puntos (según el ancho en caracteres ya
    configurado para texto: 32 = 58mm, 48 = 80mm)."""
    chars = int(printer_cfg.get("paper_width_chars") or 48)
    return 384 if chars <= 32 else 576


def _raster_image(img: "Image.Image") -> bytes:
    """Empaqueta una imagen en modo '1' (blanco/negro) de Pillow al formato
    ESC/POS 'GS v 0' (raster bit image, modo normal): 1 bit por píxel, 8
    píxeles por byte, MSB primero, cada fila alineada a byte."""
    width, height = img.size
    width_bytes = width // 8
    pixels = img.load()
    data = bytearray(width_bytes * height)
    idx = 0
    for y in range(height):
        for xb in range(width_bytes):
            byte = 0
            base = xb * 8
            for bit in range(8):
                # Modo '1' de Pillow: valor 0 = negro, 255 = blanco.
                if pixels[base + bit, y] == 0:
                    byte |= 1 << (7 - bit)
            data[idx] = byte
            idx += 1
    xl, xh = width_bytes & 0xFF, (width_bytes >> 8) & 0xFF
    yl, yh = height & 0xFF, (height >> 8) & 0xFF
    return GS + b"v0\x00" + bytes([xl, xh, yl, yh]) + bytes(data)


def render_image(image_spec: dict, printer_cfg: dict) -> bytes:
    if (printer_cfg.get("print_mode") or "escpos").lower() != "escpos":
        raise PrinterError(
            f"Impresora '{printer_cfg.get('name', '?')}' está en modo texto plano — "
            "no puede imprimir imágenes (solo impresoras en modo ESC/POS)."
        )
    out = bytearray()
    out += INIT
    out += ALIGN["center"]
    out += _imagen_a_raster(image_spec.get("base64") or "", image_spec.get("width_dots"), printer_cfg)
    out += ALIGN["left"]
    feed_after = image_spec.get("feed_after")
    out += FEED * max(0, int(feed_after if feed_after is not None else 1))
    if image_spec.get("cut", True):
        out += CUT_PARTIAL
    return bytes(out)


def _imagen_a_raster(b64: str, width_dots, printer_cfg: dict) -> bytes:
    """PNG/JPG en base64 → bytes 'GS v 0' al ancho de la impresora."""
    try:
        raw_bytes = base64.b64decode(b64, validate=False)
    except Exception as exc:
        raise PrinterError(f"Imagen inválida (base64 corrupto): {exc}")
    try:
        img = Image.open(io.BytesIO(raw_bytes))
        img.load()
    except Exception as exc:
        raise PrinterError(f"No se pudo leer la imagen: {exc}")

    width_dots = int(
        width_dots
        or printer_cfg.get("image_width_dots")
        or _default_image_width(printer_cfg)
    )
    width_dots = max(8, (width_dots // 8) * 8)  # múltiplo de 8, exigido por GS v 0

    img = img.convert("L")
    w, h = img.size
    if w != width_dots:
        new_h = max(1, round(h * (width_dots / w)))
        img = img.resize((width_dots, new_h), Image.LANCZOS)
    img = img.convert("1", dither=Image.FLOYDSTEINBERG)
    return _raster_image(img)


# ----------------------------- punto de entrada -----------------------------
def render(content: dict, printer_cfg: dict) -> bytes:
    """content: {"blocks": [...]}, {"raw": {...}} o {"image": {...}}.
    Los PDF ({"pdf": {...}}) no pasan por aquí: ver print_pdf()."""
    if content.get("image"):
        return render_image(content["image"], printer_cfg)
    if content.get("raw"):
        return render_raw(content["raw"], printer_cfg)
    blocks = content.get("blocks") or []
    if (printer_cfg.get("print_mode") or "escpos").lower() == "text":
        return render_blocks_text(blocks, printer_cfg)
    return render_blocks_escpos(blocks, printer_cfg)


# ----------------------------- envío por SMB -----------------------------
class PrinterError(RuntimeError):
    pass


def send_to_printer(payload: bytes, printer_cfg: dict) -> None:
    """Envía los bytes a la impresora según su tipo de conexión."""
    conn = (printer_cfg.get("conn_type") or "smb").lower()
    if conn == "raw":
        _send_raw(payload, printer_cfg)
    elif conn == "lpr":
        _send_lpr(payload, printer_cfg)
    else:
        _send_smb(payload, printer_cfg)


def _send_lpr(payload: bytes, printer_cfg: dict) -> None:
    """LPR/LPD (RFC 1179, puerto 515). Para print servers (D-Link, etc.) que
    se usan por cola LPR, igual que al agregarlos en Windows. El 'nombre de
    cola' es el mismo que pones en Windows."""
    host = printer_cfg.get("lpr_host") or printer_cfg.get("raw_host") or printer_cfg.get("smb_host")
    port = int(printer_cfg.get("lpr_port") or 515)
    queue = (printer_cfg.get("lpr_queue") or "lp").strip()
    if not host:
        raise PrinterError(
            f"Impresora '{printer_cfg.get('name','?')}' (LPR) sin IP/host configurado"
        )

    hostname = "print-agent"
    dfname = f"dfA001{hostname}"
    cfname = f"cfA001{hostname}"
    # 'l' = imprimir el archivo SIN filtrar caracteres de control (binario/ESC-POS)
    control = (
        f"H{hostname}\n"
        f"Proot\n"
        f"l{dfname}\n"
        f"U{dfname}\n"
        f"N{dfname}\n"
    ).encode("ascii", "replace")

    def _ack(sock, step: str) -> None:
        resp = sock.recv(1)
        if resp != b"\x00":
            raise PrinterError(f"LPD rechazó '{step}' (respuesta {resp!r})")

    try:
        with socket.create_connection((host, port), timeout=15) as s:
            s.settimeout(15)
            # 1) Recibir trabajo para la cola
            s.sendall(b"\x02" + queue.encode("ascii", "replace") + b"\n")
            _ack(s, "inicio de trabajo")
            # 2) Archivo de control
            s.sendall(b"\x02" + str(len(control)).encode() + b" " + cfname.encode() + b"\n")
            _ack(s, "control (cabecera)")
            s.sendall(control + b"\x00")
            _ack(s, "control (datos)")
            # 3) Archivo de datos (el ticket)
            s.sendall(b"\x03" + str(len(payload)).encode() + b" " + dfname.encode() + b"\n")
            _ack(s, "datos (cabecera)")
            s.sendall(payload + b"\x00")
            _ack(s, "datos (envío)")
    except OSError as exc:
        raise PrinterError(f"No se pudo imprimir por LPR a {host}:{port} (cola '{queue}') — {exc}")


def _send_raw(payload: bytes, printer_cfg: dict) -> None:
    """RAW por socket TCP (puerto 9100). Para print servers de red (D-Link,
    etc.) e impresoras con interfaz LAN/JetDirect."""
    host = printer_cfg.get("raw_host") or printer_cfg.get("smb_host")
    port = int(printer_cfg.get("raw_port") or 9100)
    if not host:
        raise PrinterError(
            f"Impresora '{printer_cfg.get('name','?')}' (RAW) sin IP/host configurado"
        )
    try:
        with socket.create_connection((host, port), timeout=15) as s:
            s.sendall(payload)
    except OSError as exc:
        raise PrinterError(f"No se pudo conectar a {host}:{port} — {exc}")


def _send_smb(payload: bytes, printer_cfg: dict) -> None:
    host = printer_cfg.get("smb_host")
    share = printer_cfg.get("smb_share")
    if not host or not share:
        raise PrinterError(
            f"Impresora '{printer_cfg.get('name','?')}' sin host/recurso configurado"
        )

    with tempfile.NamedTemporaryFile(prefix="ticket_", suffix=".prn", delete=False) as f:
        f.write(payload)
        tmp_path = f.name
    try:
        cmd = ["smbclient", f"//{host}/{share}"]
        user = printer_cfg.get("smb_user")
        if user:
            cmd += ["-U", f"{user}%{printer_cfg.get('smb_pass','')}"]
        else:
            cmd += ["-N"]
        if printer_cfg.get("smb_domain"):
            cmd += ["-W", printer_cfg["smb_domain"]]
        if printer_cfg.get("smb_ip"):
            cmd += ["-I", printer_cfg["smb_ip"]]
        if printer_cfg.get("smb_protocol") == "NT1":
            cmd += ["-m", "NT1", "--option=client min protocol=NT1"]
        cmd += ["-c", f'print "{tmp_path}"']

        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=30)
        if proc.returncode != 0:
            raise PrinterError(
                f"smbclient falló (code {proc.returncode}): "
                f"{(proc.stderr or proc.stdout).strip()}"
            )
    finally:
        try:
            os.unlink(tmp_path)
        except OSError:
            pass


def print_job(content: dict, printer_cfg: dict) -> None:
    if content.get("pdf"):
        print_pdf(content["pdf"], printer_cfg)
        return
    if (printer_cfg.get("conn_type") or "").lower() == "ipp":
        raise PrinterError(f"'{printer_cfg.get('name','?')}' es una impresora A4 (IPP): solo recibe documentos PDF")
    send_to_printer(render(content, printer_cfg), printer_cfg)


# ----------------------------- documentos A4 (PDF por IPP) -----------------------------
# 16 dic 2026: imprimir PDF (contratos, cotizaciones…) en una impresora A4 de red
# sin depender del navegador de la tablet. Muchas impresoras de oficina (ej. Canon
# G6010) NO aceptan PDF por IPP, pero sí JPEG: cada página se dibuja a 300 ppp y
# se manda como un trabajo IPP aparte, en orden.
PDF_DPI = 300


def pdf_a_jpegs(pdf_bytes: bytes, color: bool, dpi: int = PDF_DPI) -> list[bytes]:
    import io

    import pypdfium2 as pdfium

    doc = pdfium.PdfDocument(pdf_bytes)
    out = []
    try:
        for i in range(len(doc)):
            img = doc[i].render(scale=dpi / 72).to_pil()
            img = img.convert("RGB" if color else "L")
            buf = io.BytesIO()
            img.save(buf, format="JPEG", quality=90, dpi=(dpi, dpi))
            out.append(buf.getvalue())
    finally:
        doc.close()
    if not out:
        raise PrinterError("El PDF no tiene páginas")
    return out


def _ipp_attr(tag: int, name: str, value) -> bytes:
    import struct
    v = value if isinstance(value, bytes) else str(value).encode("utf-8")
    n = name.encode("utf-8")
    return bytes([tag]) + struct.pack(">H", len(n)) + n + struct.pack(">H", len(v)) + v


def _ipp_print_job(url: str, data: bytes, fmt: str, job_name: str, color: bool, sides: str = "") -> str:
    """Manda UNA página. Devuelve un aviso ("" si todo bien).

    16 dic 2026 (bug: imprimía sin parar): la Canon imprime aunque responda
    "ocupada"/error, así que la respuesta NO decide reintentos. Solo se
    lanza error si no se pudo conectar (la página no salió)."""
    import socket as _s
    import struct
    import urllib.error
    import urllib.request

    uri = url.replace("http://", "ipp://", 1).replace("https://", "ipps://", 1)
    body = b"\x02\x00" + struct.pack(">H", 0x0002) + struct.pack(">I", 1)
    body += b"\x01"
    body += _ipp_attr(0x47, "attributes-charset", "utf-8")
    body += _ipp_attr(0x48, "attributes-natural-language", "es")
    body += _ipp_attr(0x45, "printer-uri", uri)
    body += _ipp_attr(0x42, "requesting-user-name", "print-agent")
    body += _ipp_attr(0x42, "job-name", job_name[:200])
    body += _ipp_attr(0x49, "document-format", fmt)
    body += b"\x02"
    body += _ipp_attr(0x44, "media", "iso_a4_210x297mm")
    body += _ipp_attr(0x44, "print-color-mode", "color" if color else "monochrome")
    if sides:
        body += _ipp_attr(0x44, "sides", sides)
    else:
        body += _ipp_attr(0x44, "print-scaling", "fit")
    body += b"\x03" + data
    req = urllib.request.Request(url, data=body, headers={"Content-Type": "application/ipp"})
    try:
        resp = urllib.request.urlopen(req, timeout=60).read()
    except urllib.error.URLError as exc:
        if isinstance(exc.reason, (ConnectionRefusedError, _s.gaierror, OSError)) and not isinstance(exc.reason, TimeoutError):
            raise PrinterError(f"No se pudo conectar a la impresora A4 ({url}) — {exc.reason}")
        return f"sin respuesta clara: {exc}"
    except (TimeoutError, OSError) as exc:
        return f"sin respuesta clara: {exc}"  # ya se envió: no se reintenta
    if len(resp) < 4:
        return "respuesta vacía"
    status = struct.unpack(">H", resp[2:4])[0]
    return "" if status < 0x0100 else f"la impresora respondió 0x{status:04x}"


# ───── doble cara (16 dic 2026): documento entero en UN trabajo PWG raster ─────
# La Canon G6010 solo hace dúplex si recibe todas las páginas en un mismo
# trabajo; acepta image/pwg-raster a 600 ppp en escala de grises (sgray_8) y su
# reverso va girado 180° (pwg-raster-document-sheet-back = rotated).
PWG_DPI = 600
A4_PX = (4960, 7016)   # 210 × 297 mm a 600 ppp


def _pwg_linea(px) -> bytes:
    """Una línea en el run-length del PWG raster (1 byte por píxel)."""
    import numpy as np
    w = px.shape[0]
    cortes = np.flatnonzero(px[1:] != px[:-1]) + 1
    inicios = np.concatenate(([0], cortes))
    largos = np.diff(np.concatenate((inicios, [w])))
    out = bytearray()
    lit: list[int] = []

    def soltar():
        if not lit:
            return
        if len(lit) == 1:
            out.extend((0, lit[0]))
        else:
            out.append(257 - len(lit))
            out.extend(lit)
        lit.clear()

    vals = px[inicios].tolist()
    for v, n in zip(vals, largos.tolist()):
        if n == 1:
            lit.append(v)
            if len(lit) == 128:
                soltar()
            continue
        soltar()
        while n > 0:
            k = min(n, 128)
            if k == 1:
                lit.append(v)
            else:
                out.extend((k - 1, v))
            n -= k
    soltar()
    return bytes(out)


def _pwg_cabecera(w: int, h: int, duplex: bool, reverso: bool, total: int) -> bytes:
    import struct
    hdr = bytearray(1796)
    hdr[0:9] = b"PwgRaster"

    def u32(off, val):
        struct.pack_into(">I", hdr, off, val & 0xFFFFFFFF)

    def i32(off, val):
        struct.pack_into(">i", hdr, off, val)

    u32(272, 1 if duplex else 0)          # Duplex
    u32(276, PWG_DPI); u32(280, PWG_DPI)  # HWResolution
    u32(340, 1)                           # NumCopies
    u32(352, 595); u32(356, 842)          # PageSize (puntos)
    u32(368, 0)                           # Tumble: no (borde largo)
    u32(372, w); u32(376, h)              # Width, Height
    u32(384, 8); u32(388, 8)              # BitsPerColor, BitsPerPixel
    u32(392, w)                           # BytesPerLine
    u32(400, 18)                          # ColorSpace sGray
    u32(420, 1)                           # NumColors
    u32(452, total)                       # TotalPageCount
    i32(456, -1 if reverso else 1)        # CrossFeedTransform
    i32(460, -1 if reverso else 1)        # FeedTransform
    u32(472, w); u32(476, h)              # ImageBox derecha/abajo
    hdr[1732:1748] = b"iso_a4_210x297mm"  # PageSizeName
    return bytes(hdr)


def pdf_a_pwg(pdf_bytes: bytes, duplex: bool) -> bytes:
    import numpy as np
    import pypdfium2 as pdfium
    from PIL import Image

    doc = pdfium.PdfDocument(pdf_bytes)
    try:
        n = len(doc)
        out = bytearray(b"RaS2")
        for i in range(n):
            img = doc[i].render(scale=PWG_DPI / 72, grayscale=True).to_pil().convert("L")
            if img.size != A4_PX:
                img.thumbnail(A4_PX)
                hoja = Image.new("L", A4_PX, 255)
                hoja.paste(img, ((A4_PX[0] - img.width) // 2, (A4_PX[1] - img.height) // 2))
                img = hoja
            reverso = duplex and i % 2 == 1
            if reverso:
                img = img.rotate(180)
            a = np.asarray(img, dtype=np.uint8)
            out += _pwg_cabecera(A4_PX[0], A4_PX[1], duplex, reverso, n)
            y, h = 0, a.shape[0]
            while y < h:
                rep = 1
                while y + rep < h and rep < 256 and np.array_equal(a[y + rep], a[y]):
                    rep += 1
                out.append(rep - 1)
                out += _pwg_linea(a[y])
                y += rep
        if n == 0:
            raise PrinterError("El PDF no tiene páginas")
        return bytes(out)
    finally:
        doc.close()


def print_pdf(spec: dict, printer_cfg: dict) -> None:
    import base64

    if (printer_cfg.get("paper") or "ticket") != "a4" or (printer_cfg.get("conn_type") or "").lower() != "ipp":
        raise PrinterError(f"'{printer_cfg.get('name','?')}' no es una impresora A4 (IPP): no imprime PDF")
    url = (printer_cfg.get("ipp_url") or "").strip()
    if not url:
        raise PrinterError(f"Impresora '{printer_cfg.get('name','?')}' sin dirección IPP")
    color = spec.get("color")
    if color is None:
        color = (printer_cfg.get("color_mode") or "monochrome") == "color"
    pdf = base64.b64decode(spec["base64"])
    if spec.get("duplex") and printer_cfg.get("duplex") and not color:
        import pypdfium2 as pdfium
        d = pdfium.PdfDocument(pdf)
        n = len(d)
        d.close()
        if n > 1:
            # doble cara: cada copia = un trabajo con el documento entero
            nombre = (spec.get("name") or "documento").strip() or "documento"
            raster = pdf_a_pwg(pdf, duplex=True)
            copias = max(1, int(spec.get("copies") or 1))
            hechas = int(spec.get("hechas") or 0)
            while hechas < copias:
                aviso = _ipp_print_job(url, raster, "image/pwg-raster", nombre, False,
                                       sides="two-sided-long-edge")
                if aviso:
                    spec.setdefault("avisos", []).append(f"copia {hechas + 1}: {aviso}")
                hechas += 1
                spec["hechas"] = hechas
            return
    paginas = pdf_a_jpegs(pdf, bool(color))
    nombre = (spec.get("name") or "documento").strip() or "documento"
    copias = max(1, int(spec.get("copies") or 1))
    total = len(paginas) * copias
    # 16 dic 2026 (bug: imprimía sin parar): "hechas" se guarda en el trabajo
    # (la cola lo persiste si hay error), así un reintento sigue desde la
    # página siguiente y NUNCA repite lo ya impreso.
    hechas = int(spec.get("hechas") or 0)
    while hechas < total:
        i = hechas % len(paginas)
        aviso = _ipp_print_job(url, paginas[i], "image/jpeg", f"{nombre} ({i + 1}/{len(paginas)})", bool(color))
        if aviso:
            spec.setdefault("avisos", []).append(f"página {i + 1}: {aviso}")
        hechas += 1
        spec["hechas"] = hechas
