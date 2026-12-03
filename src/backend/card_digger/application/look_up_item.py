"""Read one listing by its identifier. One request.

For a caller that already knows which listing it means and wants to know how
it stands now: whether it is still for sale, at what price, and when it was
listed. Nothing is paged and nothing is collected, so there is no
`CollectionMeta` here — the answer is the listing, or the reason there is none.

**A listing that is gone is not a listing that sold.** Mercari answers 404 for
one that was deleted, and that arrives here as `not_found_404`, apart from a
listing that came back saying `sold_out`. A caller that folded the two together
would be recording a sale nobody saw.
"""

from __future__ import annotations

from dataclasses import dataclass

from card_digger.application.collection import RequestGate
from card_digger.domain.errors import MarketplaceError, Operation, SafetyStop
from card_digger.domain.models import CollectionError, MarketplaceItem
from card_digger.domain.ports import Clock, MarketplacePort, Sleeper


#: Longer than any identifier Mercari issues (`m` and eleven digits, measured),
#: and short enough that a pasted paragraph is refused before it is sent.
ITEM_ID_MAX_LENGTH = 64


class InvalidItemId(Exception):
    """The identifier is not one. The caller's mistake, never sent on."""


@dataclass(frozen=True)
class ItemLookup:
    item_id: str
    #: None when the listing could not be read. `error` says why.
    item: MarketplaceItem | None
    #: None with no item means the safety stop: no single request failed, the
    #: run refused to make one.
    error: CollectionError | None = None


def clean_item_id(item_id: str) -> str:
    """The identifier with the surrounding whitespace removed, or a refusal.

    Whitespace inside it is refused rather than removed, for the same reason
    as a seller's: an identifier is copied, not typed.
    """
    cleaned = item_id.strip()
    if not cleaned or len(cleaned) > ITEM_ID_MAX_LENGTH:
        raise InvalidItemId()
    if any(character.isspace() for character in cleaned):
        raise InvalidItemId()
    return cleaned


async def look_up_item(
    port: MarketplacePort,
    item_id: str,
    *,
    clock: Clock,
    sleeper: Sleeper,
    gate: RequestGate | None = None,
) -> ItemLookup:
    """Ask the marketplace for one listing, through the shared gate."""
    gate = gate or RequestGate(clock, sleeper)
    try:
        item = await gate.run(Operation.ITEM, lambda: port.get_item(item_id))
    except SafetyStop:
        return ItemLookup(item_id=item_id, item=None)
    except MarketplaceError as error:
        return ItemLookup(
            item_id=item_id,
            item=None,
            error=CollectionError(code=error.code, operation=error.operation),
        )
    return ItemLookup(item_id=item_id, item=item)
