"""One deck checked against Proxic Arena's deck rules, for the export window.

Everything the Proxic Arena Export window shows about a deck is measured here,
off Tk, from a detached snapshot and the rules Arena published: which cards
travel and which token cards ride along for their pictures (``arena_tokens``),
which printing each card goes in (``arena_printings``), the size and copy
limits and repeated legendary cards (``arena_limits``), the cards Arena cannot
play (``arena_support``), and the tokens the deck's cards make with no picture
in the deck. The window only words and draws the answer.

A sideboard goes along only to an Arena that takes one (its spec 0215,
``ArenaFormat.sideboard``) and only when something in the deck uses it: a main
deck card Arena marks as reaching outside the game (Burning Wish), or a
companion in the sideboard. Otherwise Arena would leave it out anyway, so it
stays here and its pictures are not sent. A sent sideboard is checked like the
main deck: its size, its copies added to the main deck's, its cards' printings
and playability, the tokens its cards make.

A Specialize card (Alchemy) turns into one of five other cards in a game, each
its own Scryfall card linked from the base card as a ``combo_piece``; those
are the deck's ``specialize_faces``, sent for their pictures (Arena spec 0207).
A meld card's melded card (Brisela) is its own Scryfall card too, linked as a
``meld_result``: the deck's ``meld_results``, sent the same way (Arena
Decision 100).

The Roles a deck's cards make go along on their own (Arena Decision 100):
Scryfall prints them on sheets the database files as cards ("Wicked //
Cursed"), which a player cannot find as tokens. Each card names its own
sheet; the first card naming a Role picks that Role's sheet, and a sheet the
player put in the deck wins over all. They are the deck's ``brought_tokens``,
each Role a token card of its own.

A deck Arena's import would refuse is ``blocked``: too few or too many cards,
too many copies, a short side deck, too big a sideboard, or a card Arena cannot
play, since one such card refuses the whole import. Everything else -- a
repeated legendary card, printings swapped, tokens without a picture, a
sideboard left out -- is information and never stops a send.
"""

from __future__ import annotations

from dataclasses import dataclass

from mtgdb.core.scryfall_json import json_list
from mtgdb.deck.arena_limits import ArenaDeckLimits, arena_deck_limits
from mtgdb.deck.arena_printings import arena_export_deck
from mtgdb.deck.arena_support import (
    ArenaRules, card_key, front_face_name, unsupported_deck_names)
from mtgdb.deck.arena_tokens import (
    ArenaDeckParts, is_token_sheet, sheet_tokens, split_for_arena, token_status)
from mtgdb.deck.model import Deck


@dataclass(frozen=True)
class ArenaCheck:
    """A deck measured against Arena's rules. ``limits`` is None when the rules are unknown."""

    rules: ArenaRules
    parts: ArenaDeckParts
    # The cards as they would be sent: each in a printing Arena has.
    export_deck: Deck
    swaps: tuple = ()
    limits: ArenaDeckLimits | None = None
    unsupported: tuple = ()
    held_tokens: tuple = ()
    missing_tokens: tuple = ()
    sideboard_count: int = 0
    # Whether the sideboard goes with the deck (Arena spec 0215), and the
    # front-face names of the cards that use it: main-deck cards that reach
    # outside the game, then sideboard companions.
    sideboard_sent: bool = False
    sideboard_users: tuple = ()
    # The specialized cards of the deck's Specialize cards, as full card rows,
    # each sent for its picture (Arena spec 0207).
    specialize_faces: tuple = ()
    # The melded cards of the deck's meld cards, as full card rows (Decision 100).
    meld_results: tuple = ()
    # Token sheets sent on their own for the Roles the deck's cards make,
    # ``(card, 1)`` each, as the Tokens section takes them (Decision 100).
    brought_tokens: tuple = ()

    @property
    def tokens(self):
        """Every token card that goes: the deck's own, then those brought on their own."""
        return tuple(self.parts.tokens) + tuple(self.brought_tokens)

    @property
    def sideboard_left_out(self):
        """True when Arena takes a sideboard but nothing in this one's deck uses it."""
        return (bool(self.sideboard_count) and not self.sideboard_sent
                and self.rules.format is not None and self.rules.format.sideboard is not None)

    @property
    def blocked(self):
        """True when Arena's import would refuse the deck as it stands."""
        if not self.parts.cards.total("main"):
            return True
        if self.unsupported:
            return True
        return self.limits is not None and not self.limits.allowed


def sideboard_users(cards, rules):
    """The front-face names of the cards that make Arena keep ``cards``' sideboard.

    Empty when Arena takes no sideboard, the deck has none, or nothing uses it.
    An Arena that keeps every sideboard (``only_when_used`` false) keeps this
    one whatever is in it; the names are then those of any card that uses it.
    """
    side_rules = rules.format.sideboard if rules.format is not None else None
    if side_rules is None or not cards.total("side"):
        return ()
    found = {}
    for board, keys in (("main", rules.support.sideboard_users),
                        ("side", rules.support.companions)):
        for entry in cards.entries(board):
            name = front_face_name((entry.get("card") or {}).get("name"))
            if name and card_key(name) in keys:
                found.setdefault(name.casefold(), name)
    return tuple(found.values())


