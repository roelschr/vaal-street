"""The command line with `--game poe2`: each command reads PoE 2's archive, ledger and Gold fees, and
writes amounts in Divines. Known answers are those of the synthetic archive (tests/poe2.py)."""

from __future__ import annotations

import shutil

import pytest
from poe2 import DAWN

from vaalstreet import cli
from vaalstreet.games import POE2
from vaalstreet.ledger import Ledger


@pytest.fixture()
def root(both_root, tmp_path, monkeypatch):
    """A copy of the data folder with both games, so a command may write its ledger."""
    target = tmp_path / "data"
    shutil.copytree(both_root, target, ignore=shutil.ignore_patterns("desk*.sqlite*"))
    monkeypatch.setenv("VAAL_DATA_DIR", str(target))
    return target


def test_flips_are_listed_in_divines_with_the_three_currencies_prices(root, capsys):
    cli.main(["flips", "--game", "poe2", "--league", DAWN])
    out = capsys.readouterr().out
    # A Divine is 145.5 Exalted and 20 Chaos in Dawn's last hour.
    assert f"{DAWN} - 1 Divine = 145.5 Exalted = 20 Chaos" in out
    assert "d/hour" in out and "c/hour" not in out
    assert "exalted-divine" in out and "Test Rune" in out


def test_flips_take_one_pair_of_markets_or_every_cross(root, capsys):
    cli.main(["flips", "--game", "poe2", "--league", DAWN, "--kind", "exalted-divine"])
    one = [ln.split()[2] for ln in capsys.readouterr().out.splitlines()[2:]]
    assert one and set(one) == {"exalted-divine"}
    cli.main(["flips", "--game", "poe2", "--league", DAWN, "--kind", "cross"])
    every = {ln.split()[2] for ln in capsys.readouterr().out.splitlines()[2:]}
    assert "exalted-divine" in every and every <= {"exalted-chaos", "exalted-divine", "chaos-divine"}
    # PoE 1 has no Exalted market: the command says which kinds it has.
    with pytest.raises(SystemExit, match="PoE 1 has no exalted plans"):
        cli.main(["flips", "--kind", "exalted"])


def test_the_stash_is_kept_in_poe2s_own_ledger_and_valued_in_divines(root, capsys):
    cli.main(["stash", "set", "Test Rune", "100", "--game", "poe2", "--league", DAWN])
    out = capsys.readouterr().out
    assert "Exalted mkt" in out and "Chaos mkt" in out and "Divine mkt" in out
    assert out.index("Exalted mkt") < out.index("Chaos mkt") < out.index("Divine mkt")
    assert "Divines (between" in out and "Chaos (between" not in out
    (line,) = Ledger(root, game=POE2).stash(DAWN).values()
    assert line == 100
    assert not (root / "desk.sqlite").exists(), "PoE 1's ledger file was not even created"
    cli.main(["stash", "--plan", "--game", "poe2", "--league", DAWN])
    plan = capsys.readouterr().out
    # The rune's Divine market pays 10% more than its Exalted one, so the plan sells there.
    assert "Divine" in plan and "The plan brings in" in plan and "Divines for lines worth" in plan


def test_export_writes_the_game_asked_for(root, capsys):
    cli.main(["stash", "set", "Test Rune", "100", "--game", "poe2", "--league", DAWN])
    capsys.readouterr()
    cli.main(["export", "stash", "--game", "poe2", "--league", DAWN])
    out = capsys.readouterr().out
    assert "Worth (Divines)" in out and "Test Rune" in out


def test_price_shows_one_column_per_market(root, capsys):
    cli.main(["price", "Test Rune", "--game", "poe2", "--league", DAWN, "--rows", "2"])
    out = capsys.readouterr().out
    assert "vs_divine" in out and "vs_exalted" in out and "vs_chaos" in out


def test_league_commands_read_poe2s_leagues(root, capsys):
    cli.main(["divine-timing", "--game", "poe2", "--league", DAWN])
    out = capsys.readouterr().out
    # Dusk is Dawn's only precedent, and its Divine was cheapest on league day 1 (tests/poe2.py).
    assert "Dusk" in out and "Divine (ex)" in out
    cli.main(["playbook", "--game", "poe2", "--league", DAWN])
    assert "prices in divine" in capsys.readouterr().out


def test_report_writes_a_poe2_page(root, tmp_path, capsys):
    """The report page is written for PoE 2 as well: counted in Divines, in a file named after the game."""
    out = tmp_path / "site"
    cli.main(["report", "--game", "poe2", "--league", DAWN, "--day", "3", "--out", str(out)])
    page = (out / "poe2-dawn-day-3.html").read_text()
    assert f"<h1>{DAWN}, league day 3</h1>" in page and "Path of Exile 2's" in page
    assert "Prices are in Divine Orbs" in page
    assert "Nothing was uploaded" in capsys.readouterr().err


def test_fees_name_the_game_in_what_to_run(root):
    with pytest.raises(SystemExit, match="fees refresh --game poe2"):
        cli.main(["fees", "--game", "poe2"])


def test_ratio_takes_exalted(capsys):
    cli.main(["ratio", "30.5", "--currency", "exalted"])
    assert "61 Exalted for 2" in capsys.readouterr().out
