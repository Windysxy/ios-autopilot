"""Comprehensive tests for v0.8-P1: intra-window occlusion pruning, 16x16 blind-spot grid,
free fg_bundle_id extraction, TreeSnapshot/EvidenceReceipt models, and --state cache metadata.
"""

from __future__ import annotations

from typing import Any

from ios_autopilot.models import Bounds, EvidenceReceipt, TreeSnapshot, UIElement
from ios_autopilot.ui_tree import (
    _bounds_iou,
    _effective_opaque_rect,
    _surface_uncovered_ratio,
    format_tree_text,
    load_element_cache,
    parse_axe_json,
    parse_wda_xml,
    save_element_cache,
)


# ---------------------------------------------------------------------------
# 1. Layer 1: Deterministic system opaque roles & 100% self-preservation
# ---------------------------------------------------------------------------


def test_layer1_sheet_alert_keyboard_prune_behind_and_preserve_inside_wda() -> None:
    xml = """<?xml version="1.0" encoding="UTF-8"?>
    <AppiumAUT>
      <XCUIElementTypeApplication name="ShopApp" bundleId="com.example.shop" width="393" height="852" x="0" y="0">
        <XCUIElementTypeWindow width="393" height="852" x="0" y="0">
          <!-- Underlying screen buttons -->
          <XCUIElementTypeButton label="TopVisibleBtn" x="20" y="120" width="140" height="44" enabled="true" accessible="true"/>
          <XCUIElementTypeButton label="CoveredBySheet" x="20" y="500" width="140" height="44" enabled="true" accessible="true"/>
          <XCUIElementTypeButton label="CoveredByAlert" x="120" y="340" width="150" height="44" enabled="true" accessible="true"/>
          <XCUIElementTypeButton label="CoveredByKeyboard" x="20" y="700" width="140" height="44" enabled="true" accessible="true"/>

          <!-- System Sheet covering y=440..852 -->
          <XCUIElementTypeSheet label="Options" x="0" y="440" width="393" height="412" enabled="true">
            <XCUIElementTypeButton label="SheetConfirm" x="20" y="480" width="353" height="48" enabled="true" accessible="true"/>
            <XCUIElementTypeButton label="SheetBehindKeyboard" x="20" y="680" width="353" height="48" enabled="true" accessible="true"/>
          </XCUIElementTypeSheet>

          <!-- System Alert covering y=300..420 -->
          <XCUIElementTypeAlert label="Warning" x="46" y="300" width="300" height="120" enabled="true">
            <XCUIElementTypeButton label="AlertOK" x="180" y="360" width="120" height="44" enabled="true" accessible="true"/>
          </XCUIElementTypeAlert>

          <!-- System Keyboard covering y=580..852 -->
          <XCUIElementTypeKeyboard x="0" y="580" width="393" height="272" enabled="true">
            <XCUIElementTypeKey label="A" x="10" y="640" width="36" height="42" enabled="true" accessible="true"/>
          </XCUIElementTypeKeyboard>
        </XCUIElementTypeWindow>
      </XCUIElementTypeApplication>
    </AppiumAUT>
    """
    snap = parse_wda_xml(xml, udid="p1-l1-wda")
    labels = [el.label for el in snap.elements]

    # Underlying unobstructed top button survives
    assert "TopVisibleBtn" in labels
    # Buttons inside Sheet / Alert / Keyboard are NEVER occluded by their own container
    assert "SheetConfirm" in labels
    assert "AlertOK" in labels
    assert "A" in labels
    # Buttons behind Sheet / Alert / Keyboard ARE pruned
    assert "CoveredBySheet" not in labels
    assert "CoveredByAlert" not in labels
    assert "CoveredByKeyboard" not in labels
    # Sheet button covered by higher-Z Keyboard IS pruned
    assert "SheetBehindKeyboard" not in labels


