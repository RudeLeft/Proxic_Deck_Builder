"""Proxic Arena's deck rules as this application reads them, and the names a deck carries that Arena cannot play.

Proxic Arena publishes its deck rules (its specs 0021, 0022 and 0024): every
card it can play, every printing of each it has -- in the order Arena prefers
them -- the set codes it answers to, whether it takes any printing of a card it
plays and which cards' printings change them, and Open Format's limits. The Deck Builder
follows that document and knows nothing of how Arena plays a card, so when
Arena's game engine changes, every export follows with no release here
(DECK-012, ARN-015).

The document arrives three ways, all in the one shape this module reads: fresh
from a linked Arena, as the copy saved from the last download, or as the copy
built into the program (``ARENA_DECK_RULES_FILE`` in ``ui/assets.py``) for a
computer never linked. Fetching and saving belong to ``arena/connection.py``;
which printing an export uses to ``deck/arena_printings.py``; the size and copy
limits to ``deck/arena_limits.py``.

The name key mirrors Arena's own lookup: accents are stripped, the name is
lowercased, apostrophes and commas are dropped, and every other run of
non-alphanumeric characters becomes one underscore. Both the curly and the
straight apostrophe are dropped, which Arena's own rule does not do, because
the two spellings of one name must not read as two different cards.
"""

from __future__ import annotations

from dataclasses import dataclass, field
import json
from types import MappingProxyType
import unicodedata

FACE_SEPARATOR = " // "

# One printing in the document: Arena's edition code and collector number,
# joined by a space, which neither ever contains.
PRINTING_SEPARATOR = " "

# The parts every rules document carries; one missing means it is not one.
RULES_DOCUMENT_PARTS = ("rulesVersion", "format", "cards", "editions", "setCodes")


def _empty_mapping():
    return MappingProxyType({})


@dataclass(frozen=True)
class ArenaSupport:
    """Which cards and printings Arena can play.

    ``names`` holds lookup keys, of every card and every face. ``printings``
    maps a card's key to the printings Arena has of it, each ``"<EDITION>
    <NUMBER>"``, in the order Arena prefers them (a tuple: the order is
    Arena's instruction, ARN-011). ``set_codes`` maps every set code Arena
    accepts, upper-cased, to the edition it finds, and ``editions`` gives each
    edition's ``(Scryfall set code, edition type, release date)``. Empty means
    "not known", and callers report and change nothing.

    ``any_printing`` is Arena's ``format.anyPrinting`` (its spec 0024): Arena
    keeps any printing of a card it plays, except the cards keyed in
    ``printing_matters`` (and their faces), whose printing changes the card, so
    only a printing listed for them is taken. False, as an older Arena's rules
    leave it, means every card's printing must be one listed.

    ``sideboard_users`` and ``companions`` (Arena spec 0215) hold the keys of
    the cards Arena marks ``sideboard`` ``USES`` (a card that reaches outside
    the game, or puts a card there: Burning Wish) and ``COMPANION``: a deck's
    sideboard is kept only when its main deck holds the first or its sideboard
    the second. Arena's own engine decides which cards those are; nothing here
    reads rules text.
    """

    names: frozenset = frozenset()
    printings: object = field(default_factory=_empty_mapping)
    set_codes: object = field(default_factory=_empty_mapping)
    editions: object = field(default_factory=_empty_mapping)
    any_printing: bool = False
    printing_matters: frozenset = frozenset()
    sideboard_users: frozenset = frozenset()
    companions: frozenset = frozenset()

    @property
    def knows_printings(self):
        return bool(self.printings)


@dataclass(frozen=True)
class ArenaSideboard:
    """The sideboard Arena takes (its spec 0215), as its rules' ``format.sideboard`` says.

    Up to ``max_cards`` cards, a companion one of them, after the ``marker``
    line; copies count with the main deck's when ``copies_with_main``. With
    ``only_when_used`` Arena keeps it only when something in the deck uses it,
    and otherwise answers ``left_out_note``.
    """

    max_cards: int
    copies_with_main: bool = True
    marker: str = "// Sideboard"
    only_when_used: bool = True
    left_out_note: str = "Sideboard left out: nothing in this deck uses it."


