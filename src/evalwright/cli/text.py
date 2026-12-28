"""Text for the terminal, shared by the commands."""


def one_line(text: str) -> str:
    """``text`` with each character that isn't printable replaced by its escape.

    A path or an answer of the daemon may hold anything: line breaks, escape codes, characters
    that change the direction of the text, and bytes that aren't UTF-8 and can't print.
    """
    return "".join(c if c.isprintable() else repr(c)[1:-1] for c in text)