def test_layer1_modal_attribute_and_axe_json_occlusion() -> None:
    axe_tree: dict[str, Any] = {
        "type": "Application",
        "bundleId": "com.example.modal",
        "frame": {"x": 0, "y": 0, "width": 393, "height": 852},
        "children": [
            {
                "type": "Window",
                "frame": {"x": 0, "y": 0, "width": 393, "height": 852},
                "children": [
                    {
                        "type": "Button",
                        "AXLabel": "BackgroundAboveModal",
                        "frame": {"x": 20, "y": 100, "width": 160, "height": 44},
                    },
                    {
                        "type": "Button",
                        "AXLabel": "BackgroundBehindModal",
                        "frame": {"x": 80, "y": 380, "width": 160, "height": 44},
                    },
                    {
                        "type": "Other",
                        "accessibilityViewIsModal": True,
                        "frame": {"x": 30, "y": 280, "width": 333, "height": 260},
                        "children": [
                            {
                                "type": "Button",
                                "AXLabel": "ModalAction",
                                "frame": {"x": 60, "y": 460, "width": 273, "height": 44},
                            }
                        ],
                    },
                ],
            }
        ],
    }
    snap = parse_axe_json(axe_tree, udid="p1-l1-axe")
    labels = [el.label for el in snap.elements]
    assert "BackgroundAboveModal" in labels
    assert "ModalAction" in labels
    assert "BackgroundBehindModal" not in labels


def test_layer1_navbar_tabbar_and_2pt_inset_margin() -> None:
    xml = """<?xml version="1.0" encoding="UTF-8"?>
    <AppiumAUT>
      <XCUIElementTypeApplication width="393" height="852" x="0" y="0">
        <XCUIElementTypeWindow width="393" height="852" x="0" y="0">
          <XCUIElementTypeScrollView x="0" y="0" width="393" height="852" enabled="true">
            <!-- Scrolled behind NavigationBar (0..96), center y=52 <= 94 -> PRUNED -->
            <XCUIElementTypeCell label="RowUnderNav" x="0" y="30" width="393" height="44" enabled="true" accessible="true"/>
            <!-- Top touches NavigationBar.bottom (y=96), center y=118 > 94 -> KEPT -->
            <XCUIElementTypeCell label="RowTouchingNav" x="0" y="96" width="393" height="44" enabled="true" accessible="true"/>
            <!-- Thin row starting at y=94 (within 2pt inset margin, center y=96 > 94) -> KEPT -->
            <XCUIElementTypeButton label="EdgeButtonAtNavBottom" x="16" y="94" width="120" height="4" enabled="true" accessible="true"/>
            <!-- Normal visible row -->
            <XCUIElementTypeCell label="RowMiddle" x="0" y="300" width="393" height="44" enabled="true" accessible="true"/>
            <!-- Bottom touches TabBar.y (769), center y=747 < 771 -> KEPT -->
            <XCUIElementTypeCell label="RowTouchingTab" x="0" y="725" width="393" height="44" enabled="true" accessible="true"/>
            <!-- Scrolled under TabBar (769..852), center y=812 >= 771 -> PRUNED -->
            <XCUIElementTypeCell label="RowUnderTab" x="0" y="790" width="393" height="44" enabled="true" accessible="true"/>
          </XCUIElementTypeScrollView>

          <XCUIElementTypeNavigationBar label="Catalog" x="0" y="0" width="393" height="96" enabled="true">
            <XCUIElementTypeButton label="NavBack" x="8" y="48" width="80" height="40" enabled="true" accessible="true"/>
          </XCUIElementTypeNavigationBar>

          <XCUIElementTypeTabBar x="0" y="769" width="393" height="83" enabled="true">
            <XCUIElementTypeButton label="TabHome" x="16" y="780" width="80" height="44" enabled="true" accessible="true"/>
          </XCUIElementTypeTabBar>
        </XCUIElementTypeWindow>
      </XCUIElementTypeApplication>
    </AppiumAUT>
    """
    snap = parse_wda_xml(xml, udid="p1-inset")
    labels = [el.label for el in snap.elements]

    assert "NavBack" in labels
    assert "TabHome" in labels
    assert "RowTouchingNav" in labels
    assert "EdgeButtonAtNavBottom" in labels
    assert "RowMiddle" in labels
    assert "RowTouchingTab" in labels

    assert "RowUnderNav" not in labels
    assert "RowUnderTab" not in labels

    # Tiny/collapsed rects safely return None from _effective_opaque_rect
    assert _effective_opaque_rect(Bounds(0, 0, 4, 4)) is None
    assert _effective_opaque_rect(Bounds(0, 0, 10, 3)) is None
    assert _effective_opaque_rect(Bounds(0, 0, 393, 96)) == (2.0, 2.0, 391.0, 94.0)


