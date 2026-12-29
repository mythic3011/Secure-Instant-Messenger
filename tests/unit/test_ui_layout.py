from __future__ import annotations

import xml.etree.ElementTree as ET
from collections.abc import AsyncIterator
from unittest.mock import AsyncMock, patch

import pytest
from textual.pilot import Pilot
from textual.widget import Widget
from textual.widgets import Input

from client.ui.app import IMApp
from client.ui.contracts import ChatHistoryResult, ConversationSummaryViewModel, UIScreenState
from client.ui.screens.chat import ChatScreen
from client.ui.screens.conversations import ConversationListScreen
from client.ui.screens.friends import FriendsScreen

USERNAME = "demo_account"
PEER_NAME = "demo_contact"
PEER_ID = "demo-peer"
CONVERSATION_ID = "demo-chat"


@pytest.fixture(params=(False, True), ids=("color", "monochrome"))
def no_color(request: pytest.FixtureRequest) -> bool:
    return request.param


@pytest.fixture(params=((94, 30), (140, 44)), ids=("94x30", "140x44"))
async def messenger(
    request: pytest.FixtureRequest, no_color: bool, monkeypatch: pytest.MonkeyPatch
) -> AsyncIterator[tuple[IMApp, Pilot]]:
    if no_color:
        monkeypatch.setenv("NO_COLOR", "1")
    else:
        monkeypatch.delenv("NO_COLOR", raising=False)

    app = IMApp(server_url="https://messenger.invalid", username=USERNAME)
    async with app.run_test(size=request.param) as pilot:
        assert app.no_color is no_color
        yield app, pilot


def assert_widgets_fit(parent: Widget, *selectors: str) -> None:
    for selector in selectors:
        widget = parent.query_one(selector)
        assert widget.content_region.width > 0, f"{selector} has no content column"
        assert widget.content_region.height > 0, f"{selector} has no content row"
        assert widget.region in parent.content_region, f"{selector} is clipped by {parent.id}"
        visible, _ = widget.screen.get_widget_at(*widget.region.bottom_right_inclusive)
        assert widget in visible.ancestors_with_self, f"{selector} is obscured"


def assert_bordered_controls(row: Widget, *selectors: str) -> None:
    assert_widgets_fit(row, *selectors)
    for selector in selectors:
        region = row.query_one(selector).region
        assert region.y == row.region.y + 1, f"{selector} does not start below the separator"
        assert region.height == 3, f"{selector} lacks a content row or border"
        assert region.bottom == row.region.bottom, f"{selector} ends above the last row"


def assert_rendered_palette(widget: Widget, no_color: bool) -> None:
    content_offset = widget.content_region.offset - widget.region.offset
    style = widget.get_style_at(*content_offset)
    colors = [color.get_truecolor() for color in (style.color, style.bgcolor) if color]
    assert colors
    assert any(len(set(rgb)) > 1 for rgb in colors) is (not no_color)


def assert_inbox_layout(inbox: ConversationListScreen) -> None:
    assert_widgets_fit(inbox, "#header", "#hero", "#toolbar")
    assert_widgets_fit(inbox.query_one("#hero"), "#hero_title", "#hero_subtitle", "#summary")
    toolbar = inbox.query_one("#toolbar")
    assert_bordered_controls(toolbar, "#btn_friends", "#btn_logout", "#btn_exit")


def screenshot_rows(app: IMApp) -> list[str]:
    # Textual generates the SVG locally from the active screen.
    svg = ET.fromstring(app.export_screenshot())  # noqa: S314
    rows: dict[float, str] = {}
    for element in svg.findall(".//{http://www.w3.org/2000/svg}text"):
        y = element.get("y")
        if y is not None:
            position = float(y)
            rows[position] = rows.get(position, "") + "".join(element.itertext())
    return [rows[y].replace("\xa0", " ") for y in sorted(rows)]


async def test_inbox_overview_and_actions_fit(
    messenger: tuple[IMApp, Pilot], no_color: bool
) -> None:
    app, pilot = messenger
    inbox = ConversationListScreen(my_username=USERNAME)
    await app.push_screen(inbox)
    await pilot.pause()
    assert_inbox_layout(inbox)

    inbox.populate([ConversationSummaryViewModel(CONVERSATION_ID, PEER_ID, PEER_NAME, 2)])
    await pilot.pause()

    assert_inbox_layout(inbox)
    assert_widgets_fit(inbox.query_one("#conv_list"), ".conversation_name")
    assert_rendered_palette(inbox.query_one("#header"), no_color)

    assert await pilot.click("#btn_friends")
    friends = app.screen
    assert isinstance(friends, FriendsScreen)
    request_id = "demo-request"
    friends.populate_pending([{"id": request_id, "sender_name": PEER_NAME}])
    await pilot.pause()

    assert_widgets_fit(friends.query_one("#hero"), "#pending_summary")
    assert_widgets_fit(friends.query_one("#add_row"), "#add_input", "#btn_add")
    assert_bordered_controls(friends.query_one("#toolbar"), "#btn_back", "#btn_exit")
    assert "Send Request" in " ".join(screenshot_rows(app))
    assert_widgets_fit(
        friends.query_one(".req_row"),
        ".req_name",
        f"#accept_{request_id}",
        f"#decline_{request_id}",
    )


async def test_chat_composer_fits_below_history(
    messenger: tuple[IMApp, Pilot],
    no_color: bool,
) -> None:
    app, pilot = messenger
    chat = ChatScreen(CONVERSATION_ID, PEER_ID, PEER_NAME, "demo-user")
    with (
        patch.object(chat, "_request_history", new=AsyncMock()),
        patch.object(chat, "_sweep_ttl", new=AsyncMock()),
    ):
        await app.push_screen(chat)
        chat.render_history_result(
            ChatHistoryResult(
                state=UIScreenState(kind="ok"),
                messages=(
                    {
                        "sender_id": PEER_ID,
                        "plaintext": "Synthetic offline message",
                        "sent_at": 1_700_000_000,
                        "delivery_status": "delivered",
                        "ttl_seconds": None,
                    },
                ),
            )
        )
        await pilot.pause()

        assert_widgets_fit(chat, "#messages", "#input_row")
        assert_widgets_fit(chat.query_one("#messages"), ".message_body")
        composer = chat.query_one("#input_row")
        assert composer.region.bottom == chat.region.bottom
        assert_bordered_controls(composer, "#msg_input", "#btn_send", "#btn_settings", "#btn_back")
        message_input = chat.query_one("#msg_input", Input)
        assert_rendered_palette(chat.query_one("#header"), no_color)

        rows = screenshot_rows(app)
        for label in ("Send", "Settings", "Back"):
            assert label in rows[-2]
        assert "▁" in rows[-1]

        assert await pilot.click("#msg_input")
        assert chat.focused is message_input
        assert message_input.styles.border.bottom[0] == "double"
        await pilot.press("h", "i")
        assert message_input.value == "hi"

        for selector in ("#btn_send", "#btn_settings", "#btn_back"):
            await pilot.press("tab")
            control = composer.query_one(selector)
            assert chat.focused is control
            assert control.styles.border.bottom[0] == "double"

        assert await pilot.click("#btn_back")
        assert app.screen is not chat
