"""The MCP endpoint: the HTTP front door and every tool."""
import asyncio
import base64
import struct

import pytest
from mcp import Client
from starlette.testclient import TestClient

import config
import generation
import mcp_server
import printing
import upscale
from conftest import http_error

MODERN = "2026-07-28"
LEGACY = "2025-06-18"
ACCEPT = {"Accept": "application/json, text/event-stream"}


def call(name, **arguments):
    """Call a tool on a fresh server, as an MCP client would."""

    async def go():
        async with Client(mcp_server.create_server()) as client:
            return await client.call_tool(name, arguments)

    return asyncio.run(go())


def tool_names():
    async def go():
        async with Client(mcp_server.create_server()) as client:
            return [tool.name for tool in (await client.list_tools()).tools]

    return asyncio.run(go())


def b64(data):
    return base64.b64encode(data).decode()


def text_of(result):
    return "\n".join(item.text for item in result.content if item.type == "text")


def png_header(width, height):
    """Just enough PNG for its size to be read."""
    return (
        b"\x89PNG\r\n\x1a\n\x00\x00\x00\x0dIHDR"
        + struct.pack(">II", width, height)
        + b"\x08\x02\x00\x00\x00"
    )


def jpeg_header(width, height, orientation=None):
    """A JPEG's headers, optionally with an EXIF orientation tag."""
    out = b"\xff\xd8"
    if orientation:
        tiff = (
            b"MM\x00\x2a\x00\x00\x00\x08"
            + b"\x00\x01"
            + struct.pack(">HHIHH", 0x0112, 3, 1, orientation, 0)
            + b"\x00\x00\x00\x00"
        )
        exif = b"Exif\x00\x00" + tiff
        out += b"\xff\xe1" + struct.pack(">H", len(exif) + 2) + exif
    frame = struct.pack(">BHHB", 8, height, width, 3) + b"\x01\x22\x00" * 3
    out += b"\xff\xc0" + struct.pack(">H", len(frame) + 2) + frame
    return out + b"\xff\xda"


# --------------------------------------------------------------------------
# HTTP
# --------------------------------------------------------------------------


@pytest.fixture
def http(flask_app):
    """The whole server -- MCP plus the web UI -- as uvicorn would run it."""
    asgi = mcp_server.create_asgi_app(flask_app, "127.0.0.1")
    with TestClient(asgi, base_url="http://127.0.0.1:8081") as client:
        yield client


def legacy_initialize(http, **headers):
    return http.post(
        mcp_server.ENDPOINT,
        json={
            "jsonrpc": "2.0",
            "id": 1,
            "method": "initialize",
            "params": {
                "protocolVersion": LEGACY,
                "capabilities": {},
                "clientInfo": {"name": "test", "version": "1"},
            },
        },
        headers={**ACCEPT, **headers},
    )


def test_a_legacy_client_can_initialize(http):
    reply = legacy_initialize(http)

    assert reply.status_code == 200
    result = reply.json()["result"]
    assert result["protocolVersion"] == LEGACY
    assert result["serverInfo"]["name"] == "localprint"
    assert config.PRINTER in result["instructions"]


def test_a_modern_client_can_list_tools(http):
    reply = http.post(
        mcp_server.ENDPOINT,
        json={
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/list",
            "params": {
                "_meta": {
                    "io.modelcontextprotocol/protocolVersion": MODERN,
                    "io.modelcontextprotocol/clientCapabilities": {},
                }
            },
        },
        headers={**ACCEPT, "MCP-Protocol-Version": MODERN, "Mcp-Method": "tools/list"},
    )

    assert reply.status_code == 200
    result = reply.json()["result"]
    assert result["resultType"] == "complete"
    assert [tool["name"] for tool in result["tools"]] == [
        "analyze_pdf", "print_pdf", "print_image",
    ]


def test_the_web_ui_is_still_served(http, recorded_jobs, pdf_bytes):
    assert "<form" in http.get("/").text
    assert http.get("/queue").json()["known"] is True

    reply = http.post(
        "/",
        data={"mode": "pdf", "copies": "1"},
        files={"pdf": ("doc.pdf", pdf_bytes, "application/pdf")},
        headers={"X-Requested-With": "LocalPrint"},
    )
    assert reply.json()["ok"] is True
    assert len(recorded_jobs) == 1


@pytest.mark.parametrize(
    "headers, status",
    [
        ({"Origin": "http://evil.example"}, 403),
        ({"Host": "evil.example:8081"}, 421),
        ({"Origin": "http://localhost:3000"}, 200),
    ],
)
def test_requests_from_elsewhere_are_refused(http, headers, status):
    assert legacy_initialize(http, **headers).status_code == status


