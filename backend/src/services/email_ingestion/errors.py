"""What can go wrong while reading mail."""


class MailError(Exception):
    """A mailbox could not be read."""


class MailAuthError(MailError):
    """The server rejected the sign-in."""


class MailUnavailable(MailError):
    """Network or server trouble; the same request may work later."""


class MessageNotFound(MailError):
    """This mailbox has no such message."""
