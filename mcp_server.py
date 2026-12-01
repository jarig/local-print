"""MCP endpoint: lets AI assistants on the LAN analyse, print and draw.

Built on the official MCP Python SDK. The SDK's Streamable HTTP transport
is an ASGI app, so it becomes the server's front door: it answers `/mcp`
itself and hands every other path to the Flask app, which keeps serving the
web UI exactly as before. uvicorn runs the combination on the one port.

The endpoint is stateless and answers with plain JSON; the SDK serves both
current clients and older ones that open with `initialize`.

Files travel inside the JSON as base64, since that is the only way a tool
argument can carry one, and images come back as MCP image content.
"""
import base64
import binascii
import functools
import os
import socket
import tempfile
from typing import Annotated, Literal, Optional

from a2wsgi import WSGIMiddleware
from mcp.server.mcpserver import Image, MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.server.transport_security import TransportSecuritySettings
from mcp_types import ToolAnnotations
from pydantic import BaseModel, Field
from starlette.routing import Mount

import config
import documents
import generation
import openrouter_images
import printing
import upscale

ENDPOINT = "/mcp"

SERVER_NAME = "localprint"
SERVER_TITLE = "LocalPrint"
SERVER_VERSION = "1.0.0"

# A file arrives base64-encoded inside JSON: a third bigger than the upload
# limit, plus room for the rest of the message.
MAX_BODY = config.MAX_UPLOAD_SIZE * 4 // 3 + 1024 * 1024

LOOPBACK_HOSTS = ("127.0.0.1", "localhost", "[::1]")


# --------------------------------------------------------------------------
# Argument types
# --------------------------------------------------------------------------

FileData = Annotated[
    str,
    Field(
        description="The file's contents, base64-encoded. A data: URL is "
        "also accepted."
    ),
]
ColorMode = Annotated[
    Literal["color", "grayscale"],
    Field(description="Print in colour, or in grayscale (black & white)."),
]
Copies = Annotated[
    int,
    Field(
        ge=config.MIN_COPIES,
        le=config.MAX_COPIES,
        description="How many copies to print.",
    ),
]
Prompt = Annotated[str, Field(max_length=generation.MAX_PROMPT_LENGTH)]
Style = Annotated[
    Literal[tuple(generation.STYLE_INSTRUCTIONS)],
    Field(
        description="A style preset: "
        + "; ".join(f"{key} ({label})" for key, label, _ in generation.STYLE_PRESETS)
        + ". With comic, the prompt is the story to tell across 3-6 panels."
    ),
]
Orientation = Literal[generation.ORIENTATIONS]
Model = Annotated[
    Literal[tuple(generation.GENERATE_OPTIONS)],
    Field(
        description="The image model: "
        + "; ".join(
            f"{key} ({label}, {hint})"
            for _group, models in generation.GENERATE_MODELS
            for key, label, hint, _options in models
        )
        + "."
    ),
]


class PdfInfo(BaseModel):
    page_count: int
    title: str
    author: str
    encrypted: bool


def _decode_file(raw, name):
    """The bytes of a base64 (or data: URL) argument, within the upload limit."""
    raw = raw.strip()
    if raw.startswith("data:"):
        _, separator, raw = raw.partition(",")
        if not separator:
            raise ValueError(f"'{name}' is a data: URL with no data.")

    # Tolerate line breaks, the URL-safe alphabet and missing padding.
    raw = "".join(raw.split()).replace("-", "+").replace("_", "/")
    raw += "=" * (-len(raw) % 4)
    try:
        data = base64.b64decode(raw, validate=True)
    except (binascii.Error, ValueError):
        raise ValueError(f"'{name}' is not valid base64.") from None

    if not data:
        raise ValueError(f"'{name}' is empty.")
    if len(data) > config.MAX_UPLOAD_SIZE:
        raise ValueError(
            f"The file is too large. Maximum size is {config.MAX_UPLOAD_MB} MB."
        )
    return data


def _reported(tool):
    """Turn the failures a caller can act on into tool errors for the model.

    Anything else is a bug, and the SDK reports it without its details.
    """

    @functools.wraps(tool)
    def wrapper(*args, **kwargs):
        try:
            return tool(*args, **kwargs)
        except (ValueError, printing.PrintError, openrouter_images.ImageAPIError) as error:
            raise ToolError(str(error)) from error

    return wrapper


