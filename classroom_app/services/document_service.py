"""Document preview, attachment path safety, and Office/PDF/text section extraction."""

import base64
import hashlib
import html
import os
import re
import xml.etree.ElementTree as ET
import zipfile

from docx import Document
from flask import abort, current_app, url_for
from openpyxl import load_workbook
from openpyxl.utils import get_column_letter
from pptx import Presentation

from classroom_app.config import resolve_upload_folder

MAX_PREVIEW_FILE_BYTES = 50 * 1024 * 1024  # 50 MB guard for server-side parsing
_SAFE_HEX_RE = re.compile(r"^[0-9A-Fa-f]{6}$")
_SAFE_FONT_RE = re.compile(r"^[A-Za-z0-9 \-_,]+$")


def _safe_hex_color(raw_color) -> str:
    if not raw_color:
        return ""
    candidate = str(raw_color).strip().lstrip("#")[-6:]
    return f"#{candidate}" if _SAFE_HEX_RE.match(candidate) else ""


def _safe_font_name(raw_name) -> str:
    if not raw_name:
        return ""
    cleaned = str(raw_name).strip()
    return cleaned if _SAFE_FONT_RE.match(cleaned) and len(cleaned) <= 60 else ""


def _read_text_with_fallback(full_path: str, max_chars: int = 200000) -> str:
    with open(full_path, "rb") as fh:
        raw = fh.read(max_chars * 4)
    if not raw:
        return ""
    for encoding in ("utf-8-sig", "utf-16", "cp1252", "latin-1"):
        try:
            text = raw.decode(encoding)
            return text[:max_chars]
        except (UnicodeDecodeError, LookupError):
            continue
    return raw.decode("utf-8", errors="replace")[:max_chars]


def export_pptx_slides(full_path: str):
    """Render PPTX slides to cached PNGs via PowerPoint COM on Windows when available."""
    if os.name != "nt":
        return []

    try:
        import pythoncom
        import win32com.client
    except Exception:
        return []

    upload_folder = resolve_upload_folder()
    with open(full_path, "rb") as fh:
        source_hash = hashlib.sha256(fh.read()).hexdigest()[:16]

    cache_dir = os.path.join(upload_folder, "document_renders", "pptx", source_hash)
    os.makedirs(cache_dir, exist_ok=True)
    slide_files = sorted(
        (
            os.path.join(cache_dir, name)
            for name in os.listdir(cache_dir)
            if name.lower().startswith("slide-") and name.lower().endswith(".png")
        ),
        key=lambda path: int(re.search(r"(\d+)", os.path.basename(path)).group(1)),
    )
    if slide_files:
        return slide_files

    powerpoint = None
    presentation = None
    pythoncom.CoInitialize()
    try:
        powerpoint = win32com.client.Dispatch("PowerPoint.Application")
        presentation = powerpoint.Presentations.Open(
            os.path.abspath(full_path),
            ReadOnly=True,
            Untitled=False,
            WithWindow=False,
        )
        for slide_number in range(1, presentation.Slides.Count + 1):
            slide_path = os.path.join(cache_dir, f"slide-{slide_number}.png")
            presentation.Slides(slide_number).Export(slide_path, "PNG", 1600, 900)
        presentation.Close()
        powerpoint.Quit()
        presentation = None
        powerpoint = None
    except Exception:
        current_app.logger.exception("PowerPoint slide export failed")
    finally:
        try:
            if presentation is not None:
                presentation.Close()
        except Exception:
            pass
        try:
            if powerpoint is not None:
                powerpoint.Quit()
        except Exception:
            pass
        pythoncom.CoUninitialize()

    return sorted(
        (
            os.path.join(cache_dir, name)
            for name in os.listdir(cache_dir)
            if name.lower().startswith("slide-") and name.lower().endswith(".png")
        ),
        key=lambda path: int(re.search(r"(\d+)", os.path.basename(path)).group(1)),
    )