def specialize_faces(deck, boards, cards_of):
    """The cards ``deck``'s Specialize cards turn into, one row each, in deck order.

    Each Specialize card links its five specialized cards in ``related_parts``
    as ``combo_piece`` entries (Scryfall); ``cards_of(ids)`` reads their rows,
    None for one not in the database (left out). Only a card whose keywords
    hold Specialize is read, because other cards use ``combo_piece`` too.
    """
    if cards_of is None:
        return ()
    wanted = {}
    for board in boards:
        for entry in deck.entries(board):
            card = entry.get("card") or {}
            if "specialize" not in {str(word).casefold() for word in json_list(card.get("keywords"))}:
                continue
            own = str(card.get("name") or "").casefold()
            for part in json_list(card.get("related_parts")):
                if (isinstance(part, dict) and part.get("component") == "combo_piece"
                        and part.get("id")
                        and str(part.get("name") or "").casefold() != own):
                    wanted.setdefault(str(part["id"]), None)
    if not wanted:
        return ()
    return tuple(row for row in cards_of(list(wanted)) or () if row)


def _linked_ids(deck, boards, wanted):
    """The ids of the cards ``deck``'s cards link to, in deck order: ``wanted(card, part)`` picks."""
    found = {}
    for board in boards:
        for entry in deck.entries(board):
            card = entry.get("card") or {}
            for part in json_list(card.get("related_parts")):
                if isinstance(part, dict) and part.get("id") and wanted(card, part):
                    found.setdefault(str(part["id"]), None)
    return list(found)


def meld_results(deck, boards, cards_of):
    """The melded cards of ``deck``'s meld cards, one row per name, in deck order."""
    if cards_of is None:
        return ()
    ids = _linked_ids(deck, boards, lambda _card, part: part.get("component") == "meld_result")
    named = {}
    for row in (cards_of(ids) if ids else ()) or ():
        if row:
            named.setdefault(front_face_name(row.get("name")).casefold(), row)
    return tuple(named.values())


def brought_token_sheets(deck, boards, cards_of, held):
    """The Roles the deck's cards make, each a token card ``(card, 1)``, none it already holds.

    Only a sheet the database files as a card (``is_token_sheet``) is brought:
    an ordinary token is the player's to add. Each Role goes alone, under its
    own name, cut from the first sheet that carries it (``sheet_tokens``: the
    second Role on a sheet is marked ``upside_down``). ``held`` are the deck's
    own token cards, ``(card, quantity)``; a name one of them covers stays theirs.
    """
    if cards_of is None:
        return ()
    ids = _linked_ids(deck, boards, lambda _card, part: (
        part.get("component") == "token" and " // " in str(part.get("name") or "")))
    taken = set()
    for card, _quantity in held:
        taken.update(name.strip().casefold() for name in str(card.get("name") or "").split(" // "))
    brought = []
    for row in (cards_of(ids) if ids else ()) or ():
        if not row or not is_token_sheet(row):
            continue
        for token, quantity in sheet_tokens([(row, 1)]):
            key = str(token.get("name") or "").casefold()
            if key and key not in taken:
                taken.add(key)
                brought.append((token, quantity))
    return tuple(brought)


def check_for_arena(deck, rules, printings_of, cards_of=None):
    """Return the ``ArenaCheck`` of a detached ``deck`` under ``rules``.

    ``printings_of(name)`` reads the Scryfall printings of a name; it is asked
    only for a card whose printing Arena does not have, and only here, on the
    worker that runs this. ``cards_of(ids)`` reads card rows by Scryfall id,
    for the Specialize cards' faces; without it none are sent.
    """
    parts = split_for_arena(deck)
    cards = parts.cards
    users = sideboard_users(cards, rules)
    side_rules = rules.format.sideboard if rules.format is not None else None
    sent = bool(side_rules is not None and cards.total("side")
                and (users or not side_rules.only_when_used))
    boards = ("main", "side") if sent else ("main",)
    limits = (arena_deck_limits(cards, rules.format, sideboard=sent)
              if rules.known else None)
    unsupported = tuple(unsupported_deck_names(
        cards, rules.support.names, boards=boards))
    export_deck, swaps = arena_export_deck(
        cards, rules.support, printings_of, boards=boards)
    brought = brought_token_sheets(cards, boards, cards_of, parts.tokens)
    held, missing = token_status(deck, boards, brought)
    return ArenaCheck(
        rules=rules, parts=parts, export_deck=export_deck, swaps=tuple(swaps),
        limits=limits, unsupported=unsupported, held_tokens=held,
        missing_tokens=missing, sideboard_count=cards.total("side"),
        sideboard_sent=sent, sideboard_users=users,
        specialize_faces=specialize_faces(cards, boards, cards_of),
        meld_results=meld_results(cards, boards, cards_of), brought_tokens=brought)