def test_configured_host_names_are_accepted(flask_app, monkeypatch):
    monkeypatch.setattr(config, "MCP_HOSTS", ["printserver.lan"])
    asgi = mcp_server.create_asgi_app(flask_app, "127.0.0.1")
    with TestClient(asgi, base_url="http://printserver.lan:8081") as client:
        assert legacy_initialize(client).status_code == 200


def test_an_oversized_body_is_refused(flask_app, monkeypatch):
    monkeypatch.setattr(mcp_server, "MAX_BODY", 100)
    asgi = mcp_server.create_asgi_app(flask_app, "127.0.0.1")
    with TestClient(asgi, base_url="http://127.0.0.1:8081") as client:
        assert legacy_initialize(client).status_code == 413


def test_ai_tools_are_only_offered_with_a_key(monkeypatch):
    assert tool_names() == ["analyze_pdf", "print_pdf", "print_image"]

    monkeypatch.setattr(config, "OPENROUTER_API_KEY", "sk-test-key")
    assert tool_names()[3:] == ["generate_image", "modify_image", "upscale_image"]


# --------------------------------------------------------------------------
# PDFs
# --------------------------------------------------------------------------


def test_analyze_pdf_counts_the_pages(pdf7_bytes):
    result = call("analyze_pdf", pdf=b64(pdf7_bytes))
    assert result.is_error is False
    assert result.structured_content["page_count"] == 7


def test_analyze_pdf_reports_a_file_that_is_not_a_pdf(png_bytes):
    result = call("analyze_pdf", pdf=b64(png_bytes))
    assert result.is_error is True
    assert "not a PDF" in text_of(result)


def test_print_pdf_prints_the_chosen_pages_in_grayscale(recorded_jobs, pdf7_bytes):
    result = call(
        "print_pdf",
        pdf=b64(pdf7_bytes), pages="1-3, 5", color_mode="grayscale",
        copies=2, duplex=True,
    )

    assert result.is_error is False
    job = recorded_jobs[0]
    assert job["pages"] == "1-3,5"
    assert job["options"] == {"ColorModel": "Gray"}
    assert (job["copies"], job["duplex"]) == (2, True)
    assert job["filename"].endswith(".pdf")
    assert job["existed"] and job["size"] == len(pdf7_bytes)
    assert "Pages 1-3,5 of 7, grayscale, 2 copies, double-sided" in text_of(result)


def test_print_pdf_defaults_to_all_pages_in_colour(recorded_jobs, pdf_bytes):
    call("print_pdf", pdf=b64(pdf_bytes))
    job = recorded_jobs[0]
    assert job["pages"] is None
    assert job["options"] == {"ColorModel": "RGB"}
    assert (job["copies"], job["duplex"]) == (config.MIN_COPIES, False)


@pytest.mark.parametrize(
    "arguments, message",
    [
        ({"pages": "8"}, "there is no page 8"),
        ({"pages": "abc"}, "Invalid page selection"),
        ({"color_mode": "sepia"}, "color_mode"),
        ({"copies": 0}, "copies"),
        ({"copies": 1.5}, "copies"),
        ({"pdf": "not base64!"}, "not valid base64"),
    ],
)
def test_print_pdf_rejects_bad_arguments(recorded_jobs, pdf7_bytes, arguments, message):
    result = call("print_pdf", **{"pdf": b64(pdf7_bytes), **arguments})
    assert result.is_error is True
    assert message in text_of(result)
    assert recorded_jobs == []


def test_printer_failures_are_reported_to_the_model(monkeypatch, pdf_bytes):
    def explode(*_args, **_kwargs):
        raise printing.PrintError("Print failed: printer on fire")

    monkeypatch.setattr(printing, "submit", explode)
    result = call("print_pdf", pdf=b64(pdf_bytes))
    assert result.is_error is True
    assert "printer on fire" in text_of(result)


# --------------------------------------------------------------------------
# Images
# --------------------------------------------------------------------------


def test_print_image_accepts_a_data_url(recorded_jobs, png_bytes):
    result = call(
        "print_image",
        image="data:image/png;base64," + b64(png_bytes), color_mode="grayscale",
    )

    assert result.is_error is False
    job = recorded_jobs[0]
    assert job["filename"].endswith(".png")
    assert job["options"] == {"ColorModel": "Gray"}
    assert job["pages"] is None