def test_hidden_or_ghost_occluder_does_not_prune_visible_elements() -> None:
    xml = """<?xml version="1.0" encoding="UTF-8"?>
    <AppiumAUT>
      <XCUIElementTypeApplication width="393" height="852" x="0" y="0">
        <XCUIElementTypeWindow width="393" height="852" x="0" y="0">
          <XCUIElementTypeButton label="ActiveBtn" x="40" y="400" width="160" height="44" enabled="true" accessible="true"/>
          <!-- Hidden Sheet with alpha=0 must NOT occlude ActiveBtn -->
          <XCUIElementTypeSheet label="HiddenSheet" x="0" y="300" width="393" height="552" alpha="0" enabled="true"/>
          <!-- Pushed-out SwiftUI ghost Sheet with negative x must NOT occlude ActiveBtn -->
          <XCUIElementTypeSheet label="GhostSheet" x="-100" y="300" width="393" height="552" enabled="true"/>
        </XCUIElementTypeWindow>
      </XCUIElementTypeApplication>
    </AppiumAUT>
    """
    snap = parse_wda_xml(xml, udid="p1-hidden-occ")
    labels = [el.label for el in snap.elements]
    assert "ActiveBtn" in labels


# ---------------------------------------------------------------------------
# 2. Layer 2: R2-1 Transparent Onboarding Counterexample vs Real Pushed Page
# ---------------------------------------------------------------------------


