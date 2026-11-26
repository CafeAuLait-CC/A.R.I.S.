from pathlib import Path


def field_script() -> str:
    """Share the existing typed parameter form without another browser asset URL."""
    return (Path(__file__).with_name("static") / "policy-fields.js").read_text()
