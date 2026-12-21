"""Artist exclusions ("Not for me"): one matching rule for every list."""
import unittest

import _support  # noqa: F401  (puts app/ on sys.path, blocks network)
import server


class ArtistExclusion(unittest.TestCase):
    def setUp(self):
        self.excl = [
            {"kind": "artist", "match": "DJ Example"},
            {"kind": "artist", "match": "https://hated.bandcamp.com"},
            {"kind": "release", "match": "https://x.bandcamp.com/album/one"},
        ]

    def hit(self, **t):
        return server._excluded_track(t, self.excl)

    def test_name_match_is_whole_name_and_case_insensitive(self):
        self.assertTrue(self.hit(artist="dj  example", releaseUrl="https://a.bandcamp.com/album/z"))
        self.assertFalse(self.hit(artist="DJ Example Jr", releaseUrl="u"))

    def test_collaborations_count(self):
        self.assertTrue(self.hit(artist="Someone & DJ Example", releaseUrl="u"))
        self.assertTrue(self.hit(artist="Someone feat. DJ Example", releaseUrl="u"))
        self.assertTrue(self.hit(artist="A, DJ Example", releaseUrl="u"))

    def test_url_match_is_by_host_not_substring(self):
        self.assertTrue(self.hit(artist="Z", artistUrl="https://hated.bandcamp.com/music", releaseUrl="u"))
        self.assertFalse(self.hit(artist="Z", artistUrl="https://nothated.bandcamp.com", releaseUrl="u"))

    def test_short_name_no_longer_matches_inside_urls(self):
        excl = [{"kind": "artist", "match": "dub"}]
        t = {"artist": "Somebody", "artistUrl": "https://dubstep-label.bandcamp.com", "releaseUrl": "u"}
        self.assertFalse(server._excluded_track(t, excl))

    def test_release_exclusion(self):
        self.assertTrue(self.hit(artist="Anyone", releaseUrl="https://x.bandcamp.com/album/one"))

    def test_various_artists_is_never_an_artist_token(self):
        self.assertEqual(server._artist_tokens("Various Artists"), set())
        excl = [{"kind": "artist", "match": "Various Artists"}]
        self.assertFalse(server._excluded_track({"artist": "Various Artists", "releaseUrl": "u"}, excl))


if __name__ == "__main__":
    unittest.main()
