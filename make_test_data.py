"""
Generates the test corpus: a PO master CSV and 8 invoice PDFs.

Seven are normal text PDFs. One (INV-2291) is deliberately rasterised to a
scanned image with no text layer, to exercise the vision path.

Run once:  python make_test_data.py
"""
import os
import io
import csv

from reportlab.lib.pagesizes import A4
from reportlab.lib.units import mm
from reportlab.pdfgen import canvas as rl_canvas

OUT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "data")
INV_DIR = os.path.join(OUT, "invoices")

# --------------------------------------------------------------------------
# PO master -- the procurement system's side of the world
# --------------------------------------------------------------------------
PO_MASTER = [
    # po_number, vendor, po_value, currency, status, buyer
    ("PO-1043", "Acme Industrial Corporation", 750000.00, "INR", "OPEN", "Priya Nair"),
    ("PO-1051", "Northwind Logistics Pvt Ltd", 220000.00, "INR", "OPEN", "Rahul Menon"),
    ("PO-1066", "Bluepeak Software Services", 480000.00, "INR", "OPEN", "Priya Nair"),
    ("PO-1072", "Suraj Packaging & Supplies", 95000.00, "INR", "OPEN", "Anil Kumar"),
    ("PO-1088", "Vertex Facility Management", 310000.00, "INR", "OPEN", "Rahul Menon"),
    ("PO-1095", "Orion Components Ltd", 1400000.00, "INR", "OPEN", "Anil Kumar"),
    ("PO-1102", "Lakeview Print House", 64000.00, "INR", "CLOSED", "Priya Nair"),
]

APPROVED_VENDORS = {row[1] for row in PO_MASTER}


