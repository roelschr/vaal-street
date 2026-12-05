"""Item pictures: which address each game asks, what the desk keeps, and what it does when an address is in trouble.

Every address here is a local server written for the test. `conftest.no_real_picture_address` points
both games' real addresses at a port nothing listens on, so no test asks GGG or poe2db for a picture.

The pictures are a few bytes that start as a PNG and a WebP start, which is all the desk looks at.
"""

from __future__ import annotations

import os
import threading
import time
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from vaalstreet import items, server
from vaalstreet.paths import icons_dir

PNG = b"\x89PNG\r\n\x1a\n" + b"drawn as PoE 1 draws it"
WEBP = b"RIFF" + (26).to_bytes(4, "little") + b"WEBP" + b"drawn as PoE 2 draws it"
PAGE = b"<html><body>Too many requests, try again later</body></html>"


class Address:
    """A local picture address. `answers` maps an art's last name to what it gets: (status, body), or
    "hang" for a request that is held until the test lets go. Any other art gets a 404."""

    def __init__(self, answers: dict):
        self.asked: list[str] = []
        self.let_go = threading.Event()
        address = self

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                address.asked.append(self.path)
                answer = answers.get(self.path.rsplit("/", 1)[-1].rsplit(".", 1)[0], (404, b""))
                if answer == "hang":
                    address.let_go.wait(10)
                    return
                status, body = answer
                self.send_response(status)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *args):
                pass

        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.host = f"127.0.0.1:{self.httpd.server_port}"
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()

    def url(self, kind: str) -> str:
        return f"http://{self.host}/image/{{art}}.{kind}"

    def close(self) -> None:
        self.let_go.set()
        self.httpd.shutdown()


@pytest.fixture()
def addresses(monkeypatch):
    """`addresses(poe1={...}, poe2={...})`: a local address per game named, set as that game's own."""
    monkeypatch.setenv("NO_PROXY", "127.0.0.1,localhost")
    made: dict[str, Address] = {}

    def start(**answers: dict) -> dict[str, Address]:
        for realm, given in answers.items():
            made[realm] = Address(given)
            monkeypatch.setitem(items.ICON_URLS, realm, made[realm].url("png" if realm == "poe1" else "webp"))
        return made

    yield start
    for address in made.values():
        address.close()


@pytest.fixture()
def app(tmp_path, monkeypatch):
    """A desk whose items are whatever a test asks for: item `x` has the art `Art/x`, in both games."""

    class Any(dict):
        def get(self, item_id, default=None):
            return {"art": f"Art/{item_id}"}

    monkeypatch.setattr(items, "load", lambda root, realm: Any())
    return server.App(tmp_path, sync=False)


def test_each_game_asks_its_own_address_and_keeps_its_own_folder(app, addresses, tmp_path):
    """PoE 1's pictures come from GGG's picture address, PoE 2's from poe2db's image host, because GGG's
    has only the art PoE 1 also has. The two games draw different pictures under one art path, so
    each game's are kept in a folder of its own, once, for good."""
    at = addresses(poe1={"orb": (200, PNG)}, poe2={"orb": (200, WEBP), "rune": (200, WEBP)})
    assert app.icon("orb") == PNG and app.icon("orb", "poe1") == PNG
    assert app.icon("orb", "poe2") == WEBP and app.icon("rune", "poe2") == WEBP
    assert app.icon("rune", "poe2") == WEBP and app.icon("orb", "poe2") == WEBP and app.icon("orb") == PNG
    assert at["poe1"].asked == ["/image/Art/orb.png"], "asked once"
    assert at["poe2"].asked == ["/image/Art/orb.webp", "/image/Art/rune.webp"], "asked once each"
    assert (tmp_path / "icons" / "Art_orb.png").read_bytes() == PNG
    assert (tmp_path / "icons" / "poe2" / "Art_orb.webp").read_bytes() == WEBP
    # A desk started again reads the folder and asks nothing.
    again = server.App(tmp_path, sync=False)
    assert again.icon("orb", "poe2") == WEBP and again.icon("orb") == PNG
    assert len(at["poe1"].asked) == 1 and len(at["poe2"].asked) == 2
    assert not list((tmp_path / "icons").rglob("*.part")), "no half-written file is left behind"


