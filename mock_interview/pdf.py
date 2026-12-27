"""Interview report as a PDF, built with ReportLab (pure Python: no system libraries needed)."""
from io import BytesIO
from pathlib import Path
from xml.sax.saxutils import escape

from django.conf import settings
from django.utils import timezone
from reportlab.lib import colors
from reportlab.lib.enums import TA_CENTER
from reportlab.lib.pagesizes import A4
from reportlab.lib.styles import ParagraphStyle
from reportlab.lib.units import mm
from reportlab.platypus import Image, KeepTogether, Paragraph, SimpleDocTemplate, Spacer, Table, TableStyle

INK = colors.HexColor("#0b1028")
MUTED = colors.HexColor("#5b647d")
VIOLET = colors.HexColor("#6e3bd7")
LINE = colors.HexColor("#dfe3ee")

BODY = ParagraphStyle("body", fontName="Helvetica", fontSize=10, leading=14.5, textColor=INK)
SMALL = ParagraphStyle("small", parent=BODY, fontSize=8.5, leading=12, textColor=MUTED)
H1 = ParagraphStyle("h1", parent=BODY, fontName="Helvetica-Bold", fontSize=20, leading=24)
H2 = ParagraphStyle("h2", parent=BODY, fontName="Helvetica-Bold", fontSize=13, leading=17, textColor=VIOLET, spaceBefore=14, spaceAfter=5)
QUESTION = ParagraphStyle("q", parent=BODY, fontName="Helvetica-Bold", spaceBefore=9, spaceAfter=3)
SCORE = ParagraphStyle("score", parent=BODY, fontName="Helvetica-Bold", fontSize=17, leading=21, alignment=TA_CENTER)
SCORE_LABEL = ParagraphStyle("scorelabel", parent=SMALL, alignment=TA_CENTER)


def _text(value):
    """Escape for ReportLab markup, and drop characters its built-in fonts can't draw."""
    value = str(value or "")
    for old, new in {"\u2018": "'", "\u2019": "'", "\u201c": '"', "\u201d": '"', "\u2013": "-", "\u2014": "-", "\u2026": "...", "\u2022": "-", "\u20b9": "Rs. "}.items():
        value = value.replace(old, new)
    value = value.encode("cp1252", "ignore").decode("cp1252")
    return escape(value).replace("\n", "<br/>")


def _bullets(items):
    return [Paragraph("- " + _text(item), BODY) for item in items if str(item).strip()]


def _footer(canvas, doc):
    canvas.saveState()
    canvas.setFont("Helvetica", 8)
    canvas.setFillColor(MUTED)
    canvas.drawString(doc.leftMargin, 10 * mm, "Elevo interview report")
    canvas.drawRightString(A4[0] - doc.rightMargin, 10 * mm, f"Page {doc.page}")
    canvas.restoreState()


def build_interview_report(session, turns, feedback, tutor_feedback=""):
    """Return the PDF bytes for one interview."""
    buffer = BytesIO()
    doc = SimpleDocTemplate(
        buffer, pagesize=A4, leftMargin=18 * mm, rightMargin=18 * mm, topMargin=16 * mm, bottomMargin=18 * mm,
        title="Elevo interview report", author="Elevo",
    )
    user = session.user
    when = timezone.localtime(session.start_time).strftime("%d %b %Y, %I:%M %p") if session.start_time else ""
    title = [
        Paragraph("Interview report", H1),
        Paragraph(_text(f"{user.get_full_name() or user.username} | {session.job_role or 'General'} | {when}"), SMALL),
    ]
    icon = Path(settings.BASE_DIR) / "core/static/core/images/logo_icon.png"
    header = Table(
        [[Image(str(icon), 14 * mm, 14 * mm) if icon.exists() else "", title]], colWidths=[19 * mm, doc.width - 19 * mm]
    )
    header.setStyle(TableStyle([("VALIGN", (0, 0), (-1, -1), "MIDDLE"), ("LEFTPADDING", (0, 0), (-1, -1), 0)]))
    story = [header, Spacer(1, 8 * mm)]

    band = (session.current_band or session.performance_band or "standard").replace("_", " ").title()
    cells = [
        (f"{feedback['overall_score']}%", "Overall"),
        (f"{feedback['communication_score']}%", "Communication"),
        (feedback["confidence_level"], "Confidence"),
        (band, "Level reached"),
    ]
    scores = Table(
        [[Paragraph(_text(v), SCORE) for v, _ in cells], [Paragraph(label, SCORE_LABEL) for _, label in cells]],
        colWidths=[doc.width / 4] * 4,
    )
    scores.setStyle(TableStyle([
        ("BOX", (0, 0), (-1, -1), 0.7, LINE), ("LINEAFTER", (0, 0), (-2, -1), 0.7, LINE),
        ("TOPPADDING", (0, 0), (-1, 0), 9), ("BOTTOMPADDING", (0, 1), (-1, 1), 9),
        ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
    ]))
    story.append(scores)

    if tutor_feedback:
        story += [Paragraph("Notes from your tutor", H2), Paragraph(_text(tutor_feedback), BODY)]
    for heading, key in (("Strengths", "strengths"), ("What to improve", "areas_for_improvement"), ("Next steps", "recommendations")):
        items = _bullets(feedback.get(key) or [])
        if items:
            story += [Paragraph(heading, H2), *items]
    if feedback.get("technical_assessment"):
        story += [Paragraph("Assessment", H2), Paragraph(_text(feedback["technical_assessment"]), BODY)]

    story.append(Paragraph("Transcript", H2))
    number = 0
    for turn in turns:
        if not (turn.user_answer or "").strip():
            continue  # closing message, or a question that was never answered
        number += 1
        story.append(KeepTogether([Paragraph(f"{number}. {_text(turn.ai_question)}", QUESTION)]))
        story.append(Paragraph(_text(turn.user_answer), BODY))
    if not number:
        story.append(Paragraph("No answers were recorded.", BODY))

    doc.build(story, onFirstPage=_footer, onLaterPages=_footer)
    return buffer.getvalue()
