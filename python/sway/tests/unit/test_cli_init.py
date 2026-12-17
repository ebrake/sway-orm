from unittest.mock import Mock

from typer.testing import CliRunner

import sway.cli.config as cli
from sway.migrations.config import SwayConfig


def test_init_hides_existing_and_entered_credentials(monkeypatch):
    existing = SwayConfig(databases={"default": "postgresql://me:oldsecret@db/app"})
    monkeypatch.setattr(cli, "load_config", lambda: existing)
    save = Mock()
    monkeypatch.setattr(cli, "save_config", save)
    url = "postgresql://db/app?password=newsecret"
    result = CliRunner().invoke(cli.app, ["init"], input=f"y\nmodels\n{url}\nmigrations\n")
    assert result.exit_code == 0, result.output
    assert "oldsecret" not in result.output
    assert "newsecret" not in result.output
    assert save.call_args.kwargs["databases"] == {"default": url}
