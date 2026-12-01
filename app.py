#!/usr/bin/env python3
"""LocalPrint - a mobile-friendly LAN web UI for printing PDFs and images."""
import os
import re
import socket
import tempfile

from flask import (
    Flask,
    Response,
    jsonify,
    redirect,
    render_template,
    request,
    url_for,
)

import config
import openrouter_images
import printing
import upscale

app = Flask(__name__)
app.config["MAX_CONTENT_LENGTH"] = config.MAX_UPLOAD_SIZE

PAGE_RANGE_PATTERN = re.compile(r"\d+(?:-\d+)?(?:,\d+(?:-\d+)?)*")
DIGITS_SPLIT_BY_SPACE = re.compile(r"\d\s+\d")


def get_lan_ip():
    """Find this machine's IPv4 address inside the LAN subnet."""
    addresses = set()
    try:
        hostname = socket.gethostname()
        for info in socket.getaddrinfo(
            hostname, None, family=socket.AF_INET, type=socket.SOCK_STREAM
        ):
            addresses.add(info[4][0])
    except socket.gaierror:
        pass

    # Helps when hostname resolution does not expose the LAN interface.
    try:
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        sock.connect((config.LAN_PREFIX + "1", 9))
        addresses.add(sock.getsockname()[0])
        sock.close()
    except OSError:
        pass

    for address in sorted(addresses):
        if address.startswith(config.LAN_PREFIX):
            return address

    raise RuntimeError(
        f"No {config.LAN_PREFIX}x LAN interface found. Refusing to start."
    )


def validate_page_range(value):
    """Accept expressions such as 1, 1-5, 1,3,7 or 1-3,5,8-10."""
    if not value:
        return None

    value = value.strip()
    if not value:
        return None

    # Whitespace around separators is fine, but "1 3" must not silently
    # collapse into page 13.
    if DIGITS_SPLIT_BY_SPACE.search(value):
        raise ValueError(
            "Separate page numbers with commas, e.g. 1,3 or 1-3."
        )

    value = re.sub(r"\s+", "", value)
    if not PAGE_RANGE_PATTERN.fullmatch(value):
        raise ValueError(
            "Invalid page selection. Use e.g. 1, 1-3, or 1,3,5-7."
        )

    for part in value.split(","):
        if "-" in part:
            start, end = map(int, part.split("-", 1))
            if start < 1 or end < 1 or start > end:
                raise ValueError(f"Invalid page range: {part}")
        elif int(part) < 1:
            raise ValueError("Page numbers must start at 1.")

    return value


def wants_json():
    """True when the request came from the fetch/XHR enhanced form."""
    return request.headers.get("X-Requested-With") == "LocalPrint"


def respond(message, status=200, ok=False):
    """Render the form, or reply with JSON for the enhanced client."""
    if wants_json():
        return jsonify(ok=ok, message=message), status
    return render_template(
        "index.html",
        message=message,
        ok=ok,
        printer=config.PRINTER,
        max_upload_mb=config.MAX_UPLOAD_MB,
        min_copies=config.MIN_COPIES,
        max_copies=config.MAX_COPIES,
        printer_options=printing.discover_options(),
        queue=printing.queue_status(),
        ai_enabled=openrouter_images.enabled(),
        max_prompt_length=MAX_PROMPT_LENGTH,
        style_presets=STYLE_PRESETS,
        story_styles=STORY_STYLES,
        generate_models=GENERATE_MODELS,
        default_generate_model=DEFAULT_GENERATE_MODEL,
    ), status


def select_printer_options():
    """Read the print options from the form, allowing only real choices.

    The browser submits a keyword's *value*, never a whole `lp` option, and
    each value has to be one the printer told us about. Nothing the client
    sends is ever passed through to the command line unchecked.
    """
    chosen = {}

    for option in printing.discover_options():
        value = (request.form.get("opt_" + option["keyword"]) or "").strip()
        if not value:
            continue

        if value not in {choice["value"] for choice in option["choices"]}:
            raise ValueError(
                f"{option['label']}: {value} is not supported by this printer."
            )
        chosen[option["keyword"]] = value

    return chosen


def parse_copies():
    raw = request.form.get("copies", str(config.MIN_COPIES))
    try:
        copies = int(raw)
    except (TypeError, ValueError):
        raise ValueError(
            f"Copies must be a whole number between "
            f"{config.MIN_COPIES} and {config.MAX_COPIES}."
        )
    if copies < config.MIN_COPIES or copies > config.MAX_COPIES:
        raise ValueError(
            f"Copies must be between {config.MIN_COPIES} "
            f"and {config.MAX_COPIES}."
        )
    return copies


