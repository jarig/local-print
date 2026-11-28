"""Browser tests for the print form.

These drive the real UI against a live server with the printer stubbed out,
covering the parts that only exist in JavaScript: mode switching, drag and
drop, the PDF page preview, and the no-JavaScript fallback.
"""
import re
from urllib.parse import urlparse

import pytest

from conftest import build_png

playwright_api = pytest.importorskip(
    "playwright.sync_api", reason="Playwright is not installed"
)
sync_playwright = playwright_api.sync_playwright
expect = playwright_api.expect

pytestmark = pytest.mark.e2e

PHONE = {"width": 390, "height": 844}

FAKE_BALANCE = 7.5

# The stubbed printer always reports a colour choice, so it is the handiest
# option to drive in tests.
COLOUR = 'input[name="opt_ColorModel"][value="RGB"]'
GRAY = 'input[name="opt_ColorModel"][value="Gray"]'


# --------------------------------------------------------------------------
# Fixtures
# --------------------------------------------------------------------------


@pytest.fixture(scope="session")
def browser():
    with sync_playwright() as playwright:
        instance = playwright.chromium.launch()
        yield instance
        instance.close()


@pytest.fixture
def page(browser, live_server):
    context = browser.new_context(viewport=PHONE)
    page = context.new_page()

    errors = []
    page.on("pageerror", lambda error: errors.append(str(error)))
    page.on(
        "console",
        lambda message: (
            errors.append(message.text) if message.type == "error" else None
        ),
    )

    # The live server holds a fake OpenRouter key, so answer the balance
    # check in the browser rather than let it reach OpenRouter.
    page.route(
        "**/balance",
        lambda route: route.fulfill(json={"ok": True, "remaining": FAKE_BALANCE}),
    )

    page.goto(live_server)
    page.wait_for_function("() => !document.documentElement.classList.contains('no-js')")

    # Lets a test that provokes a failed request discard the browser's log
    # line about it.
    page.console_errors = errors
    yield page

    # No test should leave console errors behind.
    assert errors == [], f"Console errors: {errors}"
    context.close()


@pytest.fixture
def no_js_page(browser, live_server):
    """A page where app.js never loads, exercising the fallback form."""
    context = browser.new_context(viewport=PHONE)
    page = context.new_page()
    page.route("**/static/app.js", lambda route: route.abort())
    page.goto(live_server)
    yield page
    context.close()


def choose(page, selector, path):
    page.set_input_files(selector, path)


MIME_BY_SUFFIX = {
    ".pdf": "application/pdf",
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".txt": "text/plain",
}


def drop(page, path):
    """Dispatch a genuine drop event carrying the file onto the drop zone."""
    import base64
    import pathlib

    path = pathlib.Path(path)
    payload = base64.b64encode(path.read_bytes()).decode("ascii")
    mime = MIME_BY_SUFFIX[path.suffix.lower()]

    page.evaluate(
        """
        ({ name, mime, payload }) => {
            const binary = atob(payload);
            const bytes = new Uint8Array(binary.length);
            for (let i = 0; i < binary.length; i++) {
                bytes[i] = binary.charCodeAt(i);
            }
            const file = new File([bytes], name, { type: mime });
            const transfer = new DataTransfer();
            transfer.items.add(file);
            document.getElementById("drop-zone").dispatchEvent(
                new DragEvent("drop", {
                    bubbles: true,
                    cancelable: true,
                    dataTransfer: transfer,
                })
            );
        }
        """,
        {"name": path.name, "mime": mime, "payload": payload},
    )


def select_pdf(page, path, pages=7):
    choose(page, "#pdf", path)
    page.wait_for_selector(".page-tile")
    if pages:
        page.wait_for_function(
            "count => document.querySelectorAll('.page-tile').length === count",
            arg=pages,
        )


# --------------------------------------------------------------------------
# Layout
# --------------------------------------------------------------------------


def test_form_fits_a_narrow_phone_without_sideways_scrolling(page):
    page.set_viewport_size({"width": 320, "height": 800})
    overflow = page.evaluate(
        "() => document.documentElement.scrollWidth"
        " - document.documentElement.clientWidth"
    )
    assert overflow == 0


def test_touch_targets_are_large_enough(page):
    for selector in ("#submit", "#copies", "#copies-up", "#copies-down"):
        box = page.locator(selector).bounding_box()
        assert box["height"] >= 44, f"{selector} is only {box['height']}px tall"


def test_text_inputs_avoid_ios_zoom_on_focus(page):
    for selector in ("#pages", "#copies"):
        size = page.eval_on_element = page.locator(selector).evaluate(
            "element => parseFloat(getComputedStyle(element).fontSize)"
        )
        assert size >= 16, f"{selector} font-size is {size}px"


def test_dark_mode_follows_the_system_setting(page):
    page.emulate_media(color_scheme="dark")
    background = page.evaluate(
        "() => getComputedStyle(document.body).backgroundColor"
    )
    assert background == "rgb(11, 11, 12)"


# --------------------------------------------------------------------------
# Mode switching
# --------------------------------------------------------------------------


def test_pdf_is_the_default_mode(page):
    expect(page.locator("#mode-pdf")).to_be_checked()
    expect(page.locator("#pages-field")).to_be_visible()


