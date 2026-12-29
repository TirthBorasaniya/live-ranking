import httpx
import pytest

from live_ranking.feed import check as c


def view(uri: str, *labels: tuple[str, str], author: tuple[tuple[str, str], ...] = ()) -> dict[str, object]:
    def named(pairs: tuple[tuple[str, str], ...]) -> list[dict[str, str]]:
        return [{"src": src, "val": value} for src, value in pairs]

    return {"uri": uri, "labels": named(labels), "author": {"did": "did:author", "labels": named(author)}}


class Bluesky:
    """Answers for a few posts and leaves out all others, as the real service does."""

    def __init__(self, *posts: dict[str, object]) -> None:
        self.posts = {str(post["uri"]): post for post in posts}
        self.asked: list[int] = []
        self.faults: list[httpx.Response] = []
        self.labelers = f"{c.MODERATION};redact"

    def __call__(self, request: httpx.Request) -> httpx.Response:
        if self.faults:
            return self.faults.pop()
        uris = request.url.params.get_list("uris")
        self.asked.append(len(uris))
        found = [self.posts[uri] for uri in uris if uri in self.posts]
        return httpx.Response(200, json={"posts": found}, headers={"atproto-content-labelers": self.labelers})

    def check(self) -> c.PostCheck:
        return c.PostCheck(transport=httpx.MockTransport(self), sleep=lambda _: None)


def test_keeps_only_posts_that_exist_and_are_safe() -> None:
    bluesky = Bluesky(
        view("fine"),
        view("bot", author=(("did:author", "bot"), ("did:author", "!no-unauthenticated"))),
        view("labelled", (c.MODERATION, "porn")),
        view("rude author", author=((c.MODERATION, "rude"),)),
        view("own label", ("did:author", "nudity")),
    )
    check = bluesky.check()
    assert check.passed([*bluesky.posts, "deleted"]) == {"fine", "bot"}
    assert check.dropped == {"labelled by moderation": 2, "labelled by the author": 1, "gone": 1}


def test_asks_for_a_limited_number_at_once() -> None:
    bluesky = Bluesky(*(view(f"post {n}") for n in range(60)))
    assert len(bluesky.check().passed(bluesky.posts)) == 60
    assert sorted(bluesky.asked) == [10, 25, 25]
    assert bluesky.check().passed([]) == set()


def test_posts_that_could_not_be_checked_may_be_left_out() -> None:
    bluesky = Bluesky(*(view(f"post {n}") for n in range(50)))

    def check(*, all_or_nothing: bool) -> c.PostCheck:
        transport = httpx.MockTransport(bluesky)
        return c.PostCheck(attempts=1, all_or_nothing=all_or_nothing, transport=transport)

    bluesky.faults = [httpx.Response(502)]
    assert len(check(all_or_nothing=False).passed(bluesky.posts)) == 25
    bluesky.faults = [httpx.Response(502)]
    with pytest.raises(c.CheckFailed):
        check(all_or_nothing=True).passed(bluesky.posts)
    bluesky.faults = [httpx.Response(502)] * 2
    with pytest.raises(c.CheckFailed):
        check(all_or_nothing=False).passed(bluesky.posts)


def test_tries_again_and_then_gives_up() -> None:
    bluesky = Bluesky(view("fine"))
    garbled = httpx.Response(200, text="{", headers={"atproto-content-labelers": c.MODERATION})
    bluesky.faults = [httpx.Response(502), garbled]
    assert bluesky.check().passed(["fine"]) == {"fine"}
    bluesky.faults = [httpx.Response(429)] * c.ATTEMPTS
    with pytest.raises(c.CheckFailed):
        bluesky.check().passed(["fine"])


def test_an_answer_without_moderation_labels_is_not_trusted() -> None:
    bluesky = Bluesky(view("fine"))
    bluesky.labelers = "did:plc:someone-else"
    with pytest.raises(c.CheckFailed, match="moderation"):
        bluesky.check().passed(["fine"])
