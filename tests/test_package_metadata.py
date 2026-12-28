import tomllib
from pathlib import Path


def test_license_files_exist():
    root = Path(__file__).resolve().parents[1]
    with (root / "pyproject.toml").open("rb") as config:
        license_patterns = tomllib.load(config)["project"]["license-files"]

    assert license_patterns, "The package must include its license file"
    for pattern in license_patterns:
        assert any(path.is_file() for path in root.glob(pattern)), (
            f"No license file matches {pattern!r}"
        )
