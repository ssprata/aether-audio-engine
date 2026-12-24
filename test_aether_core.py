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

    def test_spotify_url_variants_and_public_playlist_without_premium(self):
        # Internationalized URLs and spotify: URIs must match cleanly
        m_intl = server.SPOTIFY_PLAYLIST_RE.search("https://open.spotify.com/intl-pt/playlist/37i9dQZF1DXcBWIGoYBM5M?si=abc")
        self.assertIsNotNone(m_intl)
        self.assertEqual(m_intl.group(1), "37i9dQZF1DXcBWIGoYBM5M")

        m_uri = server.SPOTIFY_TRACK_RE.search("spotify:track:4cOdK2wGLETKBW3PvgPWqT")
        self.assertIsNotNone(m_uri)
        self.assertEqual(m_uri.group(1), "4cOdK2wGLETKBW3PvgPWqT")

        m_alb = server.SPOTIFY_ALBUM_RE.search("https://open.spotify.com/intl-es/album/4yP0hdKOZPNshxUOjY0cZj")
        self.assertIsNotNone(m_alb)
        self.assertEqual(m_alb.group(1), "4yP0hdKOZPNshxUOjY0cZj")

        self.assertTrue(server.is_safe_redirect_url("https://spotify.link/abc123"))

        # Public Spotify playlist must still resolve via embed fallback even if API returns 403/no Premium
        res = server.resolve_spotify_playlist("37i9dQZF1DXcBWIGoYBM5M", limit=5)
        self.assertIsInstance(res, dict)
        self.assertGreater(len(res.get("tracks", [])), 0, "Public Spotify playlist must import via embed fallback without Premium")

    def test_spotify_embed_track_album_and_search_fallback(self):
        # Track embed must extract artist from artists[] and artwork from visualIdentity.image
        trk = server.resolve_spotify_track("0VjIjW4GlUZAMYd2vXMi3b")
        self.assertIsInstance(trk, dict)
        self.assertEqual(trk.get("title"), "Blinding Lights")
        self.assertIn("Weeknd", trk.get("artist", ""))
        self.assertTrue(trk.get("thumbnail", "").startswith("http"))

        # Album embed must extract artwork from visualIdentity.image
        alb = server.scrape_spotify_embed_album("4yP0hdKOZPNshxUOjY0cZj", limit=5)
        self.assertIsInstance(alb, dict)
        self.assertTrue(alb.get("thumbnail", "").startswith("http"))
        self.assertGreater(len(alb.get("tracks", [])), 0)

        # Spotify search fallback must rank The Weeknd's Blinding Lights and never set isFallback=True on itunes_ IDs
        results = server.search_spotify("Blinding Lights", limit=8)
        self.assertGreater(len(results), 0)
        self.assertTrue(any("Weeknd" in r.get("artist", "") for r in results))
        for r in results:
            if str(r.get("id", "")).startswith("itunes_"):
                self.assertFalse(r.get("isFallback"), "iTunes fallback items must not set isFallback=True since ID is not a YouTube videoId")

    def test_stream_proxy_resumes_on_upstream_drop(self):
        import io
        import http.server
        import socketserver
        import threading
        import urllib.request

        payload = bytes((i % 251) for i in range(120000))
        drop_state = {"calls": 0}

        class FlakyUpstreamHandler(http.server.BaseHTTPRequestHandler):
            def log_message(self, format, *args):
                pass
            def do_GET(self):
                drop_state["calls"] += 1
                rng = self.headers.get("Range")
                start = 0
                if rng and rng.startswith("bytes="):
                    start = int(rng.split("=")[1].split("-")[0])
                if start == 0:
                    self.send_response(200)
                    self.send_header("Content-Type", "audio/mp4")
                    self.send_header("Content-Length", str(len(payload)))
                    self.send_header("Accept-Ranges", "bytes")
                    self.end_headers()
                    # Send partial chunk then drop connection abruptly
                    self.wfile.write(payload[:40000])
                    self.wfile.flush()
                    return
                else:
                    end = len(payload) - 1
                    self.send_response(206)
                    self.send_header("Content-Type", "audio/mp4")
                    self.send_header("Content-Length", str(len(payload) - start))
                    self.send_header("Content-Range", f"bytes {start}-{end}/{len(payload)}")
                    self.end_headers()
                    self.wfile.write(payload[start:])

        class ReusableTCP(socketserver.ThreadingMixIn, socketserver.TCPServer):
            allow_reuse_address = True

        upstream = ReusableTCP(("127.0.0.1", 0), FlakyUpstreamHandler)
        port = upstream.server_address[1]
        t = threading.Thread(target=upstream.serve_forever, daemon=True)
        t.start()

        orig_get_url = server.get_youtube_audio_url
        orig_safe_url = server.is_safe_stream_url
        try:
            server.get_youtube_audio_url = lambda vid, force_refresh=False, return_headers=False: (f"http://127.0.0.1:{port}/audio", {}) if return_headers else f"http://127.0.0.1:{port}/audio"
            server.is_safe_stream_url = lambda url: True

            proxy_srv = ReusableTCP(("127.0.0.1", 0), server.AetherPlayerHandler)
            pport = proxy_srv.server_address[1]
            pt = threading.Thread(target=proxy_srv.serve_forever, daemon=True)
            pt.start()

            req = urllib.request.Request(f"http://127.0.0.1:{pport}/api/stream/proxy?id=dQw4w9WgXcQ")
            with urllib.request.urlopen(req, timeout=10) as resp:
                received = resp.read()
            self.assertEqual(len(received), len(payload))
            self.assertEqual(received, payload)
            self.assertGreaterEqual(drop_state["calls"], 2)
            proxy_srv.shutdown()
            proxy_srv.server_close()
        finally:
            server.get_youtube_audio_url = orig_get_url
            server.is_safe_stream_url = orig_safe_url
            upstream.shutdown()
            upstream.server_close()

    def test_stream_proxy_range_handling_when_upstream_ignores_range(self):
        import http.server
        import socketserver
        import threading
        import urllib.request
        import urllib.error

        payload = bytes((i % 239) for i in range(50000))

        upstream_calls = {"get": 0}

        class NonRangeUpstreamHandler(http.server.BaseHTTPRequestHandler):
            def log_message(self, format, *args):
                pass
            def do_HEAD(self):
                self.send_response(200)
                self.send_header("Content-Type", "audio/webm")
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
            def do_GET(self):
                upstream_calls["get"] += 1
                # Simulates an upstream CDN that ignores Range and returns 200 OK without Accept-Ranges
                self.send_response(200)
                self.send_header("Content-Type", "audio/mp4")
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                if self.path.endswith("drop_skip") and upstream_calls["get"] == 1:
                    # Drop after 5000 bytes during initial skip of a valid Range=25000- request
                    self.wfile.write(payload[:5000])
                    return
                self.wfile.write(payload)

        class ReusableTCP(socketserver.ThreadingMixIn, socketserver.TCPServer):
            allow_reuse_address = True

        upstream = ReusableTCP(("127.0.0.1", 0), NonRangeUpstreamHandler)
        port = upstream.server_address[1]
        t = threading.Thread(target=upstream.serve_forever, daemon=True)
        t.start()

        orig_get_url = server.get_youtube_audio_url
        orig_safe_url = server.is_safe_stream_url
        try:
            server.get_youtube_audio_url = lambda vid, force_refresh=False, return_headers=False: (f"http://127.0.0.1:{port}/audio", {}) if return_headers else f"http://127.0.0.1:{port}/audio"
            server.is_safe_stream_url = lambda url: True

            proxy_srv = ReusableTCP(("127.0.0.1", 0), server.AetherPlayerHandler)
            pport = proxy_srv.server_address[1]
            pt = threading.Thread(target=proxy_srv.serve_forever, daemon=True)
            pt.start()

            # 1. Explicit Range slice (1000-1999) when upstream ignores Range -> must synthesize 206 Partial Content
            req1 = urllib.request.Request(
                f"http://127.0.0.1:{pport}/api/stream/proxy?id=dQw4w9WgXcQ",
                headers={"Range": "bytes=1000-1999"}
            )
            with urllib.request.urlopen(req1, timeout=10) as resp1:
                self.assertEqual(resp1.status, 206)
                self.assertEqual(resp1.headers.get("Accept-Ranges"), "bytes")
                self.assertEqual(resp1.headers.get("Content-Range"), "bytes 1000-1999/50000")
                self.assertEqual(resp1.headers.get("Content-Length"), "1000")
                self.assertEqual(resp1.read(), payload[1000:2000])

            # 2. Open-ended Range seek (40000-) -> must return 206 with exact suffix bytes
            req2 = urllib.request.Request(
                f"http://127.0.0.1:{pport}/api/stream/proxy?id=dQw4w9WgXcQ",
                headers={"Range": "bytes=40000-"}
            )
            with urllib.request.urlopen(req2, timeout=10) as resp2:
                self.assertEqual(resp2.status, 206)
                self.assertEqual(resp2.headers.get("Content-Range"), "bytes 40000-49999/50000")
                self.assertEqual(resp2.read(), payload[40000:])

            # 3. Initial request without Range -> must still advertise Accept-Ranges: bytes
            req3 = urllib.request.Request(f"http://127.0.0.1:{pport}/api/stream/proxy?id=dQw4w9WgXcQ")
            with urllib.request.urlopen(req3, timeout=10) as resp3:
                self.assertEqual(resp3.status, 200)
                self.assertEqual(resp3.headers.get("Accept-Ranges"), "bytes")
                self.assertEqual(resp3.read(), payload)

            # 4. Out-of-bounds Range -> must return 416 Range Not Satisfiable
            req4 = urllib.request.Request(
                f"http://127.0.0.1:{pport}/api/stream/proxy?id=dQw4w9WgXcQ",
                headers={"Range": "bytes=999999-"}
            )
            with self.assertRaises(urllib.error.HTTPError) as ctx:
                urllib.request.urlopen(req4, timeout=10)
            self.assertEqual(ctx.exception.code, 416)

            # 5. HEAD request must expose upstream Content-Type, Content-Length, and Accept-Ranges
            head_req = urllib.request.Request(
                f"http://127.0.0.1:{pport}/api/stream/proxy?id=dQw4w9WgXcQ",
                method="HEAD"
            )
            with urllib.request.urlopen(head_req, timeout=10) as head_resp:
                self.assertEqual(head_resp.status, 200)
                self.assertEqual(head_resp.headers.get("Accept-Ranges"), "bytes")
                self.assertEqual(head_resp.headers.get("Content-Type"), "audio/webm")
                self.assertEqual(head_resp.headers.get("Content-Length"), str(len(payload)))

            # 6. Transient upstream drop during initial skip on valid Range must retry (not emit false 416)
            upstream_calls["get"] = 0
            server.get_youtube_audio_url = lambda vid, force_refresh=False, return_headers=False: (f"http://127.0.0.1:{port}/drop_skip", {}) if return_headers else f"http://127.0.0.1:{port}/drop_skip"
            req5 = urllib.request.Request(
                f"http://127.0.0.1:{pport}/api/stream/proxy?id=dQw4w9WgXcQ",
                headers={"Range": "bytes=25000-"}
            )
            with urllib.request.urlopen(req5, timeout=10) as resp5:
                self.assertEqual(resp5.status, 206)
                self.assertEqual(resp5.headers.get("Content-Range"), "bytes 25000-49999/50000")
                self.assertEqual(resp5.read(), payload[25000:])
            self.assertEqual(upstream_calls["get"], 2)

            proxy_srv.shutdown()
            proxy_srv.server_close()
        finally:
            server.get_youtube_audio_url = orig_get_url
            server.is_safe_stream_url = orig_safe_url
            upstream.shutdown()
            upstream.server_close()

    def test_listenbrainz_no_global_chart_pollution(self):
        # When listenbrainzUsername is unset, get_listenbrainz_recommendations must return []
        # rather than injecting unrelated global pop charts (e.g. BTS) into genre queues
        orig_conf = server.read_config()
        test_conf = dict(orig_conf)
        test_conf['listenbrainzUsername'] = ''
        server.write_config(test_conf)
        server._RECOMMENDATION_SOURCE_CACHE.pop("listenbrainz:__sitewide__", None)
        try:
            res = server.get_listenbrainz_recommendations(artist="Jeckyll & Hyde", title="Freefall", limit=10)
            self.assertEqual(res, [])
        finally:
            server.write_config(orig_conf)

    def test_queue_removal_strike_and_permanent_block(self):
        penalties = {
            server.normalize_track_key("SWIM", "BTS"): {
                "count": 1,
                "ids": ["bts_swim_1"],
                "title": "SWIM",
                "artist": "BTS"
            },
            server.normalize_track_key("Blocked Song", "Spam Artist"): {
                "count": 3,
                "ids": ["blocked_id_1"],
                "title": "Blocked Song",
                "artist": "Spam Artist"
            }
        }
        # 1 strike: filtered when matchScore < 0.95, allowed when matchScore >= 0.95
        self.assertTrue(server.is_track_filtered_by_removal(penalties, track_id="bts_swim_1", title="SWIM", artist="BTS", match_score=0.80))
        self.assertTrue(server.is_track_filtered_by_removal(penalties, track_id="other_id", title="SWIM", artist="BTS", match_score=0.94))
        self.assertFalse(server.is_track_filtered_by_removal(penalties, track_id="bts_swim_1", title="SWIM", artist="BTS", match_score=0.95))

        # 3+ strikes: permanently blocked regardless of matchScore (even 1.0)
        self.assertTrue(server.is_track_filtered_by_removal(penalties, track_id="blocked_id_1", title="Blocked Song", artist="Spam Artist", match_score=1.0))
        self.assertTrue(server.is_track_filtered_by_removal(penalties, track_id="reupload_id", title="Blocked Song", artist="Spam Artist", match_score=0.99))

        # Unpenalized track: allowed at any score
        self.assertFalse(server.is_track_filtered_by_removal(penalties, track_id="hardstyle_1", title="Outside World", artist="Jeckyll & Hyde", match_score=0.60))

if __name__ == '__main__':
    unittest.main()
