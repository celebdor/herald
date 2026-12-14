from importlib.metadata import version

import pytest

from herald import cli


def test_version_flag_reports_installed_distribution(capsys):
    with pytest.raises(SystemExit) as exc:
        cli.build_parser().parse_args(["--version"])
    assert exc.value.code == 0
    assert capsys.readouterr().out.split()[-1] == version("herald-tui")
