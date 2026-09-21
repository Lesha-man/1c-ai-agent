import pytest

from tools.workspace import WorkspacePath


@pytest.mark.parametrize(
    "path",
    [
        "CON.txt",
        "dir/AUX.bsl",
        "dir./module.bsl",
        "dir/module.bsl ",
        "COM¹.txt",
        "LPT³.bsl",
        "bad?.bsl",
    ],
)
def test_workspace_path_rejects_windows_reserved_or_aliased_components(path: str) -> None:
    with pytest.raises(ValueError):
        WorkspacePath(path)
