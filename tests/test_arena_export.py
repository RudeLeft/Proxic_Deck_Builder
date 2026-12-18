"""Proxic Arena export contract: the package, the printings, the tokens and the window (ARN-*)."""

import ast
import hashlib
import io
import json
import os
import pathlib
import re
import sys
import tempfile
import threading
import zipfile

ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from mtgdb.arena.connection import SENT, SendResult
from mtgdb.arena.export import (
    PICTURES_MEMBER, REAL_ART_DIRECTORY, ArenaExportCancelled, ArenaExportJob,
    ArenaPackage, art_filename, build_package, distinct_art_cards,
    front_face_name,
)
from mtgdb.core.background_jobs import JobCancelled
from mtgdb.deck.arena_check import check_for_arena
from mtgdb.deck.arena_support import load_arena_rules, rules_from_document
from mtgdb.deck.arena_tokens import split_for_arena
from mtgdb.deck.io import deck_to_text
from mtgdb.deck.model import Deck
from mtgdb.printing.service import back_faces

# A minimal valid-looking PNG header. These tests never reach the network:
# the downloader is injected (ARN-003), so the stub stands in for it.
_PNG_BYTES = b"\x89PNG\r\n\x1a\n" + b"\x00" * 64


def _card(identifier, name, set_code="tst", png="https://example/art.png",
          number="1", type_line="Instant", content_kind="card"):
    return {
        "id": identifier, "name": name, "set_code": set_code,
        "collector_number": number, "image_png": png, "type_line": type_line,
        "content_kind": content_kind,
    }


def _stub_downloader(calls=None):
    """Stand in for printing.service.ensure_png without a network.

    Each card gets its own bytes, so each picture has its own hash.
    """
    def ensure(card, cache_dir, cancel_event=None):
        if calls is not None:
            calls.append(card.get("id"))
        if not card.get("image_png"):
            return None
        path = pathlib.Path(cache_dir) / f"{card['id']}.png"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(_PNG_BYTES + str(card["id"]).encode())
        return str(path)
    return ensure


def _two_faced(identifier, front, back, set_code, layout="transform"):
    """A card with its own image on each face, shaped like stored card data."""
    return {
        "id": identifier, "name": f"{front} // {back}", "set_code": set_code,
        "collector_number": "1", "layout": layout,
        "image_png": f"https://example/{identifier}-front.png",
        "card_faces": [
            {"name": front, "image_uris": {
                "png": f"https://example/{identifier}-front.png"}},
            {"name": back, "image_uris": {
                "png": f"https://example/{identifier}-back.png"}},
        ],
    }


def _stub_face_downloader(calls=None, fail=()):
    """Stand in for printing.service.ensure_face_png without a network."""
    def ensure(card, face_index, cache_dir, cancel_event=None):
        if calls is not None:
            calls.append((card.get("id"), face_index))
        if (card.get("id"), face_index) in fail:
            raise OSError("no art for this face")
        path = pathlib.Path(cache_dir) / f"{card['id']}.face{face_index}.png"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(_PNG_BYTES + f"{card['id']}-{face_index}".encode())
        return str(path)
    return ensure


def _members(package):
    with zipfile.ZipFile(io.BytesIO(package.data)) as archive:
        return {name: archive.read(name) for name in archive.namelist()}


def _package(deck, cache, tokens=(), **options):
    sideboard = options.pop("sideboard", False)
    parts_text = deck_to_text(deck, include_side=sideboard, tokens=tokens,
                              side_marker="// Sideboard")
    job = ArenaExportJob.from_deck(
        deck, parts_text, cache, token_cards=[card for card, _qty in tokens],
        printings=options.pop("printings", False), sideboard=sideboard,
        becomes_cards=options.pop("becomes", ()))
    return build_package(job, options.pop("ensure", _stub_downloader()), **options)


# -- the package (arena/export.py) --------------------------------------------

def _arena_index_key(filename):
    """Arena's own rule: the trailing [SET] stripped, the rest case-folded.

    Written out here rather than imported: Proxic Arena is a separate project
    this repository cannot reach, so the rule the names must satisfy is
    restated as an independent expectation (VER-010).
    """
    stem = pathlib.Path(filename).stem
    return re.sub(r"\s*\[[^\]]*\]\s*$", "", stem).strip().lower()


def _art_naming_check():
    """ARN-002: every name resolves back to the card Arena looks up."""
    cards = [
        _card("a", "Lightning Bolt", "lea"),
        _card("b", "Delver of Secrets // Insectile Aberration", "isd"),
        _card("c", "Éowyn, Lady of Rohan", "ltr"),
        _card("d", "Ach! Hans, Run!", "unh"),
        # A name carrying characters no filesystem accepts.
        _card("e", 'Ko:tar? "Quote"/Slash', "tst"),
    ]
    names = {card["id"]: art_filename(card) for card in cards}
    return (
        names["a"] == "Lightning Bolt [LEA].png"
        # Filed under the front face alone.
        and names["b"] == "Delver of Secrets [ISD].png"
        # Accents survive: Arena case-folds but does not strip them.
        and names["c"] == "Éowyn, Lady of Rohan [LTR].png"
        and names["d"] == "Ach! Hans, Run! [UNH].png"
        and not any(
            character in names["e"] for character in '<>:"/\\|?*'[:-1])
        and all(
            _arena_index_key(names[card["id"]])
            == front_face_name(card["name"]).lower()
            for card in cards[:4])
        and art_filename({"name": ""}) is None
        and art_filename({"name": "///"}) is None
        and art_filename(None) is None
        and art_filename({"name": "Nameless Set"}) == "Nameless Set.png")


def _one_image_per_name_check():
    """ARN-002: Arena's name-keyed index gets exactly one image per name."""
    deck = Deck("Collision", "commander")
    deck.add(_card("bolt-lea", "Lightning Bolt", "lea"), "main", 1)
    deck.add(_card("bolt-m10", "Lightning Bolt", "m10"), "main", 1)
    deck.add(_card("mind", "Mind Stone", "m20"), "main", 1)
    deck.add(_card("side", "Subgoyf", "mb2"), "side", 2)
    deck.add(_card("bolt-side", "Lightning Bolt", "4ed"), "side", 1)
    chosen = distinct_art_cards(deck)
    return (
        [front_face_name(card["name"]) for card in chosen] == ["Lightning Bolt", "Mind Stone"]
        and chosen[0]["id"] == "bolt-lea" and len(chosen) == 2)


def _package_layout_check():
    """ARN-001, ARN-004, ARN-014: decklist and pictures, built in memory, nothing on disk."""
    deck = Deck("Layout Probe", "commander")
    deck.add(_card("a", "Lightning Bolt", "lea"), "main", 4)
    deck.add(_card("c", "Éowyn, Lady of Rohan", "ltr"), "main", 1)
    deck.add(_card("x", "Subgoyf", "mb2", png=None), "main", 1)
    deck.add(_card("s", "Sideboard Only", "sbo"), "side", 3)
    with tempfile.TemporaryDirectory() as directory:
        base = pathlib.Path(directory)
        events = []
        package = _package(deck, base / "cache", progress_cb=lambda *args: events.append(args))
        written = sorted(
            str(path.relative_to(base)) for path in base.rglob("*") if path.is_file())
    members = _members(package)
    decklist = members.get("Layout Probe.txt", b"").decode("utf-8")
    return (
        isinstance(package, ArenaPackage)
        and package.filename == "Layout Probe.zip"
        and sorted(members) == [
            "Layout Probe.txt",
            f"{REAL_ART_DIRECTORY}/Lightning Bolt [LEA].png",
            f"{REAL_ART_DIRECTORY}/Éowyn, Lady of Rohan [LTR].png"]
        and decklist.startswith("// Layout Probe (commander)")
        and "Sideboard" not in decklist and "Sideboard Only" not in decklist
        # The art-less card is counted, and did not stop the package.
        and package.missing_art == ("Subgoyf",)
        and (package.image_count, package.card_count, package.held_count) == (2, 3, 0)
        and events and events[-1] == ("package", 3, 3, "Layout Probe.zip")
        # Only the picture cache was written: no package on disk.
        and all(name.startswith("cache") for name in written))


def _held_pictures_check():
    """ARN-014: pictures Arena already holds are named in pictures.json, not sent."""
    deck = Deck("Held", "modern")
    deck.add(_card("a", "Lightning Bolt", "lea"), "main", 4)
    deck.add(_card("b", "Shock", "m21"), "main", 4)
    asked = []
    with tempfile.TemporaryDirectory() as directory:
        cache = pathlib.Path(directory)
        bolt_hash = hashlib.sha256(_PNG_BYTES + b"a").hexdigest()
        shock_hash = hashlib.sha256(_PNG_BYTES + b"b").hexdigest()

        def known(hashes):
            asked.append(list(hashes))
            return {bolt_hash, "f" * 64}

        def broken(_hashes):
            raise OSError("Arena went away")

        held = _package(deck, cache, known_pictures=known)
        fallback = _package(deck, cache, known_pictures=broken)
    members = _members(held)
    named = json.loads(members.get(PICTURES_MEMBER, b"{}"))
    return (
        asked == [sorted([bolt_hash, shock_hash])]
        and f"{REAL_ART_DIRECTORY}/Lightning Bolt [LEA].png" not in members
        and f"{REAL_ART_DIRECTORY}/Shock [M21].png" in members
        and named == {f"{REAL_ART_DIRECTORY}/Lightning Bolt [LEA].png": bolt_hash}
        and (held.image_count, held.held_count) == (2, 1)
        # When the question fails, every picture goes.
        and PICTURES_MEMBER not in _members(fallback)
        and fallback.held_count == 0
        and f"{REAL_ART_DIRECTORY}/Lightning Bolt [LEA].png" in _members(fallback))


def _tokens_in_package_check():
    """ARN-013: token cards ride in the Tokens section with their pictures."""
    deck = Deck("Ape Tribal", "modern")
    pongify = _card("po", "Pongify", "plc", number="44")
    pongify["related_parts"] = json.dumps([
        {"component": "token", "name": "Ape", "type_line": "Token Creature — Ape"}])
    deck.add(pongify, "main", 4)
    deck.add(_card("fo", "Forest", "m21", number="274", type_line="Basic Land — Forest"), "main", 56)
    deck.add(_card("ape", "Ape", "totc", number="15", type_line="Token Creature — Ape",
                   content_kind="token"), "main", 1)
    deck.add(_card("pictureless", "Treasure", "tfra", png=None, type_line="Token Artifact",
                   content_kind="token"), "main", 1)
    parts = split_for_arena(deck)
    with tempfile.TemporaryDirectory() as directory:
        package = _package(parts.cards, pathlib.Path(directory), tokens=parts.tokens)
    members = _members(package)
    decklist = members["Ape Tribal.txt"].decode("utf-8")
    return (
        f"{REAL_ART_DIRECTORY}/Ape [TOTC].png" in members
        and decklist.endswith("// Tokens\n1 Ape [TOTC:15]\n1 Treasure [TFRA:1]\n")
        and "56 Forest" in decklist and "Ape [TOTC:15]" not in decklist.split("// Tokens")[0]
        and package.token_pictures == 1
        # A token without a picture is not a card without art.
        and package.missing_art == ()
        and package.card_count == 2)