def test_r2_1_transparent_swiftui_onboarding_overlay_does_not_prune_product_list() -> None:
    # Variation A: Direct full-screen (85% height) transparent SwiftUI Other overlay with [X] and [跳过]
    xml_flat = """<?xml version="1.0" encoding="UTF-8"?>
    <AppiumAUT>
      <XCUIElementTypeApplication width="393" height="852" x="0" y="0">
        <XCUIElementTypeWindow width="393" height="852" x="0" y="0">
          <!-- Lower-Z sibling: product list page -->
          <XCUIElementTypeOther x="0" y="0" width="393" height="852" enabled="true">
            <XCUIElementTypeScrollView x="0" y="96" width="393" height="756" enabled="true">
              <XCUIElementTypeButton label="Product Alpha" x="16" y="140" width="361" height="80" enabled="true" accessible="true"/>
              <XCUIElementTypeButton label="Product Beta" x="16" y="240" width="361" height="80" enabled="true" accessible="true"/>
              <XCUIElementTypeButton label="Product Gamma" x="16" y="420" width="361" height="80" enabled="true" accessible="true"/>
            </XCUIElementTypeScrollView>
          </XCUIElementTypeOther>

          <!-- Higher-Z sibling: transparent SwiftUI onboarding overlay spanning 85% height -->
          <XCUIElementTypeOther x="0" y="60" width="393" height="724" enabled="true">
            <XCUIElementTypeButton label="X" x="340" y="68" width="40" height="40" enabled="true" accessible="true"/>
            <XCUIElementTypeButton label="跳过" x="296" y="732" width="80" height="44" enabled="true" accessible="true"/>
          </XCUIElementTypeOther>
        </XCUIElementTypeWindow>
      </XCUIElementTypeApplication>
    </AppiumAUT>
    """
    snap_flat = parse_wda_xml(xml_flat, udid="p1-r2-1-flat")
    labels_flat = [el.label for el in snap_flat.elements]
    assert "Product Alpha" in labels_flat
    assert "Product Beta" in labels_flat
    assert "Product Gamma" in labels_flat
    assert "X" in labels_flat
    assert "跳过" in labels_flat

    # Variation B: Nested SwiftUI ZStack -> VStack transparent wrapper (AXe JSON)
    axe_nested: dict[str, Any] = {
        "type": "Application",
        "frame": {"x": 0, "y": 0, "width": 393, "height": 852},
        "children": [
            {
                "type": "Window",
                "frame": {"x": 0, "y": 0, "width": 393, "height": 852},
                "children": [
                    {
                        "type": "Other",
                        "frame": {"x": 0, "y": 0, "width": 393, "height": 852},
                        "children": [
                            {
                                "type": "Button",
                                "AXLabel": "Buy Shoes",
                                "frame": {"x": 16, "y": 200, "width": 360, "height": 64},
                            },
                            {
                                "type": "Button",
                                "AXLabel": "Buy Hat",
                                "frame": {"x": 16, "y": 400, "width": 360, "height": 64},
                            },
                        ],
                    },
                    {
                        "type": "Other",
                        "frame": {"x": 0, "y": 0, "width": 393, "height": 852},
                        "children": [
                            {
                                "type": "Group",
                                "frame": {"x": 0, "y": 60, "width": 393, "height": 724},
                                "children": [
                                    {
                                        "type": "Button",
                                        "AXLabel": "X",
                                        "frame": {"x": 340, "y": 68, "width": 40, "height": 40},
                                    },
                                    {
                                        "type": "Button",
                                        "AXLabel": "跳过",
                                        "frame": {"x": 296, "y": 732, "width": 80, "height": 44},
                                    },
                                ],
                            }
                        ],
                    },
                ],
            }
        ],
    }
    snap_nested = parse_axe_json(axe_nested, udid="p1-r2-1-nested")
    labels_nested = [el.label for el in snap_nested.elements]
    assert "Buy Shoes" in labels_nested
    assert "Buy Hat" in labels_nested
    assert "X" in labels_nested
    assert "跳过" in labels_nested