def select_upload(mode):
    """Return (upload, suffix, pages) for the requested mode."""
    pdf_upload = request.files.get("pdf")
    image_upload = request.files.get("image")
    has_pdf = bool(pdf_upload and pdf_upload.filename)
    has_image = bool(image_upload and image_upload.filename)

    if has_pdf and has_image:
        raise ValueError("Choose either a PDF or an image, not both.")

    if mode == "pdf":
        if not has_pdf:
            raise ValueError("Please select a PDF file.")
        _, suffix = os.path.splitext(pdf_upload.filename.lower())
        if suffix not in config.PDF_EXTENSIONS:
            raise ValueError("The selected file must be a PDF.")
        pages = validate_page_range(request.form.get("pages", ""))
        return pdf_upload, suffix, pages

    if not has_image:
        raise ValueError("Please select an image.")
    _, suffix = os.path.splitext(image_upload.filename.lower())
    if suffix not in config.IMAGE_EXTENSIONS:
        raise ValueError("Image must be a JPEG or PNG.")
    return image_upload, suffix, None


@app.route("/", methods=["GET", "POST"])
def index():
    if request.method == "GET":
        # Success messages arrive via the post/redirect/get query string.
        return respond(request.args.get("message"), ok=True)

    mode = request.form.get("mode")
    if mode not in {"pdf", "image"}:
        return respond("Invalid print mode.", 400)

    temp_filename = None
    try:
        copies = parse_copies()
        duplex = "duplex" in request.form
        printer_options = select_printer_options()
        upload, suffix, pages = select_upload(mode)

        with tempfile.NamedTemporaryFile(
            suffix=suffix, delete=False
        ) as tmp:
            temp_filename = tmp.name
        upload.save(temp_filename)

        message = printing.submit(
            temp_filename, copies, duplex, pages, printer_options
        )
    except ValueError as error:
        return respond(str(error), 400)
    except printing.PrintError as error:
        return respond(str(error), 500)
    except Exception as error:  # noqa: BLE001 - surfaced to the user
        return respond(f"Error: {error}", 500)
    finally:
        if temp_filename and os.path.exists(temp_filename):
            os.unlink(temp_filename)

    if wants_json():
        return jsonify(ok=True, message=message)

    # Post/redirect/get so a refresh never reprints the job.
    return redirect(url_for("index", message=message))


@app.route("/queue")
def queue():
    """The queue's current state, for the status line to poll."""
    return jsonify(printing.queue_status())


@app.route("/queue/clear", methods=["POST"])
def clear_queue():
    """Discard everything waiting and restart a stopped queue."""
    try:
        message = printing.clear_queue()
    except printing.PrintError as error:
        return respond(str(error), 500)

    if wants_json():
        return jsonify(
            ok=True, message=message, queue=printing.queue_status()
        )

    return redirect(url_for("index", message=message))


# Generous, but stops an absurd size from reaching the arithmetic.
MAX_IMAGE_EDGE = 100_000


def parse_dimension(name, required=True):
    raw = request.values.get(name, "")
    if not raw and not required:
        return None
    try:
        value = int(raw)
    except ValueError:
        raise ValueError(f"{name} must be a whole number of pixels.")
    if not 1 <= value <= MAX_IMAGE_EDGE:
        raise ValueError(f"{name} must be between 1 and {MAX_IMAGE_EDGE}.")
    return value


@app.route("/upscale/plan")
def upscale_plan():
    """Whether an image of this size is too small for A4, and the fix."""
    if not openrouter_images.enabled():
        return jsonify(ok=False, message="Upscaling is not configured."), 404
    try:
        width = parse_dimension("width")
        height = parse_dimension("height")
    except ValueError as error:
        return jsonify(ok=False, message=str(error)), 400
    return jsonify(ok=True, **upscale.plan(width, height))


def read_uploaded_image(image):
    """(bytes, extension, (width, height) as displayed) of an image upload.

    Raises ValueError for anything that is not a readable JPEG or PNG.
    """
    _, suffix = os.path.splitext(image.filename.lower())
    if suffix not in config.IMAGE_EXTENSIONS:
        raise ValueError("Image must be a JPEG or PNG.")

    data = image.read()
    width, height = upscale.image_size(data)

    # The browser reports the size as displayed. A photo with an EXIF
    # rotation stores its edges the other way round, and only the displayed
    # orientation tells the model which way up to draw it.
    shown = (
        parse_dimension("width", required=False),
        parse_dimension("height", required=False),
    )
    if all(shown) and sorted(shown) == sorted((width, height)):
        width, height = shown
    return data, suffix, (width, height)