def test_switching_to_image_hides_the_page_field(page):
    page.click("label:has(#mode-image)")
    expect(page.locator("#pages-field")).to_be_hidden()
    expect(page.locator("#pdf-preview")).to_be_hidden()


def test_switching_modes_clears_the_chosen_file(page, sample_files):
    choose(page, "#pdf", sample_files["pdf1"])
    expect(page.locator("#preview")).to_be_visible()

    page.click("label:has(#mode-image)")
    expect(page.locator("#preview")).to_be_hidden()
    assert page.eval_on_selector("#pdf", "e => e.value") == ""


# --------------------------------------------------------------------------
# File selection
# --------------------------------------------------------------------------


def test_choosing_a_pdf_shows_its_name_and_size(page, sample_files):
    choose(page, "#pdf", sample_files["pdf1"])
    expect(page.locator("#preview")).to_be_visible()
    expect(page.locator("#filename")).to_have_text("one-page.pdf")
    expect(page.locator("#filesize")).not_to_have_text("")


def test_choosing_an_image_shows_a_thumbnail(page, sample_files):
    page.click("label:has(#mode-image)")
    choose(page, "#image", sample_files["png"])
    expect(page.locator("#thumb img")).to_be_visible()


def test_a_pdf_dropped_in_image_mode_switches_back_to_pdf(page, sample_files):
    """The mode follows the file, so the wrong tab is never a dead end."""
    page.click("label:has(#mode-image)")
    drop(page, sample_files["pdf1"])
    expect(page.locator("#mode-pdf")).to_be_checked()
    expect(page.locator("#pages-field")).to_be_visible()
    expect(page.locator("#filename")).to_have_text("one-page.pdf")


def test_an_image_dropped_in_pdf_mode_switches_to_image(page, sample_files):
    drop(page, sample_files["png"])
    expect(page.locator("#mode-image")).to_be_checked()
    expect(page.locator("#pages-field")).to_be_hidden()
    expect(page.locator("#thumb img")).to_be_visible()


def test_unsupported_files_are_refused_before_upload(page, sample_files):
    choose(page, "#pdf", sample_files["txt"])
    expect(page.locator("#live-message")).to_be_visible()
    expect(page.locator("#live-message")).to_contain_text("Unsupported")
    expect(page.locator("#preview")).to_be_hidden()


def test_uppercase_extensions_are_accepted(page, sample_files):
    select_pdf(page, sample_files["pdfUpper"], pages=3)
    expect(page.locator("#filename")).to_have_text("Contract.PDF")


def test_removing_a_file_resets_the_form(page, sample_files):
    select_pdf(page, sample_files["pdf7"])
    page.click("#remove")

    expect(page.locator("#preview")).to_be_hidden()
    expect(page.locator("#pdf-preview")).to_be_hidden()
    assert page.locator(".page-tile").count() == 0


def test_dropping_a_file_selects_it(page, sample_files):
    drop(page, sample_files["pdf7"])
    expect(page.locator("#preview")).to_be_visible()
    expect(page.locator("#filename")).to_have_text("seven-pages.pdf")
    page.wait_for_selector(".page-tile")
    assert page.locator(".page-tile").count() == 7


def test_dropping_an_unsupported_file_is_refused(page, sample_files):
    drop(page, sample_files["txt"])
    expect(page.locator("#live-message")).to_contain_text("Unsupported")
    expect(page.locator("#preview")).to_be_hidden()


# --------------------------------------------------------------------------
# PDF page preview
# --------------------------------------------------------------------------


def test_preview_renders_one_tile_per_page(page, sample_files):
    select_pdf(page, sample_files["pdf7"])
    assert page.locator(".page-tile").count() == 7
    expect(page.locator("#preview-summary")).to_have_text("Printing all 7 pages")


def test_every_visible_tile_gets_rendered(page, sample_files):
    select_pdf(page, sample_files["pdf7"])
    page.wait_for_function(
        "() => document.querySelectorAll('.page-tile canvas').length > 0"
    )
    assert page.locator(".page-tile canvas").count() > 0


def test_a_single_page_pdf_reads_naturally(page, sample_files):
    select_pdf(page, sample_files["pdf1"], pages=1)
    expect(page.locator("#preview-summary")).to_have_text("Printing 1 page")


def test_tapping_a_page_excludes_it(page, sample_files):
    select_pdf(page, sample_files["pdf7"])
    page.click('.page-tile[data-page="3"]')

    expect(page.locator('.page-tile[data-page="3"]')).to_have_class(
        re.compile(r"\boff\b")
    )
    assert page.input_value("#pages") == "1-2,4-7"
    expect(page.locator("#preview-summary")).to_have_text("Printing 6 of 7 pages")


def test_tapping_again_restores_the_page(page, sample_files):
    select_pdf(page, sample_files["pdf7"])
    page.click('.page-tile[data-page="3"]')
    page.click('.page-tile[data-page="3"]')

    assert page.input_value("#pages") == ""
    expect(page.locator("#preview-summary")).to_have_text("Printing all 7 pages")


def test_selection_is_written_as_the_shortest_expression(page, sample_files):
    select_pdf(page, sample_files["pdf7"])
    for number in (2, 3, 6):
        page.click(f'.page-tile[data-page="{number}"]')

    assert page.input_value("#pages") == "1,4-5,7"
    expect(page.locator("#preview-summary")).to_have_text("Printing 4 of 7 pages")


