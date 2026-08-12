import pytest

from tools.onec import SourcePath


def test_source_path_rejects_windows_drive_path() -> None:
    with pytest.raises(ValueError):
        SourcePath(r"C:\work\Configuration.xml")