def _cancel_check():
    """ARN-005: a cancelled package raises the shared cancel and writes nothing."""
    deck = Deck("Cancelled", "commander")
    for index in range(4):
        deck.add(_card(f"c{index}", f"Card {index}"), "main", 1)
    cancel = threading.Event()
    cancel.set()
    raised = None
    with tempfile.TemporaryDirectory() as directory:
        try:
            _package(deck, pathlib.Path(directory), cancel_event=cancel)
        except JobCancelled as exc:
            raised = exc
        written = list(pathlib.Path(directory).rglob("*"))
    return isinstance(raised, ArenaExportCancelled) and written == []


def _back_face_check():
    """ARN-002/ARN-003: a card that turns over also bundles its back face."""
    deck = Deck("Faces", "modern")
    deck.add(_two_faced("d1", "Delver of Secrets", "Insectile Aberration", "isd"), "main", 2)
    deck.add(_two_faced("m1", "Valki, God of Lies", "Tibalt, Cosmic Impostor", "khm",
                        layout="modal_dfc"), "main", 1)
    deck.add({"id": "g1", "name": "Bonecrusher Giant // Stomp", "set_code": "eld",
              "collector_number": "1", "image_png": "https://example/g1.png",
              "card_faces": [{"name": "Bonecrusher Giant"}, {"name": "Stomp"}]}, "main", 1)
    deck.add(_card("b", "Lightning Bolt", "lea"), "main", 4)
    deck.add(_two_faced("s1", "Side Front", "Side Back", "sss"), "side", 1)
    calls = []
    with tempfile.TemporaryDirectory() as directory:
        cache = pathlib.Path(directory)
        full = _package(deck, cache, back_faces_of=back_faces,
                        ensure_face=_stub_face_downloader(calls))
        failed = _package(deck, cache, back_faces_of=back_faces,
                          ensure_face=_stub_face_downloader(fail={("d1", 1)}))
        bare = _package(deck, cache)
    art = sorted(m for m in _members(full) if m.startswith(f"{REAL_ART_DIRECTORY}/"))
    return (
        art == sorted([
            f"{REAL_ART_DIRECTORY}/Delver of Secrets [ISD].png",
            f"{REAL_ART_DIRECTORY}/Insectile Aberration [ISD].png",
            f"{REAL_ART_DIRECTORY}/Valki, God of Lies [KHM].png",
            f"{REAL_ART_DIRECTORY}/Tibalt, Cosmic Impostor [KHM].png",
            f"{REAL_ART_DIRECTORY}/Bonecrusher Giant [ELD].png",
            f"{REAL_ART_DIRECTORY}/Lightning Bolt [LEA].png"])
        and (full.image_count, full.card_count, full.back_face_count) == (6, 4, 2)
        and sorted(calls) == [("d1", 1), ("m1", 1)]
        and "Delver of Secrets // Insectile Aberration" in _members(full)["Faces.txt"].decode()
        and failed.missing_art == ("Insectile Aberration",)
        and (failed.image_count, failed.back_face_count) == (5, 1)
        and (bare.image_count, bare.back_face_count) == (4, 0))


def _injected_downloader_check():
    """ARN-003: the package module reaches neither printing nor the network."""
    source = (ROOT / "mtgdb/arena/export.py").read_text(encoding="utf-8")
    imported = set()
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Import):
            imported.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            imported.add(node.module)
    calls = []
    deck = Deck("Injected", "commander")
    deck.add(_card("a", "Lightning Bolt"), "main", 1)
    with tempfile.TemporaryDirectory() as directory:
        _package(deck, pathlib.Path(directory), ensure=_stub_downloader(calls))
    return (
        not any(
            name.startswith(("mtgdb.printing", "mtgdb.ui", "tkinter", "sqlite3"))
            or name == "mtgdb.core.net"
            for name in imported)
        and "mtgdb.core.background_jobs" in imported
        and calls == ["a"])


# -- the printings (deck/arena_printings.py) ----------------------------------

def _row(identifier, name, set_code, number, **extra):
    """A stored Scryfall printing, shaped like a `cards` row."""
    row = {
        "id": identifier, "name": name, "set_code": set_code,
        "collector_number": number, "lang": "en", "paper": 1, "promo": 0,
        "frame_effects": "[]", "promo_types": "[]", "universes_beyond": 0,
        "image_png": f"https://example/{identifier}.png",
    }
    row.update(extra)
    return row


def _printing_support():
    """A small rules document's support: printings in Arena's own order."""
    from mtgdb.deck.arena_support import ArenaSupport

    return ArenaSupport(
        names=frozenset({
            "island", "lightning_bolt", "ugin_the_spirit_dragon",
            "llanowar_elves", "nameless_wonder", "shock"}),
        printings={
            # Arena lists TRK first: Arena decides, never this program.
            "island": ("TRK 319", "C21 400", "M21 263"),
            "lightning_bolt": ("2X2 117", "M10 146"),
            "ugin_the_spirit_dragon": ("UGF 1",),
            "llanowar_elves": ("M19 314", "DOM 168"),
            "nameless_wonder": ("OLD 9",),
            "shock": ("SHW 5", "SHW 300"),
        },
        # CON is Conflux's second code; UGIN is only Ugin's Fate's Scryfall
        # code, which Arena's set codes do not accept.
        set_codes={
            "M21": "M21", "TRK": "TRK", "C21": "C21", "M10": "M10",
            "2X2": "2X2", "UGF": "UGF", "M19": "M19", "DOM": "DOM",
            "OLD": "OLD", "SHW": "SHW"},
        editions={
            "M21": ("m21", "", ""), "TRK": ("trk", "", ""), "C21": ("c21", "", ""),
            "M10": ("m10", "", ""), "2X2": ("2x2", "", ""), "UGF": ("ugin", "", ""),
            "M19": ("m19", "", ""), "DOM": ("dom", "", ""), "OLD": ("old", "", ""),
            "SHW": ("shw", "", "")})


def _printing_swap_check():
    """ARN-011: a printing Arena lacks goes as one it has, in Arena's order, and only then."""
    from mtgdb.deck.arena_printings import (
        arena_export_deck, choose_printing, printing_accepted,
    )
    from mtgdb.deck.arena_support import ArenaSupport

    support = _printing_support()
    rows = {
        "Island": [
            _row("island-mdd", "Island", "mdd", "294"),
            _row("island-m21", "Island", "m21", "263"),
            _row("island-trk", "Island", "trk", "319", universes_beyond=1),
            _row("island-c21", "Island", "c21", "400"),
        ],
        "Lightning Bolt": [
            _row("bolt-m10", "Lightning Bolt", "m10", "146"),
            _row("bolt-m10-promo", "Lightning Bolt", "m10", "146p", promo=1),
            _row("bolt-2x2", "Lightning Bolt", "2x2", "117"),
        ],
        "Ugin, the Spirit Dragon": [_row("ugin", "Ugin, the Spirit Dragon", "ugin", "1")],
        "Llanowar Elves": [_row("elves-promo", "Llanowar Elves", "pdom", "168s")],
        "Nameless Wonder": [_row("wonder", "Nameless Wonder", "xyz", "9")],
        "Shock": [
            _row("shock-xyz", "Shock", "xyz", "1"),
            _row("shock-showcase", "Shock", "shw", "5", frame_effects='["showcase"]'),
            _row("shock-plain", "Shock", "shw", "300"),
        ],
    }
    asked = []

    def printings_of(name):
        asked.append(name)
        return rows.get(name, [])

    island_mdd = rows["Island"][0]
    bolt_promo = rows["Lightning Bolt"][1]
    fine = Deck("Fine", "modern")
    for card in (rows["Island"][1], rows["Lightning Bolt"][0]):
        fine.add(card, "main", 4)
    fine_out, fine_swaps = arena_export_deck(fine, support, printings_of)
    asked_for_fine = list(asked)

    deck = Deck("Mixed", "modern")
    deck.add(island_mdd, "main", 20)
    deck.add(rows["Island"][1], "main", 2)
    deck.add(bolt_promo, "main", 4)
    deck.add(rows["Ugin, the Spirit Dragon"][0], "main", 1)
    deck.add(rows["Llanowar Elves"][0], "main", 4)
    deck.add(rows["Nameless Wonder"][0], "main", 1)
    deck.add(rows["Shock"][0], "main", 4)
    deck.add(_row("mystery", "Mystery Card", "zzz", "1"), "main", 1)
    deck.add(bolt_promo, "side", 1)
    before = deck.snapshot_entries()
    exported, swaps = arena_export_deck(deck, support, printings_of)
    text = deck_to_text(exported, include_side=False)
    by_name = {swap.name: swap for swap in swaps}
    downloaded = []
    with tempfile.TemporaryDirectory() as tmp:
        _package(exported, pathlib.Path(tmp), ensure=_stub_downloader(downloaded))
    version_one = ArenaSupport(names=support.names)
    v1_out, v1_swaps = arena_export_deck(deck, version_one, printings_of)
    return (
        fine_out is fine and fine_swaps == () and asked_for_fine == []
        and printing_accepted(support, {"name": "Island", "set_code": "m21",
                                         "collector_number": "263"})
        and printing_accepted(support, {"name": "Island", "set_code": "M21"})
        and printing_accepted(support, {"name": "Island"})
        and not printing_accepted(support, island_mdd)
        and not printing_accepted(support, bolt_promo)
        # Arena's first printing that can be pictured, whatever this program
        # might think of it (a Universes Beyond printing, here).
        and (by_name["Island"].to_set, by_name["Island"].to_number) == ("TRK", "319")
        and (by_name["Island"].from_set, by_name["Island"].from_number) == ("MDD", "294")
        # The same set wins when Arena has it, at Arena's own number.
        and (by_name["Lightning Bolt"].to_set, by_name["Lightning Bolt"].to_number) == ("M10", "146")
        # A set Arena knows only by another code is written in Arena's code.
        and (by_name["Ugin, the Spirit Dragon"].to_set,
             by_name["Ugin, the Spirit Dragon"].to_number) == ("UGF", "1")
        and "1 Ugin, the Spirit Dragon [UGF:1]" in text
        # Nothing Arena has can be pictured: the line names the card alone.
        and by_name["Llanowar Elves"].to_set == ""
        and "4 Llanowar Elves\n" in text
        and "Mystery Card" not in by_name
        and "1 Mystery Card [ZZZ:1]" in text
        and "22 Island [TRK:319]" not in text and "20 Island [TRK:319]" in text
        and "4 Lightning Bolt [M10:146]" in text
        # Within one set, Arena's order decides too.
        and "4 Shock [SHW:5]" in text
        and "MDD" not in text and "146p" not in text
        and asked.count("Island") == 1 and "Mystery Card" not in asked
        and "island-trk" in downloaded and "island-mdd" not in downloaded
        and "bolt-m10" in downloaded and "bolt-m10-promo" not in downloaded
        and deck.snapshot_entries() == before
        and island_mdd["set_code"] == "mdd" and deck.total("side") == 1
        and v1_out is deck and v1_swaps == ()
        and choose_printing(version_one, island_mdd, rows["Island"]) is None)