def test_typing_an_expression_updates_the_tiles(page, sample_files):
    select_pdf(page, sample_files["pdf7"])
    page.fill("#pages", "1,3,6-7")
    page.dispatch_event("#pages", "input")

    page.wait_for_function(
        "() => document.querySelectorAll('.page-tile.off').length === 3"
    )
    off = page.eval_on_selector_all(
        ".page-tile.off", "els => els.map(e => e.dataset.page).join(',')"
    )
    assert off == "2,4,5"
    expect(page.locator("#preview-summary")).to_have_text("Printing 4 of 7 pages")


def test_out_of_range_pages_are_ignored_by_the_preview(page, sample_files):
    select_pdf(page, sample_files["pdf7"])
    page.fill("#pages", "1,99")
    page.dispatch_event("#pages", "input")

    expect(page.locator("#preview-summary")).to_have_text("Printing 1 of 7 pages")


def test_select_none_then_select_all(page, sample_files):
    select_pdf(page, sample_files["pdf7"])

    page.click("#toggle-all")
    expect(page.locator("#preview-summary")).to_have_text("No pages selected")
    assert page.locator(".page-tile.off").count() == 7

    page.click("#toggle-all")
    expect(page.locator("#preview-summary")).to_have_text("Printing all 7 pages")
    assert page.locator(".page-tile.off").count() == 0


def test_deselecting_everything_blocks_printing(page, sample_files):
    """An empty expression means "all pages" to CUPS, so this must not submit."""
    select_pdf(page, sample_files["pdf7"])
    page.click("#toggle-all")

    expect(page.locator("#pages-error")).to_be_visible()
    page.click("#submit")
    expect(page.locator("#live-message")).to_contain_text("No pages are selected")


def test_preview_is_cleared_after_a_successful_print(page, sample_files):
    select_pdf(page, sample_files["pdf7"])
    page.click("#submit")

    expect(page.locator("#live-message")).to_contain_text("request id")
    expect(page.locator("#pdf-preview")).to_be_hidden()


# --------------------------------------------------------------------------
# Page expression validation
# --------------------------------------------------------------------------


@pytest.mark.parametrize("expression", ["abc", "1-", "5-2", "0", "1 3"])
def test_bad_page_expressions_are_flagged_inline(page, sample_files, expression):
    select_pdf(page, sample_files["pdf7"])
    page.fill("#pages", expression)
    page.dispatch_event("#pages", "input")
    expect(page.locator("#pages-error")).to_be_visible()


def test_a_bad_expression_prevents_submission(page, sample_files):
    select_pdf(page, sample_files["pdf7"])
    page.fill("#pages", "abc")
    page.dispatch_event("#pages", "input")
    page.click("#submit")
    expect(page.locator("#live-message")).to_contain_text("Fix the page selection")


@pytest.mark.parametrize("expression", ["1", "1-3", "1,3,5-7", " 1 , 3 "])
def test_good_page_expressions_pass(page, sample_files, expression):
    select_pdf(page, sample_files["pdf7"])
    page.fill("#pages", expression)
    page.dispatch_event("#pages", "input")
    expect(page.locator("#pages-error")).to_be_hidden()


# --------------------------------------------------------------------------
# Copies and duplex
# --------------------------------------------------------------------------


def test_the_stepper_changes_the_copy_count(page):
    page.click("#copies-up")
    page.click("#copies-up")
    assert page.input_value("#copies") == "3"

    page.click("#copies-down")
    assert page.input_value("#copies") == "2"


def test_the_stepper_respects_the_limits(page):
    page.click("#copies-down")
    assert page.input_value("#copies") == "1"

    page.fill("#copies", "20")
    page.click("#copies-up")
    assert page.input_value("#copies") == "20"


def test_duplex_can_be_toggled(page):
    expect(page.locator("#duplex")).not_to_be_checked()
    page.click("label:has(#duplex)")
    expect(page.locator("#duplex")).to_be_checked()


# --------------------------------------------------------------------------
# Printer options
# --------------------------------------------------------------------------


def open_options(page):
    """The panel starts collapsed, so most tests have to open it first."""
    page.click("#options > summary")
    expect(page.locator("#options")).to_have_attribute("open", "")


def test_options_start_collapsed(page):
    # Printing is usually "pick a file, press Print"; the extras stay out of
    # the way until they are wanted.
    expect(page.locator("#options")).not_to_have_attribute("open", "")
    expect(page.locator(GRAY)).to_be_hidden()


def test_the_collapsed_panel_says_printer_defaults(page):
    expect(page.locator("#options-summary")).to_have_text("Printer defaults")


def test_the_panel_opens_on_tap(page):
    open_options(page)
    expect(page.locator(f"label:has({GRAY})")).to_be_visible()


def test_the_printers_options_are_shown(page):
    open_options(page)
    expect(page.locator(f"label:has({GRAY})")).to_contain_text("Black & white")


def test_the_printers_defaults_start_selected(page):
    open_options(page)
    expect(page.locator(COLOUR)).to_be_checked()
    expect(page.locator(GRAY)).not_to_be_checked()