def test_layer2_pushed_fullscreen_detail_page_prunes_lower_page_scrollview_and_navbar() -> None:
    # Branch (a): Pushed full-screen detail page with ScrollView >= 40% screen area
    xml_scroll = """<?xml version="1.0" encoding="UTF-8"?>
    <AppiumAUT>
      <XCUIElementTypeApplication width="393" height="852" x="0" y="0">
        <XCUIElementTypeWindow width="393" height="852" x="0" y="0">
          <!-- Covered lower full-screen list page -->
          <XCUIElementTypeOther x="0" y="0" width="393" height="852" enabled="true">
            <XCUIElementTypeScrollView x="0" y="96" width="393" height="756" enabled="true">
              <XCUIElementTypeButton label="CoveredListItem1" x="16" y="150" width="361" height="50" enabled="true" accessible="true"/>
              <XCUIElementTypeButton label="CoveredListItem2" x="16" y="300" width="361" height="50" enabled="true" accessible="true"/>
            </XCUIElementTypeScrollView>
          </XCUIElementTypeOther>

          <!-- Higher-Z pushed full-screen detail page (IoU=1.0, area=100%, ScrollView=88%) -->
          <XCUIElementTypeOther x="0" y="0" width="393" height="852" enabled="true">
            <XCUIElementTypeScrollView x="0" y="96" width="393" height="756" enabled="true">
              <XCUIElementTypeStaticText label="Detail Title" x="16" y="120" width="240" height="30" enabled="true"/>
              <XCUIElementTypeButton label="Add To Cart" x="16" y="720" width="361" height="50" enabled="true" accessible="true"/>
            </XCUIElementTypeScrollView>
          </XCUIElementTypeOther>
        </XCUIElementTypeWindow>
      </XCUIElementTypeApplication>
    </AppiumAUT>
    """
    snap_scroll = parse_wda_xml(xml_scroll, udid="p1-l2-scroll")
    labels_scroll = [el.label for el in snap_scroll.elements]
    assert "Detail Title" in labels_scroll
    assert "Add To Cart" in labels_scroll
    assert "CoveredListItem1" not in labels_scroll
    assert "CoveredListItem2" not in labels_scroll

    # Branch (b): Pushed full-screen page with independent NavigationBar descendant (AXe JSON)
    axe_nav: dict[str, Any] = {
        "type": "Application",
        "frame": {"x": 0, "y": 0, "width": 393, "height": 852},
        "children": [
            {
                "type": "Window",
                "frame": {"x": 0, "y": 0, "width": 393, "height": 852},
                "children": [
                    {
                        "type": "Other",
                        "frame": {"x": 0, "y": 0, "width": 393, "height": 852},
                        "children": [
                            {
                                "type": "Button",
                                "AXLabel": "OldPageBtn",
                                "frame": {"x": 20, "y": 300, "width": 200, "height": 48},
                            }
                        ],
                    },
                    {
                        "type": "Other",
                        "frame": {"x": 0, "y": 0, "width": 393, "height": 852},
                        "children": [
                            {
                                "type": "NavigationBar",
                                "AXLabel": "Settings",
                                "frame": {"x": 0, "y": 0, "width": 393, "height": 96},
                                "children": [
                                    {
                                        "type": "Button",
                                        "AXLabel": "Back",
                                        "frame": {"x": 8, "y": 50, "width": 70, "height": 40},
                                    }
                                ],
                            },
                            {
                                "type": "Button",
                                "AXLabel": "SaveSettings",
                                "frame": {"x": 20, "y": 300, "width": 200, "height": 48},
                            },
                        ],
                    },
                ],
            }
        ],
    }
    snap_nav = parse_axe_json(axe_nav, udid="p1-l2-nav")
    labels_nav = [el.label for el in snap_nav.elements]
    assert "Back" in labels_nav
    assert "SaveSettings" in labels_nav
    assert "OldPageBtn" not in labels_nav

    # Branch (c): Direct meaningful child elements summing >= 35% screen area
    xml_direct = """<?xml version="1.0" encoding="UTF-8"?>
    <AppiumAUT>
      <XCUIElementTypeApplication width="393" height="852" x="0" y="0">
        <XCUIElementTypeWindow width="393" height="852" x="0" y="0">
          <XCUIElementTypeOther x="0" y="0" width="393" height="852" enabled="true">
            <XCUIElementTypeButton label="CoveredHomeBtn" x="20" y="400" width="200" height="48" enabled="true" accessible="true"/>
          </XCUIElementTypeOther>
          <XCUIElementTypeOther x="0" y="0" width="393" height="852" enabled="true">
            <XCUIElementTypeImage label="HeroBanner" x="0" y="0" width="393" height="360" enabled="true"/>
            <XCUIElementTypeButton label="Continue" x="16" y="740" width="361" height="50" enabled="true" accessible="true"/>
          </XCUIElementTypeOther>
        </XCUIElementTypeWindow>
      </XCUIElementTypeApplication>
    </AppiumAUT>
    """
    snap_direct = parse_wda_xml(xml_direct, udid="p1-l2-direct")
    labels_direct = [el.label for el in snap_direct.elements]
    assert "HeroBanner" in labels_direct
    assert "Continue" in labels_direct
    assert "CoveredHomeBtn" not in labels_direct

    assert _bounds_iou(Bounds(0, 0, 393, 852), Bounds(0, 0, 393, 852)) == 1.0
    assert _bounds_iou(Bounds(0, 0, 100, 100), Bounds(200, 200, 100, 100)) == 0.0


# ---------------------------------------------------------------------------
# 3. 16x16 Spatial Coverage Blind-Spot Grid & Unlabeled Icons Warning
# ---------------------------------------------------------------------------


