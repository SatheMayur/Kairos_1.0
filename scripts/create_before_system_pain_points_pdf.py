from __future__ import annotations

import textwrap
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
OUT = ROOT / "docs" / "KAIROS_BEFORE_SYSTEM_PAIN_POINTS_REPORT.pdf"

PAGE_W = 595.28
PAGE_H = 841.89
MARGIN_X = 48
MARGIN_TOP = 54
MARGIN_BOTTOM = 54
NAVY = (0.06, 0.13, 0.23)
BLUE = (0.10, 0.30, 0.62)
RED = (0.62, 0.16, 0.16)
AMBER = (0.60, 0.38, 0.08)
MUTED = (0.38, 0.42, 0.49)
LINE = (0.78, 0.82, 0.88)
SOFT = (0.95, 0.97, 1.00)
SOFT_RED = (1.00, 0.94, 0.94)


def esc(text: str) -> str:
    return text.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")


def rgb(color: tuple[float, float, float]) -> str:
    return f"{color[0]:.3f} {color[1]:.3f} {color[2]:.3f}"


class PdfBuilder:
    def __init__(self) -> None:
        self.pages: list[str] = []
        self.lines: list[str] = []
        self.page_no = 0
        self.y = PAGE_H - MARGIN_TOP
        self.new_page(first=True)

    def new_page(self, first: bool = False) -> None:
        if not first:
            self.footer()
            self.pages.append("\n".join(self.lines))
        self.page_no += 1
        self.lines = []
        self.y = PAGE_H - MARGIN_TOP
        if self.page_no > 1:
            self.text("Kairos - Before System Pain Points", 9, MARGIN_X, PAGE_H - 28, font="B", color=MUTED)
            self.rule(PAGE_H - 36)

    def footer(self) -> None:
        self.rule(34)
        self.text(f"Before System Business Report | Page {self.page_no}", 8.5, MARGIN_X, 22, color=MUTED)

    def ensure(self, height: float) -> None:
        if self.y - height < MARGIN_BOTTOM:
            self.new_page()

    def text(
        self,
        value: str,
        size: float,
        x: float,
        y: float,
        *,
        font: str = "R",
        color: tuple[float, float, float] = NAVY,
    ) -> None:
        font_name = "/F2" if font == "B" else "/F1"
        self.lines.append(f"BT {rgb(color)} rg {font_name} {size:.2f} Tf {x:.2f} {y:.2f} Td ({esc(value)}) Tj ET")

    def rect(
        self,
        x: float,
        y: float,
        w: float,
        h: float,
        *,
        fill: tuple[float, float, float] | None = None,
        stroke: tuple[float, float, float] | None = LINE,
    ) -> None:
        if fill:
            self.lines.append(f"{rgb(fill)} rg {x:.2f} {y:.2f} {w:.2f} {h:.2f} re f")
        if stroke:
            self.lines.append(f"{rgb(stroke)} RG 0.75 w {x:.2f} {y:.2f} {w:.2f} {h:.2f} re S")

    def rule(self, y: float) -> None:
        self.lines.append(f"{rgb(LINE)} RG 0.75 w {MARGIN_X:.2f} {y:.2f} m {PAGE_W - MARGIN_X:.2f} {y:.2f} l S")

    def para(self, value: str, *, size: float = 10.7, color: tuple[float, float, float] = (0.14, 0.18, 0.26)) -> None:
        width = int((PAGE_W - 2 * MARGIN_X) / (size * 0.48))
        for line in textwrap.wrap(value, width=width):
            self.ensure(size + 7)
            self.text(line, size, MARGIN_X, self.y, color=color)
            self.y -= size + 4
        self.y -= 4

    def heading(self, value: str, *, level: int = 1) -> None:
        size = 18 if level == 1 else 13
        gap = 23 if level == 1 else 14
        self.ensure(gap + size + 10)
        self.y -= gap
        self.text(value, size, MARGIN_X, self.y, font="B", color=NAVY)
        self.y -= size + 7

    def callout(self, title: str, body: str, *, danger: bool = False) -> None:
        color = RED if danger else BLUE
        fill = SOFT_RED if danger else SOFT
        size = 10.4
        text = f"{title}: {body}"
        width = int((PAGE_W - 2 * MARGIN_X - 24) / (size * 0.48))
        lines = textwrap.wrap(text, width=width)
        height = 23 + len(lines) * (size + 4)
        self.ensure(height + 8)
        y0 = self.y - height + 8
        self.rect(MARGIN_X, y0, PAGE_W - 2 * MARGIN_X, height, fill=fill, stroke=(0.84, 0.72, 0.72) if danger else (0.70, 0.80, 0.93))
        self.rect(MARGIN_X, y0, 4, height, fill=color, stroke=color)
        y = self.y - 12
        for idx, line in enumerate(lines):
            self.text(line, size, MARGIN_X + 13, y, font="B" if idx == 0 else "R", color=(0.18, 0.20, 0.26))
            y -= size + 4
        self.y = y0 - 12

    def metric_cards(self, items: list[tuple[str, str]]) -> None:
        cols = 3
        gap = 8
        card_w = (PAGE_W - 2 * MARGIN_X - gap * (cols - 1)) / cols
        card_h = 70
        rows = (len(items) + cols - 1) // cols
        self.ensure(rows * (card_h + gap) + 10)
        for idx, (number, label) in enumerate(items):
            row = idx // cols
            col = idx % cols
            x = MARGIN_X + col * (card_w + gap)
            y = self.y - card_h - row * (card_h + gap)
            self.rect(x, y, card_w, card_h, fill=(1, 1, 1), stroke=LINE)
            self.text(number, 18, x + 10, y + 38, font="B", color=RED if idx < 3 else AMBER)
            for line_no, line in enumerate(textwrap.wrap(label, width=23)[:2]):
                self.text(line, 8.6, x + 10, y + 22 - line_no * 11, color=MUTED)
        self.y -= rows * (card_h + gap) + 12

    def bullet(self, value: str) -> None:
        size = 10.5
        width = int((PAGE_W - 2 * MARGIN_X - 18) / (size * 0.48))
        lines = textwrap.wrap(value, width=width)
        self.ensure(len(lines) * (size + 4) + 2)
        for idx, line in enumerate(lines):
            self.text("-" if idx == 0 else " ", size, MARGIN_X + 2, self.y, color=BLUE)
            self.text(line, size, MARGIN_X + 16, self.y, color=(0.14, 0.18, 0.26))
            self.y -= size + 4

    def table(self, headers: list[str], rows: list[list[str]], widths: list[float]) -> None:
        table_w = PAGE_W - 2 * MARGIN_X
        col_w = [table_w * w for w in widths]
        size = 8.5
        line_h = size + 3

        def wrap_cell(value: str, w: float) -> list[str]:
            return textwrap.wrap(value, width=max(8, int(w / (size * 0.48)))) or [""]

        def draw(values: list[str], header: bool = False) -> None:
            wrapped = [wrap_cell(value, col_w[i] - 12) for i, value in enumerate(values)]
            row_h = max(24, 12 + max(len(cell) for cell in wrapped) * line_h)
            self.ensure(row_h + 2)
            y0 = self.y - row_h
            x = MARGIN_X
            for i, cell in enumerate(wrapped):
                fill = (0.91, 0.94, 0.98) if header else None
                self.rect(x, y0, col_w[i], row_h, fill=fill, stroke=LINE)
                ty = self.y - 13
                for line in cell:
                    self.text(line, size, x + 6, ty, font="B" if header else "R", color=NAVY if header else (0.14, 0.18, 0.26))
                    ty -= line_h
                x += col_w[i]
            self.y = y0

        draw(headers, header=True)
        for row in rows:
            draw(row)
        self.y -= 12

    def finish(self) -> None:
        self.footer()
        self.pages.append("\n".join(self.lines))