def _shipped_rules_printing_check():
    """ARN-011: the real refusals of 2026-10-23, against the shipped rules.

    Arena once refused Island MDD 294 and Space Beleren PLST UNF-178, which it
    lacked; it has both today. So the shipped rules are checked both ways: as
    they ship, where a printing Arena has is kept, and with those two taken
    out, where each must become a printing Arena does have.
    """
    from mtgdb.deck.arena_printings import arena_export_deck, printing_accepted
    from mtgdb.deck.arena_support import ArenaSupport, load_arena_rules

    shipped = load_arena_rules(ROOT / "assets/arena/deck_rules.json").support
    lacking = dict(shipped.printings)
    lacking["island"] = tuple(p for p in shipped.printings["island"] if p != "MDD 294")
    lacking["space_beleren"] = tuple(
        p for p in shipped.printings["space_beleren"] if p != "PLST UNF-178")
    older = ArenaSupport(
        names=shipped.names, printings=lacking,
        set_codes=shipped.set_codes, editions=shipped.editions)
    island_rows = [
        _row("island-mdd", "Island", "mdd", "294"),
        _row("island-m21", "Island", "m21", "263"),
        _row("island-m21-showcase", "Island", "m21", "310", frame_effects='["showcase"]'),
    ]
    beleren_rows = [
        _row("beleren-plst", "Space Beleren", "plst", "UNF-178"),
        _row("beleren-178", "Space Beleren", "unf", "178"),
        _row("beleren-276", "Space Beleren", "unf", "276", frame_effects='["showcase"]'),
    ]
    rows = {"Island": island_rows, "Space Beleren": beleren_rows}
    deck = Deck("Refused", "vintage")
    deck.add(island_rows[0], "main", 11)
    deck.add(beleren_rows[0], "main", 2)

    def export(support):
        exported, swaps = arena_export_deck(deck, support, lambda name: rows.get(name, []))
        accepted = all(printing_accepted(support, entry["card"])
                       for entry in exported.entries("main"))
        return {swap.name: swap for swap in swaps}, accepted

    swapped, older_accepted = export(older)
    kept, shipped_accepted = export(shipped)
    island, beleren = swapped.get("Island"), swapped.get("Space Beleren")
    return (
        shipped.knows_printings and older_accepted and shipped_accepted
        and island is not None and beleren is not None
        and f"{island.to_set} {island.to_number}" in older.printings["island"]
        and (island.to_set, island.to_number) == ("M21", "263")
        and (beleren.to_set, beleren.to_number) == ("UNF", "178")
        and all(
            (name in kept) != printing_accepted(shipped, card)
            for name, card in (("Island", island_rows[0]),
                               ("Space Beleren", beleren_rows[0]))))


def _keep_printing_check():
    """ARN-011: an Arena that takes any printing gets the deck's own, but for the cards it marks."""
    from dataclasses import replace

    from mtgdb.deck.arena_printings import arena_export_deck, printing_accepted

    support = replace(
        _printing_support(), any_printing=True,
        printing_matters=frozenset({"balloon_stand"}),
        names=_printing_support().names | {"balloon_stand"},
        printings=dict(_printing_support().printings, balloon_stand=("UNF 1",)),
        set_codes=dict(_printing_support().set_codes, UNF="UNF"),
        editions=dict(_printing_support().editions, UNF=("unf", "", "")))
    island_mdd = _row("island-mdd", "Island", "mdd", "294")
    bolt_promo = _row("bolt-promo", "Lightning Bolt", "plst", "M10-146")
    stand_promo = _row("stand-promo", "Balloon Stand", "punf", "1p")
    rows = {"Balloon Stand": [stand_promo, _row("stand-unf", "Balloon Stand", "unf", "1")]}
    deck = Deck("Mine", "modern")
    deck.add(island_mdd, "main", 20)
    deck.add(bolt_promo, "main", 4)
    deck.add(stand_promo, "main", 1)
    exported, swaps = arena_export_deck(deck, support, lambda name: rows.get(name, []))
    text = deck_to_text(exported, include_side=False)

    document = json.loads(json.dumps(_RULES_DOCUMENT))
    document["format"]["anyPrinting"] = True
    document["cards"].append({"name": "Balloon Stand", "faces": ["Balloon Stand"],
                              "printings": ["TST 4"], "printingMatters": True})
    read = rules_from_document(document).support
    older = rules_from_document(_RULES_DOCUMENT).support
    shipped = load_arena_rules(ROOT / "assets/arena/deck_rules.json").support
    return (
        # The player's printings and pictures go as the deck holds them...
        printing_accepted(support, island_mdd) and printing_accepted(support, bolt_promo)
        and "20 Island [MDD:294]" in text and "4 Lightning Bolt [PLST:M10-146]" in text
        # ...but a card whose printing changes it still goes as one Arena has.
        and not printing_accepted(support, stand_promo)
        and [(swap.name, swap.to_set, swap.to_number) for swap in swaps]
        == [("Balloon Stand", "UNF", "1")]
        and "1 Balloon Stand [UNF:1]" in text
        # The rules document says so; an older Arena's, which does not, swaps.
        and read.any_printing and read.printing_matters == {"balloon_stand"}
        and not older.any_printing and older.printing_matters == frozenset()
        # The shipped copy is Arena 1.13.0's: any printing, 24 cards strict.
        and shipped.any_printing and len(shipped.printing_matters) == 24
        and {"everythingamajig", "garbage_elemental", "sly_spy", "balloon_stand"}
        <= shipped.printing_matters
        and printing_accepted(shipped, bolt_promo))


def _unchanged_package_check():
    """ARN-011: a deck of printings Arena has goes exactly as the deck holds it."""
    from mtgdb.deck.arena_printings import arena_export_deck

    deck = Deck("Same", "modern")
    deck.add(_row("island-m21", "Island", "m21", "263"), "main", 20)
    deck.add(_row("bolt-m10", "Lightning Bolt", "m10", "146"), "main", 4)
    with tempfile.TemporaryDirectory() as tmp:
        before = _members(_package(deck, pathlib.Path(tmp)))
        exported, swaps = arena_export_deck(deck, _printing_support(), lambda _name: [])
        after = _members(_package(exported, pathlib.Path(tmp)))
    return swaps == () and exported is deck and before == after


# -- the window's words (ui/arena_export.py) -----------------------------------

_RULES_DOCUMENT = {
    "rulesVersion": "test",
    "format": {"minCards": 60, "maxCards": 65, "maxCopies": 4,
               "unlimitedCopies": ["Forest"], "sideDecks": {}},
    "cards": [
        {"name": "Forest", "faces": ["Forest"], "printings": ["TST 1"]},
        {"name": "Lightning Bolt", "faces": ["Lightning Bolt"], "printings": ["TST 2"]},
        {"name": "Krenko, Mob Boss", "faces": ["Krenko, Mob Boss"], "printings": ["TST 3"]},
    ],
    "editions": [{"code": "TST", "scryfallCode": "tst", "type": "", "date": ""}],
    "setCodes": {"TST": "TST"},
}


def _rows_check():
    """DECK-012, ARN-007 to ARN-011: the deck check in plain words, red for what Arena refuses."""
    from mtgdb.ui.arena_export import BAD, INFO, OK, WARN, arena_check_rows

    rules = rules_from_document(_RULES_DOCUMENT)
    forest = _card("fo", "Forest", number="1", type_line="Basic Land — Forest")
    bolt = _card("bo", "Lightning Bolt", number="2")
    krenko = _card("kr", "Krenko, Mob Boss", number="3",
                   type_line="Legendary Creature — Goblin Warrior")
    clean = Deck("Clean", "modern")
    clean.add(forest, "main", 56)
    clean.add(bolt, "main", 4)
    clean_check = check_for_arena(clean, rules, lambda _name: [])

    broken = Deck("Broken", "modern")
    broken.add(forest, "main", 50)
    broken.add(bolt, "main", 5)
    broken.add(krenko, "main", 2)
    broken.add(_card("my", "Mystery Card", number="9"), "main", 1)
    broken.add(bolt, "side", 3)
    broken.add(_card("em", "Elspeth Emblem", content_kind="emblem"), "main", 1)
    broken_check = check_for_arena(broken, rules, lambda _name: [])

    # Within every limit, but one card Arena cannot play refuses the import.
    unplayable = Deck("Unplayable", "modern")
    unplayable.add(forest, "main", 59)
    unplayable.add(_card("my", "Mystery Card", number="9"), "main", 1)
    unplayable_check = check_for_arena(unplayable, rules, lambda _name: [])

    # Two token cards ride along for their pictures: still 60 cards.
    with_tokens = Deck("With Tokens", "modern")
    with_tokens.add(forest, "main", 56)
    with_tokens.add(bolt, "main", 4)
    with_tokens.add(_card("gob", "Goblin", type_line="Token Creature — Goblin",
                          content_kind="token"), "main", 2)
    tokens_check = check_for_arena(with_tokens, rules, lambda _name: [])

    swapped = Deck("Swapped", "modern")
    swapped.add(forest, "main", 56)
    swapped.add(_card("bz", "Lightning Bolt", "zzz", number="9"), "main", 4)
    swap_check = check_for_arena(
        swapped, rules, lambda name: [_row("bt", "Lightning Bolt", "tst", "2")])
    return (
        not clean_check.blocked
        and arena_check_rows(clean_check) == [
            (OK, "60 cards", "Arena plays decks of 60 to 65 cards."),
            (OK, "Copies are within Arena's limit",
             "Up to 4 of any card. Basic lands can have any number."),
            (OK, "Every card plays in Proxic Arena", "")]
        and broken_check.blocked
        and arena_check_rows(broken_check) == [
            (BAD, "58 cards", "Arena needs at least 60. Add 2 more."),
            (BAD, "Lightning Bolt: 5 copies", "Arena allows 4 of a card. Take out 1."),
            (BAD, "Mystery Card doesn't play in Proxic Arena yet",
             "Arena doesn't have this card. Take it out to send the deck."),
            (WARN, "Krenko, Mob Boss: 2 copies",
             "Allowed, but it's legendary: you can control only one at a time, so "
             "Arena asks you to discard the other."),
            (INFO, "Sideboard stays here",
             "Your Proxic Arena takes no sideboard yet, so its 3 cards aren't sent."),
            (INFO, "Left out: Elspeth Emblem", "Emblems and art cards aren't part of a deck.")]
        and arena_check_rows(tokens_check)[0] == (
            OK, "60 cards", "Arena plays decks of 60 to 65 cards.")
        and not tokens_check.blocked
        and unplayable_check.blocked
        and arena_check_rows(unplayable_check)[0][0] == OK
        and (BAD, "Mystery Card doesn't play in Proxic Arena yet",
             "Arena doesn't have this card. Take it out to send the deck.")
        in arena_check_rows(unplayable_check)
        and not swap_check.blocked
        and arena_check_rows(swap_check)[-1] == (
            INFO, "1 card goes in a printing Arena has",
            "Lightning Bolt: ZZZ 9 → TST 2. Arena doesn't have the printings you "
            "chose; the cards play the same, and your saved deck keeps its own.")
        # An empty main deck cannot be sent.
        and check_for_arena(Deck("Empty", "modern"), rules, lambda _n: []).blocked)