def test_paper_type_starts_on_auto(page):
    # The stubbed printer defaults to a specific stock; Auto is better.
    open_options(page)
    assert page.input_value('select[name="opt_MediaType"]') == "Auto"


def test_choosing_black_and_white_sticks(page):
    open_options(page)
    page.click(f"label:has({GRAY})")
    expect(page.locator(GRAY)).to_be_checked()
    expect(page.locator(COLOUR)).not_to_be_checked()


def test_collapsed_options_summarise_the_changes(page):
    open_options(page)
    page.click(f"label:has({GRAY})")
    page.select_option('select[name="opt_PageSize"]', "A5")
    page.click("#options > summary")

    summary = page.locator("#options-summary")
    expect(summary).to_contain_text("Black & white")
    expect(summary).to_contain_text("A5")


def test_the_summary_ignores_untouched_options(page):
    # Only what the user actually changed is worth reporting.
    open_options(page)
    page.click(f"label:has({GRAY})")
    page.click("#options > summary")
    expect(page.locator("#options-summary")).to_have_text("Black & white")


def test_a_chosen_option_is_sent_when_printing(page, sample_files):
    open_options(page)
    page.click(f"label:has({GRAY})")
    select_pdf(page, sample_files["pdf1"], pages=1)
    page.click("#submit")
    expect(page.locator("#live-message")).to_contain_text("request id")


def test_options_survive_a_mode_switch(page):
    open_options(page)
    page.click(f"label:has({GRAY})")
    page.click("label:has(#mode-image)")
    expect(page.locator(GRAY)).to_be_checked()


def test_a_collapsed_panel_still_sends_its_options(page, sample_files):
    # The fields are hidden, not disabled, so they must still be submitted.
    open_options(page)
    page.click(f"label:has({GRAY})")
    page.click("#options > summary")

    select_pdf(page, sample_files["pdf1"], pages=1)
    page.click("#submit")
    expect(page.locator("#live-message")).to_contain_text("request id")


# --------------------------------------------------------------------------
# Upscaling low-resolution images
# --------------------------------------------------------------------------


def choose_image(page, path):
    page.click("label:has(#mode-image)")
    with page.expect_response(re.compile(r"/upscale/plan\?")):
        choose(page, "#image", path)


def fake_upscale(page, status=200, body=None, size=(2480, 3312)):
    """Answer the upscale request in the browser, never reaching OpenRouter."""
    sent = []

    def handle(route):
        sent.append(route.request)
        if status == 200:
            route.fulfill(
                status=200,
                content_type="image/jpeg",
                headers={
                    "X-Upscaled-Width": str(size[0]),
                    "X-Upscaled-Height": str(size[1]),
                },
                body=build_png(*size),
            )
        else:
            route.fulfill(status=status, json=body)

    page.route("**/upscale", handle)
    return sent


def test_a_low_resolution_image_offers_an_upscale(page, sample_files):
    choose_image(page, sample_files["png"])

    expect(page.locator("#upscale")).to_be_visible()
    expect(page.locator("#upscale-note")).to_contain_text("Low resolution")
    expect(page.locator("#upscale-btn")).to_have_text(
        "Upscale 8\u00d78 \u2192 2880\u00d72880"
    )


def test_a_sharp_image_offers_no_upscale(page, sample_files):
    choose_image(page, sample_files["pngSharp"])
    expect(page.locator("#upscale")).to_be_hidden()


def test_pdfs_offer_no_upscale(page, sample_files):
    select_pdf(page, sample_files["pdf1"], pages=1)
    expect(page.locator("#upscale")).to_be_hidden()


def test_upscaling_replaces_the_image(page, sample_files):
    sent = fake_upscale(page, size=(2880, 2880))
    choose_image(page, sample_files["png"])

    page.click("#upscale-btn")

    expect(page.locator("#live-message")).to_contain_text(
        "Upscaled from 8\u00d78 to 2880\u00d72880"
    )
    expect(page.locator("#filename")).to_have_text("picture-upscaled.jpg")
    expect(page.locator("#upscale")).to_be_hidden()
    assert page.evaluate(
        "() => document.getElementById('image').files[0].name"
    ) == "picture-upscaled.jpg"
    assert len(sent) == 1


def test_the_upscaled_image_is_what_gets_printed(page, sample_files):
    fake_upscale(page, size=(2880, 2880))
    choose_image(page, sample_files["png"])
    page.click("#upscale-btn")
    expect(page.locator("#filename")).to_have_text("picture-upscaled.jpg")

    with page.expect_request(
        lambda request: request.method == "POST"
        and urlparse(request.url).path == "/"
    ) as printed:
        page.click("#submit")

    assert b"picture-upscaled.jpg" in printed.value.post_data_buffer
    expect(page.locator("#live-message")).to_contain_text("request id")


def test_printing_waits_while_upscaling(page, sample_files):
    pending = []
    page.route("**/upscale", lambda route: pending.append(route))
    choose_image(page, sample_files["png"])

    page.click("#upscale-btn")

    expect(page.locator("#upscale-btn")).to_be_disabled()
    expect(page.locator("#upscale-btn")).to_contain_text("Upscaling")
    expect(page.locator("#submit")).to_be_disabled()

    # Removing the file abandons the upscale; with nothing left, Print stays off.
    page.click("#remove")
    expect(page.locator("#upscale")).to_be_hidden()
    expect(page.locator("#submit")).to_be_disabled()
    choose_image(page, sample_files["png"])
    expect(page.locator("#submit")).to_be_enabled()


