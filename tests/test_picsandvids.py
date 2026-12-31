"""Instagram /share/ handling and fallback: python -m unittest discover -s tests -p test_picsandvids.py."""

import asyncio
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from yarl import URL

from modules import picsandvids
from modules.picsandvids import Vids


class FakeResponse:
    def __init__(self, status, headers=None, body=b""):
        self.status = status
        self.headers = headers or {}
        self._body = body

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return None

    async def read(self):
        return self._body


class FakeSession:
    """Returns queued responses in order, recording every get() call."""

    def __init__(self, responses):
        self.responses = list(responses)
        self.calls = []

    def get(self, url, **kwargs):
        self.calls.append((str(url), kwargs))
        if not self.responses:
            raise AssertionError(f"unexpected session.get({url!r})")
        item = self.responses.pop(0)
        if isinstance(item, Exception):
            raise item
        return item


class _Typing:
    async def __aenter__(self):
        return None

    async def __aexit__(self, *exc):
        return None


def _make_cog(session):
    cog = Vids.__new__(Vids)
    cog.bot = SimpleNamespace(session=session)
    cog.il = SimpleNamespace(context="fake-context")
    return cog


def _make_message(ctx):
    return SimpleNamespace(
        channel=SimpleNamespace(typing=lambda: _Typing()),
        edit=AsyncMock(),
    )


def _ig_cog(session, ctx):
    cog = _make_cog(session)
    cog.bot.get_context = AsyncMock(return_value=ctx)
    cog.bot.utils = SimpleNamespace(MoreContext=object)
    return cog


class IgUrlParsingTests(unittest.TestCase):
    def _groups(self, text):
        match = Vids.IG_URL.search(text)
        self.assertIsNotNone(match, text)
        return match.groupdict()

    def test_share_url_is_share_not_username(self):
        groups = self._groups("https://www.instagram.com/share/EKEVjy6W7")
        self.assertEqual(groups["kind"], "share")
        self.assertEqual(groups["code"], "EKEVjy6W7")
        self.assertIsNone(groups["username"])

    def test_share_with_subkind(self):
        self.assertEqual(
            self._groups("https://www.instagram.com/share/reel/TOKEN1")["kind"],
            "share")
        self.assertEqual(
            self._groups("https://www.instagram.com/share/p/TOKEN2")["code"],
            "TOKEN2")

    def test_plain_post_and_reel(self):
        self.assertEqual(
            self._groups("https://www.instagram.com/p/ABC123/")["kind"], "p")
        self.assertEqual(
            self._groups("https://www.instagram.com/reel/Dg0EQc4IWi1/")["code"],
            "Dg0EQc4IWi1")
        self.assertEqual(
            self._groups("https://www.instagram.com/tv/ABC123/")["kind"], "tv")

    def test_username_scoped_post_keeps_reserved_segment(self):
        groups = self._groups("https://www.instagram.com/some.user/p/XYZ_9-")
        self.assertEqual(groups["username"], "some.user")
        self.assertEqual(groups["kind"], "p")
        self.assertEqual(groups["code"], "XYZ_9-")

    def test_trailing_period_not_captured(self):
        self.assertEqual(
            self._groups("check https://www.instagram.com/share/EKEVjy6W7 please.")["code"],
            "EKEVjy6W7")

    def test_profile_only_url_does_not_match(self):
        # A single path segment is a profile, not a post: matching it
        # would load the username as a shortcode.
        for text in ("https://www.instagram.com/someuser/",
                     "https://www.instagram.com/someuser",
                     "https://www.instagram.com/some.user/",
                     "instagram.com/someuser/"):
            self.assertIsNone(Vids.IG_URL.search(text), text)


class AbsoluteAndMirrorTests(unittest.TestCase):
    def test_absolute_url_from_match_in_surrounding_text(self):
        # Regression for issue #310: URL(match.string) is relative when
        # the message has surrounding text, and with_host() then raised.
        match = Vids.IG_URL.search("look at https://www.instagram.com/p/ABC123/ ok")
        url = picsandvids._absolute_instagram_url(match)
        # The match starts at instagram.com, so no www. or scheme is
        # captured; _absolute_instagram_url supplies the scheme.
        self.assertEqual(url.host, "instagram.com")
        self.assertEqual(url.scheme, "https")

    def test_bare_host_gets_https_scheme(self):
        match = Vids.IG_URL.search("instagram.com/reel/ABC123/")
        self.assertEqual(picsandvids._absolute_instagram_url(match).scheme, "https")

    def test_mirror_rewrites_host_and_strips_query(self):
        url = URL("https://www.instagram.com/p/ABC123/?igsh=xyz")
        self.assertEqual(str(picsandvids._mirror_url(url)),
                         "https://kkinstagram.com/p/ABC123/")


