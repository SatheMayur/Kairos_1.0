from __future__ import annotations

import textwrap
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
OUT = ROOT / "docs" / "KAIROS_CURRENT_STAGE_BUSINESS_REPORT.pdf"


PAGE_W = 595.28
PAGE_H = 841.89
MARGIN_X = 48
MARGIN_TOP = 54
MARGIN_BOTTOM = 54
BLUE = (0.12, 0.33, 0.63)
NAVY = (0.06, 0.13, 0.23)
MUTED = (0.38, 0.42, 0.49)
LIGHT = (0.94, 0.96, 0.99)
LINE = (0.78, 0.82, 0.88)


def esc(text: str) -> str:
    return (
        text.replace("\\", "\\\\")
        .replace("(", "\\(")
        .replace(")", "\\)")
    )


def rgb(color: tuple[float, float, float]) -> str:
    return f"{color[0]:.3f} {color[1]:.3f} {color[2]:.3f}"


class PdfBuilder:
    def __init__(self) -> None:
        self.pages: list[str] = []
        self.lines: list[str] = []
        self.y = PAGE_H - MARGIN_TOP
        self.page_no = 0
        self.new_page(first=True)

    def new_page(self, first: bool = False) -> None:
        if not first:
            self.footer()
            self.pages.append("\n".join(self.lines))
        self.page_no += 1
        self.lines = []
        self.y = PAGE_H - MARGIN_TOP
        if self.page_no > 1:
            self.text("K. Girdharlal AI Recruitment System", 9, MARGIN_X, PAGE_H - 28, font="B", color=MUTED)
            self.rule(PAGE_H - 36, color=LINE)

    def footer(self) -> None:
        self.rule(34, color=LINE)
        self.text(f"Current Stage Business Report | Page {self.page_no}", 8.5, MARGIN_X, 22, color=MUTED)

    def ensure(self, needed: float) -> None:
        if self.y - needed < MARGIN_BOTTOM:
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

    def rule(self, y: float, *, color: tuple[float, float, float] = LINE) -> None:
        x2 = PAGE_W - MARGIN_X
        self.lines.append(f"{rgb(color)} RG 0.75 w {MARGIN_X:.2f} {y:.2f} m {x2:.2f} {y:.2f} l S")

    def heading(self, value: str, level: int = 1) -> None:
        size = 18 if level == 1 else 13
        gap = 22 if level == 1 else 14
        self.ensure(gap + 18)
        self.y -= gap
        self.text(value, size, MARGIN_X, self.y, font="B", color=NAVY)
        self.y -= size + 6

    def para(self, value: str, *, size: float = 10.8, color: tuple[float, float, float] = (0.14, 0.18, 0.26)) -> None:
        wrapper = textwrap.TextWrapper(width=int((PAGE_W - 2 * MARGIN_X) / (size * 0.48)))
        for line in wrapper.wrap(value):
            self.ensure(size + 6)
            self.text(line, size, MARGIN_X, self.y, color=color)
            self.y -= size + 4
        self.y -= 4

    def bullet(self, value: str) -> None:
        size = 10.6
        width = int((PAGE_W - 2 * MARGIN_X - 18) / (size * 0.48))
        parts = textwrap.wrap(value, width=width)
        self.ensure((size + 4) * max(1, len(parts)) + 2)
        for idx, line in enumerate(parts):
            x = MARGIN_X + 16
            marker = "-" if idx == 0 else " "
            self.text(marker, size, MARGIN_X + 2, self.y)
            self.text(line, size, x, self.y, color=(0.14, 0.18, 0.26))
            self.y -= size + 4

    def callout(self, title: str, body: str) -> None:
        text = f"{title}: {body}"
        size = 10.5
        width = int((PAGE_W - 2 * MARGIN_X - 24) / (size * 0.48))
        wrapped = textwrap.wrap(text, width=width)
        height = 22 + len(wrapped) * (size + 4)
        self.ensure(height + 10)
        y0 = self.y - height + 8
        self.rect(MARGIN_X, y0, PAGE_W - 2 * MARGIN_X, height, fill=(0.94, 0.97, 1.0), stroke=(0.69, 0.79, 0.93))
        x = MARGIN_X + 12
        y = self.y - 12
        for i, line in enumerate(wrapped):
            self.text(line, size, x, y, font="B" if i == 0 else "R", color=(0.09, 0.24, 0.45))
            y -= size + 4
        self.y = y0 - 14

    def metrics(self, items: list[tuple[str, str]]) -> None:
        cols = 3
        gap = 8
        card_w = (PAGE_W - 2 * MARGIN_X - gap * (cols - 1)) / cols
        card_h = 66
        rows = (len(items) + cols - 1) // cols
        self.ensure(rows * (card_h + gap) + 10)
        for idx, (number, label) in enumerate(items):
            row = idx // cols
            col = idx % cols
            x = MARGIN_X + col * (card_w + gap)
            y = self.y - card_h - row * (card_h + gap)
            self.rect(x, y, card_w, card_h, fill=(0.99, 1.0, 1.0), stroke=LINE)
            self.text(number, 20, x + 10, y + 34, font="B", color=BLUE)
            for line_no, line in enumerate(textwrap.wrap(label, width=22)[:2]):
                self.text(line, 8.7, x + 10, y + 19 - line_no * 11, color=MUTED)
        self.y -= rows * (card_h + gap) + 10

    def table(self, headers: list[str], rows: list[list[str]], widths: list[float]) -> None:
        table_w = PAGE_W - 2 * MARGIN_X
        col_w = [table_w * w for w in widths]
        size = 8.6
        line_h = size + 3

        def wrap_cell(text: str, w: float) -> list[str]:
            return textwrap.wrap(text, width=max(8, int(w / (size * 0.48)))) or [""]

        def draw_row(values: list[str], is_header: bool = False) -> None:
            wrapped = [wrap_cell(v, col_w[i] - 12) for i, v in enumerate(values)]
            row_h = max(24, 12 + line_h * max(len(v) for v in wrapped))
            self.ensure(row_h + 2)
            y0 = self.y - row_h
            fill = (0.91, 0.94, 0.98) if is_header else None
            x = MARGIN_X
            for i, lines in enumerate(wrapped):
                self.rect(x, y0, col_w[i], row_h, fill=fill, stroke=LINE)
                ty = self.y - 13
                for line in lines:
                    self.text(line, size, x + 6, ty, font="B" if is_header else "R", color=NAVY if is_header else (0.14, 0.18, 0.26))
                    ty -= line_h
                x += col_w[i]
            self.y = y0

        draw_row(headers, is_header=True)
        for row in rows:
            draw_row(row)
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
    out.extend(f"xref\n0 {len(objects)+1}\n".encode("ascii"))
    out.extend(b"0000000000 65535 f \n")
    for offset in offsets[1:]:
        out.extend(f"{offset:010d} 00000 n \n".encode("ascii"))
    out.extend(
        f"trailer\n<< /Size {len(objects)+1} /Root {catalog_id} 0 R >>\nstartxref\n{xref}\n%%EOF\n".encode("ascii")
    )
    path.write_bytes(out)


