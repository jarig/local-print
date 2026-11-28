"""OpenRouter's image API: generating an image, and redrawing one.

Every image model is reached through OpenRouter's single `/api/v1/images`
endpoint, so switching model is a matter of naming a different one. Uses
only the standard library, so the AI features add no dependencies to the
server.
"""
import base64
import json
import socket
import urllib.error
import urllib.request

import config

IMAGES_URL = "https://openrouter.ai/api/v1/images"

# Large images routinely take a minute or more.
TIMEOUT_SECONDS = 300

CONTENT_TYPES = {".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg"}

# What the printing pipeline can take, and the extension each is saved as.
PRINTABLE_TYPES = {"image/jpeg": ".jpg", "image/png": ".png"}


class ImageAPIError(Exception):
    """Raised when the image API did not produce a printable image."""


def enabled():
    return bool(config.OPENROUTER_API_KEY)


def _api_error(error):
    """The API's own explanation of a failed request, if it gave one."""
    try:
        detail = json.loads(error.read().decode("utf-8"))["error"]["message"]
    except (ValueError, KeyError, TypeError, OSError):
        detail = ""
    return detail or f"HTTP {error.code}"


def _send(payload, action, api_key=None):
    """POST to the image API. Returns (image bytes, media type)."""
    api_key = api_key or config.OPENROUTER_API_KEY
    if not api_key:
        raise ImageAPIError(f"{action} is not configured.")

    request = urllib.request.Request(
        IMAGES_URL,
        data=json.dumps(dict(payload, n=1)).encode("utf-8"),
        method="POST",
        headers={
            "Authorization": f"Bearer {api_key}",
            "Content-Type": "application/json",
        },
    )

    try:
        with urllib.request.urlopen(request, timeout=TIMEOUT_SECONDS) as reply:
            result = json.loads(reply.read().decode("utf-8"))
    except urllib.error.HTTPError as error:
        raise ImageAPIError(f"{action} failed: {_api_error(error)}")
    except urllib.error.URLError as error:
        raise ImageAPIError(f"Could not reach OpenRouter: {error.reason}")
    except (TimeoutError, socket.timeout):
        raise ImageAPIError(f"{action} timed out. Try again later.")
    except ValueError:
        raise ImageAPIError("OpenRouter sent a response that could not be read.")

    try:
        image = result["data"][0]
        data = base64.b64decode(image["b64_json"])
    except (KeyError, IndexError, TypeError, ValueError):
        raise ImageAPIError("The image model did not return an image.")

    media_type = image.get("media_type") or "image/jpeg"
    if media_type not in PRINTABLE_TYPES:
        raise ImageAPIError(
            f"The image model returned {media_type}, which cannot be printed."
        )
    return data, media_type


def generate(prompt, model, options, api_key=None):
    """Draw a new image from a text description.

    `options` carries the model's own size and quality settings, since
    models differ in which ones they accept.
    """
    payload = dict(options, model=model, prompt=prompt)
    return _send(payload, "Image generation", api_key)


def edit(data, suffix, prompt, model, options, action, api_key=None):
    """Redraw an existing image following `prompt`."""
    content_type = CONTENT_TYPES.get(suffix)
    if not content_type:
        raise ImageAPIError("Only JPEG and PNG images can be used.")

    source = f"data:{content_type};base64,{base64.b64encode(data).decode()}"
    payload = dict(
        options,
        model=model,
        prompt=prompt,
        input_references=[{"type": "image_url", "image_url": {"url": source}}],
    )
    return _send(payload, action, api_key)