class PostFromUrlTests(unittest.TestCase):
    def test_post_url_parsed(self):
        self.assertEqual(
            picsandvids._post_from_url(URL("https://www.instagram.com/reel/ABC123/?igsh=x")),
            ("reel", "ABC123"))

    def test_share_url_is_not_a_post(self):
        self.assertIsNone(
            picsandvids._post_from_url(URL("https://www.instagram.com/share/TOKEN")))

    def test_foreign_host_rejected(self):
        self.assertIsNone(
            picsandvids._post_from_url(URL("https://evil.example/p/ABC123/")))
        self.assertIsNone(
            picsandvids._post_from_url(URL("https://instagram.com.evil.example/p/ABC123/")))

    def test_http_post_url_rejected(self):
        self.assertIsNone(
            picsandvids._post_from_url(URL("http://www.instagram.com/p/ABC123/")))


class ResolveShareUrlTests(unittest.IsolatedAsyncioTestCase):
    async def _resolve(self, responses, url="https://www.instagram.com/share/EKEVjy6W7"):
        session = FakeSession(responses)
        result = await _make_cog(session)._resolve_share_url(URL(url))
        return result, session

    async def test_absolute_redirect_resolves_and_strips_query(self):
        result, session = await self._resolve([
            FakeResponse(302, {"Location": "https://www.instagram.com/reel/REAL123/?igsh=xyz"}),
        ])
        self.assertEqual(str(result), "https://www.instagram.com/reel/REAL123/")
        self.assertEqual(len(session.calls), 1)
        _, kwargs = session.calls[0]
        self.assertFalse(kwargs["allow_redirects"])
        self.assertEqual(kwargs["headers"], {"User-Agent": "Mozilla/5.0"})
        self.assertEqual(kwargs["timeout"].total, 5)

    async def test_relative_redirect_resolves(self):
        result, _ = await self._resolve([FakeResponse(302, {"Location": "/p/REAL123/"})])
        self.assertEqual(str(result), "https://www.instagram.com/p/REAL123/")

    async def test_share_to_share_then_post(self):
        result, session = await self._resolve([
            FakeResponse(302, {"Location": "https://www.instagram.com/share/SECOND"}),
            FakeResponse(302, {"Location": "https://www.instagram.com/p/REAL123/"}),
        ])
        self.assertEqual(str(result), "https://www.instagram.com/p/REAL123/")
        self.assertEqual(len(session.calls), 2)

    async def test_foreign_redirect_is_not_followed(self):
        result, session = await self._resolve([
            FakeResponse(302, {"Location": "https://evil.example/p/ABC123/"}),
        ])
        self.assertIsNone(result)
        self.assertEqual(len(session.calls), 1)

    async def test_instagram_non_post_redirect_returns_none(self):
        result, session = await self._resolve([
            FakeResponse(302, {"Location": "https://www.instagram.com/accounts/login/"}),
        ])
        self.assertIsNone(result)
        self.assertEqual(len(session.calls), 1)

    async def test_http_redirect_is_not_followed(self):
        result, session = await self._resolve([
            FakeResponse(302, {"Location": "http://www.instagram.com/p/ABC123/"}),
        ])
        self.assertIsNone(result)
        self.assertEqual(len(session.calls), 1)

    async def test_login_wall_200_returns_none(self):
        result, _ = await self._resolve([FakeResponse(200, {}, b"<html>login</html>")])
        self.assertIsNone(result)

    async def test_missing_location_returns_none(self):
        result, _ = await self._resolve([FakeResponse(302, {})])
        self.assertIsNone(result)

    async def test_redirect_cycle_terminates(self):
        result, session = await self._resolve([
            FakeResponse(302, {"Location": "https://www.instagram.com/share/EKEVjy6W7"}),
        ])
        self.assertIsNone(result)
        self.assertEqual(len(session.calls), 1)

    async def test_transport_error_returns_none(self):
        result, _ = await self._resolve([RuntimeError("boom")])
        self.assertIsNone(result)

    async def test_non_share_input_makes_no_request(self):
        session = FakeSession([])
        result = await _make_cog(session)._resolve_share_url(
            URL("https://www.instagram.com/p/ABC123/"))
        self.assertIsNone(result)
        self.assertEqual(session.calls, [])

    async def test_hop_limit_stops_chain(self):
        responses = [
            FakeResponse(302, {"Location": f"https://www.instagram.com/share/T{i}"})
            for i in range(1, 7)
        ]
        result, session = await self._resolve(responses)
        self.assertIsNone(result)
        self.assertEqual(len(session.calls), 5)


