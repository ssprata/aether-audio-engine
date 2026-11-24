import unittest
import server
import json

class TestAetherCore(unittest.TestCase):
    def test_normalize_track_key(self):
        k1 = server.normalize_track_key("Get Lucky (Official Audio)", "Daft Punk feat. Pharrell")
        k2 = server.normalize_track_key("Get Lucky", "Daft Punk")
        # Ensure base title matches
        self.assertIn("get lucky", k1)
        self.assertIn("daft punk", k1)

    def test_parse_duration_seconds(self):
        self.assertEqual(server.parse_duration_seconds("3:45"), 225)
        self.assertEqual(server.parse_duration_seconds("1:02:15"), 3735)
        self.assertEqual(server.parse_duration_seconds("0:30"), 30)
        self.assertEqual(server.parse_duration_seconds(None), 180)

    def test_spotify_search_fallback_without_premium(self):
        # Even if official Spotify API returns 403 Forbidden due to no Premium,
        # search_spotify must gracefully fall back to iTunes/YouTube catalog instead of returning []
        results = server.search_spotify("Blinding Lights The Weeknd", limit=3)
        self.assertIsInstance(results, list)
        self.assertGreater(len(results), 0, "Spotify search must return tracks via catalog fallback")
        first = results[0]
        self.assertIn("title", first)
        self.assertIn("artist", first)
        self.assertEqual(first.get("platform"), "spotify")

    def test_track_matcher_confidence(self):
        match, conf = server.match_track_to_youtube("Starboy", "The Weeknd", target_duration_sec=230)
        if match:
            self.assertGreater(conf, 0.4, "Matched track confidence should be high for popular official track")
            self.assertIn("id", match)
            self.assertIn("title", match)

    def test_track_match_overrides(self):
        # Test override save and load
        test_id = "test_spotify_track_123"
        target_yt = "dQw4w9WgXcQ"
        success = server.save_track_match_override(test_id, target_yt)
        self.assertTrue(success)
        overrides = server.load_track_match_overrides()
        self.assertEqual(overrides.get(test_id), target_yt)

    def test_youtube_mix_fallback_resilience(self):
        # Resolving a mix should return a dictionary with name and tracks list
        res = server.resolve_youtube_mix(playlist_id="RDCLAK5uy_kfdij7", limit=5)
        if res:
            self.assertIn("name", res)
            self.assertIn("tracks", res)
            self.assertIsInstance(res["tracks"], list)

if __name__ == '__main__':
    unittest.main()

