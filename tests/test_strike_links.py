"""Tests for Shareable Strike Links (v3.3.0 UI parity).

Pins the ?pane=&target=&tool=&ports= contract between the copy control, the
one-shot prefill applier (post-catalog, pre-sweep), the allowlist/caps, the
delegated click wiring, the real control IDs in public/index.html, plus the
v3.3.0 UI version unification.
"""

from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
HTML = (REPO / "public" / "index.html").read_text()


def test_share_button_present_and_wired():
    assert 'id="btnCopyStrikeLink"' in HTML
    assert 'aria-label="Copy shareable strike link"' in HTML
    assert "getElementById('btnCopyStrikeLink')" in HTML
    assert "copyStrikeLink(this)" in HTML


def test_oneshot_applier_runs_before_boot_sweep():
    assert "function applyStrikeFromURL()" in HTML
    assert "function copyStrikeLink(" in HTML
    assert "__strikeLinkConsumed" in HTML
    assert "applyStrikeFromURL();" in HTML
    prefill = HTML.index("applyStrikeFromURL();")
    boot = HTML.index("runFullStrike();")
    assert 0 < prefill < boot


def test_values_validated_and_capped():
    assert "STRIKE_PANES.indexOf(p)" in HTML
    assert "selectOptionIfAllowed('toolSelect'" in HTML
    assert "/^[0-9,\\s-]{1,120}$/" in HTML
    assert ".slice(0, 253)" in HTML


def test_serialized_ids_exist_in_html():
    for cid in ("targetInput", "toolSelect", "portsInput",
                "btnCopyStrikeLink", "btnRunStrike", "cmdBox"):
        assert f'id="{cid}"' in HTML, f"missing control {cid}"
    for pane in ("overview", "headers", "entropy"):
        assert f'data-tab="{pane}"' in HTML, f"missing pane {pane}"


def test_no_new_innerhtml_sinks():
    assert HTML.count("innerHTML") == 0


def test_ui_version_unified_to_runtime():
    assert "HexStrike Security Arsenal v3.3" in HTML
    assert "HexStrike Security Arsenal v3.2" not in HTML