def test_blind_spot_grid_flags_sparse_mtkview_and_webview() -> None:
    # Sparse MTKView game canvas with a tiny HUD pause button
    xml_mtk = """<?xml version="1.0" encoding="UTF-8"?>
    <AppiumAUT>
      <XCUIElementTypeApplication width="393" height="852" x="0" y="0">
        <XCUIElementTypeWindow width="393" height="852" x="0" y="0">
          <XCUIElementTypeOther name="MTKView" x="0" y="0" width="393" height="852" enabled="true">
            <XCUIElementTypeButton label="Pause" x="340" y="44" width="40" height="40" enabled="true" accessible="true"/>
            <XCUIElementTypeStaticText label="Score 100" x="16" y="48" width="100" height="24" enabled="true"/>
            <XCUIElementTypeButton label="Audio" x="290" y="44" width="40" height="40" enabled="true" accessible="true"/>
          </XCUIElementTypeOther>
        </XCUIElementTypeWindow>
      </XCUIElementTypeApplication>
    </AppiumAUT>
    """
    snap_mtk = parse_wda_xml(xml_mtk, udid="p1-mtk")
    opaque_warns = [w for w in snap_mtk.warnings if w.startswith("opaque_ui_surface:")]
    assert len(opaque_warns) == 1
    assert "%" in opaque_warns[0]
    assert "16x16" in opaque_warns[0]

    # Sparse WebView in AXe JSON (even with no label on the WebView node itself)
    axe_web: dict[str, Any] = {
        "type": "Application",
        "frame": {"x": 0, "y": 0, "width": 393, "height": 852},
        "children": [
            {
                "type": "Window",
                "frame": {"x": 0, "y": 0, "width": 393, "height": 852},
                "children": [
                    {
                        "type": "NavigationBar",
                        "AXLabel": "Browser",
                        "frame": {"x": 0, "y": 0, "width": 393, "height": 96},
                        "children": [
                            {"type": "Button", "AXLabel": "Reload", "frame": {"x": 340, "y": 50, "width": 40, "height": 40}}
                        ],
                    },
                    {
                        "type": "WebView",
                        "frame": {"x": 0, "y": 96, "width": 393, "height": 756},
                        "children": [
                            {"type": "Button", "AXLabel": "Play", "frame": {"x": 150, "y": 400, "width": 90, "height": 44}},
                            {"type": "StaticText", "AXLabel": "Loading", "frame": {"x": 150, "y": 460, "width": 90, "height": 24}},
                        ],
                    },
                ],
            }
        ],
    }
    snap_web = parse_axe_json(axe_web, udid="p1-web-sparse")
    assert any(w.startswith("opaque_ui_surface:") and "%" in w for w in snap_web.warnings)


def test_blind_spot_grid_does_not_falsely_flag_well_populated_webview() -> None:
    # WebView covering (0, 96, 393, 756) populated with 8 full-width article rows covering >75% of cells
    rows_xml = "\n".join(
        f'<XCUIElementTypeStaticText label="Article Row {i}" x="10" y="{104 + i * 90}" width="373" height="78" enabled="true"/>'
        for i in range(8)
    )
    xml_rich = f"""<?xml version="1.0" encoding="UTF-8"?>
    <AppiumAUT>
      <XCUIElementTypeApplication width="393" height="852" x="0" y="0">
        <XCUIElementTypeWindow width="393" height="852" x="0" y="0">
          <XCUIElementTypeWebView label="News" x="0" y="96" width="393" height="756" enabled="true">
            {rows_xml}
          </XCUIElementTypeWebView>
        </XCUIElementTypeWindow>
      </XCUIElementTypeApplication>
    </AppiumAUT>
    """
    snap_rich = parse_wda_xml(xml_rich, udid="p1-web-rich")
    assert not any("opaque_ui_surface" in w for w in snap_rich.warnings)

    # Direct math check on _surface_uncovered_ratio
    ratio_full = _surface_uncovered_ratio(Bounds(0, 0, 160, 160), [Bounds(0, 0, 160, 160)], 160, 160)
    assert ratio_full == 0.0
    ratio_half = _surface_uncovered_ratio(Bounds(0, 0, 160, 160), [Bounds(0, 0, 160, 80)], 160, 160)
    assert ratio_half == 0.5


