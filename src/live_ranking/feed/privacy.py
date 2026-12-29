"""The privacy notice of the feed, as a small web page."""

import html
from typing import Final

from live_ranking.feed.about import NAME, PERSONAL_NAME

_PAGE: Final = """<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{name}: privacy</title>
<style>
body {{ font: 16px/1.5 system-ui, sans-serif; max-width: 38em; margin: 2em auto; padding: 0 1em }}
</style>
</head>
<body>
<h1>{name}: privacy</h1>
<h2>If you read this feed</h2>
<p>While you are signed in, the feed records which posts it sent you and when, and your content languages.
If your app reports it, the feed also records which of these posts you saw, liked, reposted, answered, quoted
or shared, whether you followed the author, and whether you asked for more or fewer posts like them.</p>
<p>These records are used only to measure and improve the ranking{and_personal}. They are not sold, shared or
published. Your account id is not in them. They carry a code instead, which only the operator can link to your
account.</p>
<p>Each record is deleted after 90 days. If you delete your account, they are deleted within about nine
days.</p>
{personal}<h2>If you post on Bluesky</h2>
<p>To rank posts, the feed keeps a private copy of public posts, likes and reposts for up to 90 days. When you
delete one of them, or your account, it is deleted here too, within about nine days.</p>
<h2>Contact</h2>
<p>To have your records deleted now, or to ask a question, write to
<a href="https://bsky.app/profile/{contact}">@{contact}</a>.</p>
</body>
</html>
"""


_PERSONAL: Final = """<h2>If you read {name}</h2>
<p>This feed chooses posts for you by what you liked on Bluesky in the last 24 hours, and by what other
people liked who liked the same posts. Likes on Bluesky are public. It leaves out what you have seen in it in
the last day. In about half of your visits, popular posts take turns with yours, to learn which of both lists
people like more. Both lists are among the records above.</p>
"""


def privacy_page(contact: str, *, personal: bool = False) -> str:
    """Return the notice with the Bluesky handle of the operator, and if ``personal``, for both feeds."""
    return _PAGE.format(
        name=NAME,
        contact=html.escape(contact),
        and_personal=" and, in the second feed, to leave out what you have seen" if personal else "",
        personal=_PERSONAL.format(name=PERSONAL_NAME) if personal else "",
    )