def test_a_failed_upscale_keeps_the_original(page, sample_files):
    fake_upscale(
        page, status=502,
        body={"ok": False, "message": "Upscaling failed: Rate limit reached."},
    )
    choose_image(page, sample_files["png"])

    page.click("#upscale-btn")

    expect(page.locator("#live-message")).to_contain_text("Rate limit reached")
    expect(page.locator("#live-message")).to_have_class(re.compile(r"\berror\b"))
    expect(page.locator("#filename")).to_have_text("picture.png")
    expect(page.locator("#upscale-btn")).to_be_enabled()
    expect(page.locator("#upscale-btn")).to_contain_text("Upscale 8")
    expect(page.locator("#submit")).to_be_enabled()

    page.console_errors[:] = [
        error for error in page.console_errors if "status of 502" not in error
    ]


# --------------------------------------------------------------------------
# Generating an image from a description
# --------------------------------------------------------------------------

# What Grok Imagine returns at 1K in 2:3, the default.
GENERATED = (832, 1248)


def open_generator(page):
    page.click("label:has(#mode-image)")
    page.click("#generate-toggle")


def fake_generate(page, status=200, body=None, hold=False, image_type="image/jpeg"):
    """Answer the generate request in the browser, never reaching OpenRouter."""
    sent = []

    def handle(route):
        sent.append(route.request)
        if hold:
            return  # Left pending, as a slow generation would be.
        if status == 200:
            route.fulfill(
                status=200,
                content_type=image_type,
                headers={
                    "X-Generated-Width": str(GENERATED[0]),
                    "X-Generated-Height": str(GENERATED[1]),
                },
                body=build_png(*GENERATED),
            )
        else:
            route.fulfill(status=status, json=body)

    page.route("**/generate", handle)
    return sent


def test_generating_is_offered_in_image_mode_only(page):
    expect(page.locator("#generate")).to_be_hidden()

    page.click("label:has(#mode-image)")
    expect(page.locator("#generate-toggle")).to_have_text("Generate from text")
    expect(page.locator("#generate-panel")).to_be_hidden()

    page.click("label:has(#mode-pdf)")
    expect(page.locator("#generate")).to_be_hidden()


def test_the_button_reveals_the_description_box(page):
    open_generator(page)

    expect(page.locator("#generate-panel")).to_be_visible()
    expect(page.locator("#prompt")).to_be_focused()
    expect(page.locator("#generate-toggle")).to_have_attribute(
        "aria-expanded", "true"
    )

    page.click("#generate-toggle")
    expect(page.locator("#generate-panel")).to_be_hidden()


def test_the_description_box_avoids_ios_zoom(page):
    open_generator(page)
    size = page.locator("#prompt").evaluate(
        "element => parseFloat(getComputedStyle(element).fontSize)"
    )
    assert size >= 16
    assert page.locator("#generate-btn").bounding_box()["height"] >= 44


def test_an_empty_description_is_refused_locally(page):
    sent = fake_generate(page)
    open_generator(page)

    page.click("#generate-btn")

    expect(page.locator("#prompt-error")).to_contain_text("Describe the image")
    assert sent == []


def test_generating_shows_the_image_ready_to_print(page):
    sent = fake_generate(page)
    open_generator(page)
    page.fill("#prompt", "A red fox in the snow!")
    page.click("label.chip:has(input[value='landscape'])")

    page.click("#generate-btn")

    expect(page.locator("#filename")).to_have_text(
        "generated-a-red-fox-in-the-snow.jpg"
    )
    expect(page.locator("#image-view")).to_be_visible()
    expect(page.locator("#image-view-caption")).to_have_text(
        "832\u00d71248 px"
    )
    expect(page.locator("#live-message")).to_contain_text("Image generated")
    expect(page.locator("#generate-btn")).to_have_text("Modify")
    expect(page.locator("#submit")).to_be_enabled()
    # Generated small to save cost, so a sharper print is one tap away.
    expect(page.locator("#upscale-btn")).to_contain_text("Upscale 832\u00d71248")

    body = sent[0].post_data
    assert "A red fox in the snow!" in body
    assert "landscape" in body


def test_the_chosen_style_is_sent(page):
    sent = fake_generate(page)
    open_generator(page)
    expect(page.locator("#generate-style")).to_have_value("none")
    page.fill("#prompt", "A cat on a sofa")
    page.select_option("#generate-style", label="Line art (for colouring)")

    page.click("#generate-btn")

    expect(page.locator("#generate-btn")).to_have_text("Modify")
    assert 'name="style"\r\n\r\nline-art\r\n' in sent[0].post_data


