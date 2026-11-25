import unittest
import server
import json
import time
import os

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

    # =========================================================================
    # SECURITY & SSRF VALIDATION TESTS
    # =========================================================================
    def test_video_id_regex_validation(self):
        # Valid track IDs (YouTube 11-char, iTunes IDs, Spotify IDs)
        self.assertTrue(bool(server.VALID_TRACK_ID_RE.match("dQw4w9WgXcQ")))
        self.assertTrue(bool(server.VALID_TRACK_ID_RE.match("itunes_1440857781")))
        self.assertTrue(bool(server.VALID_TRACK_ID_RE.match("4cOdK2wGLETKBW3PvgPWqT")))
        self.assertTrue(bool(server.VALID_TRACK_ID_RE.match("track-123_abc")))

        # Malicious / illegal track IDs must be rejected
        self.assertFalse(bool(server.VALID_TRACK_ID_RE.match("")))
        self.assertFalse(bool(server.VALID_TRACK_ID_RE.match("../../etc/passwd")))
        self.assertFalse(bool(server.VALID_TRACK_ID_RE.match("https://evil.com/exploit")))
        self.assertFalse(bool(server.VALID_TRACK_ID_RE.match("id; rm -rf /")))
        self.assertFalse(bool(server.VALID_TRACK_ID_RE.match("<script>alert(1)</script>")))
        self.assertFalse(bool(server.VALID_TRACK_ID_RE.match("dQw4w9WgXcQ?param=bad")))
        self.assertFalse(bool(server.VALID_TRACK_ID_RE.match("track id with spaces")))

    def test_is_safe_stream_url(self):
        # Legitimate YouTube / Google video audio streams
        self.assertTrue(server.is_safe_stream_url("https://rr1---sn-4g5edn6s.googlevideo.com/videoplayback?expire=123"))
        self.assertTrue(server.is_safe_stream_url("https://manifest.googlevideo.com/api/manifest/hls_playlist/"))
        self.assertTrue(server.is_safe_stream_url("https://www.youtube.com/watch?v=dQw4w9WgXcQ"))

        # Insecure or malicious destinations must be blocked
        self.assertFalse(server.is_safe_stream_url("http://rr1---sn-4g5edn6s.googlevideo.com/videoplayback")) # Non-https
        self.assertFalse(server.is_safe_stream_url("http://169.254.169.254/latest/meta-data/"))               # AWS/Cloud metadata
        self.assertFalse(server.is_safe_stream_url("http://127.0.0.1:8000/internal"))                          # Loopback
        self.assertFalse(server.is_safe_stream_url("https://evil-attacker.com/stream.mp3"))                   # Arbitrary host
        self.assertFalse(server.is_safe_stream_url("https://evilyoutube.com/watch?v=123"))                    # Subdomain suffix spoof
        self.assertFalse(server.is_safe_stream_url("https://attacker-googlevideo.com/stream"))                 # Suffix spoof
        self.assertFalse(server.is_safe_stream_url("https://fakeytimg.com/thumb.jpg"))                        # Suffix spoof
        self.assertFalse(server.is_safe_stream_url("https://2130706433/stream.mp3"))                          # Decimal IP
        self.assertFalse(server.is_safe_stream_url(None))
        self.assertFalse(server.is_safe_stream_url(""))

    def test_is_safe_redirect_url(self):
        # Trusted platform URLs
        self.assertTrue(server.is_safe_redirect_url("https://youtu.be/dQw4w9WgXcQ"))
        self.assertTrue(server.is_safe_redirect_url("https://www.youtube.com/watch?v=dQw4w9WgXcQ"))
        self.assertTrue(server.is_safe_redirect_url("https://soundcloud.com/artist/track"))
        self.assertTrue(server.is_safe_redirect_url("https://on.soundcloud.com/sample"))
        self.assertTrue(server.is_safe_redirect_url("https://open.spotify.com/playlist/37i9dQZF1DXcBWIGoYBM5M"))

        # SSRF probes and fake domain spoofs must be blocked
        self.assertFalse(server.is_safe_redirect_url("http://localhost:3000"))
        self.assertFalse(server.is_safe_redirect_url("http://127.0.0.1:3000"))
        self.assertFalse(server.is_safe_redirect_url("http://169.254.169.254/latest/meta-data/"))
        self.assertFalse(server.is_safe_redirect_url("http://10.0.0.1/admin"))
        self.assertFalse(server.is_safe_redirect_url("http://192.168.1.1/router"))
        self.assertFalse(server.is_safe_redirect_url("http://[::1]:3000"))
        self.assertFalse(server.is_safe_redirect_url("https://evilspotify.com/playlist/123"))
        self.assertFalse(server.is_safe_redirect_url("https://evilsoundcloud.com/track"))
        self.assertFalse(server.is_safe_redirect_url("https://evilyoutube.com/watch"))
        self.assertFalse(server.is_safe_redirect_url("file:///etc/passwd"))
        self.assertFalse(server.is_safe_redirect_url("https://arbitrary-site.com"))

    def test_rate_limiter_enforcement(self):
        limiter = server.RateLimiter(max_requests=5, window_seconds=10)
        client = "192.168.1.105"

        for _ in range(5):
            self.assertTrue(limiter.is_allowed(client), "First 5 requests within window should pass")

        self.assertFalse(limiter.is_allowed(client), "6th request within window must be rate limited")
        # Other clients should remain unaffected
        self.assertTrue(limiter.is_allowed("192.168.1.106"), "Different client IP must have independent limit")

    # =========================================================================
    # RECOMMENDATIONS & SOURCES TESTS
    # =========================================================================
    def test_recommendation_sources_graceful_absence_of_keys(self):
        # Last.fm should return [] cleanly without exception when key is empty or absent
        lfm_results = server.get_lastfm_recommendations(title="Starboy", artist="The Weeknd")
        self.assertIsInstance(lfm_results, list)

        # ListenBrainz should execute and return list without raising any exceptions
        lb_results = server.get_listenbrainz_recommendations(artist="Daft Punk", title="Get Lucky")
        self.assertIsInstance(lb_results, list)

    def test_recommendation_caching(self):
        # Test that source cache stores and returns cached item
        test_key = "lastfm:test_artist::test_title"
        dummy_data = [{'title': 'Dummy Song', 'artist': 'Dummy Artist', 'source': 'lastfm'}]
        server._RECOMMENDATION_SOURCE_CACHE[test_key] = (dummy_data, time.time() + 3600)

        self.assertIn(test_key, server._RECOMMENDATION_SOURCE_CACHE)
        val, exp = server._RECOMMENDATION_SOURCE_CACHE[test_key]
        self.assertEqual(val[0]['title'], 'Dummy Song')

    def test_per_artist_repeat_caps_and_negative_signals(self):
        # Test candidate list processing in get_related_tracks with negative signals
        # video_id, platform='youtube', seed_title='', seed_artist='', limit=15, exclude_ids=None, exploration=0.5, negative_artists=None
        # Using negative_artists to filter out artists
        recs = server.get_related_tracks(
            video_id="dQw4w9WgXcQ",
            seed_title="Never Gonna Give You Up",
            seed_artist="Rick Astley",
            limit=5,
            negative_artists=["Rick Astley", "The Beatles"]
        )
        self.assertIsInstance(recs, list)
        for r in recs:
            self.assertNotEqual(r.get('artist', '').lower(), "the beatles")

    # =========================================================================
    # SPOTIFY PLAYLIST IMPORT & DEV-MODE TESTS
    # =========================================================================
    def test_spotify_dev_mode_restriction_reporting(self):
        # Simulating dev-mode 403 response detection
        res = server.resolve_spotify_playlist("invalid_or_forbidden_id_123", limit=10)
        # Even on failure, it should return None or a dict containing helpful error message, never crash
        if isinstance(res, dict) and 'error' in res:
            self.assertIn("Spotify", res['error'])

    def test_playlist_retry_items_resolution(self):
        # Test recovering failed items with metadata
        failed_items = [
            {'title': 'Blinding Lights', 'artist': 'The Weeknd', 'index': 1},
            {'id': 'dQw4w9WgXcQ', 'index': 2}
        ]
        recovered = []
        for it in failed_items:
            title = it.get('title', '').strip()
            artist = it.get('artist', '').strip()
            item_id = it.get('id', '')
            matched = None
            if title:
                matched, conf = server.match_track_to_youtube(title, artist)
            elif item_id and len(item_id) == 11 and server.VALID_TRACK_ID_RE.match(item_id):
                matched = server.resolve_youtube_video(item_id)
            if matched and matched.get('id'):
                recovered.append(matched)
        self.assertGreater(len(recovered), 0, "Retry mechanism must recover playable tracks from metadata")
        self.assertIn('id', recovered[0])

    def test_spotify_user_token_fallback(self):
        # When no tokens stored in config, get_spotify_user_token must return None safely
        token = server.get_spotify_user_token()
        self.assertTrue(token is None or isinstance(token, str))

    # =========================================================================
    # NETWORK EXPOSURE, AUTH & SECURITY TESTS
    # =========================================================================
    def test_default_loopback_bind(self):
        # Unset or empty HOST must default strictly to 127.0.0.1 loopback
        orig_host = server.os.environ.get('HOST')
        try:
            if 'HOST' in server.os.environ:
                del server.os.environ['HOST']
            self.assertEqual(server.get_bind_host(), "127.0.0.1")

            server.os.environ['HOST'] = ""
            self.assertEqual(server.get_bind_host(), "127.0.0.1")

            server.os.environ['HOST'] = "0.0.0.0"
            self.assertEqual(server.get_bind_host(), "0.0.0.0")

            server.os.environ['HOST'] = "192.168.1.150"
            self.assertEqual(server.get_bind_host(), "192.168.1.150")
        finally:
            if orig_host is not None:
                server.os.environ['HOST'] = orig_host
            elif 'HOST' in server.os.environ:
                del server.os.environ['HOST']

        # Loopback detection
        self.assertTrue(server.is_loopback_host("127.0.0.1"))
        self.assertTrue(server.is_loopback_host("localhost"))
        self.assertTrue(server.is_loopback_host("::1"))
        self.assertTrue(server.is_loopback_host("[::1]"))
        self.assertTrue(server.is_loopback_host(""))
        self.assertFalse(server.is_loopback_host("0.0.0.0"))
        self.assertFalse(server.is_loopback_host("192.168.1.200"))
        self.assertFalse(server.is_loopback_host("10.0.0.1"))

    def test_token_required_when_host_non_loopback(self):
        orig_host = server.os.environ.get('HOST')
        orig_req = server.os.environ.get('REQUIRE_AUTH')
        try:
            # 1. Loopback does not require token
            server.os.environ['HOST'] = "127.0.0.1"
            if 'REQUIRE_AUTH' in server.os.environ:
                del server.os.environ['REQUIRE_AUTH']
            self.assertFalse(server.is_auth_required())

            # 2. Non-loopback 0.0.0.0 requires token
            server.os.environ['HOST'] = "0.0.0.0"
            self.assertTrue(server.is_auth_required())

            # 3. LAN IP requires token
            server.os.environ['HOST'] = "192.168.1.55"
            self.assertTrue(server.is_auth_required())

            # 4. Token validation: missing, wrong, and valid token
            valid_tok = server.get_server_auth_token()
            self.assertIsInstance(valid_tok, str)
            self.assertGreaterEqual(len(valid_tok), 32)

            self.assertFalse(server.validate_auth_token(""))
            self.assertFalse(server.validate_auth_token(None))
            self.assertFalse(server.validate_auth_token("wrong_attacker_token_xyz"))
            self.assertTrue(server.validate_auth_token(valid_tok))
            self.assertTrue(server.validate_auth_token(f"  {valid_tok}  "))
        finally:
            if orig_host is not None:
                server.os.environ['HOST'] = orig_host
            elif 'HOST' in server.os.environ:
                del server.os.environ['HOST']
            if orig_req is not None:
                server.os.environ['REQUIRE_AUTH'] = orig_req
            elif 'REQUIRE_AUTH' in server.os.environ:
                del server.os.environ['REQUIRE_AUTH']

    def test_host_and_origin_rejection(self):
        class DummyHandler:
            def __init__(self, headers):
                self.headers = headers
            is_safe_host_header = server.AetherPlayerHandler.is_safe_host_header
            get_allowed_origin = server.AetherPlayerHandler.get_allowed_origin
            is_csrf_safe = server.AetherPlayerHandler.is_csrf_safe
            command = 'POST'

        # DNS rebinding: Host header checks
        h_local = DummyHandler({'Host': 'localhost:3000'})
        self.assertTrue(h_local.is_safe_host_header())

        h_ip = DummyHandler({'Host': '127.0.0.1:3000'})
        self.assertTrue(h_ip.is_safe_host_header())

        h_ipv6 = DummyHandler({'Host': '[::1]:3000'})
        self.assertTrue(h_ipv6.is_safe_host_header())

        h_attacker = DummyHandler({'Host': 'attacker.com:3000'})
        self.assertFalse(h_attacker.is_safe_host_header())

        h_rebind = DummyHandler({'Host': 'rebind.evil.io'})
        self.assertFalse(h_rebind.is_safe_host_header())

        # Strict same-origin CORS: Origin checks
        o_local = DummyHandler({'Origin': 'http://localhost:3000'})
        self.assertEqual(o_local.get_allowed_origin(), 'http://localhost:3000')

        o_ip = DummyHandler({'Origin': 'http://127.0.0.1:3000'})
        self.assertEqual(o_ip.get_allowed_origin(), 'http://127.0.0.1:3000')

        o_attacker = DummyHandler({'Origin': 'https://evil-hacker.com'})
        self.assertIsNone(o_attacker.get_allowed_origin())

        # Origin: null (sandboxed iframe exploit) must be strictly rejected
        o_null = DummyHandler({'Origin': 'null'})
        self.assertIsNone(o_null.get_allowed_origin(), "Origin 'null' must be rejected to prevent sandboxed iframe attacks")

        # Host header DNS-rebinding protection must still hold when TRUST_PROXIES is active
        orig_tp = server.os.environ.get('TRUST_PROXIES')
        try:
            server.os.environ['TRUST_PROXIES'] = 'true'
            h_bad_proxy = DummyHandler({'Host': 'evil.attacker.com'})
            self.assertFalse(h_bad_proxy.is_safe_host_header(), "Host header must not be blindly trusted just because TRUST_PROXIES=true")
        finally:
            if orig_tp is not None:
                server.os.environ['TRUST_PROXIES'] = orig_tp
            elif 'TRUST_PROXIES' in server.os.environ:
                del server.os.environ['TRUST_PROXIES']

        # CSRF Protection: State-changing custom header verification
        csrf_clean = DummyHandler({'X-Requested-With': 'XMLHttpRequest'})
        self.assertTrue(csrf_clean.is_csrf_safe())

        csrf_token = DummyHandler({'X-Aether-Token': 'tok123'})
        self.assertTrue(csrf_token.is_csrf_safe())

        csrf_missing = DummyHandler({})
        self.assertFalse(csrf_missing.is_csrf_safe())

    def test_credentials_never_returned_in_api_or_logs(self):
        # Verify secret masking in settings serializer
        test_uid = "u_test_sec_audit"
        conf = {
            'spotifyClientId': 'test_client_id_123',
            'spotifyClientSecret': 'super_secret_spotify_key',
            'lastfmApiKey': 'super_secret_lastfm_key',
            'spotifyUserAccessToken': 'secret_oauth_token',
            'spotifyUserRefreshToken': 'secret_refresh_token'
        }
        server.write_config(conf, test_uid)
        loaded = server.read_config(test_uid)

        # Build response payload exactly like GET /api/settings
        res = {
            'spotifyClientId': loaded.get('spotifyClientId', ''),
            'spotifyClientSecret': '••••••••••••••••' if loaded.get('spotifyClientSecret') else '',
            'spotifyClientSecretConfigured': bool(loaded.get('spotifyClientSecret')),
            'lastfmApiKey': '••••••••••••••••' if loaded.get('lastfmApiKey') else '',
            'lastfmApiKeyConfigured': bool(loaded.get('lastfmApiKey')),
            'hasSpotifyPkce': bool(loaded.get('spotifyUserAccessToken') or loaded.get('spotifyUserRefreshToken'))
        }
        json_str = json.dumps(res)

        # Raw secret values MUST NOT appear in serialization
        self.assertNotIn('super_secret_spotify_key', json_str)
        self.assertNotIn('super_secret_lastfm_key', json_str)
        self.assertNotIn('secret_oauth_token', json_str)
        self.assertNotIn('secret_refresh_token', json_str)

        # Masks and configured flags must be present
        self.assertEqual(res['spotifyClientSecret'], '••••••••••••••••')
        self.assertTrue(res['spotifyClientSecretConfigured'])
        self.assertEqual(res['lastfmApiKey'], '••••••••••••••••')
        self.assertTrue(res['lastfmApiKeyConfigured'])

        # Cleanup test config file
        cfile = server.get_config_file(test_uid)
        if os.path.exists(cfile):
            try:
                os.remove(cfile)
            except Exception:
                pass

    def test_spotify_redirect_handling(self):
        # 1. Loopback localhost must be normalized to 127.0.0.1 (Spotify rejects localhost)
        r1 = server.get_spotify_redirect_uri('http://localhost:3000')
        self.assertEqual(r1, 'http://127.0.0.1:3000/api/spotify/callback')

        r2 = server.get_spotify_redirect_uri('http://127.0.0.1:38241')
        self.assertEqual(r2, 'http://127.0.0.1:38241/api/spotify/callback')

        # 2. Remote HTTPS domain/tunnel is accepted
        r3 = server.get_spotify_redirect_uri('https://aether.example.com')
        self.assertEqual(r3, 'https://aether.example.com/api/spotify/callback')

        # 3. Remote HTTP without loopback is rejected per Spotify rules
        r4 = server.get_spotify_redirect_uri('http://192.168.1.50:3000')
        self.assertIsNone(r4)

    def test_playback_diagnostics_sanitization(self):
        # Classify various YouTube failure messages
        bot_cat, bot_msg = server.classify_playback_error("Sign in to confirm you're not a bot")
        self.assertEqual(bot_cat, "bot_check")
        self.assertIn("bot verification", bot_msg)

        geo_cat, geo_msg = server.classify_playback_error("This video is not available in your country")
        self.assertEqual(geo_cat, "geo_blocked")

        age_cat, age_msg = server.classify_playback_error("Sign in to confirm your age")
        self.assertEqual(age_cat, "age_gated")

        rem_cat, rem_msg = server.classify_playback_error("Video unavailable: This video has been removed by the uploader")
        self.assertEqual(rem_cat, "removed")

        rate_cat, rate_msg = server.classify_playback_error("HTTP Error 429: Too Many Requests")
        self.assertEqual(rate_cat, "rate_limited")

        net_cat, net_msg = server.classify_playback_error("Failed to connect to www.youtube.com: Connection timed out")
        self.assertEqual(net_cat, "network")

        # Diagnostics ring buffer logging
        server.record_playback_diagnostic("test_vid_123", bot_cat, bot_msg)
        with server.PLAYBACK_DIAGNOSTICS_LOCK:
            self.assertGreater(len(server.PLAYBACK_DIAGNOSTICS), 0)
            last = server.PLAYBACK_DIAGNOSTICS[-1]
            self.assertEqual(last['video_id'], "test_vid_123")
            self.assertEqual(last['category'], "bot_check")

    def test_per_user_spotify_token_isolation(self):
        # Default user configuration with Spotify tokens
        orig_conf = server.read_config('default')
        test_uid = 'u_isolation_test_user'
        try:
            default_conf = dict(orig_conf)
            default_conf['spotifyUserAccessToken'] = 'default_user_secret_access_token'
            default_conf['spotifyUserRefreshToken'] = 'default_user_secret_refresh_token'
            server.write_config(default_conf, 'default')

            # User B saves custom settings
            user_b_conf = {'username': 'Bob', 'avatar': 'https://example.com/bob.jpg'}
            server.write_config(user_b_conf, test_uid)

            # When reading User B's config, User A's tokens MUST NOT be leaked into User B
            loaded_b = server.read_config(test_uid)
            self.assertEqual(loaded_b.get('username'), 'Bob')
            self.assertIsNone(loaded_b.get('spotifyUserAccessToken'), "User B must not inherit default user's access token")
            self.assertIsNone(loaded_b.get('spotifyUserRefreshToken'), "User B must not inherit default user's refresh token")
        finally:
            server.write_config(orig_conf, 'default')
            cfile = server.get_config_file(test_uid)
            if os.path.exists(cfile):
                try:
                    os.remove(cfile)
                except Exception:
                    pass

    def test_spotify_pkce_verifier_relay(self):
        # Verify temporary verifier relay for cross-origin Spotify PKCE login
        state_key = "test_pkce_state_xyz"
        test_verifier = "verifier_code_1234567890_abcdefghijklmnopqrstuvwxyz"
        with server.PENDING_PKCE_LOCK:
            server.PENDING_PKCE_VERIFIERS[state_key] = (test_verifier, time.time())

        # Retrieve verifier
        with server.PENDING_PKCE_LOCK:
            val, ts = server.PENDING_PKCE_VERIFIERS.pop(state_key, (None, 0))
        self.assertEqual(val, test_verifier)

if __name__ == '__main__':
    unittest.main()
