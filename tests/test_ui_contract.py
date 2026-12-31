import re
from pathlib import Path

from truefan_control.policy import WARM_HYSTERESIS_C


ROOT = Path(__file__).resolve().parents[1]


def read(path):
    return (ROOT / path).read_text(encoding="utf-8")


def test_dashboard_has_required_monitoring_and_percent_controls():
    html = read("app/templates/index.html")

    assert 'name="viewport"' in html
    assert "External watchdog: authoritative" in html
    assert 'id="safety-state"' in html
    assert 'id="bmc-mode"' in html
    assert 'id="duty-percent"' in html
    assert 'id="temp-max-drive"' in html
    assert 'id="temp-cpu"' in html
    assert 'id="temp-avg-drive"' in html
    assert 'id="temp-nvme"' in html
    assert 'id="drive-grid"' in html
    assert 'id="fan-grid"' in html
    assert 'id="agent-state"' in html
    assert 'id="last-refresh"' in html
    assert "token" not in html.lower()
    assert 'id="duty-slider"' in html
    assert 'min="22"' in html and 'max="100"' in html
    assert 'id="ttl-seconds"' in html
    assert 'data-profile="quiet"' in html
    assert 'data-profile="cooling"' in html
    assert 'data-profile="emergency"' in html
    assert 'id="control-result"' in html


def test_dashboard_sends_no_token_and_uses_structured_control_apis():
    javascript = read("app/static/js/dashboard.js")

    for gone in ("token", "sessionstorage", "localstorage", "authorization", "bearer"):
        assert gone not in javascript.lower()
    assert "access.writes_enabled === false" in javascript
    assert '"/api/control"' in javascript
    assert "/api/profile/" in javascript
    assert "requested_duty" in javascript
    assert "effective_duty" in javascript
    assert "controls_locked" in javascript


def test_mobile_css_prevents_390px_horizontal_overflow():
    css = read("app/static/style.css")

    assert "overflow-x: hidden" in css
    assert "max-width: 100%" in css
    assert "@media (max-width: 480px)" in css
    assert "minmax(0, 1fr)" in css


def test_hidden_attribute_beats_class_display_rules():
    # Any element with the hidden attribute must actually hide: class rules like
    # .metric{display:flex} otherwise win on specificity over the UA [hidden] default.
    # Kept as a defensive default for future data-optional elements.
    css = read("app/static/style.css")

    assert "[hidden]" in css
    assert "display: none !important" in css


def test_dashboard_formats_missing_values_and_machine_reasons_for_people():
    javascript = read("app/static/js/dashboard.js")

    assert 'replaceAll("_", " ")' in javascript
    assert "value === null || value === undefined" in javascript


def test_avg_hdd_card_replaces_board_and_is_computed_client_side():
    # The Board card (board_c often null on this BMC) was replaced by an always-
    # populated Avg HDD card computed from the drives array /status already sends.
    html = read("app/templates/index.html")
    javascript = read("app/static/js/dashboard.js")

    assert 'id="temp-avg-drive"' in html
    assert 'id="temp-board"' not in html
    # averaged over spinning drives, NVMe excluded, coloured on drive thresholds
    assert "avgDrive" in javascript
    assert "nvme" in javascript.lower()
    assert 'temperature(elements.avgDrive, "max_drive_c"' in javascript


# hermes-skills design-md/references/neon-noir.tokens.json, the colours this page uses.
NEON_NOIR = {
    "#0c070d", "#150e15", "#1d151d", "#261d26", "#322732", "#f3eaf1", "#b5a5b5", "#907e90", "#22e4ff",
    "#172c36", "#44e7ef", "#1a242b", "#ffcf5e", "#2c202b", "#fd60d9",
}


def test_page_uses_only_house_colours_and_plain_notices():
    css = read("app/static/style.css")
    colours = {value.lower() for value in re.findall(r"#[0-9a-fA-F]{3,8}\b", css)}

    assert colours <= NEON_NOIR
    # House rule: no coloured side stripe, and a notice is a plain panel with a neutral border.
    assert "border-left" not in css and "border-right" not in css
    notice = re.search(r"\.notice \{([^}]*)\}", css).group(1)
    assert "border: 1px solid var(--line)" in notice
    assert "background: var(--panel2)" in notice


def test_every_element_the_script_looks_up_exists():
    html = read("app/templates/index.html")
    ids = re.findall(r'byId\("([^"]+)"\)', read("app/static/js/dashboard.js"))

    assert ids
    assert [name for name in ids if f'id="{name}"' not in html] == []


def test_fonts_are_served_by_the_app_itself():
    css = read("app/static/style.css")
    fonts = re.findall(r'url\("(fonts/[^"]+)"\)', css)

    assert len(fonts) == 2
    assert all((ROOT / "app/static" / name).is_file() for name in fonts)
    assert "http" not in css.replace("http://www.w3.org/2000/svg", "")


def test_warm_text_uses_the_policy_hysteresis():
    assert f"const WARM_HYSTERESIS_C = {WARM_HYSTERESIS_C};" in read("app/static/js/dashboard.js")


def test_hot_lock_keeps_emergency_usable_but_never_on_an_unconfigured_install():
    javascript = read("app/static/js/dashboard.js")
    lock = javascript.split("function lockState()", 1)[1].split("function renderControls()", 1)[0]

    assert lock.index("writes_enabled === false") < lock.index('state === "hot"')
    assert lock.count("emergency: true") == 1
