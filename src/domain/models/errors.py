"""Business rule violations. Trying again cannot fix any of them."""


class FactConflict(Exception):
    """The ID of an event or a notice was reused with different content."""


class LateFact(Exception):
    """A new fact arrived after its window closed."""


class WindowOverflow(Exception):
    """A window holds more facts than its close event expects."""


class PostingConflict(Exception):
    """An entry, or a step of a payment, contradicts what is already in the ledger."""


class WrongState(Exception):
    """A case is in a state that does not allow the step."""