def test_grok_is_the_default_model_and_another_can_be_chosen(page):
    sent = fake_generate(page)
    open_generator(page)
    expect(page.locator("#generate-model")).to_have_value("x-ai/grok-imagine-image-2.0")
    expect(page.locator("#generate-detailed")).to_have_count(0)
    groups = page.locator("#generate-model optgroup").evaluate_all(
        "groups => groups.map(g => g.label)"
    )
    assert groups == ["Permissive", "Other"]
    page.fill("#prompt", "A cat")

    page.click("#generate-btn")
    expect(page.locator("#generate-btn")).to_have_text("Modify")
    page.select_option("#generate-model", "openai/gpt-image-2.6-sunburst")
    page.click("#generate-btn")
    expect(page.locator("#generate-btn")).to_have_text("Modify")

    assert 'name="model"\r\n\r\nx-ai/grok-imagine-image-2.0\r\n' in sent[0].post_data
    assert b'name="model"\r\n\r\nopenai/gpt-image-2.6-sunburst\r\n' in sent[1].post_data_buffer


def test_a_png_result_is_kept_as_png(page):
    fake_generate(page, image_type="image/png")
    open_generator(page)
    page.fill("#prompt", "A cat")
    page.click("#generate-btn")
    expect(page.locator("#filename")).to_have_text("generated-a-cat.png")

def test_choosing_the_comic_style_asks_for_a_story(page):
    open_generator(page)
    expect(page.locator("#prompt-label")).to_have_text("Describe the image")

    page.select_option("#generate-style", "comic")
    expect(page.locator("#prompt-label")).to_have_text("Describe the story")
    assert "loses his red scarf" in page.locator("#prompt").get_attribute(
        "placeholder"
    )

    page.select_option("#generate-style", "line-art")
    expect(page.locator("#prompt-label")).to_have_text("Describe the image")


def test_the_generated_image_is_what_gets_printed(page):
    fake_generate(page)
    open_generator(page)
    page.fill("#prompt", "A lighthouse")
    page.click("#generate-btn")
    expect(page.locator("#filename")).to_have_text("generated-a-lighthouse.jpg")

    with page.expect_request(
        lambda request: request.method == "POST"
        and urlparse(request.url).path == "/"
    ) as printed:
        page.click("#submit")

    assert b"generated-a-lighthouse.jpg" in printed.value.post_data_buffer
    expect(page.locator("#live-message")).to_contain_text("request id")


def test_printing_waits_while_generating(page):
    fake_generate(page, hold=True)
    open_generator(page)
    page.fill("#prompt", "A lighthouse")

    page.click("#generate-btn")

    expect(page.locator("#generate-btn")).to_contain_text("Generating")
    expect(page.locator("#generate-btn")).to_be_disabled()
    expect(page.locator("#submit")).to_be_disabled()

    # Leaving image mode abandons the generation.
    page.click("label:has(#mode-pdf)")
    page.click("label:has(#mode-image)")
    expect(page.locator("#generate-btn")).to_be_enabled()
    expect(page.locator("#generate-btn")).to_have_text("Generate")


def test_choosing_a_file_abandons_a_generation(page, sample_files):
    fake_generate(page, hold=True)
    open_generator(page)
    page.fill("#prompt", "A lighthouse")
    page.click("#generate-btn")
    expect(page.locator("#submit")).to_be_disabled()

    choose(page, "#image", sample_files["png"])

    expect(page.locator("#filename")).to_have_text("picture.png")
    expect(page.locator("#submit")).to_be_enabled()
    expect(page.locator("#generate-btn")).to_be_enabled()
    expect(page.locator("#generate-btn")).to_have_text("Modify")


def test_the_balance_is_shown_and_refreshed_after_generating(page):
    checks = []
    page.unroute("**/balance")

    def answer(route):
        checks.append(route.request)
        left = FAKE_BALANCE if len(checks) == 1 else 0.3
        route.fulfill(json={"ok": True, "remaining": left})

    page.route("**/balance", answer)
    page.reload()
    fake_generate(page)
    open_generator(page)
    balance = page.locator("#ai-balance")
    expect(balance).to_have_text("Balance: $7.50 left")
    expect(balance).not_to_have_class(re.compile(r"\blow\b"))

    page.fill("#prompt", "A cat")
    page.click("#generate-btn")

    expect(balance).to_have_text("Balance: $0.30 left")
    expect(balance).to_have_class(re.compile(r"\blow\b"))


def test_an_unknown_balance_stays_hidden(page):
    page.unroute("**/balance")
    page.route("**/balance", lambda route: route.fulfill(json={"ok": False}))
    page.reload()
    open_generator(page)
    page.wait_for_load_state("networkidle")
    expect(page.locator("#ai-balance")).to_be_hidden()


def test_the_upscale_button_is_smaller_than_generate(page, sample_files):
    open_generator(page)
    choose_image(page, sample_files["png"])
    expect(page.locator("#upscale-btn")).to_be_visible()

    upscale_box = page.locator("#upscale-btn").bounding_box()
    generate_box = page.locator("#generate-btn").bounding_box()
    assert upscale_box["height"] < generate_box["height"]


def test_a_chosen_image_turns_the_panel_into_modify(page, sample_files):
    open_generator(page)
    expect(page.locator("#generate-toggle")).to_have_text("Generate from text")
    expect(page.locator("#generate-orientation")).to_be_visible()

    choose(page, "#image", sample_files["png"])

    expect(page.locator("#generate-toggle")).to_have_text("Modify via text")
    expect(page.locator("#prompt-label")).to_have_text("Describe the changes")
    expect(page.locator("#generate-btn")).to_have_text("Modify")
    # The result keeps the original's orientation.
    expect(page.locator("#generate-orientation")).to_be_hidden()

    page.click("#remove")
    expect(page.locator("#generate-toggle")).to_have_text("Generate from text")
    expect(page.locator("#generate-btn")).to_have_text("Generate")
    expect(page.locator("#generate-orientation")).to_be_visible()