def _name_check():
    """ARN-014: the name on Arena, checked as Arena compares names, with the next free one offered."""
    from mtgdb.ui.arena_export import BAD, INFO, OK, WARN, arena_name_status, next_free_name

    names = ("Ape Tribal", "Ape Tribal 2", "Burn")
    taken_kind, taken_text, suggestion = arena_name_status("  ape TRIBAL ", names, True)
    return (
        arena_name_status("", names, True) == (BAD, "Give the deck a name to send it.", "")
        and arena_name_status("Ape Tribal", None, False)[:2] == (
            INFO, "Once this computer is linked, this checks whether your Deck Depot "
            "already has a deck with this name.")
        and arena_name_status("Ape Tribal", None, True)[0] == INFO
        and "Check again" in arena_name_status("Ape Tribal", None, True)[1]
        and taken_kind == WARN and suggestion == "ape TRIBAL 3"
        and taken_text.startswith("Your Deck Depot already has a deck named ape TRIBAL.")
        and "makes a second deck" in taken_text
        and "stays as it is" in taken_text
        and arena_name_status("Gruul", names, True) == (
            OK, "Checked your Deck Depot: you don't have a deck named Gruul yet, so this "
            "name is free.", "")
        and next_free_name("Burn", names) == "Burn 2")


def _token_words_check():
    """ARN-010: tokens in plain words, a warning and never a refusal."""
    from mtgdb.ui.arena_export import (
        ARENA_TOKEN_MISSING, OK, WARN, arena_token_rows,
    )

    pongify = _card("po", "Pongify")
    pongify["related_parts"] = json.dumps([
        {"component": "token", "name": "Ape", "type_line": "Token Creature — Ape"}])
    krenko = _card("kr", "Krenko, Mob Boss")
    krenko["related_parts"] = json.dumps([
        {"component": "token", "name": "Goblin", "type_line": "Token Creature — Goblin"}])
    deck = Deck("Tokens", "modern")
    deck.add(pongify, "main", 4)
    deck.add(krenko, "main", 4)
    deck.add(_card("ape", "Ape", content_kind="token"), "main", 1)
    deck.add(_card("cl", "Clue", content_kind="token"), "main", 2)
    rows = arena_token_rows(check_for_arena(deck, rules_from_document(_RULES_DOCUMENT), lambda _n: []))
    return (
        [row[:3] for row in rows] == [
            # A token the deck has a picture for needs no explaining.
            (OK, "Ape (Token Creature — Ape), from Pongify", ""),
            (WARN, "Goblin (Token Creature — Goblin), from Krenko, Mob Boss",
             ARENA_TOKEN_MISSING),
            (OK, "2 Clue", "")]
        # The missing token rides with its row, for Find token.
        and rows[1][3] is not None and rows[1][3].name == "Goblin"
        and rows[0][3] is None)


def _send_words_check():
    """ARN-014, ARN-007: what reached the Deck Depot, Arena's refusal, and why Send is off."""
    from mtgdb.arena.connection import REFUSED
    from mtgdb.ui.arena_export import (
        BAD, OK, WARN, arena_footer_hint, arena_refused_text, arena_sent_text,
    )

    result = SendResult(SENT, deck_name="Ape Tribal", total_cards=60)
    package = ArenaPackage(b"", "Ape Tribal.zip", card_count=7, image_count=8, token_pictures=1)
    held = ArenaPackage(b"", "x.zip", card_count=7, image_count=8, held_count=8,
                        missing_art=("Subgoyf",), token_pictures=1)
    refused = SendResult(REFUSED, detail="The deck is not legal in Open Format.",
                         problems=tuple(f"Problem {n}" for n in range(10)))
    rules = rules_from_document(_RULES_DOCUMENT)
    blocked = check_for_arena(Deck("Empty", "modern"), rules, lambda _n: [])
    fine_deck = Deck("Fine", "modern")
    fine_deck.add(_card("fo", "Forest", number="1"), "main", 60)
    fine = check_for_arena(fine_deck, rules, lambda _n: [])
    return (
        arena_sent_text(result, package) == (
            "Sent Ape Tribal to your Deck Depot: 60 cards, 7 card pictures and 1 "
            "token picture. It's ready to pick in a game room.")
        and arena_sent_text(result, held).endswith(
            "Arena already had 8 of the pictures, so they weren't sent again. No "
            "picture could be downloaded for 1 card; Arena draws its own.")
        and arena_refused_text(refused).startswith("The deck is not legal in Open Format.\n• Problem 0")
        and arena_refused_text(refused).endswith("• and 2 more")
        and arena_footer_hint(fine, False, OK, False) == "Link this computer to send."
        and arena_footer_hint(None, True, OK, False) == "Checking the deck…"
        and arena_footer_hint(blocked, True, OK, False).startswith("Fix the red items")
        and arena_footer_hint(fine, True, WARN, False) == "Change the name to send."
        and arena_footer_hint(fine, True, BAD, False) == "Change the name to send."
        and arena_footer_hint(fine, True, OK, False) == "")


# -- the window, the button and the deck panel ---------------------------------

def _window_contract_check():
    """ARN-005, ARN-006, ARN-014: one window, off Tk, cancellable, no file saved."""
    source = (ROOT / "mtgdb/ui/arena_export.py").read_text(encoding="utf-8")
    app = (ROOT / "mtgdb/ui/app.py").read_text(encoding="utf-8")
    deck_files = (ROOT / "mtgdb/ui/deck_files.py").read_text(encoding="utf-8")
    menu = app.split("def _build_menu")[1].split("\n    def ")[0]
    file_menu = menu.split("filemenu = ")[1].split("file_btn.pack")[0]
    print_at = menu.find('text="Print Deck"')
    button_at = menu.find('text="Proxic Arena Export", role="menu_action"')
    return (
        # The button sits beside Print Deck; File holds no Proxic Arena item.
        0 < print_at < button_at
        and "command=self._export_arena" in menu[button_at:]
        and "Proxic" not in file_menu
        # One window, brought forward rather than opened twice.
        and "class ArenaExportWindow" in source
        and "window.lift()" in source
        # Rules, check and send on the deck-file worker; progress by queue.
        and "submit_deck_file_job(job" in source
        and "obtain_rules(" in source and "check_for_arena" in source
        and "queue.Queue()" in source and "progress.put(" in source
        and "self.progress.get_nowait()" in source
        and "threading.Event()" in source and 'text="Cancel"' in source
        # The upload cannot be cancelled once it starts.
        and 'self.cancel_button.state(["disabled"])' in source
        # It checks again when the deck changes, by the deck's own count.
        and "deck.generation" in source and "ARENA_RECHECK_MS" in source
        # No file is saved, and nothing native.
        and "filedialog" not in source and "asksaveasfilename" not in source
        and "zipfile" not in source and "messagebox." not in source
        and 'style="DialogTitle.TLabel"' in source and "ScrollZone(" in source
        # The heading is the window's name alone; the deck's name is in its field.
        and "deck_label" not in source
        # Check again asks Arena afresh for the rules and the Deck Depot's names.
        and 'text="Check again"' in source and "def _check_again" in source
        # Send waits for Check again, so it never goes on an old answer.
        and "if self.refreshing and not hint:" in source
        and "PALETTE" in source
        # Save Deck As says nothing about Arena.
        and "_export_arena" not in deck_files and "arena_support" not in deck_files
        and "ArenaExportMixin" in app)


def _real_png(path, size=(372, 520), border=(160, 20, 20)):
    """A card-shaped RGBA PNG: noisy art inside a coloured border, see-through corners."""
    from PIL import Image
    import random
    image = Image.new("RGBA", size, border + (255,))
    pixels = image.load()
    chance = random.Random(7)
    for y in range(20, size[1] - 20):
        for x in range(20, size[0] - 20):
            pixels[x, y] = (chance.randrange(256), 90, 140, 255)
    for y in range(8):
        for x in range(8):
            pixels[x, y] = (0, 0, 0, 0)
    path.parent.mkdir(parents=True, exist_ok=True)
    image.save(path, "PNG")
    return str(path)


def _light_pictures_check():
    """ARN-017: the light JPEG of a print PNG -- full size, much lighter, corners in the border colour, made once."""
    from PIL import Image
    from mtgdb.arena.pictures import JPEG_QUALITY, light_jpeg
    with tempfile.TemporaryDirectory() as directory:
        base = pathlib.Path(directory)
        png = _real_png(base / "print_png" / "Lightning Bolt [LEA].png")
        jpeg = light_jpeg(png, str(base / "arena_jpg"))
        made_at = pathlib.Path(jpeg).stat().st_mtime_ns
        again = light_jpeg(png, str(base / "arena_jpg"))
        with Image.open(jpeg) as read:
            size, mode = read.size, read.mode
            corner = read.convert("RGB").getpixel((2, 2))
        light = pathlib.Path(jpeg).stat().st_size * 2 < pathlib.Path(png).stat().st_size
        return (
            JPEG_QUALITY == 88
            and pathlib.Path(jpeg).name == "Lightning Bolt [LEA].jpg"
            and size == (372, 520) and mode == "RGB" and light
            and corner[0] > 120 and corner[1] < 70 and corner[2] < 70
            # Made once: a second send reuses it.
            and again == jpeg and pathlib.Path(jpeg).stat().st_mtime_ns == made_at
            and not list((base / "arena_jpg").glob("*.part")))


