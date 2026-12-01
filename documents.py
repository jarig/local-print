"""Reading a PDF on the server: how many pages it has, and its title.

The web form never needs this -- pdf.js counts pages in the browser -- but an
MCP client has no browser, so the server reads the document itself.
"""
import io
import logging

from pypdf import PdfReader

PDF_SIGNATURE = b"%PDF-"

# pypdf is chatty about the small defects real-world PDFs are full of.
logging.getLogger("pypdf").setLevel(logging.ERROR)


def _text(value):
    return str(value).strip() if value else ""


def pdf_info(data):
    """Describe a PDF: {page_count, title, author, encrypted}.

    Raises ValueError if the bytes are not a PDF that can be read.
    """
    # The header may follow a little junk, but not a whole other file.
    if PDF_SIGNATURE not in data[:1024]:
        raise ValueError("The file is not a PDF.")

    try:
        reader = PdfReader(io.BytesIO(data))
        encrypted = reader.is_encrypted
        if encrypted:
            # Most "encrypted" PDFs only restrict editing and open with an
            # empty password, which is all printing needs too.
            reader.decrypt("")
        page_count = len(reader.pages)
        metadata = reader.metadata or {}
        title = _text(metadata.get("/Title"))
        author = _text(metadata.get("/Author"))
    # A damaged or password-protected document can fail in many ways inside
    # pypdf; to the caller they all mean the same thing.
    except Exception as error:  # noqa: BLE001
        raise ValueError(f"Could not read the PDF: {error}") from None

    if page_count < 1:
        raise ValueError("The PDF has no pages.")

    return {
        "page_count": page_count,
        "title": title,
        "author": author,
        "encrypted": encrypted,
    }
