"""The release URL a successful `gh release create` printed (Issue #2254).

The noninteractive CLI prints the created release's URL on success. The
release state machine uses that line as the release link, so it must name
exactly the expected release; any other output means the link is
unavailable — never a guessed URL.
"""
from urllib.parse import urlparse


def created_release_url(stdout: str | None, *, repo: str,
                        tag: str) -> str | None:
    """The URL `gh release create` printed, when it names this release."""
    url = (stdout or "").strip()
    parsed = urlparse(url)
    expected = f"/{repo}/releases/tag/{tag}"
    if (parsed.scheme in ("http", "https") and parsed.netloc
            and parsed.path.rstrip("/").casefold().endswith(
                expected.casefold())):
        return url
    return None
