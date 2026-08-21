from pathlib import Path
from xml.etree import ElementTree


ROOT = Path(__file__).resolve().parents[1]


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