@app.route("/upscale", methods=["POST"])
def upscale_image():
    """Upscale an image and send it back for the browser to print."""
    if not openrouter_images.enabled():
        return jsonify(ok=False, message="Upscaling is not configured."), 404

    image = request.files.get("image")
    if not image or not image.filename:
        return jsonify(ok=False, message="Please select an image."), 400

    try:
        data, suffix, (width, height) = read_uploaded_image(image)
    except ValueError as error:
        return jsonify(ok=False, message=str(error)), 400

    target = upscale.plan(width, height)["target"]
    if not target:
        return jsonify(
            ok=False,
            message="This image is already sharp enough for A4.",
        ), 400

    size = (target["width"], target["height"])
    try:
        result, media_type = upscale.upscale(data, suffix, size)
    except openrouter_images.ImageAPIError as error:
        return jsonify(ok=False, message=str(error)), 502

    return image_response(result, media_type, "X-Upscaled")


def image_response(data, media_type, header_prefix):
    """Send an image back, with its real size for the browser to report."""
    try:
        width, height = upscale.image_size(data)
    except ValueError:
        return jsonify(
            ok=False, message="The image model returned an unreadable image."
        ), 502

    return Response(
        data,
        mimetype=media_type,
        headers={
            f"{header_prefix}-Width": str(width),
            f"{header_prefix}-Height": str(height),
            "Cache-Control": "no-store",
        },
    )


# Models offered for generating, grouped as the drop-down shows them:
# (group, ((key, label, hint, options by orientation), ...)). Each model
# takes its own size settings, so those live alongside it. All run at low
# quality, which looks barely different on paper and costs far less.
GENERATE_MODELS = (
    (
        "Permissive",
        (
            (
                "x-ai/grok-imagine-image-2.0",
                "Grok Imagine 2.0",
                "fewer limits",
                # 1K is its smallest size. A4 is 1:\u221a2, which it cannot
                # draw; 2:3 and 3:4 are equally close, filling 94% of the
                # page either way.
                {
                    "portrait": {
                        "resolution": "1K", "aspect_ratio": "2:3", "quality": "low",
                    },
                    "landscape": {
                        "resolution": "1K", "aspect_ratio": "3:2", "quality": "low",
                    },
                },
            ),
        ),
    ),
    (
        "Other",
        (
            (
                "openai/gpt-image-2.6-sunburst",
                "GPT Image 2.6 Sunburst",
                "detailed",
                # Exact A4 proportions, the smallest size that previews well.
                {
                    "portrait": {
                        "size": "1024x1440", "quality": "low", "output_format": "jpeg",
                    },
                    "landscape": {
                        "size": "1440x1024", "quality": "low", "output_format": "jpeg",
                    },
                },
            ),
        ),
    ),
)
GENERATE_OPTIONS = {
    key: options
    for _group, models in GENERATE_MODELS
    for key, _label, _hint, options in models
}
DEFAULT_GENERATE_MODEL = "x-ai/grok-imagine-image-2.0"

# The model accepts far more, but a description longer than this is almost
# certainly a paste gone wrong.
MAX_PROMPT_LENGTH = 4000

# Style presets for generated images: (key, label, instructions). The
# browser only ever sends a key, so the instructions sent to the model are
# always one of these.
STYLE_PRESETS = (
    ("none", "No style", ""),
    (
        "line-art",
        "Line art (for colouring)",
        "Black-and-white line art for a printable colouring page. Clean, "
        "bold, smooth black outlines of even weight on a pure white "
        "background. Every shape is a closed outline with clear, open space "
        "inside it for colouring by hand. Strictly no colour, no grey, no "
        "shading, no hatching, no gradients, no filled black areas and no "
        "texture. Keep the detail simple enough to colour with pencils or "
        "crayons. No text, no border and no frame.",
    ),
    (
        "comic",
        "Comic (line art)",
        "A comic page in black-and-white line art, made to be printed and "
        "coloured in by hand. Divide the page into between 3 and 6 panels, "
        "whichever number suits the story best, arranged in a tidy grid with "
        "bold black panel borders and white gutters, read left to right, top "
        "to bottom. Tell the story below from beginning to end across the "
        "panels, with the same characters drawn consistently in every panel. "
        "Give the characters short dialogue in speech bubbles, and add brief "
        "caption boxes where they help. Keep every line of text short, "
        "correctly spelled and clearly hand-lettered, in the same language "
        "as the story. Clean black outlines of even weight on a pure white "
        "background; strictly no colour, no grey, no shading, no hatching "
        "and no filled black areas, with open space inside shapes for "
        "colouring.",
    ),
    (
        "photo",
        "Photo",
        "A realistic, natural-looking photograph with true-to-life colours, "
        "natural lighting and sharp focus on the subject.",
    ),
    (
        "watercolour",
        "Watercolour",
        "A watercolour painting on textured paper, with soft washes, gentle "
        "colour bleeds and visible brush strokes.",
    ),
    (
        "cartoon",
        "Cartoon",
        "A bright, friendly cartoon illustration with clean outlines, flat "
        "cheerful colours and simple shapes.",
    ),
)
STYLE_INSTRUCTIONS = {key: text for key, _label, text in STYLE_PRESETS}

