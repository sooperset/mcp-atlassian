"""Markdown delimiters shared by Jira wiki and ADF writers."""


def link_target_end(text: str, start: int, first_close: int) -> int:
    """Skip balanced parentheses in a URL, retaining the existing title parser."""
    if "(" not in text[start:first_close]:
        return first_close
    depth = 0
    for pos in range(start, len(text)):
        char = text[pos]
        if char.isspace() and not depth:
            # The existing title parser expects the first ')' after the URL.
            end = text.find(")", pos)
            return end if end >= 0 else first_close
        if char.isspace() or char in "[]":
            break
        if char == "(":
            depth += 1
        elif char == ")":
            if not depth:
                return pos
            depth -= 1
    return first_close
