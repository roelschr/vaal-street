"""The league report page for Path of Exile 2: the same page counted in Divines, an item's three markets
side by side, the Divine priced in Exalted against the league before, a file name of its own, and
causality. Known answers are those of the synthetic archive (tests/poe2.py)."""

from __future__ import annotations

import re

import pytest
from poe2 import DAWN, DAWN_START, DUSK, H0, all_hours, build_poe2

from conftest import HOUR
from vaalstreet import items, report

DAY = 3


@pytest.fixture(scope="module")
def dawn(poe2_root):
    data = report.build(poe2_root, DAWN, DAY, realm="poe2")
    return data, report.render(data)


def cells(page: str, section: str) -> list[list[str]]:
    """The rows of a section's first table, as the text of their cells."""
    table = page.split(f"<h2>{section}</h2>", 1)[1].split("</table>", 1)[0]
    rows = re.findall(r"<tr>(.*?)</tr>", table)
    return [[re.sub(r"<[^>]+>", "", c) for c in re.findall(r"<t[dh][^>]*>(.*?)</t[dh]>", row)] for row in rows]


def test_the_page_names_its_game_and_counts_in_divines(dawn):
    _data, page = dawn
    assert "The state of Path of Exile 2's Currency Exchange economy" in page
    assert "Prices are in Divine Orbs unless a column says otherwise." in page
    assert "<span>Divine Orb, in Exalted</span>" in page and "<span>Divines traded, last 24 hours</span>" in page
    assert "Path of Exile 2</title>" in page
    # Nothing of the other game's wording is left on it.
    assert "in Chaos Orbs" not in page and "Chaos traded" not in page and "a few percent dearer" not in page


def test_the_divine_is_priced_in_exalted_against_the_league_before(dawn):
    data, page = dawn
    d = data["divine"]
    # In Dawn a Divine costs 50 + h/2 Exalted: 91.75 on average over day 3 (hours 72 to 95). In Dusk it
    # costs 60 + 10 * |day - 1.5|: 79.8 over the same day.
    assert d["own"][DAY][1] == pytest.approx(91.75, rel=0.01)
    assert [r["league"] for r in d["past"]] == [DUSK]
    assert d["past"][0]["price"] == pytest.approx(79.8, rel=0.01)
    # The heading keeps the latest hour: 50 + 95 / 2.
    assert d["price"] == pytest.approx(97.5, rel=0.01)
    assert f"One Divine Orb costs {report.chaos(d['price'])} Exalted" in page
    rows = cells(page, "The Divine Orb")
    assert rows[0] == ["League", f"Average Divine price on day {DAY}", "Move from the day before"]
    assert [r[0].split(" (")[0] for r in rows[1:]] == [DAWN, DUSK]
    assert rows[2][1] == report.chaos(d["past"][0]["price"])


def test_an_items_three_markets_stand_side_by_side(dawn):
    data, page = dawn
    rows = cells(page, "Most traded")
    assert rows[0] == ["Item", "Fair value", "24 hours", "Exalted market, in Divines", "Chaos market, in Divines",
                       "Divine market", "Divines traded, 24 h", "Last 3 days"]
    by_name = {r["name"]: r for r in data["traded"]}
    # The Divine is what the page counts in, so it is no row; the Exalted and the Chaos Orb are.
    assert "Divine Orb" not in by_name and {"Exalted Orb", "Chaos Orb", "Test Rune"} <= set(by_name)
    rune = by_name["Test Rune"]
    # The rune's Chaos market pays 4% more than its Exalted market and its Divine market 10% more.
    assert rune["chaos"] / rune["exalted"] == pytest.approx(1.04, rel=0.02)
    assert rune["divine"] / rune["exalted"] == pytest.approx(1.10, rel=0.02)
    printed = next(r for r in rows if r[0] == "Test Rune")
    assert printed[3:6] == [report.chaos(rune["exalted"]), report.chaos(rune["chaos"]), report.chaos(rune["divine"])]
    # The bone trades for Exalted only: its other two markets are left empty, not guessed.
    bone = next(r for r in rows if r[0] == "Test Bone")
    assert bone[3] != "–" and bone[4:6] == ["–", "–"]
    assert "Where the Divines went over the last 24 hours: what traded most, counted in Divines." in page


def test_one_earlier_league_is_enough_for_the_sections_that_compare(dawn):
    """Dusk is Dawn's only precedent. The sections that line a league up against earlier ones work from
    one, and the page says how many it had."""
    data, page = dawn
    assert data["playbook"]["precedents"] == [DUSK] and data["standing"]["precedents"] == [DUSK]
    assert "in 1 past league (Dusk), measured in Divine Orbs" in page
    # In Dusk a Divine went from about 80 Exalted on day 3 to about 150 a week later, so the Exalted Orb
    # lost about half its worth in Divines, and the bone, which stands still in Exalted, with it.
    fell = {r["name"]: r["median"] for r in data["playbook"]["down"]}
    assert set(fell) == {"Exalted Orb", "Test Bone"}
    assert fell["Exalted Orb"] == pytest.approx(-0.5, abs=0.05)
    # On day 3 a Divine costs 91.75 Exalted in Dawn and 79.8 in Dusk: the Exalted Orb is 13% cheaper.
    cheap = {r["name"]: r["vs_typical"] for r in data["standing"]["cheap"]}
    assert cheap["Exalted Orb"] == pytest.approx(79.8 / 91.75 - 1, abs=0.01)
    assert "against the typical price on the same league day in past leagues (Dusk)" in page


def test_a_small_amount_keeps_its_digits():
    # A cheap PoE 2 item is a few hundred-thousandths of a Divine; three digits alone would print 4.56e-05.
    assert report.chaos(0.0000456) == "0.0000456" and report.chaos(0.000045) == "0.000045"
    assert report.chaos(0.00183) == "0.00183"
    assert report.chaos(0.2069) == "0.207" and report.chaos(4.2) == "4.2"  # as before


def test_a_poe2_page_is_named_after_its_game(poe2_root, tmp_path):
    out = tmp_path / "site"
    written = report.write(poe2_root, out, DAWN, DAY, realm="poe2", log=None)
    assert sorted(p.name for p in written) == ["index.html", f"poe2-dawn-day-{DAY}.html"]
    assert f'href="poe2-dawn-day-{DAY}.html"' in (out / "index.html").read_text()
    assert report.slug(DAWN) == "dawn"  # PoE 1's names stay as they were


def test_a_day_does_not_see_later_hours(poe2_root, tmp_path):
    """Dawn's page for day 3 is byte-identical from the full archive and from one that ends with day 3."""
    until = H0 + (DAWN_START + 24 * DAY + 23) * HOUR
    root = build_poe2(tmp_path / "cut", [h for h in all_hours() if h <= until])
    cut = report.render(report.build(root, DAWN, DAY, realm="poe2"))
    items.load.cache_clear()
    full = report.render(report.build(poe2_root, DAWN, DAY, realm="poe2"))
    items.load.cache_clear()
    assert cut == full
    assert report.build(root, DAWN, realm="poe2")["day"] == DAY  # the cut archive really ends on that day