# --------------------------------------------------------------------------
# Invoice definitions
#
# Each dict is one scenario. `expect` is a note for you, not used by the
# pipeline -- it is what you should see when you run the demo.
# --------------------------------------------------------------------------
INVOICES = [
    {
        "file": "INV-2104_bluepeak.pdf",
        "expect": "APPROVE -- clean match inside tolerance",
        "vendor": "Bluepeak Software Services",
        "vendor_addr": "No. 44, Residency Road, Bengaluru 560025",
        "gstin": "29AABCB1234C1Z5",
        "invoice_number": "INV-2104",
        "invoice_date": "2026-11-04",
        "po_ref": "PO-1066",
        "lines": [
            ("Platform licence -- Nov 2026", 1, 280000.00),
            ("Implementation support (40 hrs)", 40, 2500.00),
        ],
        "tax_rate": 0.18,
    },
    {
        "file": "INV-2188_acme_part1.pdf",
        "expect": "APPROVE -- first of two invoices against PO-1043, cumulative still inside PO value",
        "vendor": "Acme Industrial Corporation",
        "vendor_addr": "Plot 17, MIDC Industrial Area, Pune 411019",
        "gstin": "27AAACA5678D1ZP",
        "invoice_number": "INV-2188",
        "invoice_date": "2026-11-09",
        "po_ref": "PO-1043",
        "lines": [
            ("Hydraulic actuator assembly", 12, 26000.00),
            ("Freight and handling", 1, 10000.00),
        ],
        "tax_rate": 0.18,
    },
    {
        "file": "INV-2241_acme_part2.pdf",
        "expect": "HOLD_OVER_PO -- on its own it looks fine; cumulative with INV-2188 breaches PO-1043",
        "vendor": "Acme Industrial Corporation",
        "vendor_addr": "Plot 17, MIDC Industrial Area, Pune 411019",
        "gstin": "27AAACA5678D1ZP",
        "invoice_number": "INV-2241",
        "invoice_date": "2026-11-21",
        "po_ref": "PO-1043",
        "lines": [
            ("Hydraulic actuator assembly", 10, 26000.00),
            ("On-site commissioning", 1, 85000.00),
        ],
        "tax_rate": 0.18,
    },
    {
        "file": "INV-2104_bluepeak_RESENT.pdf",
        "expect": "REJECT_DUPLICATE -- same vendor and invoice number already processed",
        "vendor": "Bluepeak Software Services",
        "vendor_addr": "No. 44, Residency Road, Bengaluru 560025",
        "gstin": "29AABCB1234C1Z5",
        "invoice_number": "INV-2104",
        "invoice_date": "2026-11-04",
        "po_ref": "PO-1066",
        "lines": [
            ("Platform licence -- Nov 2026", 1, 280000.00),
            ("Implementation support (40 hrs)", 40, 2500.00),
        ],
        "tax_rate": 0.18,
    },
    {
        "file": "INV-2291_northwind_SCANNED.pdf",
        "expect": "Vision path -> HOLD_LOW_CONFIDENCE. No text layer, extracted from the image.",
        "vendor": "Northwind Logistics Pvt Ltd",
        "vendor_addr": "Warehouse 6, Mahape, Navi Mumbai 400710",
        "gstin": "27AADCN9012E1ZQ",
        "invoice_number": "INV-2291",
        "invoice_date": "2026-11-18",
        "po_ref": "PO-1051",
        "lines": [
            ("Line haul -- Pune to Bengaluru (14 trips)", 14, 11500.00),
            ("Detention charges", 1, 8000.00),
        ],
        "tax_rate": 0.18,
        "scanned": True,
    },
    {
        "file": "INV-NONE_suraj.pdf",
        "expect": "REJECT_INCOMPLETE -- no invoice number printed anywhere",
        "vendor": "Suraj Packaging & Supplies",
        "vendor_addr": "Shed 3, Peenya 2nd Stage, Bengaluru 560058",
        "gstin": "29AAFCS3456F1ZR",
        "invoice_number": None,
        "invoice_date": "2026-11-12",
        "po_ref": "PO-1072",
        "lines": [
            ("Corrugated boxes, 5-ply (500 units)", 500, 92.00),
            ("Stretch wrap rolls", 20, 340.00),
        ],
        "tax_rate": 0.18,
    },
    {
        "file": "INV-2310_vertex_BADMATH.pdf",
        "expect": "HOLD_ARITHMETIC -- printed total does not equal subtotal plus tax",
        "vendor": "Vertex Facility Management",
        "vendor_addr": "2nd Floor, Jubilee Hills, Hyderabad 500033",
        "gstin": "36AAGCV7890G1ZS",
        "invoice_number": "INV-2310",
        "invoice_date": "2026-11-24",
        "po_ref": "PO-1088",
        "lines": [
            ("Housekeeping -- November 2026", 1, 148000.00),
            ("Security deployment (4 guards)", 4, 18000.00),
        ],
        "tax_rate": 0.18,
        "total_override": 268400.00,  # wrong on purpose
    },
    {
        "file": "INV-2333_orion_VARIANT.pdf",
        "expect": "APPROVE -- vendor prints 'Orion Components Limited'; fuzzy match resolves to Orion Components Ltd",
        "vendor": "Orion Components Limited",
        "vendor_addr": "Survey 88, Hosur Road, Bengaluru 560100",
        "gstin": "29AAHCO2345H1ZT",
        "invoice_number": "INV-2333",
        "invoice_date": "2026-11-26",
        "po_ref": "PO-1095",
        "lines": [
            ("Precision bearings, grade 7", 150, 2100.00),
            ("Sealing kits", 100, 640.00),
        ],
        "tax_rate": 0.18,
    },
]


def _money(x):
    return f"{x:,.2f}"