def test_unlabeled_icons_only_warning_threshold() -> None:
    xml_3_unlabeled = """<?xml version="1.0" encoding="UTF-8"?>
    <AppiumAUT>
      <XCUIElementTypeApplication width="393" height="852" x="0" y="0">
        <XCUIElementTypeWindow width="393" height="852" x="0" y="0">
          <XCUIElementTypeButton x="16" y="780" width="44" height="44" enabled="true" accessible="true"/>
          <XCUIElementTypeButton x="120" y="780" width="44" height="44" enabled="true" accessible="true"/>
          <XCUIElementTypeButton x="224" y="780" width="44" height="44" enabled="true" accessible="true"/>
          <XCUIElementTypeStaticText label="Home" x="16" y="100" width="100" height="28" enabled="true"/>
        </XCUIElementTypeWindow>
      </XCUIElementTypeApplication>
    </AppiumAUT>
    """
    snap_3 = parse_wda_xml(xml_3_unlabeled, udid="p1-icons-3")
    assert any(w.startswith("unlabeled_icons_only:") for w in snap_3.warnings)

    xml_2_unlabeled = """<?xml version="1.0" encoding="UTF-8"?>
    <AppiumAUT>
      <XCUIElementTypeApplication width="393" height="852" x="0" y="0">
        <XCUIElementTypeWindow width="393" height="852" x="0" y="0">
          <XCUIElementTypeButton x="16" y="780" width="44" height="44" enabled="true" accessible="true"/>
          <XCUIElementTypeButton x="120" y="780" width="44" height="44" enabled="true" accessible="true"/>
          <XCUIElementTypeButton label="Profile" x="224" y="780" width="44" height="44" enabled="true" accessible="true"/>
          <XCUIElementTypeStaticText label="Home" x="16" y="100" width="100" height="28" enabled="true"/>
        </XCUIElementTypeWindow>
      </XCUIElementTypeApplication>
    </AppiumAUT>
    """
    snap_2 = parse_wda_xml(xml_2_unlabeled, udid="p1-icons-2")
    assert not any("unlabeled_icons_only" in w for w in snap_2.warnings)


# ---------------------------------------------------------------------------
# 4. Free fg_bundle_id, [state=...] formatting, cache metadata, EvidenceReceipt
# ---------------------------------------------------------------------------


def test_free_fg_bundle_id_extraction_wda_and_axe() -> None:
    xml_bundle_attr = """
    <AppiumAUT>
      <XCUIElementTypeApplication name="Settings" bundleId="com.apple.Preferences" width="393" height="852" x="0" y="0">
        <XCUIElementTypeWindow width="393" height="852" x="0" y="0">
          <XCUIElementTypeStaticText label="General" x="20" y="120" width="100" height="24"/>
        </XCUIElementTypeWindow>
      </XCUIElementTypeApplication>
    </AppiumAUT>
    """
    snap1 = parse_wda_xml(xml_bundle_attr, udid="p1-bid-1")
    assert snap1.fg_bundle_id == "com.apple.Preferences"
    assert snap1.to_dict()["fg_bundle_id"] == "com.apple.Preferences"

    xml_name_bundle = """
    <AppiumAUT>
      <XCUIElementTypeApplication name="com.sxy.IslandHome" width="393" height="852" x="0" y="0">
        <XCUIElementTypeWindow width="393" height="852" x="0" y="0">
          <XCUIElementTypeStaticText label="Dashboard" x="20" y="120" width="120" height="24"/>
        </XCUIElementTypeWindow>
      </XCUIElementTypeApplication>
    </AppiumAUT>
    """
    snap2 = parse_wda_xml(xml_name_bundle, udid="p1-bid-2")
    assert snap2.fg_bundle_id == "com.sxy.IslandHome"

    xml_plain_name = """
    <AppiumAUT>
      <XCUIElementTypeApplication name="Settings" width="393" height="852" x="0" y="0">
        <XCUIElementTypeWindow width="393" height="852" x="0" y="0">
          <XCUIElementTypeStaticText label="General" x="20" y="120" width="100" height="24"/>
        </XCUIElementTypeWindow>
      </XCUIElementTypeApplication>
    </AppiumAUT>
    """
    snap3 = parse_wda_xml(xml_plain_name, udid="p1-bid-3")
    assert snap3.fg_bundle_id is None
    assert "fg_bundle_id" not in snap3.to_dict()

    # AXe JSON: bundleId, bundle_id, and AXUniqueId fallback
    for key, val in [
        ("bundleId", "com.apple.mobilesafari"),
        ("bundle_id", "com.example.demo"),
        ("AXUniqueId", "com.example.axuid"),
    ]:
        raw = {
            "type": "Application",
            key: val,
            "frame": {"x": 0, "y": 0, "width": 393, "height": 852},
            "children": [
                {"type": "StaticText", "AXLabel": "Hello", "frame": {"x": 20, "y": 100, "width": 100, "height": 24}}
            ],
        }
        snap_axe = parse_axe_json(raw, udid=f"p1-axe-{key}")
        assert snap_axe.fg_bundle_id == val