def test_print_image_refuses_anything_else(recorded_jobs, pdf_bytes):
    result = call("print_image", image=b64(pdf_bytes))
    assert result.is_error is True
    assert recorded_jobs == []


def test_grayscale_falls_back_to_ipp_without_a_colour_option(monkeypatch):
    monkeypatch.setattr(printing, "discover_options", lambda: [])
    options = printing.color_mode_options("grayscale")
    assert options == {"print-color-mode": "monochrome"}
    assert "print-color-mode=monochrome" in printing.build_command(
        "/tmp/x.pdf", 1, False, options=options
    )


def test_displayed_size_follows_the_exif_rotation():
    assert upscale.displayed_size(jpeg_header(400, 300)) == (400, 300)
    assert upscale.displayed_size(jpeg_header(400, 300, orientation=6)) == (300, 400)
    assert upscale.displayed_size(jpeg_header(400, 300, orientation=3)) == (400, 300)


def test_generate_image_returns_the_picture(api_key, image_api):
    result = call(
        "generate_image", prompt="A cat", style="line-art", orientation="landscape"
    )

    assert result.is_error is False
    image = result.content[0]
    assert image.mime_type == "image/jpeg"
    assert base64.b64decode(image.data) == image_api["result"]
    assert "832x1248 JPEG" in text_of(result)

    sent = image_api["sent"]()
    assert sent["model"] == generation.DEFAULT_GENERATE_MODEL
    model_options = generation.GENERATE_OPTIONS[sent["model"]]["landscape"]
    assert {key: sent[key] for key in model_options} == model_options
    assert sent["prompt"].startswith(generation.STYLE_INSTRUCTIONS["line-art"])
    assert sent["prompt"].endswith("Subject: A cat")


def test_generate_image_can_use_another_model(api_key, image_api):
    other = [key for key in generation.GENERATE_OPTIONS
             if key != generation.DEFAULT_GENERATE_MODEL][0]
    call("generate_image", prompt="A cat", model=other)
    assert image_api["sent"]()["model"] == other


def test_generate_image_tells_a_comic_story(api_key, image_api):
    call("generate_image", prompt="A fox finds a key", style="comic")
    assert image_api["sent"]()["prompt"].endswith("Story: A fox finds a key")


def test_a_png_result_is_returned_as_png(api_key, image_api, png_bytes):
    image_api["result"] = png_bytes
    image_api["media_type"] = "image/png"
    image = call("generate_image", prompt="A cat").content[0]
    assert image.mime_type == "image/png"


def test_generate_image_reports_api_failures(api_key, image_api):
    image_api["error"] = http_error(429, b'{"error": {"message": "Rate limit reached."}}')
    result = call("generate_image", prompt="A cat")
    assert result.is_error is True
    assert "Rate limit reached" in text_of(result)


def test_modify_image_sends_the_image_and_keeps_its_orientation(api_key, image_api):
    # Stored landscape, displayed portrait.
    rotated = jpeg_header(4032, 3024, orientation=6)
    result = call(
        "modify_image", image=b64(rotated), prompt="Make it night", style="watercolour"
    )

    assert result.is_error is False
    sent = image_api["sent"]()
    assert sent["prompt"].endswith("Changes: Make it night")
    assert generation.STYLE_INSTRUCTIONS["watercolour"] in sent["prompt"]
    reference = sent["input_references"][0]["image_url"]["url"]
    assert reference == "data:image/jpeg;base64," + b64(rotated)
    portrait = generation.GENERATE_OPTIONS[sent["model"]]["portrait"]
    assert {key: sent[key] for key in portrait} == portrait


def test_modify_image_needs_a_prompt(api_key, image_api, png_bytes):
    result = call("modify_image", image=b64(png_bytes), prompt=" ")
    assert result.is_error is True
    assert "Describe the changes" in text_of(result)
    assert image_api["calls"] == []


def test_upscale_image_redraws_a_small_picture(api_key, image_api, png_bytes):
    result = call("upscale_image", image=b64(png_bytes))

    assert result.is_error is False
    assert base64.b64decode(result.content[0].data) == image_api["result"]
    sent = image_api["sent"]()
    assert sent["model"] == upscale.MODEL
    target = upscale.plan(8, 8)["target"]
    assert sent["size"] == f"{target['width']}x{target['height']}"


def test_upscale_image_refuses_a_sharp_picture(api_key, image_api):
    result = call("upscale_image", image=b64(png_header(2480, 3508)))
    assert result.is_error is True
    assert "already sharp enough" in text_of(result)
    assert image_api["calls"] == []