class IgUrlTests(unittest.IsolatedAsyncioTestCase):
    async def _run(self, text, session, **patch_kwargs):
        ctx = SimpleNamespace(send=AsyncMock())
        cog = _ig_cog(session, ctx)
        match = Vids.IG_URL.search(text)
        self.assertIsNotNone(match, text)
        with patch("modules.picsandvids.instaloader.Post.from_shortcode",
                   **patch_kwargs) as mocked, \
             patch("modules.picsandvids.asyncio.sleep", new=AsyncMock()):
            await cog.ig_url(_make_message(ctx), match)
        return ctx, mocked

    async def test_plain_post_needs_no_resolution(self):
        post = SimpleNamespace(is_video=False, url="https://www.instagram.com/p/ABC123/")
        ctx, mocked = await self._run(
            "https://www.instagram.com/p/ABC123/", FakeSession([]),
            return_value=post)
        mocked.assert_called_once_with("fake-context", "ABC123")
        ctx.send.assert_awaited_once_with(post.url)

    async def test_share_resolves_before_from_shortcode(self):
        post = SimpleNamespace(is_video=False, url="https://www.instagram.com/reel/REAL123/")
        session = FakeSession([
            FakeResponse(302, {"Location": "https://www.instagram.com/reel/REAL123/?igsh=x"}),
        ])
        ctx, mocked = await self._run(
            "https://www.instagram.com/share/EKEVjy6W7", session,
            return_value=post)
        mocked.assert_called_once_with("fake-context", "REAL123")
        ctx.send.assert_awaited_once_with(post.url)

    async def test_unresolvable_share_fails_gracefully(self):
        session = FakeSession([FakeResponse(200, {}, b"login")])
        ctx, mocked = await self._run(
            "https://www.instagram.com/share/EKEVjy6W7", session,
            return_value=SimpleNamespace(is_video=False, url="unused"))
        mocked.assert_not_called()
        sent = ctx.send.await_args.args[0]
        self.assertIn("share", sent)
        self.assertIn("/reel/", sent)
        # The reply must not embed a URL on_message would re-match
        # and loop on.
        self.assertNotIn("instagram.com", sent)
        self.assertIsNone(Vids.IG_URL.search(sent))

    async def test_resolved_non_post_share_fails_without_url(self):
        # _resolve_share_url only ever returns a /p/ or /reel/ URL in
        # production, but a non-post result must take the same
        # URL-free failure reply instead of a second copy of it.
        ctx = SimpleNamespace(send=AsyncMock())
        cog = _ig_cog(FakeSession([]), ctx)
        match = Vids.IG_URL.search("https://www.instagram.com/share/EKEVjy6W7")
        with patch.object(cog, "_resolve_share_url",
                          new=AsyncMock(return_value=URL(
                              "https://www.instagram.com/share/SECOND"))), \
             patch("modules.picsandvids.instaloader.Post.from_shortcode") as mocked, \
             patch("modules.picsandvids.asyncio.sleep", new=AsyncMock()):
            await cog.ig_url(_make_message(ctx), match)
        mocked.assert_not_called()
        sent = ctx.send.await_args.args[0]
        self.assertIn("share", sent)
        self.assertNotIn("instagram.com", sent)
        self.assertIsNone(Vids.IG_URL.search(sent))

    async def test_failed_post_fallback_uses_matched_url(self):
        # Surrounding text used to make URL(match.string) relative and
        # crash the fallback with ValueError.
        session = FakeSession([])
        ctx, _ = await self._run(
            "look https://www.instagram.com/p/ABC123/ thanks", session,
            side_effect=RuntimeError("BadResponseException"))
        sent = ctx.send.await_args.args[0]
        self.assertIn("https://kkinstagram.com/p/ABC123/", sent)

    async def test_share_failure_mirrors_canonical_url_not_token(self):
        session = FakeSession([
            FakeResponse(302, {"Location": "https://www.instagram.com/reel/REAL123/"}),
        ])
        ctx, mocked = await self._run(
            "https://www.instagram.com/share/EKEVjy6W7", session,
            side_effect=RuntimeError("BadResponseException"))
        mocked.assert_called_once_with("fake-context", "REAL123")
        sent = ctx.send.await_args.args[0]
        self.assertIn("https://kkinstagram.com/reel/REAL123/", sent)
        self.assertNotIn("EKEVjy6W7", sent)

    async def test_video_filename_uses_resolved_shortcode(self):
        post = SimpleNamespace(is_video=True, video_url="https://cdn.example/v.mp4",
                               url="https://www.instagram.com/reel/REAL123/")
        session = FakeSession([
            FakeResponse(302, {"Location": "https://www.instagram.com/reel/REAL123/"}),
            FakeResponse(200, {}, b"video-bytes"),
        ])
        ctx, _ = await self._run(
            "https://www.instagram.com/share/EKEVjy6W7", session,
            return_value=post)
        sent_file = ctx.send.await_args.kwargs["file"]
        self.assertEqual(sent_file.filename, "REAL123.mp4")


class OnMessageTests(unittest.IsolatedAsyncioTestCase):
    def _cog(self, author_id):
        cog = _make_cog(FakeSession([]))
        cog.bot.user = SimpleNamespace(id=42)
        cog.ig_url = AsyncMock()
        return cog, SimpleNamespace(
            content="https://www.instagram.com/p/ABC123/",
            author=SimpleNamespace(id=author_id))

    async def test_own_message_is_ignored(self):
        cog, message = self._cog(author_id=42)
        await cog.on_message(message)
        cog.ig_url.assert_not_called()

    async def test_other_message_dispatches_ig(self):
        cog, message = self._cog(author_id=7)
        await cog.on_message(message)
        cog.ig_url.assert_awaited_once()
        self.assertIs(cog.ig_url.await_args.args[0], message)


if __name__ == "__main__":
    unittest.main()
