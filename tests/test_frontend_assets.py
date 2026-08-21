from pathlib import Path
import re
from xml.etree import ElementTree


ROOT = Path(__file__).resolve().parents[1]


def _relative_luminance(hex_color: str) -> float:
    channels = [int(hex_color[index : index + 2], 16) / 255 for index in (0, 2, 4)]
    linear = [
        channel / 12.92
        if channel <= 0.04045
        else ((channel + 0.055) / 1.055) ** 2.4
        for channel in channels
    ]
    return 0.2126 * linear[0] + 0.7152 * linear[1] + 0.0722 * linear[2]


def _contrast_ratio(foreground: str, background: str) -> float:
    luminances = sorted(
        (_relative_luminance(foreground), _relative_luminance(background))
    )
    return (luminances[1] + 0.05) / (luminances[0] + 0.05)


def test_brand_icon_assets_are_declared_and_reused_in_both_headers() -> None:
    index = (ROOT / "frontend" / "index.html").read_text(encoding="utf-8")
    public = ROOT / "frontend" / "public"
    app = (ROOT / "frontend" / "src" / "App.tsx").read_text(encoding="utf-8")

    assert '<link rel="icon" type="image/svg+xml" href="/favicon.svg" />' in index
    assert '<link rel="alternate icon" type="image/png" href="/favicon-32x32.png" />' in index
    assert '<link rel="apple-touch-icon" href="/apple-touch-icon.png" />' in index
    assert (public / "favicon.svg").is_file()
    assert (public / "favicon-32x32.png").is_file()
    assert (public / "apple-touch-icon.png").is_file()
    assert app.count('src="/favicon.svg"') == 2

    svg = ElementTree.parse(public / "favicon.svg").getroot()
    assert svg.attrib["width"] == "100%"
    assert svg.attrib["height"] == "100%"


def test_frontend_exposes_partial_job_state() -> None:
    app = (ROOT / "frontend" / "src" / "App.tsx").read_text(
        encoding="utf-8"
    )
    types = (ROOT / "frontend" / "src" / "types.ts").read_text(
        encoding="utf-8"
    )
    styles = (ROOT / "frontend" / "src" / "styles.css").read_text(
        encoding="utf-8"
    )

    assert '"partial"' in types
    assert 'partial: "部分成功"' in app
    assert "function jobStatusLabel" in app
    assert ".job-status.is-partial" in styles
    assert ".daily-update-state.is-partial" in styles


def test_partial_status_text_meets_normal_text_contrast() -> None:
    styles = (ROOT / "frontend" / "src" / "styles.css").read_text(
        encoding="utf-8"
    )

    warning = re.search(r"--warning:\s*#([0-9a-fA-F]{6})", styles)
    warning_soft = re.search(r"--warning-soft:\s*#([0-9a-fA-F]{6})", styles)

    assert warning is not None
    assert warning_soft is not None
    assert _contrast_ratio(warning.group(1), warning_soft.group(1)) >= 4.5
