"""OpenProject read operations and ticket identifiers shared with the router."""

import re

from .notify import OPENPROJECT

OPENPROJECT_READS = ("assigned_open", "search_title", "ticket_progress")

NUMBER = r"[1-9][0-9]{0,18}"
NUMBER_TOKEN = re.compile(rf"(?<![a-zA-Z0-9])({NUMBER})(?![a-zA-Z0-9])")
WORK_PACKAGE_LINK_PATH = r"/(?:projects/[a-z0-9_-]+/)?work_packages/"
TICKET_LINK = (
    rf"{re.escape(OPENPROJECT)}{WORK_PACKAGE_LINK_PATH}({NUMBER})(?![a-z0-9_])|"
    if OPENPROJECT
    else ""
)
TICKET_REFERENCE = re.compile(
    TICKET_LINK + rf"#\s*({NUMBER})(?![0-9])"
    rf"|(?:工单|tickets?)\s*#?\s*({NUMBER})(?![0-9])"
    rf"|(?<![0-9])({NUMBER})\s*号\s*(?:工单|tickets?)",
    re.IGNORECASE,
)
TICKET_TOPIC = re.compile(rf"ticket:({NUMBER})")


def ticket_references(text):
    return tuple(
        dict.fromkeys(
            match[match.lastindex] for match in TICKET_REFERENCE.finditer(text)
        )
    )