def _webp_pictures_check():
    """ARN-017 (Arena spec 0147): a WebP at quality 90 from the PNG, when Arena takes WebP, else the JPEG."""
    from PIL import Image
    from mtgdb.arena.pictures import WEBP_QUALITY, light_webp, picture_preparer
    deck = Deck("Webp", "modern")
    deck.add(_card("a", "Lightning Bolt", "lea"), "main", 4)
    with tempfile.TemporaryDirectory() as directory:
        base = pathlib.Path(directory)
        png = _real_png(base / "print_png" / "Lightning Bolt [LEA].png")
        webp = light_webp(png, str(base / "arena_webp"))
        made_at = pathlib.Path(webp).stat().st_mtime_ns
        again = light_webp(png, str(base / "arena_webp"))
        head = pathlib.Path(webp).read_bytes()[:12]
        with Image.open(webp) as read:
            size, mode, kind = read.size, read.mode, read.format
            corner = read.convert("RGB").getpixel((2, 2))
        light = pathlib.Path(webp).stat().st_size * 2 < pathlib.Path(png).stat().st_size
        chosen = {
            name: picture_preparer(formats, str(base))
            for name, formats in (("all", {"png", "jpeg", "webp"}), ("jpeg", {"png", "jpeg"}),
                                  ("png", {"png"}), ("none", None))}
        webp_made = chosen["all"](str(png))
        jpeg_made = chosen["jpeg"](str(png))

        def ensure(card, cache_dir, cancel_event=None):
            return str(png)

        job = ArenaExportJob.from_deck(deck, deck_to_text(deck, include_side=False), base)
        package = build_package(job, ensure, prepare_picture=chosen["all"])
        kept = (again == webp and pathlib.Path(webp).stat().st_mtime_ns == made_at
                and not list((base / "arena_webp").glob("*.part")))
    members = _members(package)
    return (
        WEBP_QUALITY == 90
        and pathlib.Path(webp).name == "Lightning Bolt [LEA].webp"
        and head[:4] == b"RIFF" and head[8:12] == b"WEBP" and kind == "WEBP"
        and size == (372, 520) and mode == "RGB" and light
        # The see-through corners are filled in the border colour, as the JPEG's are.
        and corner[0] > 120 and corner[1] < 70 and corner[2] < 70
        # Made once: a second send reuses it.
        and kept
        # WebP when Arena takes it, else the light JPEG, else the PNG as it is.
        and webp_made.endswith(".webp") and jpeg_made.endswith(".jpg")
        and chosen["png"] is None and chosen["none"] is None
        and f"{REAL_ART_DIRECTORY}/Lightning Bolt [LEA].webp" in members
        and members[f"{REAL_ART_DIRECTORY}/Lightning Bolt [LEA].webp"][:4] == b"RIFF")


def _webp_crops_check():
    """ARN-017 (Arena spec 0161): crops as WebP 80 when the rules' cropFormats list webp, else JPEG."""
    from PIL import Image
    from mtgdb.arena.pictures import CROP_WEBP_QUALITY, crop_preparer, crop_webp
    from mtgdb.deck.arena_support import _format
    base_rules = {"minCards": 60, "maxCards": 100, "maxCopies": 4}
    told = _format({**base_rules, "pictures": {"formats": ["png", "jpeg", "webp"], "artCrops": True,
                                               "cropFormats": ["jpeg", "webp"]}}, [])
    older = _format({**base_rules, "pictures": {"formats": ["png", "jpeg", "webp"], "artCrops": True}}, [])
    deck = Deck("Crops", "modern")
    deck.add(_card("a", "Lightning Bolt", "lea"), "main", 4)
    with tempfile.TemporaryDirectory() as directory:
        base = pathlib.Path(directory)
        jpeg = base / "art_crop" / "Lightning Bolt [LEA].jpg"
        jpeg.parent.mkdir()
        Image.new("RGB", (626, 457), (180, 60, 30)).save(jpeg, "JPEG", quality=92)
        webp = crop_webp(str(jpeg), str(base / "art_crop_webp"))
        made_at = pathlib.Path(webp).stat().st_mtime_ns
        again = crop_webp(str(jpeg), str(base / "art_crop_webp"))
        with Image.open(webp) as read:
            kind, size = read.format, read.size
        kept = again == webp and pathlib.Path(webp).stat().st_mtime_ns == made_at
        as_webp = crop_preparer(told.crop_formats, str(base))
        as_jpeg = crop_preparer(older.crop_formats, str(base))
        job = ArenaExportJob.from_deck(deck, deck_to_text(deck, include_side=False), base)
        package = build_package(job, _stub_downloader(),
                                ensure_crop=lambda card, face: as_webp(str(jpeg)))
    members = _members(package)
    source = (ROOT / "mtgdb/ui/arena_export.py").read_text(encoding="utf-8")
    return (
        CROP_WEBP_QUALITY == 80
        and told.crop_formats == {"jpeg", "webp"} and older.crop_formats == {"jpeg"}
        and kind == "WEBP" and size == (626, 457) and kept
        and pathlib.Path(webp).name == "Lightning Bolt [LEA].webp"
        and as_jpeg is None and as_webp is not None
        and "art_crops/Lightning Bolt [LEA].webp" in members
        and members["art_crops/Lightning Bolt [LEA].webp"][:4] == b"RIFF"
        and not any(name.endswith(".jpg") and name.startswith("art_crops/") for name in members)
        # The window converts each crop it fetches, only when the rules say so.
        and "crop_preparer(" in source and "_crop_as(prepare_crop, ensure_art_crop(" in source)


def _art_crop_source_check():
    """ARN-017: each picture's art crop comes from Scryfall's own crop of that face."""
    from mtgdb.arena.pictures import art_crop_url
    single = {"image_art_crop": "https://cards/bolt-crop.jpg"}
    delver = _two_faced("dv", "Delver of Secrets", "Insectile Aberration", "isd")
    delver["card_faces"][0]["image_uris"]["art_crop"] = "https://cards/delver-crop.jpg"
    delver["card_faces"][1]["image_uris"]["art_crop"] = "https://cards/insectile-crop.jpg"
    return (
        art_crop_url(single) == "https://cards/bolt-crop.jpg"
        and art_crop_url(delver) == "https://cards/delver-crop.jpg"
        and art_crop_url(delver, 1) == "https://cards/insectile-crop.jpg"
        and art_crop_url({"name": "No crop"}) is None
        and art_crop_url(delver, 5) is None)


def _jpeg_and_crops_package_check():
    """ARN-017, ARN-014: JPEGs and art crops when Arena takes them; stored; the same deck, the same bytes."""
    deck = Deck("Light", "modern")
    deck.add(_card("a", "Lightning Bolt", "lea"), "main", 4)
    deck.add(_card("b", "Shock", "m21"), "main", 4)
    deck.add(_card("x", "No Crop", "tst"), "main", 4)

    def prepare(path):
        jpeg = pathlib.Path(path).with_suffix(".jpg")
        jpeg.write_bytes(b"\xff\xd8\xff" + pathlib.Path(path).read_bytes())
        return str(jpeg)

    def crop(card, face_index):
        if card["id"] == "x":
            return None
        path = pathlib.Path(tempfile.gettempdir()) / f"crop-{card['id']}-{face_index}.jpg"
        path.write_bytes(b"\xff\xd8\xff" + card["id"].encode())
        return str(path)

    asked = []
    with tempfile.TemporaryDirectory() as directory:
        cache = pathlib.Path(directory)
        options = {"prepare_picture": prepare, "ensure_crop": crop}
        light = _package(deck, cache, **options)
        twice = _package(deck, cache, **options)
        crop_hash = hashlib.sha256(b"\xff\xd8\xff" + b"a").hexdigest()
        held = _package(deck, cache, known_pictures=lambda hashes: asked.extend(hashes) or {crop_hash},
                        **options)
        plain = _package(deck, cache)
    members = _members(light)
    with zipfile.ZipFile(io.BytesIO(light.data)) as archive:
        infos = {info.filename: info for info in archive.infolist()}
    named = json.loads(_members(held).get(PICTURES_MEMBER, b"{}"))
    return (
        sorted(name for name in members if not name.endswith(".txt")) == [
            "art_crops/Lightning Bolt [LEA].jpg", "art_crops/Shock [M21].jpg",
            f"{REAL_ART_DIRECTORY}/Lightning Bolt [LEA].jpg",
            f"{REAL_ART_DIRECTORY}/No Crop [TST].jpg",
            f"{REAL_ART_DIRECTORY}/Shock [M21].jpg"]
        and (light.image_count, light.crop_count) == (3, 2)
        # Pictures are stored, not squeezed again; every member has one fixed time.
        and all(info.compress_type == zipfile.ZIP_STORED
                for name, info in infos.items() if name.endswith(".jpg"))
        and {info.date_time for info in infos.values()} == {(1980, 1, 1, 0, 0, 0)}
        and twice.data == light.data
        # An art crop is a picture Arena may already hold, named instead of sent.
        and crop_hash in asked
        and named == {"art_crops/Lightning Bolt [LEA].jpg": crop_hash}
        and "art_crops/Lightning Bolt [LEA].jpg" not in _members(held)
        # An Arena that takes PNGs and no crops (nothing injected) gets just that.
        and sorted(name for name in _members(plain) if not name.endswith(".txt")) == [
            f"{REAL_ART_DIRECTORY}/Lightning Bolt [LEA].png",
            f"{REAL_ART_DIRECTORY}/No Crop [TST].png",
            f"{REAL_ART_DIRECTORY}/Shock [M21].png"]
        and plain.crop_count == 0)


def _printing_pictures_check():
    """ARN-018: each other printing of a name gets its own picture and crop, when Arena takes them."""
    from mtgdb.arena.export import printing_filename
    from mtgdb.deck.arena_support import _format
    deck = Deck("Goblins", "modern")
    deck.add(_card("m59", "Mountain", "dd1", number="59"), "main", 5)
    deck.add(_card("m60", "Mountain", "dd1", number="60"), "main", 6)
    deck.add(_card("m61", "Mountain", "dd1", number="61"), "main", 6)
    deck.add(_card("m62", "Mountain", "dd1", number="62"), "main", 5)
    deck.add(_card("bolt", "Lightning Bolt", "lea"), "main", 4)
    deck.add(_card("side", "Mountain", "dd1", number="63"), "side", 1)

    def crop(card, face_index):
        path = pathlib.Path(tempfile.gettempdir()) / f"crop-{card['id']}.jpg"
        path.write_bytes(b"\xff\xd8\xff" + card["id"].encode())
        return str(path)

    with tempfile.TemporaryDirectory() as directory:
        cache = pathlib.Path(directory)
        printings = _package(deck, cache, printings=True, ensure_crop=crop)
        names = _package(deck, cache, ensure_crop=crop)
    sent = sorted(name for name in _members(printings) if not name.endswith(".txt"))
    told = _format({"minCards": 60, "maxCards": 100, "maxCopies": 4,
                    "pictures": {"formats": ["png"], "printings": True}}, [])
    silent = _format({"minCards": 60, "maxCards": 100, "maxCopies": 4,
                      "pictures": {"formats": ["png"]}}, [])
    return (
        sent == [
            "art_crops/Lightning Bolt [LEA].jpg", "art_crops/Mountain [DD1-60].jpg",
            "art_crops/Mountain [DD1-61].jpg", "art_crops/Mountain [DD1-62].jpg",
            "art_crops/Mountain [DD1].jpg",
            f"{REAL_ART_DIRECTORY}/Lightning Bolt [LEA].png",
            f"{REAL_ART_DIRECTORY}/Mountain [DD1-60].png",
            f"{REAL_ART_DIRECTORY}/Mountain [DD1-61].png",
            f"{REAL_ART_DIRECTORY}/Mountain [DD1-62].png",
            f"{REAL_ART_DIRECTORY}/Mountain [DD1].png"]
        and (printings.image_count, printings.crop_count) == (5, 5)
        and printings.token_pictures == 0 and printings.missing_art == ()
        # Each printing picture is still the card's name by Arena's name rule.
        and {_arena_index_key(name) for name in sent} == {"mountain", "lightning bolt"}
        # An Arena that does not take them gets one picture per name, as before.
        and sorted(name for name in _members(names) if name.startswith(REAL_ART_DIRECTORY)) == [
            f"{REAL_ART_DIRECTORY}/Lightning Bolt [LEA].png",
            f"{REAL_ART_DIRECTORY}/Mountain [DD1].png"]
        and told.printing_pictures is True and silent.printing_pictures is False
        and printing_filename(_card("x", "Fire // Ice", "apc", number="128")) == "Fire [APC-128].png"
        and printing_filename(_card("y", "Nameless", "tst", number="")) is None)