@dataclass(frozen=True)
class ArenaFormat:
    """The deck limits Arena's import enforces, as its document states them.

    ``unlimited`` holds the keys of the cards exempt from ``max_copies`` (the
    basic lands, and only those). ``side_decks`` maps a side deck's name
    (``CONTRAPTIONS``, ``ATTRACTIONS``) to ``(fewest cards, copies of each)``,
    and ``sections`` maps a card's key to the side deck it goes to; such a card
    is not in the main deck's count. ``picture_formats`` are the picture files
    a package may carry (``png``, and ``jpeg`` from Arena 1.28.0) and
    ``art_crops`` whether it takes each picture's art crop; an Arena that does
    not say takes PNGs and no crops. ``printing_pictures`` (Arena 1.32.0) is
    whether it takes a picture of each printing of a card the deck holds in
    more than one (``<Name> [SET-NUM]``); one that does not say takes one
    picture per name. ``crop_formats`` (Arena spec 0161) are the forms an art
    crop may take; an Arena that does not say takes JPEG crops.
    ``sideboard`` (Arena spec 0215) is the sideboard Arena takes, or None for
    an Arena that takes none (its rules say ``false``, or nothing).
    """

    min_cards: int
    max_cards: int
    max_copies: int
    unlimited: frozenset = frozenset()
    side_decks: object = field(default_factory=_empty_mapping)
    sections: object = field(default_factory=_empty_mapping)
    picture_formats: frozenset = frozenset({"png"})
    art_crops: bool = False
    printing_pictures: bool = False
    crop_formats: frozenset = frozenset({"jpeg"})
    sideboard: ArenaSideboard | None = None


@dataclass(frozen=True)
class ArenaRules:
    """One rules document, read: what Arena plays, its format, and where it came from."""

    support: ArenaSupport = field(default_factory=ArenaSupport)
    format: ArenaFormat | None = None
    rules_version: str = ""

    @property
    def known(self):
        return self.format is not None


def front_face_name(name):
    """Return the face a card is played from, which is the one Arena looks up.

    A stored name holds every face ("Delver of Secrets // Insectile
    Aberration"); Arena files such a card under its front face alone.
    """
    text = str(name or "")
    head = text.split(FACE_SEPARATOR, 1)[0]
    return head.strip()


def normalize_card_name(name):
    """Return the lookup key Arena would derive from ``name``."""
    decomposed = unicodedata.normalize("NFKD", str(name or ""))
    letters = []
    for character in decomposed:
        if unicodedata.combining(character):
            continue
        lowered = character.lower()
        if lowered in ("'", "’", ","):
            continue
        if not ("a" <= lowered <= "z" or "0" <= lowered <= "9"):
            if letters and letters[-1] == "_":
                continue
            lowered = "_"
        letters.append(lowered)
    return "".join(letters).strip("_")


def card_key(name):
    """The key of a stored card name: its front face, normalized."""
    return normalize_card_name(front_face_name(name))


def rules_from_document(payload):
    """Read one rules document, or return an empty ``ArenaRules`` when it is not one.

    Anything malformed yields "not known" rather than an exception: a broken
    download or a damaged saved copy MUST NOT turn an export into a failure,
    and the caller falls back to the next copy it has.
    """
    if not isinstance(payload, dict) or any(
            part not in payload for part in RULES_DOCUMENT_PARTS):
        return ArenaRules()
    try:
        support = _support(payload["cards"], payload["setCodes"], payload["editions"],
                           payload["format"].get("anyPrinting") is True)
        rules_format = _format(payload["format"], payload["cards"])
    except (TypeError, ValueError, KeyError, AttributeError):
        return ArenaRules()
    return ArenaRules(
        support=support, format=rules_format,
        rules_version=str(payload.get("rulesVersion") or ""))


def load_arena_rules(path):
    """Read a saved or built-in rules document; empty when missing or unreadable."""
    try:
        with open(path, encoding="utf-8") as handle:
            payload = json.load(handle)
    except (OSError, ValueError):
        return ArenaRules()
    return rules_from_document(payload)