def build_pdf(page_streams: list[str], path: Path) -> None:
    objects: list[bytes] = []

    def add(obj: str | bytes) -> int:
        data = obj if isinstance(obj, bytes) else obj.encode("latin-1")
        objects.append(data)
        return len(objects)

    catalog_id = add("<< /Type /Catalog /Pages 2 0 R >>")
    pages_id = add(b"")
    font_r = add("<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>")
    font_b = add("<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica-Bold >>")

    page_ids: list[int] = []
    for stream in page_streams:
        encoded = stream.encode("latin-1", errors="replace")
        content_id = add(b"<< /Length " + str(len(encoded)).encode("ascii") + b" >>\nstream\n" + encoded + b"\nendstream")
        page_id = add(
            f"<< /Type /Page /Parent {pages_id} 0 R /MediaBox [0 0 {PAGE_W:.2f} {PAGE_H:.2f}] "
            f"/Resources << /Font << /F1 {font_r} 0 R /F2 {font_b} 0 R >> >> /Contents {content_id} 0 R >>"
        )
        page_ids.append(page_id)

    kids = " ".join(f"{pid} 0 R" for pid in page_ids)
    objects[pages_id - 1] = f"<< /Type /Pages /Kids [{kids}] /Count {len(page_ids)} >>".encode("latin-1")

    out = bytearray(b"%PDF-1.4\n%\xe2\xe3\xcf\xd3\n")
    offsets = [0]
    for i, obj in enumerate(objects, start=1):
        offsets.append(len(out))
        out.extend(f"{i} 0 obj\n".encode("ascii"))
        out.extend(obj)
        out.extend(b"\nendobj\n")
    xref = len(out)
    out.extend(f"xref\n0 {len(objects) + 1}\n".encode("ascii"))
    out.extend(b"0000000000 65535 f \n")
    for offset in offsets[1:]:
        out.extend(f"{offset:010d} 00000 n \n".encode("ascii"))
    out.extend(
        f"trailer\n<< /Size {len(objects) + 1} /Root {catalog_id} 0 R >>\nstartxref\n{xref}\n%%EOF\n".encode("ascii")
    )
    path.write_bytes(out)


