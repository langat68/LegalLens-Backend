import logging
import os
import io
import json
import tempfile
import cgi

import azure.functions as func

# 3rd-party libs
import openai
from fpdf import FPDF

# optional imports discovered at runtime to avoid import errors if not used
# PyMuPDF -> import fitz
# python-docx -> import docx

# Configure OpenAI key (or Azure OpenAI — see notes below)
openai_api_key = os.getenv("OPENAI_API_KEY")
if openai_api_key:
    openai.api_key = openai_api_key

# Helper: extract text by file extension
def extract_text_from_pdf(path):
    import fitz  # PyMuPDF
    doc = fitz.open(path)
    text_parts = []
    for p in doc:
        text_parts.append(p.get_text())
    return "\n".join(text_parts)

def extract_text_from_docx(path):
    from docx import Document
    doc = Document(path)
    return "\n".join([p.text for p in doc.paragraphs])

def extract_text_from_txt(path):
    with open(path, "r", encoding="utf-8", errors="ignore") as f:
        return f.read()

def generate_pdf_bytes(summary_obj):
    pdf = FPDF()
    pdf.set_auto_page_break(auto=True, margin=15)
    pdf.add_page()
    pdf.set_font("Arial", size=16)
    pdf.cell(0, 10, "LegalLens Summary", ln=True, align="C")
    pdf.ln(6)

    pdf.set_font("Arial", size=12)
    pdf.multi_cell(0, 8, summary_obj.get("summary", ""))
    pdf.ln(6)

    if summary_obj.get("key_points"):
        pdf.set_font("Arial", 'B', 12)
        pdf.cell(0, 8, "Key Points:", ln=True)
        pdf.set_font("Arial", size=11)
        for p in summary_obj["key_points"]:
            pdf.multi_cell(0, 7, f"- {p}")

    if summary_obj.get("references"):
        pdf.ln(4)
        pdf.set_font("Arial", 'B', 12)
        pdf.cell(0, 8, "References:", ln=True)
        pdf.set_font("Arial", size=11)
        for r in summary_obj["references"]:
            pdf.multi_cell(0, 7, f"- {r}")

    buffer = io.BytesIO()
    pdf.output(buffer)
    buffer.seek(0)
    return buffer.read()

def parse_multipart(req: func.HttpRequest):
    """
    Parse multipart/form-data body using cgi.FieldStorage.
    Returns dict of form fields and file info (filename, bytes)
    """
    content_type = req.headers.get('content-type') or req.headers.get('Content-Type', '')
    body = req.get_body()
    fp = io.BytesIO(body)
    environ = {'REQUEST_METHOD': 'POST', 'CONTENT_TYPE': content_type}
    fs = cgi.FieldStorage(fp=fp, environ=environ, keep_blank_values=True)
    # If a single file field named "file" is expected:
    fileitem = None
    if 'file' in fs:
        fileitem = fs['file']
    else:
        # attempt to find first file field
        for key in fs:
            item = fs[key]
            if hasattr(item, 'filename') and item.filename:
                fileitem = item
                break
    if not fileitem:
        return None

    filename = fileitem.filename
    file_bytes = fileitem.file.read()
    return {"filename": filename, "bytes": file_bytes}

def call_ai_to_summarize(text, user_query="Summarize this document in plain English and return JSON with keys: summary, key_points (array), references (array). Keep answers concise."):
    """
    Calls OpenAI (ChatCompletion). We ask the model to reply in JSON only.
    """
    if not openai.api_key:
        raise RuntimeError("OpenAI API key not configured")

    system_prompt = (
        "You are LegalLens, an assistant that summarizes legal documents into plain English. "
        "Return output as strict JSON only with fields: summary (string), key_points (array of short strings), references (array of short strings or citations)."
    )
    user_prompt = f"{user_query}\n\nDocument:\n{text[:12000]}"  # truncate large docs for safety

    response = openai.ChatCompletion.create(
        model=os.getenv("OPENAI_MODEL", "gpt-4o-mini"),
        messages=[
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": user_prompt}
        ],
        temperature=0.2,
        max_tokens=1000
    )

    content = response["choices"][0]["message"]["content"]
    # Model is asked to return JSON; attempt to parse.
    try:
        parsed = json.loads(content)
        return parsed
    except Exception:
        # If model returns plain text, wrap in a fallback structure
        return {"summary": content, "key_points": [], "references": []}

def main(req: func.HttpRequest) -> func.HttpResponse:
    logging.info("Analyze function triggered.")
    try:
        parsed = parse_multipart(req)
    except Exception as e:
        logging.exception("Failed to parse multipart body")
        return func.HttpResponse("Invalid multipart/form-data", status_code=400)

    if not parsed:
        return func.HttpResponse("No file uploaded (expected form field 'file')", status_code=400)

    filename = parsed["filename"]
    file_bytes = parsed["bytes"]

    # Simple size limit (e.g., 10MB)
    if len(file_bytes) > 10 * 1024 * 1024:
        return func.HttpResponse("File too large (max 10MB)", status_code=413)

    # Save to temp file
    suffix = os.path.splitext(filename)[1].lower()
    with tempfile.NamedTemporaryFile(delete=False, suffix=suffix) as tmp:
        tmp_path = tmp.name
        tmp.write(file_bytes)

    try:
        if suffix == ".pdf":
            text = extract_text_from_pdf(tmp_path)
        elif suffix in [".docx", ".doc"]:
            text = extract_text_from_docx(tmp_path)
        elif suffix == ".txt":
            text = extract_text_from_txt(tmp_path)
        else:
            # fallback: try to decode as text
            try:
                text = file_bytes.decode("utf-8", errors="ignore")
            except Exception:
                text = ""

        if not text.strip():
            return func.HttpResponse("Could not extract text from uploaded file", status_code=422)

        # optional: accept a short query param in the POST URL ?q=...
        user_q = req.params.get("q") or req.headers.get("X-User-Query") or "Summarize this document in plain English."
        summary_obj = call_ai_to_summarize(text, user_query=user_q)

        # If the client requested a PDF
        fmt = req.params.get("format") or ""
        if fmt.lower() == "pdf":
            pdf_bytes = generate_pdf_bytes(summary_obj)
            return func.HttpResponse(
                body=pdf_bytes,
                status_code=200,
                mimetype="application/pdf",
                headers={"Content-Disposition": "attachment; filename=legal-lens-summary.pdf"}
            )

        # Otherwise return JSON result
        return func.HttpResponse(
            body=json.dumps(summary_obj),
            status_code=200,
            mimetype="application/json"
        )

    except Exception as e:
        logging.exception("Error processing file")
        return func.HttpResponse(f"Error processing file: {str(e)}", status_code=500)

    finally:
        # cleanup temp file
        try:
            os.unlink(tmp_path)
        except Exception:
            pass