# An Arena with spec 0215's sideboard: Burning Wish uses it, Lurrus is a companion.
_SIDEBOARD_RULES = {
    **_RULES_DOCUMENT,
    "format": {**_RULES_DOCUMENT["format"], "maxCards": 100, "sideboard": {
        "maxCards": 15, "copiesCountWithMain": True, "companionCounts": True,
        "marker": "// Sideboard", "onlyWhenUsed": True,
        "leftOutNote": "Sideboard left out: nothing in this deck uses it."}},
    "cards": _RULES_DOCUMENT["cards"] + [
        {"name": "Burning Wish", "faces": ["Burning Wish"], "printings": ["TST 4"],
         "sideboard": "USES"},
        {"name": "Lurrus of the Dream-Den", "faces": ["Lurrus of the Dream-Den"],
         "printings": ["TST 5"], "sideboard": "COMPANION"},
        {"name": "Lava Axe", "faces": ["Lava Axe"], "printings": ["TST 6"]},
        {"name": "Flame Slash", "faces": ["Flame Slash"], "printings": ["TST 7"]},
        {"name": "Mogg War Marshal", "faces": ["Mogg War Marshal"], "printings": ["TST 8"]},
    ],
}


def _sideboard_check():
    """ARN-007, ARN-008, ARN-010: a sideboard goes only when something uses it, checked with the deck."""
    from mtgdb.ui.arena_export import BAD, INFO, OK, arena_check_rows, arena_sent_text
    rules = rules_from_document(_SIDEBOARD_RULES)
    old_rules = rules_from_document(_RULES_DOCUMENT)
    forest = _card("fo", "Forest", number="1", type_line="Basic Land — Forest")
    bolt = _card("bo", "Lightning Bolt", number="2")
    wish = _card("bw", "Burning Wish", number="4", type_line="Sorcery")
    lurrus = _card("lu", "Lurrus of the Dream-Den", number="5",
                   type_line="Legendary Creature — Cat Nightmare")
    axe = _card("la", "Lava Axe", number="6", type_line="Sorcery")
    slash = _card("fs", "Flame Slash", number="7", type_line="Sorcery")
    marshal = _card("mm", "Mogg War Marshal", number="8", type_line="Creature — Goblin Warrior")
    marshal["related_parts"] = json.dumps([
        {"component": "token", "name": "Goblin", "type_line": "Token Creature — Goblin"}])

    def deck(name, main, side):
        built = Deck(name, "modern")
        for card, quantity in main:
            built.add(card, "main", quantity)
        for card, quantity in side:
            built.add(card, "side", quantity)
        return built

    wishing = deck("Wishing", [(forest, 56), (wish, 4)],
                   [(lurrus, 1), (axe, 1), (slash, 1), (bolt, 1)])
    kept = check_for_arena(wishing, rules, lambda _n: [])
    unused = deck("Unused", [(forest, 56), (bolt, 4)], [(axe, 1), (slash, 1)])
    left = check_for_arena(unused, rules, lambda _n: [])
    companion_only = check_for_arena(
        deck("Companion", [(forest, 60)], [(lurrus, 1), (axe, 1)]), rules, lambda _n: [])
    too_big = check_for_arena(
        deck("Too Big", [(forest, 56), (wish, 4)], [(axe, 4), (slash, 4), (bolt, 4), (lurrus, 1),
                                                    (_card("m2", "Forest", number="1"), 3)]),
        rules, lambda _n: [])
    copies = check_for_arena(
        deck("Copies", [(forest, 53), (wish, 4), (bolt, 3)], [(bolt, 2)]), rules, lambda _n: [])
    basics = check_for_arena(
        deck("Basics", [(forest, 56), (wish, 4)], [(forest, 10)]), rules, lambda _n: [])
    with_tokens = check_for_arena(
        deck("Tokens", [(forest, 56), (wish, 4)], [(marshal, 1)]), rules, lambda _n: [])
    no_side = check_for_arena(deck("None", [(forest, 56), (wish, 4)], []), rules, lambda _n: [])
    old = check_for_arena(wishing, old_rules, lambda _n: [])

    text = deck_to_text(kept.export_deck, include_side=True,
                        tokens=[(_card("gt", "Goblin", content_kind="token"), 1)],
                        side_marker="// Sideboard")
    lines = text.splitlines()
    with tempfile.TemporaryDirectory() as directory:
        sent = _package(kept.export_deck, pathlib.Path(directory), sideboard=True)
        held = _package(left.export_deck, pathlib.Path(directory), sideboard=False)
    sent_pictures = sorted(name for name in _members(sent) if name.startswith(REAL_ART_DIRECTORY))
    held_pictures = sorted(name for name in _members(held) if name.startswith(REAL_ART_DIRECTORY))
    result = SendResult(SENT, deck_name="Wishing", total_cards=60, sideboard_cards=4)
    left_result = SendResult(SENT, deck_name="Unused", total_cards=60,
                             notes=("Sideboard left out: nothing in this deck uses it.",))
    package = ArenaPackage(data=b"", filename="x.zip", card_count=2, image_count=2)
    return (
        rules.format.sideboard.max_cards == 15 and old_rules.format.sideboard is None
        and rules.support.sideboard_users == frozenset({"burning_wish"})
        and rules.support.companions == frozenset({"lurrus_of_the_dream_den"})
        # Kept: Burning Wish uses it and Lurrus is a companion.
        and kept.sideboard_sent and not kept.blocked and not kept.sideboard_left_out
        and kept.sideboard_users == ("Burning Wish", "Lurrus of the Dream-Den")
        and (OK, "Sideboard: 4 cards",
             "Sent with the deck, because Burning Wish, Lurrus of the Dream-Den use it.")
        in arena_check_rows(kept)
        and arena_check_rows(kept)[0] == (OK, "60 cards", "Arena plays decks of 60 to 100 cards.")
        # Arena's marker, never a bare "Sideboard"; the deck, then the sideboard, then tokens.
        and "Sideboard" not in lines
        and lines.index("// Sideboard") < lines.index("1 Lava Axe [TST:6]") < lines.index("// Tokens")
        and lines.index("4 Burning Wish [TST:4]") < lines.index("// Sideboard")
        and sent_pictures == sorted(f"{REAL_ART_DIRECTORY}/{name} [TST].png" for name in (
            "Burning Wish", "Flame Slash", "Forest", "Lava Axe", "Lightning Bolt",
            "Lurrus of the Dream-Den"))
        # Nothing uses it: it stays here, said in Arena's words, and no picture of it goes.
        and not left.sideboard_sent and left.sideboard_left_out and not left.blocked
        and (INFO, "Sideboard left out: nothing in this deck uses it.",
             "Its 2 cards stay here. A sideboard goes with the deck only when a card like "
             "Burning Wish or a companion uses it.") in arena_check_rows(left)
        and held_pictures == [f"{REAL_ART_DIRECTORY}/Forest [TST].png",
                              f"{REAL_ART_DIRECTORY}/Lightning Bolt [TST].png"]
        and "Sideboard" not in deck_to_text(left.export_deck, include_side=False)
        # A companion alone keeps it.
        and companion_only.sideboard_sent
        and companion_only.sideboard_users == ("Lurrus of the Dream-Den",)
        # 16 cards is one too many.
        and too_big.blocked and too_big.limits.sideboard_cards == 16
        and (BAD, "Sideboard: 16 cards",
             "A sideboard can have at most 15 cards. This one has 16. Take out 1.")
        in arena_check_rows(too_big)
        and not any(row[1] == "Sideboard: 16 cards" and row[0] == OK
                    for row in arena_check_rows(too_big))
        # Four copies in the deck and sideboard together, said in Arena's words.
        and copies.blocked
        and (BAD, "Lightning Bolt: 5 copies",
             "Arena allows 4 of a card in the deck and sideboard together. This deck has "
             "3 in the deck and 2 in the sideboard. Take out 1.") in arena_check_rows(copies)
        # Basic lands are exempt there too, and the sideboard is not in the deck's size.
        and not basics.blocked and basics.limits.total_cards == 60
        # A sideboard card's tokens count once it is sent.
        and [token.name for token in with_tokens.missing_tokens] == ["Goblin"]
        and not check_for_arena(deck("Tokens", [(forest, 60)], [(marshal, 1)]),
                                rules, lambda _n: []).missing_tokens
        # No sideboard, no word of one.
        and not any("Sideboard" in row[1] for row in arena_check_rows(no_side))
        # An Arena before spec 0215 takes none: it stays here, as before.
        and not old.sideboard_sent
        and (INFO, "Sideboard stays here",
             "Your Proxic Arena takes no sideboard yet, so its 4 cards aren't sent.")
        in arena_check_rows(old)
        # Save Deck As keeps writing its own plain section.
        and "\nSideboard\n" in deck_to_text(wishing)
        # Arena's answer is shown as it is.
        and arena_sent_text(result, package).endswith(" Its sideboard of 4 cards went too.")
        and arena_sent_text(left_result, package).endswith(
            " Sideboard left out: nothing in this deck uses it."))


_SPECIALIZE_FACES = (
    ("w", "Skanos, White Dragon Vassal"), ("u", "Skanos, Blue Dragon Vassal"),
    ("b", "Skanos, Black Dragon Vassal"), ("r", "Skanos, Red Dragon Vassal"),
    ("g", "Skanos, Green Dragon Vassal"))