def main() -> None:
    p = PdfBuilder()

    p.rect(MARGIN_X - 8, PAGE_H - 92, 62, 54, fill=NAVY, stroke=NAVY)
    p.text("KG", 20, MARGIN_X, PAGE_H - 78, font="B", color=(1, 1, 1))
    p.text("K. Girdharlal AI Recruitment System", 16, MARGIN_X + 72, PAGE_H - 58, font="B")
    p.text("Before-system business pain points and case for change", 9.5, MARGIN_X + 72, PAGE_H - 76, color=MUTED)

    p.y = PAGE_H - 166
    p.text("Before Kairos", 36, MARGIN_X, p.y, font="B", color=NAVY)
    p.y -= 42
    p.text("Manual Recruitment Pain Points", 32, MARGIN_X, p.y, font="B", color=NAVY)
    p.y -= 34
    p.para("Prepared on 7 July 2026 for K. Girdharlal International. This report explains the business problem that existed before the system and why a recruitment platform was needed.", size=12.5, color=(0.20, 0.25, 0.34))
    p.callout("Main message", "Before Kairos, recruitment depended heavily on portals, spreadsheets, personal WhatsApp chats, memory, and manual follow-up. This created delay, duplication, missed candidates, weak reporting, and unnecessary hiring risk.", danger=True)
    p.metric_cards([
        ("High", "chance of missed follow-up"),
        ("High", "duplicate candidate risk"),
        ("High", "dependency on one person"),
        ("Low", "management visibility"),
        ("Slow", "manual screening cycle"),
        ("Weak", "audit trail and controls"),
    ])

    p.new_page()
    p.heading("1. Situation Before the System")
    p.para("Before Kairos, recruitment work was spread across many places: Naukri, Apna, WorkIndia, LinkedIn, Excel sheets, resumes, phone calls, and WhatsApp chats. Each tool had some useful information, but there was no single place where management could see the full hiring picture.")
    p.para("The HR team had to search candidates manually, copy details from portals, check resumes one by one, remember follow-ups, schedule interviews over calls, and update spreadsheets after the work was already done. This created a slow and fragile process.")
    p.callout("Business issue", "The work was happening, but the process was not controlled. Important hiring knowledge lived in people, chats, and files instead of a reliable system.")

    p.heading("2. Main Pain Points")
    p.table(
        ["Pain point", "What happened before", "Business effect"],
        [
            ["Manual sourcing", "HR searched each portal separately and copied candidate details by hand.", "More time spent on repetitive work and less time for real evaluation."],
            ["Scattered data", "Candidate information was split across Excel, WhatsApp, resumes, and job portals.", "No single reliable candidate record."],
            ["Duplicate candidates", "The same candidate could appear under different names, numbers, sources, or resumes.", "Repeated work, confusion, and poor candidate experience."],
            ["Slow response", "Candidate replies could sit inside WhatsApp chats or personal follow-up lists.", "Good candidates could accept other offers before HR responded."],
            ["Manual screening", "Each candidate had to be asked similar questions again and again.", "Screening took longer and was inconsistent."],
            ["Weak tracking", "Pipeline status was updated manually, often after the actual conversation.", "Management could not trust the latest status."],
            ["Interview coordination", "Slots were discussed through calls and chats.", "Double-booking, no-shows, and missed reminders became more likely."],
            ["Limited reporting", "Recruitment performance was explained by memory, not numbers.", "No clear view of source quality, drop-off, or time loss."],
        ],
        [0.23, 0.39, 0.38],
    )

    p.heading("3. What a Normal Day Looked Like")
    for item in [
        "The recruiter opened several portal tabs and searched the same role in different places.",
        "Candidate names, phone numbers, salaries, and notes were copied into a sheet.",
        "Some candidates were contacted by WhatsApp, some by phone, and some were left for later.",
        "Replies came back in different chats, often without a clean link to the right job opening.",
        "If a candidate was interested, HR had to manually collect salary, notice period, location, experience, and interview availability.",
        "At the end of the day, the sheet had to be updated from memory or from chat history.",
    ]:
        p.bullet(item)
    p.callout("Practical result", "The process looked busy, but it was difficult to know which candidates were waiting, which replies were urgent, and which jobs were actually moving forward.", danger=True)

    p.heading("4. Business Risks")
    p.table(
        ["Risk", "Likelihood", "Impact", "Example"],
        [
            ["Candidate leakage", "High", "High", "A good candidate asks a question, waits too long, and joins another company."],
            ["Wrong or duplicate record", "High", "Medium", "The same person is contacted twice or screened again from zero."],
            ["Key-person dependency", "High", "High", "If the recruiter is unavailable, hiring knowledge is stuck in their phone or memory."],
            ["Wrong-name communication", "Medium", "High", "A message uses a WhatsApp display name that does not belong to the real candidate."],
            ["Inconsistent screening", "Medium", "Medium", "Different candidates are asked different questions for the same role."],
            ["Unmeasured portal spending", "Medium", "Medium", "Credits are used on portals without knowing which source produces useful candidates."],
            ["Data privacy exposure", "Medium", "High", "Candidate personal data remains scattered across personal files and devices."],
        ],
        [0.27, 0.16, 0.14, 0.43],
    )

    p.heading("5. Cost of Staying Manual")
    p.para("The cost was not only software or subscription cost. The bigger cost was hidden inside daily work: repeated searching, missed replies, duplicate screening, unclear ownership, and slow decisions.")
    p.table(
        ["Cost area", "Hidden business cost"],
        [
            ["Time", "Recruiters spent hours on copying, searching, and checking instead of decision-making."],
            ["Candidate quality", "Strong candidates could be lost because the team responded late."],
            ["Brand image", "Duplicate contact, wrong names, or repeated questions made the company look disorganized."],
            ["Management control", "Leadership could not quickly see where hiring was stuck."],
            ["Data quality", "Wrong phone numbers, missing details, stale statuses, and duplicate records kept increasing."],
            ["Scalability", "Adding more roles made the process harder because the same manual steps multiplied."],
        ],
        [0.28, 0.72],
    )

    p.heading("6. Why Excel and WhatsApp Were Not Enough")
    p.para("Excel is useful for simple lists, and WhatsApp is useful for communication. But together they do not create a controlled recruitment process. They do not automatically know which candidate belongs to which job, who replied, who needs follow-up, or whether a job is paused.")
    p.para("A spreadsheet can store information, but it cannot reliably enforce rules. It cannot stop outreach for a closed role, detect all duplicates, remind HR at the right time, or give a live answer to management without manual work.")

    p.heading("7. What the Business Needed")
    for item in [
        "One central candidate database instead of scattered records.",
        "A single pipeline where every candidate has a clear status.",
        "Fast shortlisting support so HR can focus on judgement, not only manual comparison.",
        "Controlled WhatsApp and email outreach with logs.",
        "Interview scheduling and reminders that do not depend only on memory.",
        "Duplicate detection and data-quality checks.",
        "Daily and weekly visibility for management.",
        "A process that continues even when one person is unavailable.",
    ]:
        p.bullet(item)

    p.heading("8. Before vs. With Kairos")
    p.table(
        ["Area", "Before system", "With Kairos"],
        [
            ["Candidate records", "Scattered in sheets, portals, chats, and resumes.", "Stored centrally in one recruitment system."],
            ["Sourcing", "Repeated manual portal searching.", "Supported by connected sourcing and import workflows."],
            ["Screening", "Same questions asked manually again and again.", "Structured candidate data and scoring support."],
            ["Follow-up", "Dependent on memory and personal WhatsApp chats.", "Tracked through outreach logs and pipeline status."],
            ["Interview scheduling", "Manual slot negotiation.", "Interview proposal, confirmation, and reminder workflow."],
            ["Reporting", "Anecdotal and delayed.", "Dashboard and data-driven visibility."],
            ["Risk control", "No reliable gate for paused roles or bad contact data.", "Safeguards for job status, reachability, and audit history."],
        ],
        [0.24, 0.38, 0.38],
    )

    p.heading("9. Pain Point Summary for Management")
    p.callout("Summary", "The manual process was not failing because HR was not working hard. It was failing because the work had outgrown memory, spreadsheets, and separate communication tools.", danger=True)
    for item in [
        "Too much time was spent on repeated manual work.",
        "Candidate information was not reliably centralized.",
        "Follow-ups were easy to miss.",
        "Duplicate and incomplete candidate data reduced efficiency.",
        "Management could not see hiring progress clearly in real time.",
        "Recruitment knowledge depended too much on individual people.",
        "The process could not scale smoothly as roles and candidates increased.",
    ]:
        p.bullet(item)

    p.heading("10. Final Recommendation")
    p.para("The business case for Kairos is strong because it directly addresses the most expensive problems in manual recruitment: time loss, missed candidates, duplicated effort, weak follow-up, and poor visibility.")
    p.callout("Recommendation", "Use Kairos as the central operating system for recruitment. Keep portal searching and WhatsApp communication, but route the important records, decisions, follow-ups, and reporting through Kairos so the business has control.", danger=False)
    p.para("This document explains the before-system pain points. It should be read together with the current-stage report to understand both why the system was needed and how far it has progressed.", size=9.8, color=MUTED)

    p.finish()
    OUT.parent.mkdir(parents=True, exist_ok=True)
    build_pdf(p.pages, OUT)
    print(OUT)


if __name__ == "__main__":
    main()
