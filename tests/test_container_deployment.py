from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]


def test_container_shell_scripts_are_normalized_to_lf() -> None:
    init_script = ROOT / "scripts" / "container-init.sh"
    attributes = ROOT / ".gitattributes"

    assert b"\r\n" not in init_script.read_bytes()
    assert attributes.is_file()
    assert "*.sh text eol=lf" in attributes.read_text(encoding="utf-8")