def safe_attachment_file(filepath: str):
    """Validate an uploaded file path inside UPLOAD_FOLDER and return (dir, name, full_path)."""
    upload_folder = resolve_upload_folder()
    filepath = filepath.replace("\\", "/")
    if ".." in filepath or filepath.startswith("/") or filepath.startswith("\\"):
        abort(400)
    directory = os.path.join(upload_folder, os.path.dirname(filepath))
    filename = os.path.basename(filepath)
    try:
        if os.path.commonpath([os.path.abspath(directory), os.path.abspath(upload_folder)]) != os.path.abspath(upload_folder):
            abort(400)
    except Exception:
        abort(400)
    full_path = os.path.join(directory, filename)
    if not os.path.isfile(full_path):
        abort(404)
    return directory, filename, full_path


def extract_document_sections(full_path: str, mime_type: str, filename: str):
    """Extract preview sections and render mode ('text', 'pdf', 'image', 'office', 'unsupported')."""
    upload_folder = resolve_upload_folder()
    mime_type = (mime_type or "").lower()
    extension = os.path.splitext(filename)[1].lower()

    try:
        file_size = os.path.getsize(full_path)
    except OSError:
        return [{"title": "Document", "text": "Unable to access this file."}], "unsupported"

    if file_size == 0 and extension not in (".pdf",):
        if extension in (".jpg", ".jpeg", ".png", ".gif", ".webp", ".bmp", ".svg") or mime_type.startswith("image/"):
            return [{"title": "Image", "text": "This image file is empty."}], "unsupported"
        return [{"title": "Document", "text": "This file is empty (0 bytes)."}], "unsupported"

    if extension == ".doc" and not extension == ".docx":
        return [{
            "title": "Unsupported Legacy Format",
            "text": "Legacy .doc binary files cannot be previewed in the browser. Please convert to .docx or download the file to open it locally.",
        }], "unsupported"

    if mime_type.startswith("text/") or extension in (".txt", ".md", ".csv", ".json", ".py", ".js", ".css", ".html", ".xml"):
        if extension == ".csv":
            pass
        else:
            try:
                content = _read_text_with_fallback(full_path)
                return [{"title": "Document", "text": content}], "text"
            except Exception:
                return [{"title": "Document", "text": "Unable to read this text file."}], "text"

    if extension == ".pdf" or mime_type == "application/pdf":
        return [{"title": "PDF document", "text": "Use the page controls below to navigate this PDF."}], "pdf"

    if extension in (".jpg", ".jpeg", ".png", ".gif", ".webp", ".bmp", ".svg") or mime_type.startswith("image/"):
        return [], "image"

    if file_size > MAX_PREVIEW_FILE_BYTES:
        return [{
            "title": "File Too Large for Preview",
            "text": "This file exceeds the 50 MB in-browser preview limit. Please download it to view locally.",
        }], "unsupported"

    if extension in (".xls", ".xlsx", ".xlsm", ".csv") or "spreadsheet" in mime_type or "sheet" in mime_type:
        sections = []
        try:
            if extension == ".csv":
                import pandas as _pandas
                frame = _pandas.read_csv(full_path, dtype=str, keep_default_na=False)
                sheets = [(os.path.splitext(filename)[0], frame)]
            else:
                workbook = load_workbook(full_path, data_only=False)
                sheets = [(worksheet.title, worksheet) for worksheet in workbook.worksheets]

            for sheet_name, sheet in sheets:
                if extension == ".csv":
                    rows = [frame.columns.tolist()] + frame.fillna("").values.tolist()
                    table_rows = [["" if value is None else str(value) for value in row] for row in rows]
                    text_rows = [" | ".join(row) for row in table_rows]
                    html_rows = ['<div class="excel-sheet"><table class="excel-table"><thead><tr>']
                    for column in table_rows[0]:
                        html_rows.append(f"<th>{html.escape(column)}</th>")
                    html_rows.append("</tr></thead><tbody>")
                    for row in table_rows[1:]:
                        html_rows.append("<tr>")
                        for value in row:
                            html_rows.append(f"<td>{html.escape(value)}</td>")
                        html_rows.append("</tr>")
                    html_rows.append("</tbody></table></div>")
                    sections.append({
                        "title": sheet_name,
                        "text": "\n".join(text_rows),
                        "html": "".join(html_rows),
                        "kind": "sheet",
                    })
                    continue

                worksheet = sheet
                if worksheet.max_row == 1 and worksheet.max_column == 1 and worksheet["A1"].value is None:
                    sections.append({"title": sheet_name, "text": "This worksheet is empty.", "html": '<div class="excel-empty">This worksheet is empty.</div>', "kind": "sheet"})
                    continue

                merged_ranges = list(worksheet.merged_cells.ranges)
                table_rows = ['<div class="excel-sheet"><table class="excel-table">']
                text_rows = []
                max_row = min(worksheet.max_row, 500)
                max_col = min(worksheet.max_column, 100)
                table_rows.append('<thead><tr><th class="excel-corner"></th>')
                for column in range(1, max_col + 1):
                    table_rows.append(f'<th class="excel-column-header">{html.escape(get_column_letter(column))}</th>')
                table_rows.append("</tr></thead><tbody>")

                merged_lookup = {}
                for merged in merged_ranges:
                    for row in range(merged.min_row, merged.max_row + 1):
                        for column in range(merged.min_col, merged.max_col + 1):
                            merged_lookup[(row, column)] = (merged, (row == merged.min_row and column == merged.min_col))

                for row in range(1, max_row + 1):
                    values = []
                    table_rows.append(f'<tr><th class="excel-row-header">{row}</th>')
                    for column in range(1, max_col + 1):
                        merged = merged_lookup.get((row, column))
                        if merged and not merged[1]:
                            table_rows.append('<td class="excel-merged-hidden"></td>')
                            values.append("")
                            continue

                        cell = worksheet.cell(row=row, column=column)
                        value = "" if cell.value is None else str(cell.value)
                        values.append(value)
                        styles = []
                        alignments = []

                        if cell.font:
                            if cell.font.bold:
                                styles.append("font-weight:700")
                            if cell.font.italic:
                                styles.append("font-style:italic")
                            if cell.font.underline:
                                styles.append("text-decoration:underline")
                            safe_font = _safe_font_name(cell.font.name)
                            if safe_font:
                                styles.append(f"font-family:'{safe_font}'")
                            if cell.font.sz:
                                styles.append(f"font-size:{cell.font.sz:.1f}pt")
                            if cell.font.color:
                                try:
                                    safe_color = _safe_hex_color(cell.font.color.rgb)
                                    if safe_color:
                                        styles.append(f"color:{safe_color}")
                                except Exception:
                                    pass

                        if cell.alignment:
                            horizontal = (cell.alignment.horizontal or "left").lower()
                            if horizontal in ("left", "right", "center", "justify"):
                                alignments.append(f"text-align:{horizontal}")
                            if cell.alignment.wrap_text:
                                alignments.append("white-space:normal")

                        if cell.fill and cell.fill.fill_type == "solid":
                            try:
                                fill_color = _safe_hex_color(cell.fill.fgColor.rgb)
                                if fill_color and fill_color.lower() not in ("#000000",):
                                    styles.append(f"background-color:{fill_color}")
                            except Exception:
                                pass

                        attrs = ";".join(styles + alignments)
                        span_attrs = ""
                        if merged and merged[1]:
                            colspan = merged[0].max_col - merged[0].min_col + 1
                            rowspan = merged[0].max_row - merged[0].min_row + 1
                            span_attrs = f' colspan="{colspan}" rowspan="{rowspan}"'
                        table_rows.append(
                            f'<td{span_attrs} style="{html.escape(attrs)}">{html.escape(value)}</td>'
                        )
                    table_rows.append("</tr>")
                    text_rows.append(" | ".join(values))
                table_rows.append("</tbody></table></div>")
                sections.append({
                    "title": sheet_name,
                    "text": "\n".join(text_rows),
                    "html": "".join(table_rows),
                    "kind": "sheet",
                })
        except Exception as exc:
            sections = [{
                "title": "Spreadsheet",
                "text": f"This spreadsheet could not be rendered: {exc}",
            }]
        if not sections:
            sections = [{"title": "Spreadsheet", "text": "This workbook does not contain any worksheets."}]
        return sections, "office"

    if extension == ".docx" or mime_type.endswith("wordprocessingml.document"):
        sections = []
        try:
            from docx.table import Table as DocxTable
            from docx.text.paragraph import Paragraph as DocxParagraph

            document = Document(full_path)
            blocks = []
            allowed_img_mimes = {"image/png", "image/jpeg", "image/jpg", "image/gif", "image/webp"}

            def alignment_name(paragraph):
                value = getattr(paragraph.alignment, "name", None) if paragraph.alignment is not None else None
                if value in ("LEFT", "RIGHT", "CENTER", "JUSTIFY"):
                    return value.lower()
                return "left"

            def render_runs(paragraph):
                runs_html = []
                for run in paragraph.runs:
                    # Check for embedded images inside this run
                    blips = run._element.findall(
                        ".//{http://schemas.openxmlformats.org/drawingml/2006/main}blip"
                    )
                    for blip in blips:
                        r_id = blip.get("{http://schemas.openxmlformats.org/officeDocument/2006/relationships}embed")
                        if r_id and r_id in document.part.related_parts:
                            part = document.part.related_parts[r_id]
                            ctype = (getattr(part, "content_type", "") or "").lower()
                            if ctype in allowed_img_mimes and len(part.blob) <= 5 * 1024 * 1024:
                                b64 = base64.b64encode(part.blob).decode("ascii")
                                runs_html.append(
                                    f'<img class="docx-embedded-img" src="data:{html.escape(ctype)};base64,{b64}" alt="Embedded document image">'
                                )

                    run_text = html.escape(run.text).replace("\n", "<br>")
                    if not run_text:
                        continue

                    styles = []
                    if run.bold:
                        styles.append("font-weight:700")
                    if run.italic:
                        styles.append("font-style:italic")
                    if run.underline:
                        styles.append("text-decoration:underline")
                    safe_font = _safe_font_name(run.font.name)
                    if safe_font:
                        styles.append(f"font-family:'{safe_font}'")
                    if run.font.size:
                        styles.append(f"font-size:{run.font.size.pt:.1f}pt")
                    if run.font.color and run.font.color.rgb:
                        safe_color = _safe_hex_color(run.font.color.rgb)
                        if safe_color:
                            styles.append(f"color:{safe_color}")

                    if styles:
                        runs_html.append(f'<span style="{";".join(styles)}">{run_text}</span>')
                    else:
                        runs_html.append(run_text)
                return "".join(runs_html)

            def render_paragraph(paragraph):
                plain_text = paragraph.text.strip()
                runs_content = render_runs(paragraph)
                if not plain_text and "<img" not in runs_content:
                    return None

                alignment = alignment_name(paragraph)
                style_name = (paragraph.style.name or "").lower() if paragraph.style else ""
                p_pr = paragraph._p.pPr
                is_list = (
                    "list" in style_name
                    or (p_pr is not None and p_pr.numPr is not None)
                )

                if style_name == "title":
                    return {"text": plain_text, "html": f'<h1 class="docx-heading docx-title" style="text-align:{alignment};">{runs_content}</h1>', "list": False}
                if style_name == "subtitle":
                    return {"text": plain_text, "html": f'<p class="docx-subtitle" style="text-align:{alignment};">{runs_content}</p>', "list": False}
                if style_name.startswith("heading"):
                    level_m = re.search(r"(\d)", style_name)
                    level = min(6, max(1, int(level_m.group(1)))) if level_m else 2
                    return {"text": plain_text, "html": f'<h{level} class="docx-heading docx-h{level}" style="text-align:{alignment};">{runs_content}</h{level}>', "list": False}
                if is_list:
                    ordered = "number" in style_name
                    return {"text": plain_text, "html": f'<li style="text-align:{alignment};">{runs_content}</li>', "list": "ol" if ordered else "ul"}

                return {"text": plain_text, "html": f'<p class="docx-paragraph" style="text-align:{alignment};">{runs_content}</p>', "list": False}

            def render_table(table):
                rows_html = ['<div class="docx-table-wrap"><table class="docx-table"><tbody>']
                for r_idx, row in enumerate(table.rows):
                    rows_html.append("<tr>")
                    tag = "th" if r_idx == 0 else "td"
                    for cell in row.cells:
                        cell_parts = [render_runs(p) for p in cell.paragraphs]
                        cell_html = "<br>".join(part for part in cell_parts if part)
                        rows_html.append(f"<{tag}>{cell_html}</{tag}>")
                    rows_html.append("</tr>")
                rows_html.append("</tbody></table></div>")
                table_text = "\n".join(" | ".join(cell.text for cell in row.cells) for row in table.rows)
                return {"text": table_text, "html": "".join(rows_html), "list": False}

            raw_items = []
            for child in document.element.body:
                tag_name = child.tag.split("}")[-1]
                if tag_name == "p":
                    item = render_paragraph(DocxParagraph(child, document))
                    if item:
                        raw_items.append(item)
                elif tag_name == "tbl":
                    raw_items.append(render_table(DocxTable(child, document)))

            # Group consecutive list items into <ul> or <ol>
            idx = 0
            while idx < len(raw_items):
                cur = raw_items[idx]
                if cur["list"]:
                    list_tag = cur["list"]
                    li_html = [f"<{list_tag} class=\"docx-list\">"]
                    li_text = []
                    while idx < len(raw_items) and raw_items[idx]["list"] == list_tag:
                        li_html.append(raw_items[idx]["html"])
                        li_text.append(raw_items[idx]["text"])
                        idx += 1
                    li_html.append(f"</{list_tag}>")
                    blocks.append({"text": "\n".join(li_text), "html": "".join(li_html)})
                else:
                    blocks.append({"text": cur["text"], "html": cur["html"]})
                    idx += 1

            if not blocks:
                blocks = [{"text": "No readable text found in this Word document.", "html": '<p class="docx-paragraph">No readable text found in this Word document.</p>'}]

            sections = []
            for index in range(0, len(blocks), 25):
                chunk = blocks[index:index + 25]
                sections.append({
                    "title": f"Section {index // 25 + 1}",
                    "text": "\n".join(item["text"] for item in chunk),
                    "html": "".join(item["html"] for item in chunk),
                    "kind": "docx",
                })
        except Exception:
            try:
                with zipfile.ZipFile(full_path) as archive:
                    xml = archive.read("word/document.xml")
                root = ET.fromstring(xml)
                namespace = {"w": "http://schemas.openxmlformats.org/wordprocessingml/2006/main"}
                text_parts = [
                    node.text or ""
                    for node in root.findall(".//w:t", namespace)
                    if node.text
                ]
                plain_text = "".join(text_parts).strip()
                if plain_text:
                    sections = [{"title": "Word document", "text": plain_text, "html": f'<p class="docx-paragraph">{html.escape(plain_text)}</p>', "kind": "docx"}]
                else:
                    sections = [{"title": "Word document", "text": "This Word document is available for download, but its text could not be extracted."}]
            except Exception:
                sections = [{"title": "Word document", "text": "This Word document could not be previewed. Download the file to open it in Microsoft Word or LibreOffice."}]
        return sections, "office"

    if extension in (".ppt", ".pptx") or "presentation" in mime_type:
        sections = []
        try:
            exported_slides = export_pptx_slides(full_path)
            if exported_slides:
                presentation = Presentation(full_path)
                for slide_number, slide_path in enumerate(exported_slides, start=1):
                    plain_text = []
                    if slide_number <= len(presentation.slides):
                        slide = presentation.slides[slide_number - 1]
                        for shape in slide.shapes:
                            if getattr(shape, "has_text_frame", False):
                                for paragraph in shape.text_frame.paragraphs:
                                    if paragraph.text.strip():
                                        plain_text.append(paragraph.text.strip())
                    relative_path = os.path.relpath(slide_path, upload_folder).replace("\\", "/")
                    sections.append({
                        "title": f"Slide {slide_number}",
                        "text": "\n".join(plain_text),
                        "html": (
                            '<div class="ppt-rendered-slide">'
                            f'<img src="{url_for("document_preview_raw", filepath=relative_path)}" '
                            'alt="Rendered slide">'
                            '</div>'
                        ),
                        "kind": "slide",
                    })
                if sections:
                    return sections, "office"

            presentation = Presentation(full_path)
            slide_width = presentation.slide_width or 9144000
            slide_height = presentation.slide_height or 6858000

            for slide_number, slide in enumerate(presentation.slides, start=1):
                elements = []
                plain_text = []
                slide_background = "#ffffff"
                try:
                    background_fill = slide.background.fill
                    if background_fill.type == 1:
                        rgb = background_fill.fore_color.rgb
                        if rgb:
                            slide_background = f"#{rgb}"
                    elif background_fill.type == 3:
                        theme_color = getattr(background_fill.fore_color, "theme_color", None)
                        if theme_color is not None:
                            slide_background = "#f8fafc"
                except Exception:
                    pass
                slide_style = f"--ppt-background:{slide_background};"
                for shape in sorted(slide.shapes, key=lambda item: (item.top, item.left)):
                    left = round(shape.left / slide_width * 100, 3)
                    top = round(shape.top / slide_height * 100, 3)
                    width = round(shape.width / slide_width * 100, 3)
                    height = round(shape.height / slide_height * 100, 3)
                    style = f"left:{left}%;top:{top}%;width:{width}%;height:{height}%;"
                    try:
                        if getattr(shape, "fill", None) and shape.fill.type == 1:
                            rgb = shape.fill.fore_color.rgb
                            if rgb:
                                style += f"background-color:#{rgb};"
                        if getattr(shape, "fill", None) and shape.fill.type == 5:
                            style += "background:linear-gradient(135deg,#ffffff,#f1f5f9);"
                        if getattr(shape, "line", None):
                            try:
                                line_rgb = shape.line.color.rgb
                                line_width = getattr(shape.line, "width", None)
                                if line_rgb:
                                    width_pt = line_width.pt if line_width is not None else 1
                                    style += f"border:{max(0.5, width_pt):.1f}px solid #{line_rgb};"
                            except Exception:
                                pass
                    except Exception:
                        pass

                    if getattr(shape, "shape_type", None) == 13:
                        try:
                            image_bytes = shape.image.blob
                            image_type = shape.image.ext
                            encoded = base64.b64encode(image_bytes).decode("ascii")
                            elements.append(
                                f'<img class="ppt-image" src="data:image/{html.escape(image_type)};base64,{encoded}" '
                                f'alt="Slide image" style="{style}">'
                            )
                            continue
                        except Exception:
                            pass

                    if not getattr(shape, "has_text_frame", False):
                        continue

                    text_frame = shape.text_frame
                    text_vertical = getattr(text_frame, "vertical_anchor", None)
                    vertical = getattr(text_vertical, "name", "") if text_vertical is not None else ""
                    vertical_style = "flex-start"
                    if vertical in ("MIDDLE", "CENTER"):
                        vertical_style = "center"
                    elif vertical == "BOTTOM":
                        vertical_style = "bottom"
                    style += f"display:flex;align-items:{vertical_style};"
                    if hasattr(text_frame, "margin_left"):
                        padding_x = round((text_frame.margin_left or 0) / slide_width * 100, 3)
                        padding_y = round((text_frame.margin_top or 0) / slide_height * 100, 3)
                        style += f"padding:{padding_y}% {padding_x}%;"
                    fallback_font_pt = None
                    for fallback_paragraph in text_frame.paragraphs:
                        for fallback_run in fallback_paragraph.runs:
                            fallback_font = getattr(fallback_run, "font", None)
                            if fallback_font is not None and getattr(fallback_font, "size", None):
                                fallback_font_pt = fallback_font.size.pt
                                break
                        if fallback_font_pt:
                            break
                    if fallback_font_pt:
                        style += f"font-size:{fallback_font_pt:.1f}pt;"
                    paragraph_html = []
                    for paragraph in text_frame.paragraphs:
                        text = html.escape(paragraph.text).replace("\n", "<br>")
                        if not text:
                            continue
                        plain_text.append(paragraph.text)
                        align = getattr(paragraph.alignment, "name", "") if paragraph.alignment is not None else ""
                        align = align.lower() if align in ("LEFT", "RIGHT", "CENTER", "JUSTIFY") else "left"

                        runs = []
                        for run in paragraph.runs:
                            run_text = html.escape(run.text).replace("\n", "<br>")
                            if not run_text:
                                continue
                            run_styles = []
                            if getattr(run, "bold", None):
                                run_styles.append("font-weight:700")
                            if getattr(run, "italic", None):
                                run_styles.append("font-style:italic")
                            if getattr(run, "underline", None):
                                run_styles.append("text-decoration:underline")
                            font = getattr(run, "font", None)
                            if font is not None:
                                if getattr(font, "name", None):
                                    run_styles.append(f"font-family:'{html.escape(font.name, quote=True)}'")
                                if getattr(font, "size", None):
                                    run_styles.append(f"font-size:{font.size.pt:.1f}pt")
                                try:
                                    if font.color and font.color.rgb:
                                        run_styles.append(f"color:#{font.color.rgb}")
                                    elif getattr(font, "color", None):
                                        try:
                                            theme_color = font.color.theme_color
                                            theme_name = str(theme_color).split(".")[-1].lower()
                                            theme_fallback = {
                                                "accent1": "#4472c4",
                                                "accent2": "#ed7d31",
                                                "accent3": "#a5a5a5",
                                                "accent4": "#ffc000",
                                                "accent5": "#5b9bd5",
                                                "accent6": "#70ad47",
                                                "dark1": "#172033",
                                                "light1": "#ffffff",
                                                "dark2": "#44546a",
                                                "light2": "#e7e6e6",
                                            }.get(theme_name)
                                            if theme_fallback:
                                                run_styles.append(f"color:{theme_fallback}")
                                        except Exception:
                                            pass
                                except Exception:
                                    pass
                            runs.append(
                                f'<span style="{";".join(run_styles)}">{run_text}</span>' if run_styles else run_text
                            )

                        paragraph_html.append(
                            f'<div class="ppt-paragraph" data-align="{align}" style="text-align:{align};">'
                            + "".join(runs)
                            + "</div>"
                        )

                    if paragraph_html:
                        elements.append(
                            f'<div class="ppt-text" style="{style}">'
                            + "".join(paragraph_html)
                            + "</div>"
                        )

                slide_html = (
                    f'<div class="ppt-slide" style="{slide_style}">'
                    + "".join(elements)
                    + "</div>"
                )
                sections.append({
                    "title": f"Slide {slide_number}",
                    "text": "\n".join(plain_text),
                    "html": slide_html,
                    "kind": "slide",
                })
        except Exception:
            sections = []
        if not sections:
            sections = [{"title": "Presentation", "text": "Slide text could not be extracted."}]
        return sections, "office"

    return [{"title": "Document", "text": "Preview is not available for this file type. Download it to open with a compatible application."}], "unsupported"