def test_the_page_is_told_what_kind_of_picture_it_gets(app, addresses, monkeypatch):
    """PoE 2's pictures are WebP and PoE 1's are PNG. The desk forbids a browser to guess a kind, so it
    names the kind each picture is."""
    addresses(poe1={"orb": (200, PNG)}, poe2={"orb": (200, WEBP)})
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), server.make_handler(app))
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    try:
        for query, kind, body in (("", "image/png", PNG), ("&game=poe2", "image/webp", WEBP)):
            with urllib.request.urlopen(f"http://127.0.0.1:{httpd.server_port}/icon?id=orb{query}") as response:
                assert response.headers["Content-Type"] == kind and response.read() == body
                assert response.headers["X-Content-Type-Options"] == "nosniff"
    finally:
        httpd.shutdown()


def test_what_an_earlier_version_kept_does_not_hide_poe2s_picture(app, addresses, tmp_path):
    """Before PoE 2 had an address of its own, its pictures were asked of GGG's and kept in the one
    folder: PoE 1's drawing of an orb both games have, and a "no such picture" mark for most other
    art. Neither is PoE 2's answer now, and both stay where they are, since they are PoE 1's."""
    old = icons_dir(tmp_path)
    old.mkdir(parents=True)
    (old / "Art_orb.png").write_bytes(PNG)
    (old / "Art_rune.none").write_bytes(b"")
    at = addresses(poe1={}, poe2={"orb": (200, WEBP), "rune": (200, WEBP)})
    assert app.icon("orb", "poe2") == WEBP and app.icon("rune", "poe2") == WEBP
    assert app.icon("orb") == PNG and app.icon("rune") is None
    assert at["poe1"].asked == [], "PoE 1 reads what it kept and believes its own mark"
    assert (old / "Art_orb.png").read_bytes() == PNG and (old / "Art_rune.none").exists()


def test_a_picture_the_address_does_not_have_is_asked_for_once_a_week(app, addresses, tmp_path, monkeypatch):
    """An address that says it has no such picture is believed for a week, so a page that draws hundreds
    of rows does not ask again at every draw. Each game's answer is its own. An address that could not
    be reached leaves no mark, and a picture that is there is kept for good."""
    at = addresses(poe1={"here": (200, PNG)}, poe2={"here": (200, WEBP)})
    assert app.icon("gone", "poe2") is None and app.icon("gone", "poe2") is None
    assert at["poe2"].asked == ["/image/Art/gone.webp"] and at["poe1"].asked == []
    assert app.icon("gone") is None and app.icon("gone") is None
    assert at["poe1"].asked == ["/image/Art/gone.png"], "PoE 1's address is asked for itself, once"
    mark = icons_dir(tmp_path, "poe2") / "Art_gone.none"
    assert mark.exists() and (icons_dir(tmp_path) / "Art_gone.none").exists()
    earlier = mark.stat().st_mtime - server.ICON_RETRY_SECONDS - 60
    os.utime(mark, (earlier, earlier))
    assert app.icon("gone", "poe2") is None and len(at["poe2"].asked) == 2, "and again after a week"
    # "No such picture" is an answer, not trouble: the address is asked for other pictures as before.
    assert app.icon("here", "poe2") == WEBP and app.icon("here") == PNG
    # An address that cannot be reached leaves no mark: a later draw tries again.
    monkeypatch.setitem(items.ICON_URLS, "poe2", "http://127.0.0.1:9/image/{art}.webp")
    assert app.icon("later", "poe2") is None
    assert not (icons_dir(tmp_path, "poe2") / "Art_later.none").exists()


@pytest.mark.parametrize("trouble", [(503, b""), (429, PAGE), (403, PAGE), (200, PAGE), (200, b""), "hang"],
                         ids=["unavailable", "too many requests", "refused", "a page of text", "nothing", "no answer"])
def test_an_address_in_trouble_is_left_alone_for_a_while(app, addresses, tmp_path, monkeypatch, trouble):
    """A browser keeps about six connections to the desk, and its pictures share them with the page's own
    questions. So the desk waits only a short time for a picture, and after any answer that is neither
    a picture nor "no such picture" it leaves that address alone for some minutes: no request, no
    wait, and nothing written. The other game's address is not held back by it."""
    monkeypatch.setattr(server, "ICON_TIMEOUT", 0.3)
    monkeypatch.setattr(server, "ICON_REST_SECONDS", 1.0)
    at = addresses(poe1={"here": (200, PNG)}, poe2={"trouble": trouble, "here": (200, WEBP)})
    began = time.monotonic()
    assert app.icon("trouble", "poe2") is None
    assert time.monotonic() - began < 0.3 + 2, "the wait for a picture is short"
    assert app.icon("here", "poe2") is None and app.icon("trouble", "poe2") is None
    assert at["poe2"].asked == ["/image/Art/trouble.webp"], "left alone: not even a picture it has is asked for"
    kept = icons_dir(tmp_path, "poe2")
    assert not kept.exists() or not list(kept.iterdir()), "no picture kept and no mark written"
    assert app.icon("here") == PNG, "PoE 1's address is another one"
    time.sleep(1.05)
    assert app.icon("here", "poe2") == WEBP, "asked again once the rest is over"