def test_modifying_sends_the_image_with_the_description(page, sample_files):
    sent = fake_generate(page)
    open_generator(page)
    choose_image(page, sample_files["png"])
    page.fill("#prompt", "Add a hat")

    page.click("#generate-btn")
    expect(page.locator("#filename")).to_have_text("picture-modified.jpg")
    expect(page.locator("#live-message")).to_contain_text("Image modified")

    body = sent[0].post_data_buffer
    assert b'name="image"; filename="picture.png"' in body
    assert b'name="width"\r\n\r\n8\r\n' in body
    assert b'name="orientation"' not in body
    assert b"Add a hat" in body

    # Modifying again works on the modified image, without piling up names.
    page.click("#generate-btn")
    expect(page.locator("#generate-btn")).to_have_text("Modify")
    assert b'filename="picture-modified.jpg"' in sent[1].post_data_buffer
    expect(page.locator("#filename")).to_have_text("picture-modified.jpg")


def test_removing_the_image_abandons_its_modification(page, sample_files):
    fake_generate(page, hold=True)
    open_generator(page)
    choose_image(page, sample_files["png"])
    page.fill("#prompt", "Add a hat")
    page.click("#generate-btn")
    expect(page.locator("#generate-btn")).to_contain_text("Modifying")

    page.click("#remove")

    expect(page.locator("#generate-btn")).to_be_enabled()
    expect(page.locator("#generate-btn")).to_have_text("Generate")

def test_a_failed_generation_explains_itself(page):
    fake_generate(
        page, status=502,
        body={"ok": False, "message": "Image generation failed: Rejected."},
    )
    open_generator(page)
    page.fill("#prompt", "A lighthouse")

    page.click("#generate-btn")

    expect(page.locator("#live-message")).to_contain_text("Rejected.")
    expect(page.locator("#generate-btn")).to_be_enabled()
    # Nothing was produced, so there is still nothing to print.
    expect(page.locator("#submit")).to_be_disabled()
    expect(page.locator("#prompt")).to_have_value("A lighthouse")

    page.console_errors[:] = [
        error for error in page.console_errors if "status of 502" not in error
    ]


# --------------------------------------------------------------------------
# Large preview
# --------------------------------------------------------------------------


def test_a_chosen_image_is_previewed_large(page, sample_files):
    choose_image(page, sample_files["pngSharp"])

    expect(page.locator("#image-view")).to_be_visible()
    expect(page.locator("#image-view-caption")).to_have_text("2480\u00d73508 px")
    assert page.locator("#image-view-img").bounding_box()["width"] > 200


def test_the_large_preview_goes_with_the_image(page, sample_files):
    choose_image(page, sample_files["png"])
    page.click("#remove")
    expect(page.locator("#image-view")).to_be_hidden()

    select_pdf(page, sample_files["pdf1"], pages=1)
    expect(page.locator("#image-view")).to_be_hidden()


# --------------------------------------------------------------------------
# Submitting
# --------------------------------------------------------------------------


def test_print_is_greyed_out_until_there_is_something_to_print(page, sample_files):
    submit = page.locator("#submit")
    expect(submit).to_be_disabled()
    grey = submit.evaluate("e => getComputedStyle(e).backgroundColor")

    select_pdf(page, sample_files["pdf1"], pages=1)
    expect(submit).to_be_enabled()
    assert submit.evaluate("e => getComputedStyle(e).backgroundColor") != grey

    page.click("#remove")
    expect(submit).to_be_disabled()

    page.click("label:has(#mode-image)")
    expect(submit).to_be_disabled()
    choose(page, "#image", sample_files["png"])
    expect(submit).to_be_enabled()


def test_generate_looks_different_from_print(page, sample_files):
    open_generator(page)
    choose(page, "#image", sample_files["png"])
    expect(page.locator("#submit")).to_be_enabled()

    def background(selector):
        return page.locator(selector).evaluate(
            "e => getComputedStyle(e).backgroundImage + getComputedStyle(e).backgroundColor"
        )

    assert background("#generate-btn") != background("#submit")
    assert "gradient" in background("#generate-btn")


def test_a_successful_print_reports_the_job_and_stays_put(page, sample_files):
    select_pdf(page, sample_files["pdf7"])
    page.click("#submit")

    expect(page.locator("#live-message")).to_contain_text("request id")
    expect(page.locator("#live-message")).to_have_class(re.compile(r"\bok\b"))
    # The enhanced path posts in the background, so no navigation happens.
    assert "?" not in page.url


def test_printing_an_image_succeeds(page, sample_files):
    page.click("label:has(#mode-image)")
    choose(page, "#image", sample_files["png"])
    page.click("#submit")
    expect(page.locator("#live-message")).to_contain_text("request id")