def _support(cards, set_codes, editions, any_printing=False):
    names = set()
    printings = {}
    faces_of = {}
    matters = set()
    sideboard = {"USES": set(), "COMPANION": set()}
    for card in cards:
        key = card_key(card["name"])
        if not key:
            continue
        names.add(key)
        if card.get("printingMatters") is True:
            matters.add(key)
        if card.get("sideboard") in sideboard:
            sideboard[card["sideboard"]].add(key)
        # A card's own printings, never another card's: a face can share a
        # name with a card (Emeritus of Conflict turns over to Lightning Bolt).
        # In Arena's order, once each.
        printings[key] = tuple(dict.fromkeys(str(p) for p in card.get("printings") or ()))
        for face in card.get("faces") or ():
            face_key = card_key(face)
            if face_key:
                names.add(face_key)
                faces_of.setdefault(face_key, key)
    own = set(printings)
    for face_key, owner in faces_of.items():
        printings.setdefault(face_key, printings.get(owner, ()))
        # A face takes its card's printings, and so whether they matter.
        if face_key not in own and owner in matters:
            matters.add(face_key)
    codes = {str(code).upper(): str(edition) for code, edition in set_codes.items()}
    table = {}
    for edition in editions:
        table[str(edition["code"])] = (
            str(edition.get("scryfallCode") or edition["code"]).casefold(),
            str(edition.get("type") or ""),
            str(edition.get("date") or ""))
    return ArenaSupport(
        names=frozenset(names), printings=MappingProxyType(printings),
        set_codes=MappingProxyType(codes), editions=MappingProxyType(table),
        any_printing=any_printing, printing_matters=frozenset(matters),
        sideboard_users=frozenset(sideboard["USES"]),
        companions=frozenset(sideboard["COMPANION"]))


def _format(raw, cards):
    sides = {
        str(name): (int(rule["minCards"]), int(rule["maxCopies"]))
        for name, rule in (raw.get("sideDecks") or {}).items()}
    sections = {}
    for card in cards:
        section = card.get("section")
        if section in sides:
            sections[card_key(card["name"])] = section
    return ArenaFormat(
        min_cards=int(raw["minCards"]), max_cards=int(raw["maxCards"]),
        max_copies=int(raw["maxCopies"]),
        unlimited=frozenset(
            normalize_card_name(name) for name in raw.get("unlimitedCopies") or ()),
        side_decks=MappingProxyType(sides),
        sections=MappingProxyType(sections),
        sideboard=_sideboard(raw.get("sideboard")),
        **_pictures(raw.get("pictures")))


def _sideboard(raw):
    """The sideboard Arena takes, or None: ``false`` or nothing is an Arena before spec 0215."""
    if not isinstance(raw, dict):
        return None
    defaults = ArenaSideboard(max_cards=0)
    return ArenaSideboard(
        max_cards=int(raw["maxCards"]),
        copies_with_main=raw.get("copiesCountWithMain") is not False,
        marker=str(raw.get("marker") or defaults.marker),
        only_when_used=raw.get("onlyWhenUsed") is not False,
        left_out_note=str(raw.get("leftOutNote") or defaults.left_out_note))


def _pictures(raw):
    """What pictures a package may carry; PNGs and no crops when Arena does not say."""
    if not isinstance(raw, dict):
        return {}
    formats = frozenset(
        str(name).casefold() for name in raw.get("formats") or () if isinstance(name, str))
    crop_formats = frozenset(
        str(name).casefold() for name in raw.get("cropFormats") or () if isinstance(name, str))
    return {"picture_formats": formats or frozenset({"png"}),
            "art_crops": raw.get("artCrops") is True,
            "printing_pictures": raw.get("printings") is True,
            "crop_formats": crop_formats or frozenset({"jpeg"})}


def unsupported_deck_names(deck, supported, boards=("main", "side")):
    """Return the deck's distinct card names Arena holds no script for.

    Names are returned as they are stored, so they can be shown to the person
    who recognizes them, and deduplicated by lookup key, so one card listed in
    both boards is reported once. An empty ``supported`` set means the rules
    were unavailable, and nothing is reported. ``boards`` narrows the look to
    what is actually exported, so a card left out is never reported as lost.
    """
    if not supported:
        return []
    found = {}
    for board in boards:
        for entry in deck.entries(board):
            card = entry.get("card") or {}
            stored = str(card.get("name") or "").strip()
            if not stored:
                continue
            key = card_key(stored)
            if not key or key in supported:
                continue
            found.setdefault(key, stored)
    return sorted(found.values(), key=str.casefold)
