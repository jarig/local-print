"""Drawing a new image from a description, and redrawing one to a prompt.

Shared by the web form and the MCP server, so both offer the same models
and styles, and check a request the same way before anything is sent to
OpenRouter.
"""
import openrouter_images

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


ORIENTATIONS = ("portrait", "landscape")


def clean_prompt(prompt, modify=False):
    """The description trimmed, or ValueError if it is empty or far too long."""
    prompt = (prompt or "").strip()
    if not prompt:
        raise ValueError(
            "Describe the changes to make." if modify
            else "Describe the image to generate."
        )
    if len(prompt) > MAX_PROMPT_LENGTH:
        raise ValueError(
            f"The description is too long. Keep it under "
            f"{MAX_PROMPT_LENGTH} characters."
        )
    return prompt


def _options(style, model, orientation):
    if orientation not in ORIENTATIONS:
        raise ValueError("Invalid orientation.")
    if style not in STYLE_INSTRUCTIONS:
        raise ValueError("Unknown style.")
    if model not in GENERATE_OPTIONS:
        raise ValueError("Unknown model.")
    return GENERATE_OPTIONS[model][orientation]


def generate(prompt, style="none", orientation="portrait", model=None):
    """Draw an image from a description. Returns (image bytes, media type).

    Raises ValueError for a bad request, before anything is sent.
    """
    prompt = clean_prompt(prompt)
    model = model or DEFAULT_GENERATE_MODEL
    options = _options(style, model, orientation)
    return openrouter_images.generate(compose_prompt(prompt, style), model, options)


def modify(data, suffix, size, prompt, style="none", model=None):
    """Redraw an image as described. Returns (image bytes, media type).

    `size` is the image's (width, height) as displayed, which decides
    whether the result is drawn portrait or landscape.
    """
    prompt = clean_prompt(prompt, modify=True)
    model = model or DEFAULT_GENERATE_MODEL
    orientation = "landscape" if size[0] > size[1] else "portrait"
    options = _options(style, model, orientation)
    return openrouter_images.edit(
        data,
        suffix,
        compose_prompt(prompt, style, modify=True),
        model,
        options,
        "Modifying the image",
    )
