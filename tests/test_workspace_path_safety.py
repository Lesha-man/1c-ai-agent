import pytest

from tools.workspace import WorkspacePath


def test_workspace_path_rejects_windows_reserved_or_aliased_components() -> None:
    for path in (
        "CON.txt",
        "dir/AUX.bsl",
        "dir./module.bsl",
        "dir/module.bsl ",
        "COM¹.txt",
        "LPT³.bsl",
        "bad?.bsl",
    ):
        with pytest.raises(ValueError):
            WorkspacePath(path)