# --------------------------------------------------------------------------
# Tools
# --------------------------------------------------------------------------


def _print(data, suffix, copies, duplex, pages, options):
    """Queue bytes on the printer, keeping them on disk only while lp runs."""
    temp_filename = None
    try:
        with tempfile.NamedTemporaryFile(suffix=suffix, delete=False) as tmp:
            temp_filename = tmp.name
            tmp.write(data)
        return printing.submit(temp_filename, copies, duplex, pages, options)
    finally:
        if temp_filename and os.path.exists(temp_filename):
            os.unlink(temp_filename)


def _plural(count, word, plural=None):
    return f"{count} " + (word if count == 1 else plural or word + "s")


@_reported
def analyze_pdf(pdf: FileData) -> PdfInfo:
    """Read a PDF and report how many pages it has, with its title and
    author when set. Use it to choose pages before print_pdf."""
    return PdfInfo(**documents.pdf_info(_decode_file(pdf, "pdf")))


@_reported
def print_pdf(
    pdf: FileData,
    pages: Annotated[
        Optional[str],
        Field(
            description="Pages to print, e.g. '1', '1-3' or '1,3,5-7'. "
            "Omit to print every page."
        ),
    ] = None,
    color_mode: ColorMode = "color",
    copies: Copies = config.MIN_COPIES,
    duplex: Annotated[bool, Field(description="Print double-sided.")] = False,
) -> str:
    """Print a PDF, optionally only some of its pages, in colour or
    grayscale."""
    data = _decode_file(pdf, "pdf")
    page_count = documents.pdf_info(data)["page_count"]

    pages = printing.validate_page_range(pages)
    if pages and printing.last_page(pages) > page_count:
        raise ValueError(
            f"The PDF has {_plural(page_count, 'page')}; "
            f"there is no page {printing.last_page(pages)}."
        )

    message = _print(
        data, ".pdf", copies, duplex, pages, printing.color_mode_options(color_mode)
    )
    summary = (
        f"Pages {pages} of {page_count}" if pages
        else f"All {_plural(page_count, 'page')}"
    )
    summary += f", {color_mode}, {_plural(copies, 'copy', 'copies')}"
    if duplex:
        summary += ", double-sided"
    return f"{message}\n{summary}."


@_reported
def print_image(
    image: FileData,
    color_mode: ColorMode = "color",
    copies: Copies = config.MIN_COPIES,
) -> str:
    """Print a JPEG or PNG image, in colour or grayscale."""
    data = _decode_file(image, "image")
    suffix = upscale.image_suffix(data)
    # Reading the header proves it is an image and not a renamed anything.
    upscale.image_size(data)

    message = _print(
        data, suffix, copies, False, None, printing.color_mode_options(color_mode)
    )
    return f"{message}\nImage, {color_mode}, {_plural(copies, 'copy', 'copies')}."


PRINT_HINT = "Print it with print_image, passing this image's base64 data."


def _image_result(data, media_type, summary):
    """The image as MCP image content, with a line describing it."""
    width, height = upscale.image_size(data)
    return [
        Image(data=data, format=media_type.split("/", 1)[1]),
        f"{summary} The result is a {width}x{height} "
        f"{media_type.split('/', 1)[1].upper()}. {PRINT_HINT}",
    ]


@_reported
def generate_image(
    prompt: Annotated[Prompt, Field(description="What the picture should show.")],
    style: Style = "none",
    orientation: Orientation = "portrait",
    model: Model = generation.DEFAULT_GENERATE_MODEL,
) -> list:
    """Draw a new page-shaped image from a text description in a chosen
    style, and return it."""
    data, media_type = generation.generate(prompt, style, orientation, model)
    return _image_result(data, media_type, "Generated the image.")


@_reported
def modify_image(
    image: FileData,
    prompt: Annotated[Prompt, Field(description="What to change in the image.")],
    style: Style = "none",
    model: Model = generation.DEFAULT_GENERATE_MODEL,
) -> list:
    """Redraw a JPEG or PNG image as described (e.g. 'make it night time'),
    optionally in a style, keeping its orientation, and return it."""
    data = _decode_file(image, "image")
    suffix = upscale.image_suffix(data)
    size = upscale.displayed_size(data)

    result, media_type = generation.modify(data, suffix, size, prompt, style, model)
    return _image_result(result, media_type, "Modified the image.")


