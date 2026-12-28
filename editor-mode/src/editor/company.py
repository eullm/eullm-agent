"""The company behind the hosted service, for the pages of its own
installation only.

The ISO certifications belong to I3K Technologies Srl, and cover its
management systems, not the software: whoever installs EuLLM Agent on their
own server must not show them. So they appear only where the service is
I3K's, that is on redazia.com and its subdomains (app.redazia.com)."""

from __future__ import annotations

from urllib.parse import urlsplit

NAME = "I3K Technologies Srl"
HOSTED_ON = "redazia.com"
# The records in the IAF CertSearch register. Only the standard and the link:
# no certificate numbers, bodies, dates or logos.
CERTIFICATIONS = (
    ("ISO 9001:2015", "https://www.iafcertsearch.org/certification/N5imXdplHmj4k1tNrb3cORcC"),
    ("ISO/IEC 27001:2022", "https://www.iafcertsearch.org/certification/7ORJexYAZqt6Nz24kAFzflkG"),
)


def certifications(url: str) -> tuple:
    """The certifications to show on the installation opened at `url`:
    empty on everyone else's."""
    try:
        host = (urlsplit(url).hostname or "").rstrip(".")
    except ValueError:
        return ()
    return CERTIFICATIONS if host == HOSTED_ON or host.endswith("." + HOSTED_ON) else ()
