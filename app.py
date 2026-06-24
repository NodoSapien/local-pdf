import os
import io
import zipfile
from pathlib import Path

from flask import Flask, request, jsonify, send_file, render_template, after_this_request
from pypdf import PdfWriter, PdfReader
from PIL import Image
import img2pdf
from docx import Document
from reportlab.pdfgen import canvas as rl_canvas
from reportlab.lib.pagesizes import letter

UPLOAD_DIR = Path(__file__).parent / "uploads"
OUTPUT_DIR = Path(__file__).parent / "outputs"
UPLOAD_DIR.mkdir(exist_ok=True)
OUTPUT_DIR.mkdir(exist_ok=True)

app = Flask(__name__)
app.config["MAX_CONTENT_LENGTH"] = 200 * 1024 * 1024  # 200 MB


# ─── helpers ───────────────────────────────────────────────────────────────────

def save_upload(file_storage) -> Path:
    dest = UPLOAD_DIR / file_storage.filename
    file_storage.save(dest)
    return dest


def output_path(name: str) -> Path:
    return OUTPUT_DIR / name


def cleanup(*paths):
    for p in paths:
        try:
            Path(p).unlink(missing_ok=True)
        except Exception:
            pass


# ─── routes ────────────────────────────────────────────────────────────────────

@app.route("/")
def index():
    return render_template("index.html")


# ── MERGE ──────────────────────────────────────────────────────────────────────
@app.route("/merge", methods=["POST"])
def merge():
    files = request.files.getlist("files")
    if len(files) < 2:
        return jsonify(error="Selecciona al menos 2 archivos PDF."), 400

    writer = PdfWriter()
    saved = []
    for f in files:
        p = save_upload(f)
        saved.append(p)
        reader = PdfReader(str(p))
        for page in reader.pages:
            writer.add_page(page)

    out = output_path("merged.pdf")
    with open(out, "wb") as fh:
        writer.write(fh)

    @after_this_request
    def remove_files(response):
        cleanup(*saved)
        return response

    return send_file(str(out), as_attachment=True, download_name="merged.pdf")


# ── SPLIT ──────────────────────────────────────────────────────────────────────
@app.route("/split", methods=["POST"])
def split():
    f = request.files.get("file")
    mode = request.form.get("mode", "all")       # "all" | "range"
    pages_raw = request.form.get("pages", "")    # e.g. "1,3-5"

    if not f:
        return jsonify(error="No se recibió ningún archivo."), 400

    p = save_upload(f)
    reader = PdfReader(str(p))
    total = len(reader.pages)

    # Parse page selection
    if mode == "range" and pages_raw:
        indices = set()
        for part in pages_raw.split(","):
            part = part.strip()
            if "-" in part:
                a, b = part.split("-", 1)
                indices.update(range(int(a) - 1, int(b)))
            else:
                indices.add(int(part) - 1)
        indices = sorted(i for i in indices if 0 <= i < total)
    else:
        indices = list(range(total))

    # Build zip
    zip_buf = io.BytesIO()
    with zipfile.ZipFile(zip_buf, "w", zipfile.ZIP_DEFLATED) as zf:
        for i in indices:
            writer = PdfWriter()
            writer.add_page(reader.pages[i])
            page_buf = io.BytesIO()
            writer.write(page_buf)
            zf.writestr(f"pagina_{i+1}.pdf", page_buf.getvalue())

    zip_buf.seek(0)
    cleanup(p)
    return send_file(zip_buf, mimetype="application/zip",
                     as_attachment=True, download_name="paginas.zip")


# ── COMPRESS ───────────────────────────────────────────────────────────────────
@app.route("/compress", methods=["POST"])
def compress():
    f = request.files.get("file")
    if not f:
        return jsonify(error="No se recibió ningún archivo."), 400

    p = save_upload(f)
    reader = PdfReader(str(p))
    writer = PdfWriter()

    for page in reader.pages:
        page.compress_content_streams()
        writer.add_page(page)

    writer.add_metadata(reader.metadata or {})

    out = output_path("compressed.pdf")
    with open(out, "wb") as fh:
        writer.write(fh)

    orig_size = p.stat().st_size
    new_size = out.stat().st_size
    cleanup(p)

    response = send_file(str(out), as_attachment=True, download_name="compressed.pdf")
    response.headers["X-Original-Size"] = str(orig_size)
    response.headers["X-Compressed-Size"] = str(new_size)
    return response