# For a comic the description is the plot rather than a scene.
STORY_STYLES = {"comic"}


def compose_prompt(description, style, modify=False):
    """The description as typed, framed by the chosen style's instructions.

    With `modify`, the description says what to change in the attached
    image rather than what to draw from nothing.
    """
    instructions = STYLE_INSTRUCTIONS[style]
    story = style in STORY_STYLES

    if not modify:
        if not instructions:
            return description
        heading = "Story" if story else "Subject"
        return f"{instructions}\n\n{heading}: {description}"

    if story:
        lead = "Base the characters and setting on the attached image."
        heading = "Story"
    else:
        lead = (
            "Edit the attached image"
            + (", redrawing it in the style described above" if instructions else "")
            + ". Keep everything the changes below do not mention as it is."
        )
        heading = "Changes"
    parts = [instructions] if instructions else []
    parts.append(f"{lead}\n\n{heading}: {description}")
    return "\n\n".join(parts)


@app.route("/generate", methods=["POST"])
def generate_image():
    """Draw an image from a description, for the browser to preview.

    With an `image` upload, that image is modified as described instead,
    keeping its orientation.
    """
    if not openrouter_images.enabled():
        return jsonify(ok=False, message="Image generation is not configured."), 404

    source = request.files.get("image")
    modify = bool(source and source.filename)

    prompt = (request.form.get("prompt") or "").strip()
    if not prompt:
        message = (
            "Describe the changes to make." if modify
            else "Describe the image to generate."
        )
        return jsonify(ok=False, message=message), 400
    if len(prompt) > MAX_PROMPT_LENGTH:
        return jsonify(
            ok=False,
            message=f"The description is too long. Keep it under "
            f"{MAX_PROMPT_LENGTH} characters.",
        ), 400

    if modify:
        try:
            data, suffix, (width, height) = read_uploaded_image(source)
        except ValueError as error:
            return jsonify(ok=False, message=str(error)), 400
        orientation = "landscape" if width > height else "portrait"
    else:
        orientation = request.form.get("orientation") or "portrait"
    if orientation not in ("portrait", "landscape"):
        return jsonify(ok=False, message="Invalid orientation."), 400

    style = request.form.get("style") or "none"
    if style not in STYLE_INSTRUCTIONS:
        return jsonify(ok=False, message="Unknown style."), 400

    model = request.form.get("model") or DEFAULT_GENERATE_MODEL
    if model not in GENERATE_OPTIONS:
        return jsonify(ok=False, message="Unknown model."), 400

    full_prompt = compose_prompt(prompt, style, modify=modify)
    options = GENERATE_OPTIONS[model][orientation]
    try:
        if modify:
            result, media_type = openrouter_images.edit(
                data, suffix, full_prompt, model, options, "Modifying the image"
            )
        else:
            result, media_type = openrouter_images.generate(
                full_prompt, model, options
            )
    except openrouter_images.ImageAPIError as error:
        return jsonify(ok=False, message=str(error)), 502

    return image_response(result, media_type, "X-Generated")


@app.route("/balance")
def ai_balance():
    """What is left to spend on AI images, for the panel to show."""
    if not openrouter_images.enabled():
        return jsonify(ok=False, message="AI images are not configured."), 404

    left = openrouter_images.balance()
    if left is None:
        # Not an error worth surfacing: the panel simply shows no balance.
        return jsonify(ok=False, message="Balance unavailable.")
    return jsonify(ok=True, remaining=round(left, 2))


@app.errorhandler(413)
def too_large(_error):
    return respond(
        f"File is too large. Maximum size is {config.MAX_UPLOAD_MB} MB.",
        413,
    )


def main():
    if config.FAKE_PRINTER:
        host = "127.0.0.1"
        print(f"LocalPrint (fake printer): http://{host}:{config.PORT}")
    else:
        host = get_lan_ip()
        print(f"LocalPrint server: http://{host}:{config.PORT}")

    app.run(host=host, port=config.PORT, debug=config.DEBUG)


if __name__ == "__main__":
    main()