def _specialize_check():
    """ARN-019: a Specialize card brings a picture of each card it turns into, no crop."""
    from mtgdb.arena.export import BECOMES  # noqa: F401 (the unit kind exists)
    rules = rules_from_document({**_RULES_DOCUMENT, "cards": _RULES_DOCUMENT["cards"] + [
        {"name": "Skanos, Dragon Vassal", "faces": ["Skanos, Dragon Vassal"],
         "printings": ["HBG 18"]}],
        "editions": _RULES_DOCUMENT["editions"] + [
            {"code": "HBG", "scryfallCode": "hbg", "type": "", "date": ""}],
        "setCodes": {"TST": "TST", "HBG": "HBG"}})
    rows = {f"id-{letter}": _card(f"id-{letter}", name, "hbg", number=f"18{letter}")
            for letter, name in _SPECIALIZE_FACES}
    skanos = _card("sk", "Skanos, Dragon Vassal", "hbg", number="18",
                   type_line="Legendary Creature — Dragon Ranger")
    skanos["keywords"] = json.dumps(["Specialize"])
    skanos["related_parts"] = json.dumps(
        [{"component": "combo_piece", "id": "sk", "name": "Skanos, Dragon Vassal"}]
        + [{"component": "combo_piece", "id": f"id-{letter}", "name": name}
           for letter, name in _SPECIALIZE_FACES]
        + [{"component": "token", "id": "tok", "name": "Dragon"}])
    # A card that is not a Specialize card brings nothing for its combo pieces.
    other = _card("ot", "Lightning Bolt", number="2")
    other["related_parts"] = json.dumps(
        [{"component": "combo_piece", "id": "id-w", "name": "Skanos, White Dragon Vassal"}])
    forest = _card("fo", "Forest", number="1", type_line="Basic Land — Forest")
    asked = []

    def cards_of(ids):
        asked.append(list(ids))
        return [rows.get(identifier) for identifier in ids]

    holding = Deck("Skanos", "modern")
    holding.add(forest, "main", 55)
    holding.add(skanos, "main", 1)
    holding.add(other, "main", 4)
    check = check_for_arena(holding, rules, lambda _n: [], cards_of)
    plain = Deck("Plain", "modern")
    plain.add(forest, "main", 56)
    plain.add(other, "main", 4)
    plain_check = check_for_arena(plain, rules, lambda _n: [], cards_of)

    def crop(card, face_index):
        path = pathlib.Path(tempfile.gettempdir()) / f"crop-{card['id']}.jpg"
        path.write_bytes(b"\xff\xd8\xff" + card["id"].encode())
        return str(path)

    with tempfile.TemporaryDirectory() as directory:
        package = _package(check.export_deck, pathlib.Path(directory),
                           becomes=check.specialize_faces, ensure_crop=crop)
        missing = _package(check.export_deck, pathlib.Path(directory),
                           becomes=[dict(rows["id-w"], image_png=None)])
    members = _members(package)
    decklist = members["Skanos.txt"].decode("utf-8")
    faces = sorted(f"{REAL_ART_DIRECTORY}/{name} [HBG].png" for _l, name in _SPECIALIZE_FACES)
    return (
        [row["name"] for row in check.specialize_faces] == [name for _l, name in _SPECIALIZE_FACES]
        and asked[0] == [f"id-{letter}" for letter, _n in _SPECIALIZE_FACES]
        and not check.blocked
        and all(face in members for face in faces)
        and f"{REAL_ART_DIRECTORY}/Skanos, Dragon Vassal [HBG].png" in members
        # No crop for a specialized card; the base card keeps its own.
        and "art_crops/Skanos, Dragon Vassal [HBG].jpg" in members
        and not any(name.startswith("art_crops/Skanos, White") for name in members)
        and package.becomes_pictures == 5 and package.missing_art == ()
        and package.image_count == 3 + 5
        # Arena's name rule gives each face its own key; no deck line names one.
        and {_arena_index_key(face) for face in faces} == {
            name.lower() for _l, name in _SPECIALIZE_FACES}
        and "Skanos, White" not in decklist and "1 Skanos, Dragon Vassal" in decklist
        # A deck with none brings none, and does not ask; nor does a check with no reader.
        and plain_check.specialize_faces == () and len(asked) == 1
        and check_for_arena(holding, rules, lambda _n: []).specialize_faces == ()
        # A face with no picture is left out quietly: the card still plays.
        and missing.missing_art == () and missing.becomes_pictures == 0)


_ROLE_TYPE = "Token Enchantment — Aura Role // Token Enchantment — Aura Role"


def _role_sheet(identifier, name, set_code, number):
    sheet = _card(identifier, name, set_code, number=number, type_line=_ROLE_TYPE)
    sheet["content_kind"] = "card"  # Scryfall's flip layout: the database files it as a card
    return sheet


def _makes(card, *parts):
    card["related_parts"] = json.dumps([
        {"component": "token", "id": identifier, "name": name, "type_line": type_line}
        for identifier, name, type_line in parts])
    return card


def _roles_check():
    """ARN-010, ARN-013: the Roles a deck's cards make go on their own, each under its name."""
    from mtgdb.arena.pictures import turned_png
    from mtgdb.deck.arena_tokens import is_token_sheet, sheet_tokens
    rules = rules_from_document({**_RULES_DOCUMENT, "cards": _RULES_DOCUMENT["cards"] + [
        {"name": "A Maker", "faces": ["A Maker"], "printings": ["TST 11"]},
        {"name": "B Maker", "faces": ["B Maker"], "printings": ["TST 12"]},
        {"name": "Charming Scoundrel", "faces": ["Charming Scoundrel"], "printings": ["TST 10"]}]})
    sheets = {
        "wc": _role_sheet("wc", "Wicked // Cursed", "twoe", "17"),
        "wc-list": _role_sheet("wc-list", "Wicked // Cursed", "plst", "TWOE-17"),
        "ms": _role_sheet("ms", "Monster // Sorcerer", "twoe", "15"),
        "mv": _role_sheet("mv", "Monster // Virtuous", "twoc", "1"),
    }
    asked = []

    def cards_of(ids):
        asked.append(list(ids))
        return [sheets.get(identifier) for identifier in ids]

    forest = _card("fo", "Forest", number="1", type_line="Basic Land — Forest")
    scoundrel = _makes(_card("cs", "Charming Scoundrel", number="10", type_line="Creature"),
                       ("wc", "Wicked // Cursed", _ROLE_TYPE),
                       ("tr", "Treasure", "Token Artifact — Treasure"))
    first = _makes(_card("am", "A Maker", number="11", type_line="Creature"),
                   ("ms", "Monster // Sorcerer", _ROLE_TYPE))
    second = _makes(_card("bm", "B Maker", number="12", type_line="Creature"),
                    ("mv", "Monster // Virtuous", _ROLE_TYPE))
    deck = Deck("Roles", "modern")
    deck.add(forest, "main", 57)
    deck.add(scoundrel, "main", 1)
    deck.add(first, "main", 1)
    deck.add(second, "main", 1)
    check = check_for_arena(deck, rules, lambda _n: [], cards_of)
    brought = [(card["name"], card["set_code"], bool(card.get("upside_down")), quantity)
               for card, quantity in check.brought_tokens]
    # A sheet the player put in the deck wins, and is a token: not one of the 60.
    chosen = Deck("Chosen", "modern")
    chosen.add(forest, "main", 59)
    chosen.add(scoundrel, "main", 1)
    chosen.add(sheets["wc-list"], "main", 1)
    chosen_check = check_for_arena(chosen, rules, lambda _n: [], cards_of)
    unread = check_for_arena(deck, rules, lambda _n: [])
    turned = []

    def turn(path):
        turned.append(pathlib.Path(path).name)
        out = pathlib.Path(path).with_name("turned-" + pathlib.Path(path).name)
        out.write_bytes(b"turned")
        return str(out)

    def crop(card, face_index):
        path = pathlib.Path(tempfile.gettempdir()) / f"crop-{card['id']}-{card['name']}.jpg"
        path.write_bytes(b"\xff\xd8\xff" + card["id"].encode())
        return str(path)

    tokens = sheet_tokens(check.tokens)
    with tempfile.TemporaryDirectory() as directory:
        package = _package(check.export_deck, pathlib.Path(directory), tokens=tokens,
                           turn_picture=turn, ensure_crop=crop)
        members = _members(package)
        cursed = members.get(f"{REAL_ART_DIRECTORY}/Cursed [TWOE].png")
        # The turned picture itself: the sheet upside down, made once.
        from PIL import Image
        png = pathlib.Path(directory) / "sheet.png"
        sheet = Image.new("RGB", (2, 1))
        sheet.putpixel((0, 0), (255, 0, 0))
        sheet.save(png)
        made = turned_png(str(png))
        with Image.open(made) as picture:
            corner = picture.getpixel((1, 0))
        made_again = turned_png(str(png))
    decklist = members["Roles.txt"].decode("utf-8").splitlines()
    tokens_at = decklist.index("// Tokens")
    return (
        is_token_sheet(sheets["wc"]) and not is_token_sheet(
            _card("fi", "Fire // Ice", type_line="Instant // Instant"))
        and not is_token_sheet(_card("tr", "Treasure", type_line="Token Artifact — Treasure"))
        # Each Role once, from the first sheet carrying it in deck order (A Maker's
        # Monster, not B Maker's); the upside-down one marked.
        and brought == [("Monster", "twoe", False, 1), ("Sorcerer", "twoe", True, 1),
                        ("Virtuous", "twoc", True, 1), ("Wicked", "twoe", False, 1),
                        ("Cursed", "twoe", True, 1)]
        and not check.blocked and check.limits.total_cards == 60
        # The Roles are held now; an ordinary token is still the player's to add.
        and [token.name for token in check.missing_tokens] == ["Treasure"]
        and "Wicked // Cursed" in [token.name for token in check.held_tokens]
        # The player's own sheet wins, and only sheets are asked for, never ordinary tokens.
        and [card["name"] for card, _q in chosen_check.parts.tokens] == ["Wicked // Cursed"]
        and chosen_check.brought_tokens == () and chosen_check.limits.total_cards == 60
        and [card["set_code"] for card, _q in sheet_tokens(chosen_check.tokens)] == ["plst", "plst"]
        and all("tr" not in ids for ids in asked)
        # With no card reader nothing is brought, and the Role is missing as before.
        and unread.brought_tokens == ()
        and "Wicked // Cursed" in [token.name for token in unread.missing_tokens]
        # Each Role is its own token line and picture; the upside-down ones turned, no crop.
        and decklist[tokens_at + 1:] == [
            "1 Monster [TWOE:15]", "1 Sorcerer [TWOE:15]", "1 Virtuous [TWOC:1]",
            "1 Wicked [TWOE:17]", "1 Cursed [TWOE:17]"]
        and cursed == b"turned"
        # Only the three upside-down Roles were turned (the stub files a sheet by its id).
        and sorted(turned) == ["ms.png", "mv.png", "wc.png"]
        and "art_crops/Wicked [TWOE].jpg" in members
        and not any(name.startswith(("art_crops/Cursed", "art_crops/Sorcerer",
                                     "art_crops/Virtuous")) for name in members)
        and package.token_pictures == 5
        and corner == (255, 0, 0) and made_again == made)