def draw_invoice(spec, path):
    """Render one invoice to a text-layer PDF."""
    c = rl_canvas.Canvas(path, pagesize=A4)
    w, h = A4
    y = h - 25 * mm

    c.setFont("Helvetica-Bold", 16)
    c.drawString(20 * mm, y, spec["vendor"])
    y -= 6 * mm
    c.setFont("Helvetica", 9)
    c.drawString(20 * mm, y, spec["vendor_addr"])
    y -= 4.5 * mm
    c.drawString(20 * mm, y, f"GSTIN: {spec['gstin']}")

    c.setFont("Helvetica-Bold", 20)
    c.drawRightString(w - 20 * mm, h - 25 * mm, "TAX INVOICE")

    y -= 14 * mm
    c.setFont("Helvetica", 10)
    if spec["invoice_number"]:
        c.drawString(20 * mm, y, f"Invoice No: {spec['invoice_number']}")
    c.drawRightString(w - 20 * mm, y, f"Date: {spec['invoice_date']}")
    y -= 5.5 * mm
    if spec.get("po_ref"):
        c.drawString(20 * mm, y, f"Purchase Order: {spec['po_ref']}")
    y -= 5.5 * mm
    c.drawString(20 * mm, y, "Bill To: Meridian Manufacturing India Pvt Ltd, Bengaluru")

    # table
    y -= 12 * mm
    c.setFont("Helvetica-Bold", 9)
    c.drawString(20 * mm, y, "Description")
    c.drawRightString(118 * mm, y, "Qty")
    c.drawRightString(150 * mm, y, "Rate")
    c.drawRightString(w - 20 * mm, y, "Amount")
    y -= 2 * mm
    c.line(20 * mm, y, w - 20 * mm, y)
    y -= 6 * mm

    c.setFont("Helvetica", 9)
    subtotal = 0.0
    for desc, qty, rate in spec["lines"]:
        amt = qty * rate
        subtotal += amt
        c.drawString(20 * mm, y, desc[:60])
        c.drawRightString(118 * mm, y, str(qty))
        c.drawRightString(150 * mm, y, _money(rate))
        c.drawRightString(w - 20 * mm, y, _money(amt))
        y -= 6 * mm

    tax = round(subtotal * spec["tax_rate"], 2)
    total = spec.get("total_override", round(subtotal + tax, 2))

    y -= 3 * mm
    c.line(110 * mm, y, w - 20 * mm, y)
    y -= 6 * mm
    c.drawRightString(150 * mm, y, "Subtotal")
    c.drawRightString(w - 20 * mm, y, _money(subtotal))
    y -= 5.5 * mm
    c.drawRightString(150 * mm, y, f"GST @ {int(spec['tax_rate'] * 100)}%")
    c.drawRightString(w - 20 * mm, y, _money(tax))
    y -= 6 * mm
    c.setFont("Helvetica-Bold", 11)
    c.drawRightString(150 * mm, y, "Total Payable")
    c.drawRightString(w - 20 * mm, y, f"INR {_money(total)}")

    y -= 16 * mm
    c.setFont("Helvetica", 8)
    c.drawString(20 * mm, y, "Payment terms: Net 30. Bank: HDFC Bank, A/C ending 4417, IFSC HDFC0001234.")
    y -= 4 * mm
    c.drawString(20 * mm, y, "This is a computer-generated invoice.")

    c.showPage()
    c.save()


def rasterise(path):
    """Strip the text layer: render page 1 to an image and rebuild the PDF."""
    import pypdfium2 as pdfium

    pdf = pdfium.PdfDocument(path)
    page = pdf[0]
    pil = page.render(scale=2).to_pil().convert("L")
    pdf.close()

    # light degradation so it reads as a real scan
    from PIL import Image
    pil = pil.resize((int(pil.width * 0.72), int(pil.height * 0.72)), Image.LANCZOS)

    buf = io.BytesIO()
    pil.save(buf, format="JPEG", quality=60)
    buf.seek(0)

    from reportlab.lib.utils import ImageReader
    c = rl_canvas.Canvas(path, pagesize=A4)
    c.drawImage(ImageReader(buf), 0, 0, width=A4[0], height=A4[1])
    c.showPage()
    c.save()


def main():
    os.makedirs(INV_DIR, exist_ok=True)

    po_path = os.path.join(OUT, "po_master.csv")
    with open(po_path, "w", newline="") as f:
        wtr = csv.writer(f)
        wtr.writerow(["po_number", "vendor", "po_value", "currency", "status", "buyer"])
        wtr.writerows(PO_MASTER)
    print(f"wrote {po_path}  ({len(PO_MASTER)} POs)")

    for spec in INVOICES:
        p = os.path.join(INV_DIR, spec["file"])
        draw_invoice(spec, p)
        if spec.get("scanned"):
            rasterise(p)
        print(f"wrote {spec['file']:38s}  -> {spec['expect']}")


if __name__ == "__main__":
    main()