def test_a_picture_the_desk_keeps_does_not_wait_for_one_being_asked_for(app, addresses):
    """Pictures already kept are most of what a page asks for. One slow request to the address must not
    hold them up."""
    at = addresses(poe2={"here": (200, WEBP), "slow": "hang"})
    assert app.icon("here", "poe2") == WEBP
    waiting = threading.Thread(target=app.icon, args=("slow", "poe2"), daemon=True)
    waiting.start()
    for _ in range(200):  # until the slow request is on its way
        if len(at["poe2"].asked) == 2:
            break
        time.sleep(0.01)
    began = time.monotonic()
    assert app.icon("here", "poe2") == WEBP
    assert time.monotonic() - began < 0.5 and waiting.is_alive(), "answered while the other still waits"
    at["poe2"].let_go.set()
    waiting.join(5)


def test_items_that_share_a_picture_ask_for_it_once(addresses, tmp_path, monkeypatch):
    """Every level of an uncut gem has the same picture, and a page that lists them asks the desk for
    each under its own address at the same moment. The picture's address hears of it once, and every
    row gets the picture."""
    gems = {f"gem {level}": {"art": "Art/gem"} for level in range(1, 9)}
    monkeypatch.setattr(items, "load", lambda root, realm: gems)
    desk = server.App(tmp_path, sync=False)
    at = addresses(poe2={"gem": "hang"})
    got: list[bytes | None] = []
    rows = [threading.Thread(target=lambda item=item: got.append(desk.icon(item, "poe2")), daemon=True) for item in gems]
    for row in rows:
        row.start()
    time.sleep(0.3)  # all eight are waiting now: one for the address, seven for that one
    assert at["poe2"].asked == ["/image/Art/gem.webp"]
    # The address fails this time, so nothing is kept; the seven learn that from the one that asked.
    at["poe2"].let_go.set()
    for row in rows:
        row.join(5)
    assert got == [None] * 8 and at["poe2"].asked == ["/image/Art/gem.webp"]
    assert not list(tmp_path.rglob("*.part"))


def test_items_that_share_a_picture_all_get_it(addresses, tmp_path, monkeypatch):
    gems = {f"gem {level}": {"art": "Art/gem"} for level in range(1, 9)}
    monkeypatch.setattr(items, "load", lambda root, realm: gems)
    desk = server.App(tmp_path, sync=False)
    at = addresses(poe2={"gem": (200, WEBP)})
    got: list[bytes | None] = []
    rows = [threading.Thread(target=lambda item=item: got.append(desk.icon(item, "poe2")), daemon=True) for item in gems]
    for row in rows:
        row.start()
    for row in rows:
        row.join(5)
    assert got == [WEBP] * 8 and at["poe2"].asked == ["/image/Art/gem.webp"]
    assert [p.name for p in icons_dir(tmp_path, "poe2").iterdir()] == ["Art_gem.webp"]


def test_a_picture_far_too_large_is_not_kept(app, addresses, tmp_path, monkeypatch):
    monkeypatch.setattr(server, "ICON_BYTES", 64)
    addresses(poe2={"huge": (200, WEBP + b"x" * 100)})
    assert app.icon("huge", "poe2") is None
    assert not (icons_dir(tmp_path, "poe2") / "Art_huge.webp").exists()


def test_the_kinds_of_picture_the_desk_serves():
    assert items.picture_type(PNG) == "image/png" and items.picture_type(WEBP) == "image/webp"
    assert items.picture_type(PAGE) is None and items.picture_type(b"") is None
    assert items.picture_type(b"RIFF" + b"\0\0\0\0" + b"WAVE") is None, "not every RIFF file is a picture"


def test_the_real_addresses_are_out_of_reach_in_tests(tmp_path, monkeypatch):
    """What conftest promises: without an address of its own, a test's icon request goes nowhere."""
    assert all(url.startswith("http://127.0.0.1:9/") for url in items.ICON_URLS.values())
    assert set(items.ICON_URLS) == {"poe1", "poe2"}