def _meld_check():
    """ARN-019: a meld card brings its melded card's picture, once, with no crop."""
    brisela = _card("br", "Brisela, Voice of Nightmares", "emn", number="15b",
                    type_line="Legendary Creature — Eldrazi Angel")
    rows = {"br": brisela}
    gisela = _card("gi", "Gisela, the Broken Blade", "emn", number="28",
                   type_line="Legendary Creature — Angel Horror")
    bruna = _card("bu", "Bruna, the Fading Light", "emn", number="15a",
                  type_line="Legendary Creature — Angel Horror")
    for card in (gisela, bruna):
        card["related_parts"] = json.dumps([
            {"component": "meld_result", "id": "br", "name": "Brisela, Voice of Nightmares"},
            {"component": "meld_part", "id": "gi", "name": "Gisela, the Broken Blade"},
            {"component": "combo_piece", "id": "chk", "name": "Eldritch Moon Checklist"}])
    deck = Deck("Meld", "modern")
    deck.add(_card("fo", "Forest", number="1", type_line="Basic Land — Forest"), "main", 58)
    deck.add(gisela, "main", 1)
    deck.add(bruna, "main", 1)
    check = check_for_arena(deck, rules_from_document(_RULES_DOCUMENT), lambda _n: [],
                            lambda ids: [rows.get(identifier) for identifier in ids])

    def crop(card, face_index):
        path = pathlib.Path(tempfile.gettempdir()) / f"crop-{card['id']}.jpg"
        path.write_bytes(b"\xff\xd8\xff")
        return str(path)

    with tempfile.TemporaryDirectory() as directory:
        package = _package(check.export_deck, pathlib.Path(directory),
                           becomes=check.meld_results, ensure_crop=crop)
    members = _members(package)
    return (
        [row["name"] for row in check.meld_results] == ["Brisela, Voice of Nightmares"]
        and check.specialize_faces == ()
        and f"{REAL_ART_DIRECTORY}/Brisela, Voice of Nightmares [EMN].png" in members
        and "art_crops/Brisela, Voice of Nightmares [EMN].jpg" not in members
        and package.becomes_pictures == 1
        and "Brisela" not in members["Meld.txt"].decode("utf-8"))


def _placeholder_refresh_check():
    """ARN-017, PRN-006: a picture Scryfall changed since it was saved is downloaded again."""
    from mtgdb.core.background_jobs import JobCancelled
    from mtgdb.printing.service import download_validated_image
    from PIL import Image

    class Http:
        def __init__(self, fail=False):
            self.calls, self.fail = [], fail

        def download(self, url, path, progress_cb=None):
            self.calls.append(url)
            if self.fail:
                raise OSError("offline")
            if progress_cb:
                progress_cb(1, 1)
            Image.new("RGB", (1, 1), (0, 255, 0)).save(path, "PNG")

    with tempfile.TemporaryDirectory() as directory:
        path = pathlib.Path(directory) / "card.png"

        def placeholder(age):
            Image.new("RGB", (1, 1), (9, 9, 9)).save(path, "PNG")
            os.utime(path, (age, age))

        def colour():
            with Image.open(path) as image:
                return image.getpixel((0, 0))

        placeholder(1_000)
        newer = Http()
        download_validated_image("https://x/card.png?2000", str(path), "Card", http=newer)
        refreshed = colour()
        kept = Http()
        download_validated_image("https://x/card.png?2000", str(path), "Card", http=kept)
        placeholder(3_000)
        older = Http()
        download_validated_image("https://x/card.png?2000", str(path), "Card", http=older)
        unstamped = Http()
        download_validated_image("https://x/card.png", str(path), "Card", http=unstamped)
        placeholder(1_000)
        offline = Http(fail=True)
        offline_path = download_validated_image(
            "https://x/card.png?2000", str(path), "Card", http=offline)
        stopped = threading.Event()
        stopped.set()
        try:
            download_validated_image("https://x/card.png?2000", str(path), "Card",
                                     http=Http(), cancel_event=stopped)
            cancelled = False
        except JobCancelled:
            cancelled = True
        offline_colour = colour()
    return (
        newer.calls == ["https://x/card.png?2000"] and refreshed == (0, 255, 0)
        # Downloaded after the stamp: kept, as before.
        and kept.calls == [] and older.calls == [] and unstamped.calls == []
        # Offline: the old picture still goes, rather than none.
        and offline.calls and offline_path == str(path) and offline_colour == (9, 9, 9)
        and cancelled)


def _fingerprints_check():
    """ARN-017: a picture's SHA-256 is remembered by file, size and time, and kept for the next send."""
    from mtgdb.arena.pictures import PictureFingerprints
    with tempfile.TemporaryDirectory() as directory:
        base = pathlib.Path(directory)
        picture = base / "p.jpg"
        picture.write_bytes(b"one")
        record = base / "arena_fingerprints.json"
        first = PictureFingerprints(record)
        sha = first(picture)
        first.save()
        reopened = PictureFingerprints(record)
        # The record's key is the path as os.path.abspath writes it (a runner's
        # temp folder can have a short and a long spelling; resolve() picks the other).
        remembered = reopened._known.get(os.path.abspath(picture))
        picture.write_bytes(b"changed!")
        changed = reopened(picture)
    return (
        sha == hashlib.sha256(b"one").hexdigest()
        and remembered is not None and remembered[2] == sha
        and changed == hashlib.sha256(b"changed!").hexdigest())


def _rules_pictures_check():
    """ARN-017, ARN-012: what pictures Arena takes is its rules' to say; an Arena that does not say takes PNGs."""
    from mtgdb.deck.arena_support import _format
    told = _format({"minCards": 60, "maxCards": 100, "maxCopies": 4,
                    "pictures": {"formats": ["png", "jpeg"], "artCrops": True}}, [])
    silent = _format({"minCards": 60, "maxCards": 65, "maxCopies": 4}, [])
    source = (ROOT / "mtgdb/ui/arena_export.py").read_text(encoding="utf-8")
    return (
        told.max_cards == 100 and told.picture_formats == {"png", "jpeg"} and told.art_crops
        and silent.picture_formats == {"png"} and not silent.art_crops
        # The window follows them: WebP or light JPEGs, and crops, only when Arena takes them.
        and "picture_preparer(" in source and "prepare_picture=prepare," in source
        and "rules_format.art_crops" in source and "if crops else None" in source
        # A picture Arena said it held but lost: sent again, every picture.
        and 'result.code == "PICTURE_NOT_HELD"' in source and "pack(None)" in source
        # A removed link stops the send before packing.
        and "except ArenaLinkRefused:" in source and "SendResult(UNAUTHORIZED)" in source
        # The upload's bytes are shown as they go.
        and "progress=uploaded" in source)


def _only_the_window_names_arena_check():
    """ARN-016: Proxic Arena is named to a player only by the export window and its button.

    Every string a UI module could show is read from its syntax tree
    (docstrings left out, comments are not in the tree); outside the
    window's two modules the only one naming Proxic Arena is the menu bar
    button. Wizards' MTG Arena (the Paper / Arena / MTGO printing filter) is
    a different game and is not matched.
    """
    window = {"arena_export.py", "arena_connection.py"}
    found = []
    for path in sorted((ROOT / "mtgdb/ui").glob("*.py")):
        if path.name in window:
            continue
        tree = ast.parse(path.read_text(encoding="utf-8"))
        docstrings = {
            id(node.body[0].value) for node in ast.walk(tree)
            if isinstance(node, (ast.Module, ast.ClassDef, ast.FunctionDef,
                                 ast.AsyncFunctionDef))
            and node.body and isinstance(node.body[0], ast.Expr)
            and isinstance(node.body[0].value, ast.Constant)}
        for node in ast.walk(tree):
            if (isinstance(node, ast.Constant) and isinstance(node.value, str)
                    and id(node) not in docstrings and "Proxic Arena" in node.value):
                found.append((path.name, node.value))
    deck = (ROOT / "mtgdb/ui/deck.py").read_text(encoding="utf-8")
    search = (ROOT / "mtgdb/ui/search.py").read_text(encoding="utf-8")
    finder = search.split("def _search_for_token_names")[1].split("\n    def ")[0]
    return (
        found == [("app.py", "Proxic Arena Export")]
        # The deck panel counts and sorts every card as it always has.
        and "arena" not in deck.lower()
        and "card_count_text(self.deck.total('main'))" in deck
        and "_cards_before_tokens" not in deck
        # Find token is the window's; it searches Tokens by name.
        and 'self._selected_traits = {"content_tokens"}' in finder
        and "self._set_exact_name_batch(names)" in finder)


def main():
    checks = {
        "art filenames resolve through Arena's own rule": _art_naming_check(),
        "one image per distinct card name reaches the package": _one_image_per_name_check(),
        "the package holds the decklist and pictures, built in memory": _package_layout_check(),
        "pictures Arena already holds are named, not sent": _held_pictures_check(),
        "token cards ride in the Tokens section with their pictures": _tokens_in_package_check(),
        "a cancelled package writes nothing": _cancel_check(),
        "a card that turns over also bundles its back face": _back_face_check(),
        "the package module owns naming only and is handed its downloader":
            _injected_downloader_check(),
        "a printing Arena lacks goes as one it has, in Arena's order": _printing_swap_check(),
        "the real Island and Space Beleren refusals go as printings Arena has":
            _shipped_rules_printing_check(),
        "an Arena that takes any printing gets the deck's own, but for the cards it marks":
            _keep_printing_check(),
        "a deck of printings Arena has goes exactly as it is": _unchanged_package_check(),
        "the deck check reads in plain words, red for what Arena refuses": _rows_check(),
        "the name on Arena is checked as Arena compares names": _name_check(),
        "tokens are named in plain words, a warning and never a refusal": _token_words_check(),
        "the window says what reached the Deck Depot and why Send is off": _send_words_check(),
        "one window, off Tk, cancellable, saving no file": _window_contract_check(),
        "only the export window and its button name Proxic Arena to a player":
            _only_the_window_names_arena_check(),
        "a print PNG goes as its light JPEG: full size, much lighter, made once":
            _light_pictures_check(),
        "a WebP at quality 90 from the PNG when Arena takes WebP, else the JPEG":
            _webp_pictures_check(),
        "art crops go as WebP 80 when Arena's rules take them, else as JPEG": _webp_crops_check(),
        "each picture's art crop is Scryfall's crop of that face": _art_crop_source_check(),
        "JPEGs and art crops when Arena takes them, stored, the same deck the same bytes":
            _jpeg_and_crops_package_check(),
        "each other printing of a card goes as its own picture, when Arena takes them":
            _printing_pictures_check(),
        "a picture's fingerprint is remembered for the next send": _fingerprints_check(),
        "what pictures go is Arena's rules' to say, and the window follows them":
            _rules_pictures_check(),
        "a sideboard goes only when something uses it, checked with the deck (spec 0215)":
            _sideboard_check(),
        "a Specialize card brings each card it turns into (spec 0207)": _specialize_check(),
        "the Roles a deck's cards make go on their own, each under its name": _roles_check(),
        "a meld card brings its melded card's picture": _meld_check(),
        "a picture Scryfall changed since it was saved is downloaded again":
            _placeholder_refresh_check(),
    }
    ok = True
    for label, passed in checks.items():
        print(f"  [{'PASS' if passed else 'FAIL'}] {label}")
        ok &= bool(passed)
    print("\nARENA EXPORT:", "ALL PASS" if ok else "FAILURES")
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