def main() -> None:
    p = PdfBuilder()

    p.rect(MARGIN_X - 8, PAGE_H - 92, 62, 54, fill=NAVY, stroke=NAVY)
    p.text("KG", 20, MARGIN_X, PAGE_H - 78, font="B", color=(1, 1, 1))
    p.text("K. Girdharlal AI Recruitment System", 16, MARGIN_X + 72, PAGE_H - 58, font="B")
    p.text("Business status report from current project files and local working database", 9.5, MARGIN_X + 72, PAGE_H - 76, color=MUTED)

    p.y = PAGE_H - 170
    p.text("Current Project Stage", 34, MARGIN_X, p.y, font="B", color=NAVY)
    p.y -= 40
    p.text("and Business Readiness", 34, MARGIN_X, p.y, font="B", color=NAVY)
    p.y -= 34
    p.para("Prepared on 7 July 2026 for K. Girdharlal International recruitment operations.", size=13, color=(0.20, 0.25, 0.34))
    p.callout(
        "Current stage",
        "Operational pilot with production-ready core workflows. The system is suitable for controlled daily recruitment use while user adoption, official WhatsApp setup, and executive reporting are tightened.",
    )
    p.metrics([
        ("9", "job records"),
        ("421", "candidate records"),
        ("422", "pipeline entries"),
        ("392", "outreach records"),
        ("195", "inbound WhatsApp messages"),
        ("35", "test files"),
    ])
    p.para("Assessment basis: source code, dashboard modules, tests, configuration, and the local database present in this workspace.", size=10, color=MUTED)

    p.new_page()
    p.heading("1. Executive Summary")
    p.para("Kairos is a recruitment operating system for K. Girdharlal. It brings job openings, candidate records, resumes, shortlisting, WhatsApp and email communication, interview scheduling, analytics, and error monitoring into one controlled dashboard.")
    p.callout("Business conclusion", "The project has moved beyond an early demo. The current build already supports real recruitment operations and contains live working data. It should be treated as an operational pilot: ready for controlled business use, while a few adoption, reporting, and integration items mature.")
    p.para("The strongest business value is clear: the system reduces manual HR follow-up, keeps candidate records in one place, improves candidate tracking, prevents many wrong-message situations, and gives management a clearer view of hiring activity.")

    p.heading("2. Current Business Stage")
    p.table(
        ["Area", "Current stage", "Business meaning"],
        [
            ["Core recruitment workflow", "Ready for controlled use", "Jobs, candidates, shortlisting, outreach, interviews, resumes, and dashboard views are present and connected."],
            ["Real usage data", "Active pilot data", "The local database contains hundreds of candidate and outreach records, showing use with real workflows."],
            ["WhatsApp and email communication", "Operational with safeguards", "Messages are queued, tracked, and checked before sending so paused or closed jobs do not keep contacting candidates."],
            ["Management reporting", "Useful but improving", "Analytics and daily brief features exist, but leadership reporting can be made sharper with weekly business summaries and source-quality views."],
            ["Scale readiness", "Partly ready", "The system supports local, cloud, and scheduled operation. Before larger rollout, operating rules, training, and official channel setup should be closed."],
        ],
        [0.24, 0.24, 0.52],
    )

    p.heading("3. Current System Snapshot")
    p.para("The following numbers are taken from the current local working database during this assessment.")
    p.metrics([
        ("2", "active job openings"),
        ("5", "closed job openings"),
        ("2", "paused job openings"),
        ("394", "contacted pipeline candidates"),
        ("23", "pending candidate entries"),
        ("2", "confirmed interviews"),
    ])
    p.table(
        ["Current item", "Count", "What it tells the business"],
        [
            ["Candidate sources - Apna", "233", "Apna is currently the largest source in the working database."],
            ["Candidate sources - Naukri", "152", "Naukri is the second major source and is important for white-collar hiring."],
            ["Candidate sources - Manual", "36", "The system still supports direct HR entry for referrals, walk-ins, and special cases."],
            ["WhatsApp queue records", "257", "WhatsApp sending is tracked and not treated as a manual side activity."],
            ["Status history records", "64", "Candidate movement is being recorded for accountability."],
            ["Error log records", "125", "System problems are visible and can be reviewed instead of hidden."],
        ],
        [0.35, 0.14, 0.51],
    )

    p.heading("4. What the Product Does Today")
    p.table(
        ["Business function", "Plain-language explanation", "Current maturity"],
        [
            ["Job management", "HR can create, view, update, pause, close, and reopen job openings.", "Strong"],
            ["Job description understanding", "The system can read a role description and extract important hiring details such as skills, salary, location, and experience.", "Strong"],
            ["Candidate database", "Candidate information is stored centrally instead of remaining scattered in spreadsheets, portals, and chats.", "Strong"],
            ["Candidate sourcing", "The project contains support for candidate collection from Apna, Naukri, imports, resume bank, and other sources.", "Active"],
            ["Candidate scoring", "Each candidate can be compared against a role so HR can quickly see who is a stronger fit.", "Strong"],
            ["Pipeline tracking", "HR can track whether a candidate is pending, contacted, interested, waiting for interview, or further along.", "Strong"],
            ["WhatsApp and email outreach", "The system can prepare and send candidate messages, then record what happened.", "Active"],
            ["Interview scheduling", "Interview slots can be proposed and confirmed, with reminders and calendar support.", "Early but working"],
            ["Resume bank", "Resumes can be stored and reviewed so the same profile does not need to be handled from zero each time.", "Active"],
            ["Analytics and daily view", "Managers and HR can see dashboards, pipeline movement, and important daily actions.", "Improving"],
        ],
        [0.28, 0.53, 0.19],
    )

    p.heading("5. Business Value Already Delivered")
    for item in [
        "Central control of recruitment: jobs, candidate details, communication history, resumes, and interview status are brought into one dashboard.",
        "Faster shortlisting: scoring helps HR prioritize stronger candidates first while keeping final judgement with the recruiter.",
        "Reduced follow-up leakage: outreach is logged, WhatsApp replies can be captured, and pending stages are visible.",
        "Better candidate experience: structured messages and cleaner records reduce repeated questions and inconsistent communication.",
        "Operational safeguards: the project includes protections around paused jobs, unreachable candidates, status history, message status, and system errors.",
    ]:
        p.bullet(item)

    p.heading("6. Current Roles Being Managed")
    p.para("The database currently includes roles such as HR Executive, Senior Graphic Designer, Design Engineer, Sales Manager - Lithium Battery, AI and Process Automation Engineer, Python Developer, UI/UX Designer, and a General Inquiry bucket.")
    p.table(
        ["Role category", "Current meaning"],
        [
            ["Active roles", "Sales Manager - Lithium Battery and AI and Process Automation Engineer are active in the current local database."],
            ["Closed roles", "Several design and developer roles have been closed, showing the system keeps historical hiring records."],
            ["Paused roles", "Paused roles and general inquiries can be kept without triggering normal hiring activity."],
        ],
        [0.30, 0.70],
    )

    p.heading("7. Business Controls and Safety")
    p.table(
        ["Control", "Why it matters"],
        [
            ["Login and roles", "Recruitment data is protected so only allowed users can access the dashboard."],
            ["Paused and closed job gates", "Candidates should not be contacted for roles that are no longer active."],
            ["Reachability checks", "The system checks whether candidate contact details are usable before outreach."],
            ["Candidate status history", "Management can see how a candidate moved through the pipeline and why."],
            ["Error log dashboard", "Problems are recorded, which helps operations improve instead of guessing what failed."],
            ["WhatsApp queue", "Messages are controlled and tracked instead of being sent blindly in bulk."],
        ],
        [0.35, 0.65],
    )

    p.heading("8. What Is Still Maturing")
    p.table(
        ["Area", "Current observation", "Recommended business action"],
        [
            ["User adoption", "The current local database shows one configured user.", "Create real role-based accounts for HR, management, and recruiters before broader rollout."],
            ["Interview volume", "Interview scheduling exists, but current interview count is still low.", "Use the system for every interview for two to four weeks so scheduling data becomes reliable."],
            ["Management reporting", "Analytics exists, but business reporting can be more executive-focused.", "Add weekly management summaries: active roles, candidates contacted, replies, interviews, and source yield."],
            ["Official communication channel", "WhatsApp bridge support exists, and official WhatsApp Business settings are also present in configuration.", "Finalize the approved WhatsApp Business route for long-term reliability and compliance."],
            ["Import policy", "Bulk imports are currently configured off, likely to avoid low-quality or costly contact unlocks.", "Keep imports controlled; allow only clean sources with clear ownership."],
            ["Mobile experience", "No separate mobile app is present.", "Use the web dashboard first; consider mobile only after process adoption is stable."],
        ],
        [0.23, 0.37, 0.40],
    )

    p.heading("9. Suggested Next 30 Days")
    for item in [
        "Use Kairos as the single source of truth for every active hiring role.",
        "Create accounts for all HR users and assign permissions based on responsibility.",
        "Make every candidate contact and interview pass through the system, not personal notes.",
        "Finalize official WhatsApp Business sending for long-term reliability.",
        "Review the pending candidate queue daily and clear old or low-quality entries.",
        "Prepare a weekly management report from system data: active jobs, contacted candidates, replies, interviews, selections, and source quality.",
        "Define a simple data-cleaning rule: no candidate should remain without a valid phone, status, source, and job link unless intentionally parked.",
    ]:
        p.bullet(item)

    p.heading("10. Final Business Recommendation")
    p.callout("Recommendation", "Continue Kairos as a live operational pilot and move it toward full HR adoption in phases. The core product is already useful and business-relevant. The next focus should be disciplined daily usage, communication-channel stability, user onboarding, and management reporting.")
    p.para("In business terms, Kairos is already solving the central recruitment problem: scattered hiring work is being converted into a structured, trackable, and partly automated workflow. The system should now be measured by business outcomes such as reduced follow-up delays, faster candidate response, cleaner candidate data, and clearer hiring visibility for management.")
    p.para("Report generated from the local project state on 7 July 2026. Counts may change as the recruitment system continues to be used.", size=9.5, color=MUTED)

    p.finish()
    OUT.parent.mkdir(parents=True, exist_ok=True)
    build_pdf(p.pages, OUT)
    print(OUT)


if __name__ == "__main__":
    main()