# ── PDF → IMAGES ───────────────────────────────────────────────────────────────
@app.route("/pdf-to-images", methods=["POST"])
def pdf_to_images():
    try:
        from pdf2image import convert_from_path
    except ImportError:
        return jsonify(error="pdf2image no está instalado."), 500

    f = request.files.get("file")
    fmt = request.form.get("format", "jpg").lower()
    dpi = int(request.form.get("dpi", 150))
    if not f:
        return jsonify(error="No se recibió ningún archivo."), 400

    p = save_upload(f)
    images = convert_from_path(str(p), dpi=dpi)

    zip_buf = io.BytesIO()
    with zipfile.ZipFile(zip_buf, "w", zipfile.ZIP_DEFLATED) as zf:
        for i, img in enumerate(images):
            img_buf = io.BytesIO()
            pil_fmt = "JPEG" if fmt == "jpg" else "PNG"
            if pil_fmt == "JPEG" and img.mode in ("RGBA", "P"):
                img = img.convert("RGB")
            img.save(img_buf, format=pil_fmt, quality=85)
            zf.writestr(f"pagina_{i+1}.{fmt}", img_buf.getvalue())

    zip_buf.seek(0)
    cleanup(p)
    return send_file(zip_buf, mimetype="application/zip",
                     as_attachment=True, download_name=f"imagenes_{fmt}.zip")


# ── IMAGES → PDF ───────────────────────────────────────────────────────────────
@app.route("/images-to-pdf", methods=["POST"])
def images_to_pdf():
    files = request.files.getlist("files")
    if not files:
        return jsonify(error="No se recibieron imágenes."), 400

    saved = []
    image_paths = []
    for f in files:
        p = save_upload(f)
        saved.append(p)
        # Convert to RGB JPEG in memory for img2pdf compatibility
        img = Image.open(str(p))
        if img.mode in ("RGBA", "P", "LA"):
            img = img.convert("RGB")
        rgb_path = UPLOAD_DIR / (p.stem + "_rgb.jpg")
        img.save(str(rgb_path), "JPEG", quality=90)
        image_paths.append(str(rgb_path))
        saved.append(rgb_path)

    out = output_path("imagenes.pdf")
    with open(str(out), "wb") as fh:
        fh.write(img2pdf.convert(image_paths))

    @after_this_request
    def remove_files(response):
        cleanup(*saved)
        return response

    return send_file(str(out), as_attachment=True, download_name="imagenes.pdf")


# ── PDF → WORD ─────────────────────────────────────────────────────────────────
@app.route("/pdf-to-word", methods=["POST"])
def pdf_to_word():
    f = request.files.get("file")
    if not f:
        return jsonify(error="No se recibió ningún archivo."), 400

    p = save_upload(f)
    reader = PdfReader(str(p))

    doc = Document()
    doc.add_heading(p.stem, 0)

    for i, page in enumerate(reader.pages):
        text = page.extract_text() or ""
        doc.add_heading(f"Página {i + 1}", level=2)
        for line in text.splitlines():
            if line.strip():
                doc.add_paragraph(line)

    out = output_path(p.stem + ".docx")
    doc.save(str(out))
    cleanup(p)

    return send_file(str(out), as_attachment=True,
                     download_name=p.stem + ".docx",
                     mimetype="application/vnd.openxmlformats-officedocument"
                               ".wordprocessingml.document")


# ── WORD → PDF ─────────────────────────────────────────────────────────────────
@app.route("/word-to-pdf", methods=["POST"])
def word_to_pdf():
    f = request.files.get("file")
    if not f:
        return jsonify(error="No se recibió ningún archivo."), 400

    p = save_upload(f)
    doc = Document(str(p))

    out = output_path(p.stem + ".pdf")
    c = rl_canvas.Canvas(str(out), pagesize=letter)
    width, height = letter
    margin = 60
    y = height - margin
    line_h = 14

    for para in doc.paragraphs:
        text = para.text.strip()
        if not text:
            y -= line_h / 2
            continue
        # wrap long lines
        words = text.split()
        line = ""
        for word in words:
            test = (line + " " + word).strip()
            if c.stringWidth(test, "Helvetica", 11) < width - 2 * margin:
                line = test
            else:
                c.setFont("Helvetica", 11)
                c.drawString(margin, y, line)
                y -= line_h
                line = word
                if y < margin:
                    c.showPage()
                    y = height - margin
        if line:
            c.setFont("Helvetica", 11)
            c.drawString(margin, y, line)
            y -= line_h
        if y < margin:
            c.showPage()
            y = height - margin

    c.save()
    cleanup(p)

    return send_file(str(out), as_attachment=True,
                     download_name=p.stem + ".pdf")


if __name__ == "__main__":
    print("LocalPDF corriendo en http://localhost:5050")
    app.run(debug=True, port=5050)