@_reported
def upscale_image(image: FileData) -> list:
    """Redraw a low-resolution JPEG or PNG at print resolution for A4, so it
    prints sharply, and return it. Images already sharp enough for A4 are
    refused."""
    data = _decode_file(image, "image")
    suffix = upscale.image_suffix(data)
    width, height = upscale.displayed_size(data)

    plan = upscale.plan(width, height)
    target = plan["target"]
    if not target:
        if not plan["low_res"]:
            raise ValueError(
                f"This {width}x{height} image is already sharp enough for A4 "
                f"({plan['dpi']} dpi); upscaling would not improve the print."
            )
        raise ValueError(
            f"This {width}x{height} image cannot be upscaled: it is too long "
            "and narrow for the image model."
        )

    size = (target["width"], target["height"])
    result, media_type = upscale.upscale(data, suffix, size)
    return _image_result(
        result,
        media_type,
        f"Upscaled from {width}x{height} ({plan['dpi']} dpi on A4), aiming "
        f"for {size[0]}x{size[1]} ({target['dpi']} dpi).",
    )


PRINTS = ToolAnnotations(
    read_only_hint=False,
    destructive_hint=False,
    idempotent_hint=False,
    open_world_hint=False,
)
READS = ToolAnnotations(read_only_hint=True, open_world_hint=False)
DRAWS = ToolAnnotations(read_only_hint=True, open_world_hint=True)

# (function, title, annotations, needs the image API)
TOOLS = (
    (analyze_pdf, "Analyse PDF", READS, False),
    (print_pdf, "Print PDF", PRINTS, False),
    (print_image, "Print image", PRINTS, False),
    (generate_image, "Generate image", DRAWS, True),
    (modify_image, "Modify image", DRAWS, True),
    (upscale_image, "Upscale image", DRAWS, True),
)


def instructions():
    text = (
        f"LocalPrint prints PDFs and images on the '{config.PRINTER}' printer "
        "on the local network. Pass files as base64. Call analyze_pdf to "
        "learn a PDF's page count before choosing pages for print_pdf. Both "
        "print tools accept color_mode 'color' or 'grayscale'."
    )
    if openrouter_images.enabled():
        text += (
            " generate_image, modify_image and upscale_image return an image "
            "that print_image can print. For a colouring page use style "
            "line-art; for a story to colour in, comic."
        )
    return text


def create_server():
    """An MCP server offering the tools this configuration supports.

    The image tools are only offered with an OpenRouter key.
    """
    server = MCPServer(
        name=SERVER_NAME,
        title=SERVER_TITLE,
        version=SERVER_VERSION,
        instructions=instructions(),
    )
    for tool, title, annotations, needs_image_api in TOOLS:
        if needs_image_api and not openrouter_images.enabled():
            continue
        server.add_tool(
            tool,
            title=title,
            annotations=annotations,
            # Only analyze_pdf has a result worth a schema.
            structured_output=tool is analyze_pdf,
        )
    return server


# --------------------------------------------------------------------------
# HTTP
# --------------------------------------------------------------------------


def host_names(bind_host):
    """Every name a client may reach this server by."""
    hostname = socket.gethostname()
    names = [bind_host, *LOOPBACK_HOSTS, hostname, f"{hostname}.local"]
    fqdn = socket.getfqdn()
    if fqdn and fqdn != hostname:
        names.append(fqdn)
    names += config.MCP_HOSTS
    return list(dict.fromkeys(names))


def transport_security(bind_host):
    """Only answer requests addressed to this server by one of its names.

    A DNS-rebinding page reaches the server under the attacker's own host
    name, and a browser page elsewhere carries its own Origin; the SDK
    refuses both.
    """
    names = host_names(bind_host)
    return TransportSecuritySettings(
        enable_dns_rebinding_protection=True,
        allowed_hosts=[f"{name}:*" for name in names],
        allowed_origins=[f"http://{name}:*" for name in names],
    )


def create_asgi_app(flask_app, bind_host):
    """The whole server: MCP at ENDPOINT, the Flask web UI everywhere else."""
    asgi = create_server().streamable_http_app(
        streamable_http_path=ENDPOINT,
        stateless_http=True,
        json_response=True,
        max_request_body_size=MAX_BODY,
        transport_security=transport_security(bind_host),
        host=bind_host,
    )
    asgi.router.routes.append(Mount("/", app=WSGIMiddleware(flask_app)))
    return asgi