def test_the_form_is_reusable_after_printing(page, sample_files):
    select_pdf(page, sample_files["pdf7"])
    page.click("#submit")
    expect(page.locator("#live-message")).to_contain_text("request id")

    select_pdf(page, sample_files["pdf1"], pages=1)
    page.click("#submit")
    expect(page.locator("#live-message")).to_contain_text("request id")


# --------------------------------------------------------------------------
# Fallback without JavaScript
# --------------------------------------------------------------------------


def test_the_file_inputs_are_visible_without_javascript(no_js_page):
    box = no_js_page.locator("#pdf").bounding_box()
    assert box["width"] > 100
    assert no_js_page.locator("#drop-idle").is_hidden()


def test_a_pdf_can_be_printed_without_javascript(no_js_page, sample_files):
    no_js_page.set_input_files("#pdf", sample_files["pdf1"])
    with no_js_page.expect_navigation():
        no_js_page.click("#submit")

    assert "message=" in no_js_page.url
    expect(no_js_page.locator(".message:not(#live-message)")).to_contain_text("request id")


def test_an_image_can_be_printed_without_javascript(no_js_page, sample_files):
    no_js_page.click("label:has(#mode-image)")
    no_js_page.set_input_files("#image", sample_files["png"])
    with no_js_page.expect_navigation():
        no_js_page.click("#submit")

    expect(no_js_page.locator(".message:not(#live-message)")).to_contain_text("request id")


def test_server_side_validation_still_applies_without_javascript(
    no_js_page, sample_files
):
    no_js_page.set_input_files("#pdf", sample_files["pdf1"])
    no_js_page.fill("#pages", "abc")
    with no_js_page.expect_navigation():
        no_js_page.click("#submit")

    expect(no_js_page.locator(".message:not(#live-message)")).to_contain_text("Invalid page selection")

# --------------------------------------------------------------------------
# Queue status and clearing
# --------------------------------------------------------------------------


def reset_queue(page, live_server):
    """Empty the shared server's queue so a count can be asserted."""
    page.request.post(live_server + "/queue/clear")
    page.reload()
    page.wait_for_function(
        "() => !document.documentElement.classList.contains('no-js')"
    )


def print_one_pdf(page, sample_files):
    choose(page, "#pdf", sample_files["pdf1"])
    page.click("#submit")
    expect(page.locator("#live-message")).to_be_visible()


def test_an_empty_queue_shows_no_panel(page, live_server):
    reset_queue(page, live_server)
    expect(page.locator("#queue-panel")).to_be_hidden()


def test_a_healthy_queue_keeps_the_status_dot_green(page, live_server):
    reset_queue(page, live_server)
    expect(page.locator("#printer-dot")).not_to_have_class(re.compile("dot-stopped"))


def test_printing_makes_the_waiting_job_visible(page, live_server, sample_files):
    reset_queue(page, live_server)
    print_one_pdf(page, sample_files)

    # The panel exists so a job that never prints cannot pass unnoticed.
    expect(page.locator("#queue-panel")).to_be_visible()
    expect(page.locator("#queue-state")).to_have_text("1 job waiting")


def test_a_second_job_is_counted(page, live_server, sample_files):
    reset_queue(page, live_server)
    print_one_pdf(page, sample_files)
    print_one_pdf(page, sample_files)

    expect(page.locator("#queue-state")).to_have_text("2 jobs waiting")


def test_clearing_the_queue_from_the_browser_empties_it(
    page, live_server, sample_files
):
    reset_queue(page, live_server)
    print_one_pdf(page, sample_files)

    page.on("dialog", lambda dialog: dialog.accept())
    page.click("#clear-queue")

    expect(page.locator("#queue-panel")).to_be_hidden()
    expect(page.locator("#live-message")).to_contain_text("1 job(s) cancelled")


def test_clearing_does_not_reload_the_page(page, live_server, sample_files):
    reset_queue(page, live_server)
    print_one_pdf(page, sample_files)
    page.evaluate("() => { window.__stillHere = true; }")

    page.on("dialog", lambda dialog: dialog.accept())
    page.click("#clear-queue")
    expect(page.locator("#queue-panel")).to_be_hidden()

    assert page.evaluate("() => window.__stillHere === true")


def test_dismissing_the_confirmation_keeps_the_jobs(
    page, live_server, sample_files
):
    reset_queue(page, live_server)
    print_one_pdf(page, sample_files)

    page.on("dialog", lambda dialog: dialog.dismiss())
    page.click("#clear-queue")

    expect(page.locator("#queue-panel")).to_be_visible()
    expect(page.locator("#queue-state")).to_have_text("1 job waiting")


def test_clearing_works_without_javascript(no_js_page, live_server):
    no_js_page.request.post(live_server + "/queue/clear")
    no_js_page.request.post(
        live_server + "/",
        multipart={
            "mode": "pdf",
            "copies": "1",
            "pdf": {
                "name": "a.pdf",
                "mimeType": "application/pdf",
                "buffer": b"%PDF-1.4\n",
            },
        },
    )
    no_js_page.reload()

    expect(no_js_page.locator("#queue-panel")).to_be_visible()
    no_js_page.click("#clear-queue")

    # A plain form POST, so the redirect brings the message back with it.
    expect(no_js_page.locator(".message:not(#live-message)")).to_contain_text(
        "cancelled"
    )
    expect(no_js_page.locator("#queue-panel")).to_be_hidden()