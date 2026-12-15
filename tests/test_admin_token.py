"""``prax token admin``: the files that set the administrator's token."""

from __future__ import annotations

import os
import sys
from pathlib import Path

import pytest
from prax_cli import main as cli

from prax.wall import admin, strength

OLD = "an-old-one"


@pytest.fixture()
def host(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A machine of its own: no test reads or writes this one's files, and
    none reaches its systemd."""
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    monkeypatch.setenv("PRAX_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.delenv("PRAX_TOKEN", raising=False)
    monkeypatch.setattr(admin.shutil, "which", lambda name: None)
    for d in ("config/environment.d", "config/prax", "data"):
        (tmp_path / d).mkdir(parents=True, exist_ok=True)
    return tmp_path


def _both(host: Path) -> tuple[Path, Path]:
    conf = host / "config/environment.d/prax.conf"
    shell = host / "config/prax/shell.env"
    conf.write_bytes(f"OTHER_KEY=kept\nPRAX_TOKEN={OLD}\n".encode())
    shell.write_bytes(
        f"# PRAX_TOKEN=a-comment\r\nexport PRAX_TOKEN='{OLD}' # mine\r\n".encode()
    )
    return conf, shell


def test_a_new_token_goes_to_every_file_and_changes_nothing_else(host: Path) -> None:
    conf, shell = _both(host)
    os.chmod(conf, 0o600)
    new, paths = admin.change(host / "data")
    assert paths == [conf, shell]
    assert strength.weakness(new) is None
    assert conf.read_bytes() == f"OTHER_KEY=kept\nPRAX_TOKEN={new}\n".encode()
    assert (
        shell.read_bytes()
        == f"# PRAX_TOKEN=a-comment\r\nexport PRAX_TOKEN={new} # mine\r\n".encode()
    )
    if sys.platform != "win32":
        assert conf.stat().st_mode & 0o777 == 0o600
    assert {p.token for p in admin.find(host / "data")} == {new}
    assert sorted(p.name for p in conf.parent.iterdir()) == ["prax.conf"]


def test_a_failure_on_the_way_changes_no_file(
    host: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    conf, shell = _both(host)
    before = conf.read_bytes(), shell.read_bytes()
    stage = admin._stage

    def fails(path: Path, text: str, mode: int) -> Path:
        if path.name == shell.name:
            raise PermissionError(path)
        return stage(path, text, mode)

    monkeypatch.setattr(admin, "_stage", fails)
    with pytest.raises(PermissionError):
        admin.change(host / "data")
    assert cli.main(["token", "admin", "--new"]) == 1
    said = capsys.readouterr().err
    assert "could not be written" in said and "no door" not in said
    assert (conf.read_bytes(), shell.read_bytes()) == before
    assert [p.name for p in conf.parent.iterdir()] == ["prax.conf"]


def test_with_no_token_anywhere_it_is_door_token(host: Path) -> None:
    from prax.host import roles

    new, paths = admin.change(host / "data")
    assert paths == [host / "data/door.token"]
    assert roles.environment(host / "data")["PRAX_TOKEN"] == new
    if sys.platform != "win32":
        assert paths[0].stat().st_mode & 0o777 == 0o600


def test_a_token_set_where_prax_does_not_look_is_not_changed(
    host: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("PRAX_TOKEN", OLD)
    assert cli.main(["token", "admin", "--new"]) == 2
    assert "change it where it is set" in capsys.readouterr().err
    assert not (host / "data/door.token").exists()


def test_the_files_are_shown_without_the_token(
    host: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    conf, shell = _both(host)
    assert cli.main(["token", "admin"]) == 0
    said = "".join(capsys.readouterr())
    assert str(conf) in said and str(shell) in said
    assert f"{len(OLD)} characters" in said and OLD not in said
    conf.write_text("PRAX_TOKEN=another\n", encoding="utf-8")
    assert cli.main(["token", "admin"]) == 0
    assert "do not hold the same token" in "".join(capsys.readouterr())


def test_new_prints_the_token_and_what_comes_next(
    host: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _both(host)
    assert cli.main(["token", "admin", "--new"]) == 0
    said = capsys.readouterr().out
    assert admin.find(host / "data")[0].token in said.splitlines()
    assert "--stop" in said and "new terminal" in said


def test_new_is_only_the_administrators(capsys: pytest.CaptureFixture[str]) -> None:
    assert cli.main(["token", "add", "friend", "--new"]) == 2
    assert "prax token admin --new" in capsys.readouterr().err
