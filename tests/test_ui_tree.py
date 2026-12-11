"""Tests for WDA XML & AXe JSON parsing, ghost-node pruning, and element caching."""

from __future__ import annotations

from ios_autopilot.ui_tree import (
    format_tree_text,
    load_element_cache,
    parse_axe_json,
    parse_wda_xml,
    save_element_cache,
)

SAMPLE_WDA_XML = """<?xml version="1.0" encoding="UTF-8"?>
<AppiumAUT>
  <XCUIElementTypeApplication name="Countries" width="393" height="852" x="0" y="0" enabled="true">
    <XCUIElementTypeWindow width="393" height="852" x="0" y="0" enabled="true">
      <!-- SwiftUI NavigationStack pushed-out list screen ghost nodes at negative X -->
      <XCUIElementTypeButton name="row_france" label="France" x="-104" y="210" width="393" height="44" enabled="true" accessible="true"/>
      <XCUIElementTypeStaticText name="Paris" label="Paris" x="-90" y="220" width="80" height="20" enabled="true" accessible="true"/>
      <!-- Active Detail screen visible elements -->
      <XCUIElementTypeButton name="BackButton" label="Countries" x="8" y="54" width="90" height="44" enabled="true" accessible="true"/>
      <XCUIElementTypeStaticText name="detail_capital" label="Tokyo" x="20" y="180" width="120" height="28" enabled="true" accessible="true"/>
      <XCUIElementTypeStaticText name="detail_currency" label="JPY" x="20" y="220" width="80" height="24" enabled="true" accessible="true"/>
      <!-- Offscreen below bottom -->
      <XCUIElementTypeButton name="far_below" label="Hidden" x="20" y="960" width="100" height="44" enabled="true" accessible="true"/>
    </XCUIElementTypeWindow>
  </XCUIElementTypeApplication>
</AppiumAUT>
"""


def test_parse_wda_xml_filters_swiftui_negative_x_ghosts() -> None:
    snap = parse_wda_xml(SAMPLE_WDA_XML, udid="test-wda-1")
    assert snap.screen_width == 393
    assert snap.screen_height == 852
    assert snap.ghost_nodes_filtered == 2
    labels = [el.label for el in snap.elements]
    assert "France" not in labels
    assert "Paris" not in labels
    assert "Hidden" not in labels
    assert labels == ["Countries", "Tokyo", "JPY"]
    assert snap.elements[0].identifier == "BackButton"
    assert snap.elements[0].interactive is True
    assert snap.elements[1].identifier == "detail_capital"
    assert snap.elements[1].interactive is False


def test_parse_wda_xml_interactive_only_and_include_offscreen() -> None:
    snap_i = parse_wda_xml(SAMPLE_WDA_XML, udid="test-wda-2", interactive_only=True)
    assert [el.label for el in snap_i.elements] == ["Countries"]

    snap_all = parse_wda_xml(SAMPLE_WDA_XML, udid="test-wda-2", include_offscreen=True)
    labels = [el.label for el in snap_all.elements]
    assert "France" in labels
    assert "Hidden" in labels


def test_parse_axe_json_envelope_and_ghost_pruning() -> None:
    axe_resp = {
        "command": "describe-ui",
        "data": {
            "result": [
                {
                    "type": "Application",
                    "AXLabel": "Countries",
                    "frame": {"x": 0, "y": 0, "width": 402, "height": 874},
                    "children": [
                        {
                            "type": "Button",
                            "AXLabel": "OldListRow",
                            "AXUniqueId": "row_old",
                            "frame": {"x": -120, "y": 200, "width": 360, "height": 44},
                            "enabled": True,
                        },
                        {
                            "type": "SearchField",
                            "AXLabel": "Search",
                            "AXUniqueId": "countries.search",
                            "AXValue": "Japan",
                            "frame": {"x": 16, "y": 100, "width": 370, "height": 36},
                            "enabled": True,
                        },
                        {
                            "type": "StaticText",
                            "AXLabel": "Tokyo",
                            "frame": {"x": 20, "y": 240, "width": 100, "height": 24},
                            "enabled": True,
                        },
                    ],
                }
            ]
        },
    }

    snap = parse_axe_json(axe_resp, udid="sim-axe-1", elapsed_ms=151.4)
    assert snap.screen_width == 402
    assert snap.screen_height == 874
    assert snap.ghost_nodes_filtered == 1
    assert len(snap.elements) == 2
    assert snap.elements[0].role == "SearchField"
    assert snap.elements[0].identifier == "countries.search"
    assert snap.elements[0].value == "Japan"
    assert snap.elements[0].interactive is True
    assert snap.elements[1].label == "Tokyo"

    text = format_tree_text(snap)
    assert "ghosts_filtered=1" in text
    assert "[1] SearchField 'Search' id=countries.search val='Japan'" in text


def test_blind_spot_warning_and_cache_roundtrip() -> None:
    empty_xml = '<XCUIElementTypeApplication width="393" height="852" x="0" y="0"/>'
    snap = parse_wda_xml(empty_xml, udid="cache-test-udid")
    assert any("opaque_ui_surface" in w for w in snap.warnings)

    save_element_cache(snap)
    loaded = load_element_cache("cache-test-udid")
    assert loaded is not None
    assert loaded["udid"] == "cache-test-udid"
    assert loaded["screen"] == {"width": 393, "height": 852}