def test_format_tree_text_state_id_and_save_element_cache_metadata() -> None:
    snap = TreeSnapshot(
        udid="p1-state-cache-udid",
        backend="wda",
        screen_width=393,
        screen_height=852,
        elements=[
            UIElement(index=1, role="Button", label="Login", bounds=Bounds(20, 400, 353, 48), interactive=True)
        ],
        total_raw_nodes=12,
        window_count=2,
        elapsed_ms=42.0,
        state_id="st_a1b2c3d4",
        fg_bundle_id="com.example.app",
        stream_frame_id="frm_0099",
    )

    text = format_tree_text(snap)
    first_line = text.splitlines()[0]
    assert first_line.endswith(" [state=st_a1b2c3d4]")

    snap_dict = snap.to_dict()
    assert snap_dict["state_id"] == "st_a1b2c3d4"
    assert snap_dict["fg_bundle_id"] == "com.example.app"
    assert snap_dict["stream_frame_id"] == "frm_0099"

    # When state_id is None, header line does not include [state=...]
    snap_no_state = TreeSnapshot(udid="p1-no-state", backend="wda", screen_width=393, screen_height=852)
    assert "[state=" not in format_tree_text(snap_no_state).splitlines()[0]
    assert "state_id" not in snap_no_state.to_dict()
    assert "stream_frame_id" not in snap_no_state.to_dict()

    # save_element_cache persists all --state metadata and respects session isolation
    save_element_cache(snap, mode="full", session="sess_p1")
    loaded = load_element_cache("p1-state-cache-udid", session="sess_p1")
    assert loaded is not None
    assert loaded["state_id"] == "st_a1b2c3d4"
    assert loaded["fg_bundle_id"] == "com.example.app"
    assert loaded["window_count"] == 2
    assert loaded["screen_size"] == [393, 852]
    assert loaded["stream_frame_id"] == "frm_0099"
    assert loaded["session"] == "sess_p1"


def test_evidence_receipt_model_and_to_dict() -> None:
    receipt = EvidenceReceipt(
        ok=True,
        bundle_id="com.example.app",
        ui_verified={"matched": True, "label": "Dashboard"},
        process_health={"running": True, "pid": 4321},
        visual_health={"blank": False, "entropy": 5.2},
        verdict="pass",
        reasons=[],
        elapsed_ms=123.456,
    )
    d = receipt.to_dict()
    assert d == {
        "ok": True,
        "bundle_id": "com.example.app",
        "ui_verified": {"matched": True, "label": "Dashboard"},
        "process_health": {"running": True, "pid": 4321},
        "visual_health": {"blank": False, "entropy": 5.2},
        "verdict": "pass",
        "reasons": [],
        "elapsed_ms": 123.5,
    }
