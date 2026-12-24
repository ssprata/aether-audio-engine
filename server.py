import os
import sys
import re
import json
import base64
import time
import threading
import urllib.request
import urllib.parse
import ipaddress
import hmac
import secrets
import hashlib
try:
    from http.server import ThreadingHTTPServer as BaseHTTPServer, SimpleHTTPRequestHandler
except ImportError:
    from http.server import HTTPServer as BaseHTTPServer, SimpleHTTPRequestHandler
# ytmusicapi is lazy-loaded on demand below to eliminate startup delay

PORT = 3000

VALID_TRACK_ID_RE = re.compile(r'^[a-zA-Z0-9_-]{1,64}$')

def is_safe_stream_url(url):
    """Validate that stream URL scheme is https and domain belongs strictly to legitimate Google/YouTube streaming networks."""
    if not url or not isinstance(url, str):
        return False
    try:
        parsed = urllib.parse.urlparse(url)
        if parsed.scheme != 'https':
            return False
        hostname = (parsed.hostname or '').lower()
        if not hostname:
            return False
        # Block embedded userinfo or unusual ports
        if parsed.username or parsed.password or (parsed.port and parsed.port != 443):
            return False
        # Reject raw IP addresses
        try:
            ipaddress.ip_address(hostname.strip('[]'))
            return False
        except ValueError:
            pass
        allowed_domains = ('googlevideo.com', 'youtube.com', 'ytimg.com')
        return hostname in allowed_domains or any(hostname.endswith('.' + d) for d in allowed_domains)
    except Exception:
        return False

def is_safe_redirect_url(url):
    """Validate that redirect URL targets a trusted external music platform and does not probe loopback, private ranges, or metadata services."""
    if not url or not isinstance(url, str):
        return False
    try:
        parsed = urllib.parse.urlparse(url)
        if parsed.scheme not in ('http', 'https'):
            return False
        hostname = (parsed.hostname or '').lower()
        if not hostname:
            return False
        if parsed.username or parsed.password:
            return False
        # Block raw IP addresses (IPv4, IPv6, private, loopback)
        try:
            ipaddress.ip_address(hostname.strip('[]'))
            return False
        except ValueError:
            pass
        if (hostname in ('localhost', '0.0.0.0') or
            hostname.endswith('.internal') or
            hostname.endswith('.local')):
            return False
        allowed_domains = (
            'youtube.com',
            'youtu.be',
            'soundcloud.com',
            'spotify.com',
            'spotify.link',
            'spoti.fi',
            'spotify.app.link',
            'app.link'
        )
        return hostname in allowed_domains or any(hostname.endswith('.' + d) for d in allowed_domains)
    except Exception:
        return False

class SafeRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Prevent SSRF across redirect hops by ensuring every hop targets an allowed music domain."""
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        if not is_safe_redirect_url(newurl):
            return None
        return super().redirect_request(req, fp, code, msg, headers, newurl)

class RateLimiter:
    """Thread-safe sliding-window rate limiter per client IP."""
    def __init__(self, max_requests=180, window_seconds=60):
        self.max_requests = max_requests
        self.window_seconds = window_seconds
        self.hits = {}
        self.lock = threading.Lock()

    def is_allowed(self, client_ip):
        now = time.time()
        with self.lock:
            timestamps = self.hits.get(client_ip, [])
            timestamps = [t for t in timestamps if now - t < self.window_seconds]
            if len(timestamps) >= self.max_requests:
                self.hits[client_ip] = timestamps
                return False
            timestamps.append(now)
            self.hits[client_ip] = timestamps
            return True

STREAM_PROXY_RATE_LIMITER = RateLimiter(max_requests=180, window_seconds=60)
LINK_RESOLVE_RATE_LIMITER = RateLimiter(max_requests=60, window_seconds=60)
_RECOMMENDATION_SOURCE_CACHE = {}


# Check if running on Android (Chaquopy)
IS_ANDROID = False
try:
    from android.os import Build
    IS_ANDROID = True
except ImportError:
    pass

def _migrate_legacy_data(legacy_dir, new_data_dir):
    """Automatically move existing user data from previous exe folder to AppData."""
    if not legacy_dir or legacy_dir == new_data_dir:
        return
    import shutil
    try:
        os.makedirs(new_data_dir, exist_ok=True)
        # Migrate files
        for fname in ['config.json', 'playlists_backup.json', 'history.json']:
            old_p = os.path.join(legacy_dir, fname)
            new_p = os.path.join(new_data_dir, fname)
            if os.path.exists(old_p):
                if not os.path.exists(new_p):
                    shutil.move(old_p, new_p)
                else:
                    try:
                        os.remove(old_p)
                    except Exception:
                        pass
        # Migrate folders (uploads, downloads)
        for dname in ['uploads', 'downloads']:
            old_d = os.path.join(legacy_dir, dname)
            new_d = os.path.join(new_data_dir, dname)
            if os.path.exists(old_d) and os.path.isdir(old_d):
                os.makedirs(new_d, exist_ok=True)
                for item in os.listdir(old_d):
                    s = os.path.join(old_d, item)
                    d = os.path.join(new_d, item)
                    if not os.path.exists(d):
                        shutil.move(s, d)
                try:
                    if not os.listdir(old_d):
                        os.rmdir(old_d)
                except Exception:
                    pass
    except Exception as e:
        print("[Migration Warning]", e)

# Handle PyInstaller frozen executable environment
if getattr(sys, 'frozen', False):
    BUNDLE_DIR = getattr(sys, '_MEIPASS', os.path.dirname(os.path.abspath(__file__)))
    appdata = os.getenv('APPDATA')
    if appdata:
        DATA_DIR = os.path.join(appdata, 'AetherPlayer')
    else:
        DATA_DIR = os.path.join(os.path.expanduser('~'), '.aetherplayer')
    
    # Auto-migrate any stray files from the exe directory
    exe_dir = os.path.dirname(sys.executable)
    _migrate_legacy_data(exe_dir, DATA_DIR)
else:
    BUNDLE_DIR = os.path.dirname(os.path.abspath(__file__))
    DATA_DIR = BUNDLE_DIR

PUBLIC_DIR = os.path.join(BUNDLE_DIR, 'public')

if IS_ANDROID:
    # Under Chaquopy, redirect config and writeable uploads to application files storage
    from com.chaquo.python import Python
    context = Python.getPlatform().getApplication()
    android_files_dir = context.getFilesDir().getAbsolutePath()
    
    CONFIG_FILE = os.path.join(android_files_dir, 'config.json')
    BACKUP_FILE = os.path.join(android_files_dir, 'playlists_backup.json')
    UPLOADS_DIR = os.path.join(android_files_dir, 'uploads')
    HISTORY_FILE = os.path.join(android_files_dir, 'history.json')
    DOWNLOADS_DIR = os.path.join(android_files_dir, 'downloads')
    WEEKLY_PLAYS_FILE = os.path.join(android_files_dir, 'weekly_plays.json')
    WEEKLY_RANKING_FILE = os.path.join(android_files_dir, 'weekly_ranking_cache.json')
    QUEUE_SESSION_FILE = os.path.join(android_files_dir, 'queue_session.json')
    COOKIES_FILE = os.path.join(android_files_dir, 'cookies.txt')
    AUTH_TOKEN_FILE = os.path.join(android_files_dir, '.auth_token')
else:
    CONFIG_FILE = os.path.join(DATA_DIR, 'config.json')
    BACKUP_FILE = os.path.join(DATA_DIR, 'playlists_backup.json')
    UPLOADS_DIR = os.path.join(DATA_DIR, 'uploads')
    HISTORY_FILE = os.path.join(DATA_DIR, 'history.json')
    DOWNLOADS_DIR = os.path.join(DATA_DIR, 'downloads')
    WEEKLY_PLAYS_FILE = os.path.join(DATA_DIR, 'weekly_plays.json')
    WEEKLY_RANKING_FILE = os.path.join(DATA_DIR, 'weekly_ranking_cache.json')
    QUEUE_SESSION_FILE = os.path.join(DATA_DIR, 'queue_session.json')
    COOKIES_FILE = os.path.join(DATA_DIR, 'cookies.txt')
    AUTH_TOKEN_FILE = os.path.join(DATA_DIR, '.auth_token')

def is_loopback_host(host):
    """Determine if a given host address is strictly loopback (127.0.0.1, localhost, ::1)."""
    if not host:
        return True
    h = str(host).strip().lower()
    if h in ('127.0.0.1', 'localhost', '::1', '[::1]'):
        return True
    try:
        ip = ipaddress.ip_address(h.strip('[]'))
        return ip.is_loopback
    except ValueError:
        return False

def get_bind_host():
    """Retrieve bind host from HOST env variable, defaulting strictly to 127.0.0.1."""
    host = os.environ.get('HOST')
    if host is None or not host.strip():
        return '127.0.0.1'
    return host.strip()

def is_auth_required():
    """Access token is required whenever bound to non-loopback host or REQUIRE_AUTH is explicitly set."""
    if os.environ.get('REQUIRE_AUTH', '').lower() in ('1', 'true', 'yes'):
        return True
    host = get_bind_host()
    return not is_loopback_host(host)

_SERVER_AUTH_TOKEN = None

def get_server_auth_token():
    """Retrieve or generate 32-byte secure random auth token stored outside git in DATA_DIR."""
    global _SERVER_AUTH_TOKEN
    if _SERVER_AUTH_TOKEN:
        return _SERVER_AUTH_TOKEN
    env_token = os.environ.get('AETHER_AUTH_TOKEN')
    if env_token and env_token.strip():
        _SERVER_AUTH_TOKEN = env_token.strip()
        return _SERVER_AUTH_TOKEN
    if os.path.exists(AUTH_TOKEN_FILE):
        try:
            with open(AUTH_TOKEN_FILE, 'r', encoding='utf-8') as f:
                tok = f.read().strip()
                if tok:
                    _SERVER_AUTH_TOKEN = tok
                    return _SERVER_AUTH_TOKEN
        except Exception:
            pass
    tok = secrets.token_hex(32)
    try:
        with open(AUTH_TOKEN_FILE, 'w', encoding='utf-8') as f:
            f.write(tok + '\n')
    except Exception as e:
        print("[Auth Warning]", e)
    _SERVER_AUTH_TOKEN = tok
    return _SERVER_AUTH_TOKEN

def validate_auth_token(token_str):
    """Constant-time token validation against server access token."""
    if not token_str or not isinstance(token_str, str):
        return False
    server_tok = get_server_auth_token()
    return hmac.compare_digest(token_str.strip().encode('utf-8'), server_tok.encode('utf-8'))

def get_spotify_redirect_uri(request_origin=None):
    """
    Generate Spotify PKCE redirect URI conforming to official Spotify developer rules:
    - Loopback must strictly use http://127.0.0.1:<port>/api/spotify/callback ('localhost' is rejected by Spotify)
    - Remote/production redirect URIs must strictly use HTTPS
    """
    if not request_origin:
        port = os.environ.get('PORT', PORT)
        return f"http://127.0.0.1:{port}/api/spotify/callback"
    try:
        parsed = urllib.parse.urlparse(request_origin)
        hostname = (parsed.hostname or '').lower()
        port = parsed.port
        scheme = parsed.scheme.lower()
        if hostname in ('localhost', '127.0.0.1', '::1') or hostname.startswith('127.'):
            port_part = f":{port}" if port else ""
            return f"http://127.0.0.1{port_part}/api/spotify/callback"
        if scheme == 'https':
            port_part = f":{port}" if port and port not in (80, 443) else ""
            return f"https://{hostname}{port_part}/api/spotify/callback"
        return None
    except Exception:
        port = os.environ.get('PORT', PORT)
        return f"http://127.0.0.1:{port}/api/spotify/callback"

# Spotify PKCE temporary verifier relay (bridges localhost <-> 127.0.0.1 origin boundaries)
PENDING_PKCE_VERIFIERS = {}
PENDING_PKCE_LOCK = threading.Lock()

# Playback diagnostics and error classification (no-secrets log)
PLAYBACK_DIAGNOSTICS = []
PLAYBACK_DIAGNOSTICS_LOCK = threading.Lock()

def record_playback_diagnostic(video_id, category, message):
    with PLAYBACK_DIAGNOSTICS_LOCK:
        PLAYBACK_DIAGNOSTICS.append({
            'timestamp': int(time.time()),
            'video_id': video_id,
            'category': category,
            'message': message
        })
        if len(PLAYBACK_DIAGNOSTICS) > 50:
            PLAYBACK_DIAGNOSTICS.pop(0)

def classify_playback_error(err):
    msg = str(err).lower()
    if any(k in msg for k in ('age', 'sign in to confirm your age', 'age-restricted')):
        return ('age_gated', 'Track is age-restricted on YouTube and requires authenticated cookies.')
    if any(k in msg for k in ('bot', 'confirm you\'re not a bot', 'automated queries', 'robot')):
        return ('bot_check', 'YouTube triggered bot verification check on this server IP. Try providing cookies or using a local residential IP.')
    if any(k in msg for k in ('country', 'geo', 'not available in your country', 'location', 'blocked')):
        return ('geo_blocked', 'Track is geo-blocked by YouTube in server location.')
    if any(k in msg for k in ('private video', 'removed', 'deleted', 'unavailable', 'does not exist')):
        return ('removed', 'Track has been removed or made private on YouTube.')
    if any(k in msg for k in ('429', 'too many requests', 'rate-limit')):
        return ('rate_limited', 'YouTube or server rate limit reached. Please wait before retrying.')
    if any(k in msg for k in ('timeout', 'connection', 'network', 'unreachable', 'failed to connect')):
        return ('network', 'Network connection error while reaching audio provider.')
    return ('extraction_failed', 'Audio stream extraction failed from source provider.')

# Per-user isolated storage helpers
def sanitize_user_id(user_id):
    if not user_id or str(user_id).strip() in ('default', 'None', ''):
        return 'default'
    cleaned = re.sub(r'[^a-zA-Z0-9_-]', '', str(user_id).strip())[:32]
    return cleaned or 'default'

def get_config_file(user_id=None):
    uid = sanitize_user_id(user_id)
    if uid != 'default':
        return os.path.join(DATA_DIR, f'config_{uid}.json')
    return CONFIG_FILE

def get_backup_file(user_id=None):
    uid = sanitize_user_id(user_id)
    if uid != 'default':
        return os.path.join(DATA_DIR, f'playlists_backup_{uid}.json')
    return BACKUP_FILE

def get_queue_session_file(user_id=None):
    uid = sanitize_user_id(user_id)
    if uid != 'default':
        return os.path.join(DATA_DIR, f'queue_session_{uid}.json')
    return QUEUE_SESSION_FILE

def get_history_file(user_id=None):
    uid = sanitize_user_id(user_id)
    if uid != 'default':
        return os.path.join(DATA_DIR, f'history_{uid}.json')
    return HISTORY_FILE

def get_cookies_filepath():
    """Return path to active cookies.txt if present in DATA_DIR or BUNDLE_DIR."""
    if os.path.exists(COOKIES_FILE) and os.path.getsize(COOKIES_FILE) > 0:
        return COOKIES_FILE
    bundle_cookies = os.path.join(BUNDLE_DIR, 'cookies.txt')
    if os.path.exists(bundle_cookies) and os.path.getsize(bundle_cookies) > 0:
        return bundle_cookies
    return COOKIES_FILE

OFFLINE_INDEX_FILE = os.path.join(DOWNLOADS_DIR, 'offline_index.json')
os.makedirs(DOWNLOADS_DIR, exist_ok=True)
os.makedirs(UPLOADS_DIR, exist_ok=True)

# In-memory lyrics cache & rate-limit cooldown
LYRICS_CACHE = {}
LYRICS_RATE_LIMIT_COOLDOWN = 0

def clean_track_metadata_for_lyrics(raw_title, raw_artist):
    """Clean noisy YouTube/platform metadata into clean artist and track title for LrcLib."""
    t = raw_title or ''
    # Strip common bracketed tags e.g. [Official Video], (4K 60fps), (Lyric Video), [MV]
    noise_patterns = [
        r'\(.*?(?:official|video|audio|lyric|visualizer|remaster|live|version|edit|prod|feat|ft\.).*?\)',
        r'\[.*?(?:official|video|audio|lyric|visualizer|remaster|live|version|edit|prod|feat|ft\.).*?\]',
        r'\(.*?\)',
        r'\[.*?\]',
        r'(?i)\b(?:official\s*(?:video|audio|music\s*video)|lyric\s*video|visualizer|remastered|remaster|hd|4k)\b'
    ]
    for pat in noise_patterns:
        t = re.sub(pat, '', t, flags=re.I).strip()

    a = raw_artist or ''
    # Strip YouTube topic channel tags (e.g. "Dua Lipa - Topic" -> "Dua Lipa")
    a = re.sub(r'\s*-\s*topic\b', '', a, flags=re.I).strip()
    a = re.sub(r'\(.*?\)|\[.*?\]', '', a).strip()

    # If title has "Artist - Title", split it
    if ' - ' in t:
        parts = t.split(' - ', 1)
        potential_artist = parts[0].strip()
        potential_title = parts[1].strip()
        if potential_artist and potential_title:
            if not a or 'topic' in (raw_artist or '').lower() or 'vevo' in (raw_artist or '').lower() or a.lower() in potential_artist.lower():
                a = potential_artist
            t = potential_title

    t = re.sub(r'\s+', ' ', t).strip()
    a = re.sub(r'\s+', ' ', a).strip()
    return t, a

def get_cached_lyrics(clean_t, clean_a):
    key = f"{clean_t.lower()}|{clean_a.lower()}"
    return LYRICS_CACHE.get(key)

def set_cached_lyrics(clean_t, clean_a, lyrics_obj):
    key = f"{clean_t.lower()}|{clean_a.lower()}"
    LYRICS_CACHE[key] = lyrics_obj
    if len(LYRICS_CACHE) > 500:
        first_key = next(iter(LYRICS_CACHE))
        del LYRICS_CACHE[first_key]

def read_history(user_id=None):
    hfile = get_history_file(user_id)
    if os.path.exists(hfile):
        try:
            with open(hfile, 'r', encoding='utf-8') as f:
                return json.load(f)
        except Exception as e:
            print("Failed to read history:", e)
            return []
    return []

def write_history(history, user_id=None):
    hfile = get_history_file(user_id)
    try:
        with open(hfile, 'w', encoding='utf-8') as f:
            json.dump(history, f, indent=2, ensure_ascii=False)
    except Exception as e:
        print("Failed to write history:", e)

def append_weekly_play(song_data):
    """Store track play event with timestamp in local cache directory. Prunes entries older than 8 days."""
    if not song_data or not song_data.get('id'):
        return
    now = int(time.time())
    entry = {
        'id': song_data.get('id'),
        'title': song_data.get('title') or 'Unknown Title',
        'artist': song_data.get('artist') or 'Unknown Artist',
        'thumbnail': song_data.get('thumbnail') or '',
        'duration': song_data.get('duration') or '3:00',
        'platform': song_data.get('platform') or 'youtube',
        'timestamp': now
    }
    plays = []
    if os.path.exists(WEEKLY_PLAYS_FILE):
        try:
            with open(WEEKLY_PLAYS_FILE, 'r', encoding='utf-8') as f:
                plays = json.load(f)
        except Exception:
            plays = []
    
    # Prune plays older than 8 days (8 * 86400 = 691200 seconds)
    cutoff = now - 691200
    plays = [p for p in plays if isinstance(p, dict) and p.get('timestamp', 0) >= cutoff]
    plays.append(entry)
    
    # Cap maximum history count to 3000 to keep file fast
    if len(plays) > 3000:
        plays = plays[-3000:]
        
    try:
        with open(WEEKLY_PLAYS_FILE, 'w', encoding='utf-8') as f:
            json.dump(plays, f, ensure_ascii=False)
    except Exception as e:
        print("Failed to write weekly plays:", e)

def get_most_listened_this_week():
    """Calculate and update the ranking once per day (or at app startup) using recency-weighted decay:
    Weight(delta_t) = 2^(-delta_t / 1.8), where recent listens weigh significantly heavier than older ones."""
    import datetime
    today_str = datetime.date.today().isoformat()
    
    # 1. Check if ranking was already computed today
    if os.path.exists(WEEKLY_RANKING_FILE):
        try:
            with open(WEEKLY_RANKING_FILE, 'r', encoding='utf-8') as f:
                cached = json.load(f)
                if isinstance(cached, dict) and cached.get('date') == today_str and cached.get('tracks'):
                    return cached.get('tracks')
        except Exception:
            pass
            
    # 2. Recalculate ranking once for today
    plays = []
    if os.path.exists(WEEKLY_PLAYS_FILE):
        try:
            with open(WEEKLY_PLAYS_FILE, 'r', encoding='utf-8') as f:
                plays = json.load(f)
        except Exception:
            plays = []
            
    now = int(time.time())
    scores = {}
    track_meta = {}
    
    for p in plays:
        if not isinstance(p, dict) or not p.get('id'):
            continue
        ts = p.get('timestamp', now)
        delta_days = (now - ts) / 86400.0
        if delta_days <= 7.0:
            # Recency-weighted decay: half-life ~1.8 days
            weight = 2.0 ** (-max(0.0, delta_days) / 1.8)
            tid = p['id']
            scores[tid] = scores.get(tid, 0.0) + weight
            if tid not in track_meta:
                track_meta[tid] = {
                    'id': tid,
                    'title': p.get('title', 'Unknown'),
                    'artist': p.get('artist', 'Unknown'),
                    'thumbnail': p.get('thumbnail', ''),
                    'duration': p.get('duration', '3:00'),
                    'platform': p.get('platform', 'youtube')
                }
                
    # Sort tracks descending by momentum score
    ranked_ids = sorted(scores.keys(), key=lambda k: scores[k], reverse=True)
    top_tracks = [track_meta[k] for k in ranked_ids[:8]]
    
    # If fewer than 8 tracks have been logged this week, supplement with recent history
    if len(top_tracks) < 8:
        history = read_history()
        seen_ids = set(t['id'] for t in top_tracks)
        for h in history:
            if h.get('id') and h['id'] not in seen_ids:
                seen_ids.add(h['id'])
                top_tracks.append(h)
                if len(top_tracks) >= 8:
                    break
                    
    # Cache today's calculated ranking
    try:
        with open(WEEKLY_RANKING_FILE, 'w', encoding='utf-8') as f:
            json.dump({'date': today_str, 'tracks': top_tracks}, f, indent=2, ensure_ascii=False)
    except Exception as e:
        print("Failed to cache weekly ranking:", e)
        
    return top_tracks

def read_queue_session(user_id=None):
    qfile = get_queue_session_file(user_id)
    if os.path.exists(qfile):
        try:
            with open(qfile, 'r', encoding='utf-8') as f:
                return json.load(f)
        except Exception:
            return None
    return None

def write_queue_session(session_data, user_id=None):
    qfile = get_queue_session_file(user_id)
    try:
        with open(qfile, 'w', encoding='utf-8') as f:
            json.dump(session_data, f, ensure_ascii=False)
        return True
    except Exception as e:
        print("Failed to save queue session:", e)
        return False

# Initialize YouTube Music API client lazily to eliminate startup block
_ytmusic_instance = None

def get_ytmusic():
    global _ytmusic_instance
    if _ytmusic_instance is None:
        try:
            from ytmusicapi import YTMusic
            _ytmusic_instance = YTMusic()
        except Exception as e:
            print("Failed to initialize YTMusic:", e)
    return _ytmusic_instance

class LazyYTMusic:
    def __getattr__(self, name):
        inst = get_ytmusic()
        if inst is None:
            raise RuntimeError("YTMusic client is not initialized")
        return getattr(inst, name)

ytmusic = LazyYTMusic()

# Create necessary folders
os.makedirs(UPLOADS_DIR, exist_ok=True)

# Helper to read config (scoped per-user if user_id is provided)
def read_config(user_id=None):
    base_config = {}
    if os.path.exists(CONFIG_FILE):
        try:
            with open(CONFIG_FILE, 'r', encoding='utf-8') as f:
                base_config = json.load(f)
        except Exception:
            base_config = {}
    uid = sanitize_user_id(user_id)
    if uid == 'default':
        return base_config

    clean_base = dict(base_config)
    clean_base.pop('spotifyUserAccessToken', None)
    clean_base.pop('spotifyUserRefreshToken', None)
    clean_base.pop('spotifyTokenExpiresAt', None)

    u_file = get_config_file(uid)
    if os.path.exists(u_file):
        try:
            with open(u_file, 'r', encoding='utf-8') as f:
                u_config = json.load(f)
                clean_base.update(u_config)
                return clean_base
        except Exception:
            pass
    return clean_base

# Helper to write config (scoped per-user if user_id is provided)
def write_config(config, user_id=None):
    target_file = get_config_file(user_id)
    try:
        with open(target_file, 'w', encoding='utf-8') as f:
            json.dump(config, f, indent=2, ensure_ascii=False)
    except Exception as e:
        print("Error writing config:", e)

# Helper to extract all videoRenderers from YouTube search JSON
def find_video_renderers(data, results):
    if isinstance(data, dict):
        if 'videoRenderer' in data:
            results.append(data['videoRenderer'])
        else:
            for val in data.values():
                find_video_renderers(val, results)
    elif isinstance(data, list):
        for item in data:
            find_video_renderers(item, results)

# Helper to format duration in ms to M:SS
def format_duration_ms(ms):
    total_secs = int(ms / 1000)
    minutes = total_secs // 60
    seconds = total_secs % 60
    return f"{minutes}:{seconds:02d}"

# Default Spotify client credentials so search & metadata work out-of-the-box without manual setup
DEFAULT_SPOTIFY_CLIENT_ID = "3510f89188314655988ffca613fab25f"
DEFAULT_SPOTIFY_CLIENT_SECRET = "ce7cb9306aba4790a71f9e8bd1c25969"

_spotify_token_cache = {
    'token': None,
    'expires_at': 0,
    'key': None
}

# Spotify Auth helper with in-memory caching and fallback credentials
def get_spotify_access_token(client_id=None, client_secret=None):
    cid = (client_id or '').strip() if client_id else ''
    sec = (client_secret or '').strip() if client_secret else ''
    if not cid or not sec:
        cid = DEFAULT_SPOTIFY_CLIENT_ID
        sec = DEFAULT_SPOTIFY_CLIENT_SECRET
    if not cid or not sec:
        return None

    cache_key = f"{cid}:{sec}"
    now = time.time()
    if _spotify_token_cache['token'] and _spotify_token_cache['key'] == cache_key and now < _spotify_token_cache['expires_at'] - 60:
        return _spotify_token_cache['token']

    try:
        auth_bytes = f"{cid}:{sec}".encode('utf-8')
        auth_string = base64.b64encode(auth_bytes).decode('utf-8')
        url = 'https://accounts.spotify.com/api/token'
        headers = {
            'Authorization': f'Basic {auth_string}',
            'Content-Type': 'application/x-www-form-urlencoded'
        }
        data = urllib.parse.urlencode({'grant_type': 'client_credentials'}).encode('utf-8')
        req = urllib.request.Request(url, data=data, headers=headers)
        with urllib.request.urlopen(req, timeout=10) as res:
            response_data = json.loads(res.read().decode('utf-8'))
            token = response_data.get('access_token')
            expires_in = response_data.get('expires_in', 3600)
            if token:
                _spotify_token_cache['token'] = token
                _spotify_token_cache['expires_at'] = now + expires_in
                _spotify_token_cache['key'] = cache_key
            return token
    except Exception as err:
        print("Spotify auth error:", err)
        return None

def get_spotify_user_token(user_id=None):
    """Retrieve or refresh user Spotify access token obtained via PKCE flow."""
    config = read_config(user_id)
    token = config.get('spotifyUserAccessToken')
    exp = config.get('spotifyTokenExpiresAt', 0)
    refresh_token = config.get('spotifyUserRefreshToken')
    now = time.time()

    if token and now < exp - 60:
        return token

    if refresh_token:
        client_id = config.get('spotifyClientId') or DEFAULT_SPOTIFY_CLIENT_ID
        if client_id:
            try:
                data = urllib.parse.urlencode({
                    'grant_type': 'refresh_token',
                    'refresh_token': refresh_token,
                    'client_id': client_id
                }).encode('utf-8')
                req = urllib.request.Request(
                    'https://accounts.spotify.com/api/token',
                    data=data,
                    headers={'Content-Type': 'application/x-www-form-urlencoded'}
                )
                with urllib.request.urlopen(req, timeout=10) as res:
                    token_data = json.loads(res.read().decode('utf-8'))
                new_token = token_data.get('access_token')
                expires_in = token_data.get('expires_in', 3600)
                if new_token:
                    config['spotifyUserAccessToken'] = new_token
                    config['spotifyTokenExpiresAt'] = now + expires_in
                    if 'refresh_token' in token_data:
                        config['spotifyUserRefreshToken'] = token_data['refresh_token']
                    write_config(config, user_id)
                    return new_token
            except Exception as e:
                print(f"[Spotify PKCE Refresh Error] {e}")
    return None

# Banned modifiers, remix memes, loops, and junk keywords for true music vibe discovery
BANNED_VIBE_KEYWORDS = {
    'slowed', 'reverb', 'sped up', 'speed up', 'speedup', 'spedup',
    'nightcore', 'daycore', 'bass boosted', 'bassboost', 'bassboosted',
    '8d audio', '16d audio', '3d audio',
    '1 hour', '10 hours', '10hr', '1hr', 'extended loop', 'loop version',
    'instrumental', 'karaoke', 'backing track', 'acapella', 'a cappella',
    'cover version', 'acoustic cover', 'guitar cover', 'piano cover', 'drum cover',
    'tribute', 'parody', 'mashup', 'pitch shifted', 'pitched',
    'reaction video', 'reaction', 'tutorial', 'how to play', 'clean version'
}

def clean_title_tokens(title_text):
    if not title_text:
        return set()
    # Strip bracketed tags (e.g. [Official Video], (Live at ...), etc.)
    text = re.sub(r'[\(\[][^\)\]]*[\)\]]', '', title_text)
    text = re.sub(r'[^a-zA-Z0-9\s]', ' ', text).lower()
    stop_words = {'the', 'and', 'official', 'video', 'audio', 'feat', 'ft', 'music', 'version', 'remaster', 'remastered', 'single', 'album', 'edit', 'radio'}
    return set(w for w in text.split() if len(w) > 2 and w not in stop_words)

def is_vibe_polluted(title, seed_title='', seed_artist=''):
    title_lower = title.lower()
    
    # 1. Banned modifier/meme keywords
    for keyword in BANNED_VIBE_KEYWORDS:
        if keyword in title_lower:
            return True
            
    # Check common regex patterns for slowed & reverb, sped up, and hour loops
    if re.search(r'slowed\s*[\+&/]?\s*reverb', title_lower):
        return True
    if re.search(r'sped\s*up|speed\s*up', title_lower):
        return True
    if re.search(r'1\s*hour|10\s*hour|loop\b', title_lower):
        return True
    if re.search(r'\b(cover|remake|karaoke|instrumental|acapella)\b', title_lower):
        return True

    # 2. Check for duplicate / same song name as the seed track
    if seed_title:
        seed_tokens = clean_title_tokens(seed_title)
        cand_tokens = clean_title_tokens(title)
        
        # Exact token match (e.g. "After Dark" vs "After Dark")
        if seed_tokens and cand_tokens and seed_tokens == cand_tokens:
            return True
            
        # Seed tokens subset of candidate with high coverage (e.g. "After Dark" in "After Dark Extended")
        if seed_tokens and len(seed_tokens) >= 2 and seed_tokens.issubset(cand_tokens):
            return True
            
        # Single distinctive seed word (e.g. "Starboy")
        if len(seed_tokens) == 1:
            seed_word = list(seed_tokens)[0]
            if len(seed_word) >= 5 and seed_word in cand_tokens:
                return True

    return False

# Normalize string for robust title/artist deduplication
def normalize_track_key(title, artist):
    t = re.sub(r'[^\w\s]', '', (title or '').lower()).strip()
    a = re.sub(r'[^\w\s]', '', (artist or '').lower()).strip()
    return f"{t}::{a}"

def get_lastfm_recommendations(title, artist, limit=10):
    """Fetch track/artist recommendations from Last.fm with caching and graceful absence of API keys."""
    config = read_config()
    api_key = (config.get('lastfmApiKey') or '').strip()
    if not api_key or not artist:
        return []

    cache_key = f"lastfm:{artist.lower()}::{title.lower() if title else ''}"
    now = time.time()
    if cache_key in _RECOMMENDATION_SOURCE_CACHE:
        val, exp = _RECOMMENDATION_SOURCE_CACHE[cache_key]
        if now < exp:
            return val

    results = []
    try:
        # Prefer track.getsimilar if title is provided, otherwise artist.getsimilar
        if title:
            url = f"http://ws.audioscrobbler.com/2.0/?method=track.getsimilar&artist={urllib.parse.quote(artist)}&track={urllib.parse.quote(title)}&api_key={api_key}&format=json&limit={limit}"
        else:
            url = f"http://ws.audioscrobbler.com/2.0/?method=artist.getsimilar&artist={urllib.parse.quote(artist)}&api_key={api_key}&format=json&limit={limit}"

        req = urllib.request.Request(url, headers={'User-Agent': 'AetherPlayer/2.0'})
        with urllib.request.urlopen(req, timeout=5) as res:
            data = json.loads(res.read().decode('utf-8'))

        tracks = data.get('similartracks', {}).get('track', [])
        if not tracks and 'similarartists' in data:
            artists = data.get('similarartists', {}).get('artist', [])
            for a in artists[:limit]:
                a_name = a.get('name')
                if a_name:
                    results.append({'title': f"{a_name} Top Track", 'artist': a_name, 'source': 'lastfm'})
        else:
            for t in tracks[:limit]:
                t_name = t.get('name')
                a_info = t.get('artist')
                a_name = a_info.get('name') if isinstance(a_info, dict) else str(a_info or '')
                if t_name and a_name:
                    results.append({'title': t_name, 'artist': a_name, 'source': 'lastfm'})

        _RECOMMENDATION_SOURCE_CACHE[cache_key] = (results, now + 3600)
    except Exception as e:
        print(f"[Last.fm recommendation note] {e}")
    return results

def get_listenbrainz_recommendations(artist, title='', limit=10):
    """Fetch music recommendations from ListenBrainz with caching and graceful handling."""
    if not artist and not title:
        return []

    config = read_config()
    lb_user = (config.get('listenbrainzUsername') or '').strip()
    cache_key = f"listenbrainz:{lb_user.lower()}" if lb_user else "listenbrainz:__sitewide__"
    now = time.time()
    if cache_key in _RECOMMENDATION_SOURCE_CACHE:
        val, exp = _RECOMMENDATION_SOURCE_CACHE[cache_key]
        if now < exp:
            return val

    results = []
    try:
        if lb_user:
            url = f"https://api.listenbrainz.org/1/user/{urllib.parse.quote(lb_user)}/listens?count={limit}"
            req = urllib.request.Request(url, headers={'User-Agent': 'AetherPlayer/2.0'})
            with urllib.request.urlopen(req, timeout=2.5) as res:
                data = json.loads(res.read().decode('utf-8'))
            for item in data.get('payload', {}).get('listens', [])[:limit]:
                meta = item.get('track_metadata', {})
                t_name = meta.get('track_name')
                a_name = meta.get('artist_name')
                if t_name and a_name:
                    results.append({'title': t_name, 'artist': a_name, 'source': 'listenbrainz'})

        _RECOMMENDATION_SOURCE_CACHE[cache_key] = (results, now + 3600)
    except Exception as e:
        print(f"[ListenBrainz recommendation note] {e}")
    return results

def get_track_removal_count(penalties, track_id='', title='', artist=''):
    """Look up how many times a track has been removed from queue by normalized key or track ID."""
    if not isinstance(penalties, dict) or not penalties:
        return 0
    best_count = 0
    norm_key = normalize_track_key(title, artist) if (title or artist) else ''
    if norm_key and norm_key in penalties:
        entry = penalties.get(norm_key)
        if isinstance(entry, dict):
            best_count = max(best_count, int(entry.get('count', 0) or 0))
        elif isinstance(entry, (int, float)):
            best_count = max(best_count, int(entry))
    if track_id:
        tid_str = str(track_id)
        for entry in penalties.values():
            if isinstance(entry, dict) and tid_str in (entry.get('ids') or []):
                best_count = max(best_count, int(entry.get('count', 0) or 0))
    return best_count

def is_track_filtered_by_removal(penalties, track_id='', title='', artist='', match_score=0.0):
    """Return True if track is permanently blocked (3+ removals) or suppressed (1-2 removals & <95% match)."""
    count = get_track_removal_count(penalties, track_id=track_id, title=title, artist=artist)
    if count >= 3:
        return True
    if count > 0:
        try:
            score_val = float(match_score or 0.0)
        except (TypeError, ValueError):
            score_val = 0.0
        if score_val < 0.95:
            return True
    return False

# Get related tracks from YouTube Music algorithmic radio (same vibe, no duplicates/slowed/reverb)
def get_related_tracks(video_id, platform='youtube', seed_title='', seed_artist='', limit=15, exclude_ids=None, exploration=0.5, negative_artists=None, removed_penalties=None):
    try:
        # Invoking radio=True triggers YouTube Music's machine-learned song radio algorithm
        playlist = ytmusic.get_watch_playlist(videoId=video_id, radio=True, limit=50)
        tracks = playlist.get('tracks', [])
        
        if not tracks:
            playlist = ytmusic.get_watch_playlist(videoId=video_id, limit=30)
            tracks = playlist.get('tracks', [])
            
        related = []
        artist_counts = {}
        seen_ids = {video_id}
        seen_keys = set()
        if seed_title and seed_artist:
            seen_keys.add(normalize_track_key(seed_title, seed_artist))

        if exclude_ids:
            if isinstance(exclude_ids, str):
                seen_ids.update(x.strip() for x in exclude_ids.split(',') if x.strip())
            elif isinstance(exclude_ids, (list, set)):
                seen_ids.update(exclude_ids)

        neg_artists_set = set()
        if negative_artists:
            if isinstance(negative_artists, (list, set)):
                neg_artists_set = {x.strip().lower() for x in negative_artists if x.strip()}
            elif isinstance(negative_artists, str):
                neg_artists_set = {x.strip().lower() for x in negative_artists.split(',') if x.strip()}
        
        hop1_rank = 0
        def process_candidate_list(cand_list, source_hop=1):
            nonlocal hop1_rank
            for item in cand_list:
                item_id = item.get('videoId')
                if not item_id or item_id in seen_ids:
                    continue
                seen_ids.add(item_id)
                
                raw_title = item.get('title', 'Unknown Track')
                if is_vibe_polluted(raw_title, seed_title=seed_title, seed_artist=seed_artist):
                    continue
                    
                artists = item.get('artists', [])
                artist_name = ", ".join([a.get('name', 'Unknown Artist') for a in artists]) if artists else item.get('author', 'Unknown Artist')
                
                track_key = normalize_track_key(raw_title, artist_name)
                if track_key in seen_keys:
                    continue
                seen_keys.add(track_key)

                main_artist = artists[0].get('name', '').lower() if artists else artist_name.lower()

                # Skip negative signal: reject tracks by recently skipped artists
                if neg_artists_set and main_artist in neg_artists_set:
                    continue

                clean_title = re.sub(r'\s*[\(\[][^\]\)]*(official|video|lyric|audio|hd|4k|hq)[^\]\)]*[\)\]]\s*', '', raw_title, flags=re.I).strip()
                clean_title = re.sub(r'\s*-\s*topic\s*$', '', clean_title, flags=re.I).strip()

                seed_art_lower = (seed_artist or '').strip().lower()
                is_same_seed_artist = bool(seed_art_lower and (main_artist == seed_art_lower or seed_art_lower in artist_name.lower()))
                if source_hop == 1:
                    if is_same_seed_artist and hop1_rank < 8:
                        match_score = 0.96
                    else:
                        match_score = max(0.75, round(0.99 - hop1_rank * 0.01, 3))
                    hop1_rank += 1
                elif source_hop == 2:
                    match_score = 0.82
                else:
                    match_score = 0.72

                if removed_penalties and is_track_filtered_by_removal(
                    removed_penalties, track_id=item_id, title=(clean_title or raw_title), artist=artist_name, match_score=match_score
                ):
                    continue

                # Artist diversity cap: max 1 other song by the seed artist
                if seed_artist and main_artist == seed_artist.lower():
                    if artist_counts.get(main_artist, 0) >= 1:
                        continue

                # Per-artist repeat cap: max 1 on high exploration (>=0.7), max 2 otherwise
                repeat_cap = 1 if exploration >= 0.7 else 2
                if artist_counts.get(main_artist, 0) >= repeat_cap:
                    continue
                artist_counts[main_artist] = artist_counts.get(main_artist, 0) + 1
                
                duration = item.get('length', '3:00')
                thumbnail = ''
                thumbnails = item.get('thumbnail', [])
                if isinstance(thumbnails, list) and thumbnails:
                    thumbnail = thumbnails[-1].get('url', '')
                elif isinstance(thumbnails, dict):
                    thumbnail = thumbnails.get('url', '')
                
                track_data = {
                    'id': item_id,
                    'title': clean_title or raw_title,
                    'artist': artist_name,
                    'duration': duration,
                    'thumbnail': thumbnail,
                    'url': f"https://music.youtube.com/watch?v={item_id}",
                    'platform': platform if platform in ('youtube', 'spotify') else 'youtube',
                    'matchScore': match_score
                }
                if platform == 'spotify':
                    track_data['isFallback'] = True
                    
                related.append(track_data)
                if len(related) >= limit:
                    break

        process_candidate_list(tracks, source_hop=1)

        # 2-hop exploration if candidate pool runs low
        if len(related) < limit and tracks:
            secondary_seeds = [t.get('videoId') for t in tracks if t.get('videoId') and t.get('videoId') not in seen_ids][:2]
            for hop_id in secondary_seeds:
                if len(related) >= limit:
                    break
                try:
                    hop_pl = ytmusic.get_watch_playlist(videoId=hop_id, radio=True, limit=25)
                    hop_tracks = hop_pl.get('tracks', [])
                    process_candidate_list(hop_tracks, source_hop=2)
                except Exception:
                    pass

        # 3-hop exploration via artist/genre discovery search if still low
        if len(related) < limit and seed_artist:
            try:
                search_cands = ytmusic.search(f"{seed_artist} similar songs", filter="songs", limit=15)
                formatted_cands = []
                for sc in search_cands:
                    formatted_cands.append({
                        'videoId': sc.get('videoId'),
                        'title': sc.get('title'),
                        'artists': sc.get('artists', []),
                        'author': ", ".join([a.get('name', '') for a in sc.get('artists', [])]),
                        'length': sc.get('duration', '3:00'),
                        'thumbnail': sc.get('thumbnails', [{}])[-1].get('url', '') if sc.get('thumbnails') else ''
                    })
                process_candidate_list(formatted_cands, source_hop=3)
            except Exception:
                pass

        print(f"[Recommendations] Generated {len(related)} tracks for '{seed_title}' by '{seed_artist}' (seen pool filtered: {len(seen_ids)})")
        return related
    except Exception as e:
        print(f"Error fetching related vibe tracks for video {video_id}: {e}")
        return []

# Search YouTube
def search_youtube(query, limit=20):
    try:
        raw_results = ytmusic.search(query, filter="songs", limit=limit)
        results = []
        for item in raw_results:
            video_id = item.get('videoId')
            if not video_id:
                continue
            
            artists = item.get('artists', [])
            artist_name = ", ".join([a.get('name', 'Unknown Artist') for a in artists]) if artists else 'Unknown Artist'
            
            duration = item.get('duration', '3:00')
            
            thumbnail = ''
            thumbnails = item.get('thumbnails', [])
            if thumbnails:
                thumbnail = thumbnails[-1].get('url', '')
                
            album = item.get('album', {})
            album_id = album.get('id') if isinstance(album, dict) else None
            album_name = album.get('name') if isinstance(album, dict) else None

            results.append({
                'id': video_id,
                'title': item.get('title', 'Unknown Track'),
                'artist': artist_name,
                'duration': duration,
                'thumbnail': thumbnail,
                'url': f"https://music.youtube.com/watch?v={video_id}",
                'platform': 'youtube',
                'albumId': album_id,
                'albumName': album_name
            })
        return results
    except Exception as e:
        print("YouTube Music search error:", e)
        return []

# Search iTunes catalog for metadata, previews, and high-resolution artwork (free, no auth required)
def search_itunes_catalog(query, limit=20):
    try:
        encoded = urllib.parse.quote(query)
        url = f"https://itunes.apple.com/search?term={encoded}&entity=song&limit={limit}"
        req = urllib.request.Request(url, headers={'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64)'})
        with urllib.request.urlopen(req, timeout=7) as res:
            data = json.loads(res.read().decode('utf-8'))
        tracks = []
        for item in data.get('results', []):
            track_name = item.get('trackName')
            artist_name = item.get('artistName', 'Unknown Artist')
            duration_ms = item.get('trackTimeMillis', 180000)
            artwork = item.get('artworkUrl100', '').replace('100x100bb', '600x600bb')
            preview = item.get('previewUrl')
            tracks.append({
                'id': f"itunes_{item.get('trackId')}",
                'title': track_name,
                'artist': artist_name,
                'duration': format_duration_ms(duration_ms),
                'thumbnail': artwork or 'https://images.unsplash.com/photo-1614613535308-eb5fbd3d2c17?q=80&w=200&auto=format&fit=crop',
                'url': item.get('trackViewUrl', ''),
                'platform': 'spotify',
                'previewUrl': preview,
                'albumName': item.get('collectionName', ''),
                'isFallback': False
            })
        return tracks
    except Exception as e:
        print(f"[search_itunes_catalog error] {e}")
        return []

# Persistent manual track match overrides cache
TRACK_MATCH_OVERRIDES_FILE = os.path.join(DATA_DIR if 'DATA_DIR' in globals() else '.', 'track_matches.json')

def load_track_match_overrides():
    try:
        if os.path.exists(TRACK_MATCH_OVERRIDES_FILE):
            with open(TRACK_MATCH_OVERRIDES_FILE, 'r', encoding='utf-8') as f:
                return json.load(f)
    except Exception:
        pass
    return {}

def save_track_match_override(target_id, matched_yt_id):
    try:
        overrides = load_track_match_overrides()
        overrides[target_id] = matched_yt_id
        with open(TRACK_MATCH_OVERRIDES_FILE, 'w', encoding='utf-8') as f:
            json.dump(overrides, f, indent=2)
        return True
    except Exception as e:
        print(f"[save_track_match_override error] {e}")
        return False

def parse_duration_seconds(dur_str):
    if not dur_str:
        return 180
    parts = str(dur_str).split(':')
    try:
        if len(parts) == 2:
            return int(parts[0]) * 60 + int(parts[1])
        elif len(parts) == 3:
            return int(parts[0]) * 3600 + int(parts[1]) * 60 + int(parts[2])
    except (ValueError, TypeError):
        pass
    return 180

def match_track_to_youtube(title, artist, target_duration_sec=None):
    """
    Intelligent track matcher: calculates confidence score based on title/artist similarity,
    duration tolerance (+/- 12s), cover/remix/live penalties, and official audio bonuses.
    Returns (matched_song_dict, confidence_score).
    """
    if not title:
        return None, 0.0

    import difflib

    # 1. Check persistent overrides cache
    clean_target_title = re.sub(r'\s*[\(\[][^\]\)]*(official|video|lyric|audio|hd|4k|hq)[^\]\)]*[\)\]]\s*', '', title, flags=re.I).strip()
    norm_target_title = re.sub(r'[^\w\s]', '', clean_target_title.lower()).strip()
    norm_target_artist = re.sub(r'[^\w\s]', '', (artist or '').lower()).strip()

    # Query YouTube search
    query = f"{clean_target_title} {artist or ''}".strip()
    candidates = search_youtube(query, limit=10)
    if not candidates:
        return None, 0.0

    best_match = None
    best_score = -999.0

    penalty_keywords = ['cover', 'live', 'concert', 'karaoke', 'instrumental', 'slowed', 'reverb', 'speed up', 'nightcore', 'reaction', 'tutorial']

    for cand in candidates:
        cand_title = cand.get('title', '')
        cand_artist = cand.get('artist', '')
        cand_dur_sec = parse_duration_seconds(cand.get('duration', '3:00'))

        clean_cand_title = re.sub(r'\s*[\(\[][^\]\)]*(official|video|lyric|audio|hd|4k|hq)[^\]\)]*[\)\]]\s*', '', cand_title, flags=re.I).strip()
        clean_cand_title = re.sub(r'\s*-\s*topic\s*$', '', clean_cand_title, flags=re.I).strip()
        norm_cand_title = re.sub(r'[^\w\s]', '', clean_cand_title.lower()).strip()
        norm_cand_artist = re.sub(r'[^\w\s]', '', cand_artist.lower()).strip()

        # String similarity
        title_ratio = difflib.SequenceMatcher(None, norm_target_title, norm_cand_title).ratio()
        artist_ratio = difflib.SequenceMatcher(None, norm_target_artist, norm_cand_artist).ratio() if norm_target_artist else 0.8

        score = (title_ratio * 0.50) + (artist_ratio * 0.25)

        # Duration tolerance check
        if target_duration_sec and target_duration_sec > 0:
            diff = abs(cand_dur_sec - target_duration_sec)
            if diff <= 4:
                score += 0.20
            elif diff <= 12:
                score += 0.10
            elif diff <= 25:
                score += 0.0
            elif diff <= 60:
                score -= 0.25
            else:
                score -= 0.55

        # Keyword penalties
        cand_title_lower = cand_title.lower()
        target_title_lower = title.lower()
        for kw in penalty_keywords:
            if kw in cand_title_lower and kw not in target_title_lower:
                score -= 0.25

        # Bonuses
        if '- topic' in cand_title_lower or '- topic' in cand_artist.lower():
            score += 0.12
        if 'official audio' in cand_title_lower:
            score += 0.08

        if score > best_score:
            best_score = score
            best_match = cand

    confidence = max(0.0, min(1.0, best_score))
    return best_match, round(confidence, 2)

def search_spotify_catalog_fallback(query, limit=20):
    """Fallback Spotify catalog search without Premium/API: combines YouTube Music official songs with iTunes catalog."""
    combined = []
    seen_keys = set()

    try:
        yt_songs = ytmusic.search(query, filter="songs", limit=min(limit, 12))
        for item in yt_songs:
            vid = item.get('videoId')
            title = item.get('title')
            if not vid or not title:
                continue
            artists_list = item.get('artists') or []
            artist_str = ", ".join([a.get('name', '') for a in artists_list if a.get('name')]) or 'Unknown Artist'
            thumbs = item.get('thumbnails') or []
            thumb = thumbs[-1].get('url', '') if thumbs else ''
            dur_str = item.get('duration') or (format_duration_ms(item['duration_seconds'] * 1000) if item.get('duration_seconds') else '3:00')
            album_info = item.get('album') if isinstance(item.get('album'), dict) else {}
            t_key = normalize_track_key(title, artist_str)
            if t_key in seen_keys:
                continue
            seen_keys.add(t_key)
            combined.append({
                'id': vid,
                'title': title,
                'artist': artist_str,
                'duration': dur_str,
                'thumbnail': thumb or 'https://images.unsplash.com/photo-1614613535308-eb5fbd3d2c17?q=80&w=200&auto=format&fit=crop',
                'url': f"https://music.youtube.com/watch?v={vid}",
                'platform': 'spotify',
                'isFallback': True,
                'albumId': album_info.get('id'),
                'albumName': album_info.get('name')
            })
    except Exception as e:
        print(f"[Spotify fallback YTMusic song search error] {e}")

    itunes_results = search_itunes_catalog(query, limit=limit)
    for item in itunes_results:
        t_key = normalize_track_key(item.get('title', ''), item.get('artist', ''))
        if t_key in seen_keys:
            continue
        seen_keys.add(t_key)
        combined.append(item)
        if len(combined) >= limit:
            break

    if combined:
        return combined[:limit]

    yt_results = search_youtube(query + ' spotify', limit=15)
    for song in yt_results:
        song['platform'] = 'spotify'
        song['isFallback'] = True
        song['title'] = re.sub(r'spotify|official video|lyric video|audio', '', song['title'], flags=re.I).strip()
    return yt_results

# Search Spotify (with automatic metadata & catalog fallback for non-Premium accounts)
def search_spotify(query, limit=20):
    config = read_config()
    client_id = config.get('spotifyClientId')
    client_secret = config.get('spotifyClientSecret')
    token = get_spotify_access_token(client_id, client_secret)
    
    if token:
        try:
            url = f"https://api.spotify.com/v1/search?q={urllib.parse.quote(query)}&type=track&limit={limit}"
            req = urllib.request.Request(url, headers={'Authorization': f'Bearer {token}'})
            with urllib.request.urlopen(req, timeout=6) as res:
                data = json.loads(res.read().decode('utf-8'))
                
            tracks = []
            for t in data.get('tracks', {}).get('items', []):
                artists = ", ".join([a['name'] for a in t['artists']])
                thumbnail = t['album']['images'][0]['url'] if t['album']['images'] else 'https://images.unsplash.com/photo-1614613535308-eb5fbd3d2c17?q=80&w=200&auto=format&fit=crop'
                tracks.append({
                    'id': t['id'],
                    'title': t['name'],
                    'artist': artists,
                    'duration': format_duration_ms(t['duration_ms']),
                    'thumbnail': thumbnail,
                    'url': t['external_urls']['spotify'],
                    'platform': 'spotify',
                    'previewUrl': t.get('preview_url'),
                    'albumId': t.get('album', {}).get('id'),
                    'albumName': t.get('album', {}).get('name')
                })
            if tracks:
                return tracks
        except Exception as err:
            print(f"[Spotify API Search note: {err}] Falling back to catalog search...")

    return search_spotify_catalog_fallback(query, limit=limit)


# Regex to match URLs
YOUTUBE_VIDEO_RE = re.compile(r'(?:youtube\.com/watch\S*v=|youtu\.be/|youtube\.com/shorts/|music\.youtube\.com/watch\S*v=)([a-zA-Z0-9_-]{11})')
YOUTUBE_PLAYLIST_RE = re.compile(r'[&?]list=([a-zA-Z0-9_-]+)')

SPOTIFY_TRACK_RE = re.compile(r'(?:open\.spotify\.com/(?:intl-[a-zA-Z0-9-]+/)?track/|spotify:track:)([a-zA-Z0-9]+)')
SPOTIFY_PLAYLIST_RE = re.compile(r'(?:open\.spotify\.com/(?:intl-[a-zA-Z0-9-]+/)?playlist/|spotify:playlist:)([a-zA-Z0-9]+)')
SPOTIFY_ALBUM_RE = re.compile(r'(?:open\.spotify\.com/(?:intl-[a-zA-Z0-9-]+/)?album/|spotify:album:)([a-zA-Z0-9]+)')

SOUNDCLOUD_TRACK_RE = re.compile(r'soundcloud\.com/([a-zA-Z0-9_-]+)/(?!sets/|discover|stream|upload|search|terms|privacy|pages)([a-zA-Z0-9_-]+)')
SOUNDCLOUD_PLAYLIST_RE = re.compile(r'soundcloud\.com/([a-zA-Z0-9_-]+)/sets/([a-zA-Z0-9_-]+)')

def resolve_redirect(url):
    if not is_safe_redirect_url(url):
        return url
    try:
        req = urllib.request.Request(url, headers={
            'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/91.0.4472.124 Safari/537.36'
        })
        opener = urllib.request.build_opener(SafeRedirectHandler)
        with opener.open(req, timeout=6) as res:
            final_url = res.geturl()
            if is_safe_redirect_url(final_url):
                return final_url
            return url
    except Exception as e:
        print("Redirect resolve error:", e)
        return url

def resolve_youtube_video(video_id):
    try:
        data = ytmusic.get_song(video_id)
        video_details = data.get('videoDetails', {})
        if video_details:
            title = video_details.get('title', 'Unknown Track')
            author = video_details.get('author', 'Unknown Artist')
            length_sec = int(video_details.get('lengthSeconds', 180))
            
            minutes = length_sec // 60
            seconds = length_sec % 60
            duration = f"{minutes}:{seconds:02d}"
            
            thumbnails = video_details.get('thumbnail', {}).get('thumbnails', [])
            thumbnail = thumbnails[-1].get('url') if thumbnails else ''
            
            return {
                'id': video_id,
                'title': title,
                'artist': author,
                'duration': duration,
                'thumbnail': thumbnail,
                'url': f"https://music.youtube.com/watch?v={video_id}",
                'platform': 'youtube'
            }
    except Exception as e:
        print("YouTube Music video resolve error:", e)
        
    try:
        results = search_youtube(video_id, limit=1)
        if results:
            return results[0]
    except Exception:
        pass
        
    return {
        'id': video_id,
        'title': 'YouTube Video',
        'artist': 'YouTube',
        'duration': '3:00',
        'thumbnail': f"https://img.youtube.com/vi/{video_id}/0.jpg",
        'url': f"https://music.youtube.com/watch?v={video_id}",
        'platform': 'youtube'
    }

def find_youtube_playlist_videos(data):
    videos = []
    
    def traverse(obj):
        if isinstance(obj, dict):
            if 'playlistVideoRenderer' in obj:
                r = obj['playlistVideoRenderer']
                title = 'Unknown'
                if 'title' in r:
                    runs = r['title'].get('runs', [])
                    if runs: title = runs[0].get('text', 'Unknown')
                artist = 'Unknown'
                if 'shortBylineText' in r:
                    runs = r['shortBylineText'].get('runs', [])
                    if runs: artist = runs[0].get('text', 'Unknown')
                duration = r.get('lengthText', {}).get('simpleText', '3:00')
                vid = r.get('videoId')
                thumb = ''
                if 'thumbnail' in r and 'thumbnails' in r['thumbnail']:
                    thumb = r['thumbnail']['thumbnails'][0].get('url', '')
                if vid:
                    videos.append({
                        'id': vid,
                        'title': title,
                        'artist': artist,
                        'duration': duration,
                        'thumbnail': thumb,
                        'url': f"https://www.youtube.com/watch?v={vid}",
                        'platform': 'youtube'
                    })
            elif 'lockupViewModel' in obj:
                lvm = obj['lockupViewModel']
                vid = lvm.get('contentId')
                contentType = lvm.get('contentType')
                if vid and contentType == 'LOCKUP_CONTENT_TYPE_VIDEO':
                    label = lvm.get('rendererContext', {}).get('accessibilityContext', {}).get('label', '')
                    title = "YouTube Video"
                    artist = "Unknown Artist"
                    duration = "3:00"
                    
                    if label:
                        hour_match = re.search(r'(?:(\d+)\s*hours?,\s*)?(\d+)\s*minutes?,?\s*(?:(\d+)\s*seconds?)?$', label)
                        if hour_match:
                            h = int(hour_match.group(1)) if hour_match.group(1) else 0
                            m = int(hour_match.group(2)) if hour_match.group(2) else 0
                            s = int(hour_match.group(3)) if hour_match.group(3) else 0
                            if h > 0:
                                duration = f"{h}:{m:02d}:{s:02d}"
                            else:
                                duration = f"{m}:{s:02d}"
                            clean_label = label[:hour_match.start()].strip()
                        else:
                            clean_label = label
                            
                        if " - " in clean_label:
                            parts = clean_label.split(" - ", 1)
                            artist = parts[0].strip()
                            title = parts[1].strip()
                        else:
                            title = clean_label
                    
                    thumb = f"https://img.youtube.com/vi/{vid}/0.jpg"
                    img_data = lvm.get('contentImage', {})
                    def find_thumb(o):
                        if isinstance(o, dict):
                            if 'url' in o and o['url'].startswith('http'):
                                return o['url']
                            for val in o.values():
                                res = find_thumb(val)
                                if res: return res
                        elif isinstance(o, list):
                            for item in o:
                                res = find_thumb(item)
                                if res: return res
                        return None
                    extracted_thumb = find_thumb(img_data)
                    if extracted_thumb:
                        thumb = extracted_thumb
                        
                    videos.append({
                        'id': vid,
                        'title': title,
                        'artist': artist,
                        'duration': duration,
                        'thumbnail': thumb,
                        'url': f"https://www.youtube.com/watch?v={vid}",
                        'platform': 'youtube'
                    })
            else:
                for val in obj.values():
                    traverse(val)
        elif isinstance(obj, list):
            for item in obj:
                traverse(item)
                
    traverse(data)
    return videos

def find_playlist_title(data):
    def traverse(obj):
        if isinstance(obj, dict):
            if 'playlistMetadataRenderer' in obj:
                return obj['playlistMetadataRenderer'].get('title')
            if 'playlistSidebarPrimaryInfoRenderer' in obj:
                runs = obj['playlistSidebarPrimaryInfoRenderer'].get('title', {}).get('runs', [])
                if runs: return runs[0].get('text')
            for val in obj.values():
                res = traverse(val)
                if res: return res
        elif isinstance(obj, list):
            for item in obj:
                res = traverse(item)
                if res: return res
        return None
    return traverse(data) or "Imported YouTube Playlist"

def resolve_youtube_mix(playlist_id=None, video_id=None, limit=100):
    try:
        kwargs = {'limit': limit}
        if playlist_id:
            kwargs['playlistId'] = playlist_id
        if video_id:
            kwargs['videoId'] = video_id
        elif playlist_id and playlist_id.startswith('RDAMVM'):
            potential_vid = playlist_id[6:]
            if len(potential_vid) == 11:
                kwargs['videoId'] = potential_vid
        elif playlist_id and playlist_id.startswith('RD') and len(playlist_id) == 13:
            potential_vid = playlist_id[2:]
            if len(potential_vid) == 11:
                kwargs['videoId'] = potential_vid

        if not playlist_id and video_id:
            kwargs['radio'] = True

        res = ytmusic.get_watch_playlist(**kwargs)
        raw_tracks = res.get('tracks', [])
        tracks = []
        for item in raw_tracks:
            vid = item.get('videoId')
            if not vid:
                continue
            title = item.get('title', 'Unknown Track')
            artists = item.get('artists', [])
            artist_name = ", ".join([a.get('name', '') for a in artists if isinstance(a, dict) and a.get('name')]) if artists else item.get('author', 'Unknown Artist')
            duration = item.get('length', '3:00')
            thumb = ''
            thumbnails = item.get('thumbnail', [])
            if isinstance(thumbnails, list) and thumbnails:
                thumb = thumbnails[-1].get('url', '')
            elif isinstance(thumbnails, dict):
                thumb = thumbnails.get('url', '')
            if not thumb:
                thumb = f"https://img.youtube.com/vi/{vid}/0.jpg"
                
            tracks.append({
                'id': vid,
                'title': title,
                'artist': artist_name,
                'duration': duration,
                'thumbnail': thumb,
                'url': f"https://www.youtube.com/watch?v={vid}",
                'platform': 'youtube'
            })
            if len(tracks) >= limit:
                break
                
        if not tracks:
            # Fallback to yt-dlp flat extraction for YouTube Mixes
            try:
                import yt_dlp
                target_url = f"https://www.youtube.com/watch?v={video_id}&list={playlist_id}" if video_id else f"https://www.youtube.com/playlist?list={playlist_id}"
                ydl_opts = {
                    'extract_flat': True,
                    'quiet': True,
                    'no_warnings': True,
                    'skip_download': True,
                    'playlistend': limit
                }
                cfile = get_cookies_filepath()
                if os.path.exists(cfile) and os.path.getsize(cfile) > 0:
                    ydl_opts['cookiefile'] = cfile
                with yt_dlp.YoutubeDL(ydl_opts) as ydl:
                    info = ydl.extract_info(target_url, download=False)
                    if info:
                        entries = info.get('entries', [])
                        for entry in entries:
                            if not entry:
                                continue
                            entry_id = entry.get('id')
                            if not entry_id:
                                continue
                            dur_sec = entry.get('duration') or 180
                            tracks.append({
                                'id': entry_id,
                                'title': entry.get('title', 'Unknown Track'),
                                'artist': entry.get('uploader') or entry.get('artist') or 'Unknown Artist',
                                'duration': format_duration_sec(dur_sec),
                                'thumbnail': f"https://img.youtube.com/vi/{entry_id}/0.jpg",
                                'url': f"https://www.youtube.com/watch?v={entry_id}",
                                'platform': 'youtube'
                            })
                            if len(tracks) >= limit:
                                break
                        if not mix_title or mix_title == 'None':
                            mix_title = info.get('title')
            except Exception as ydl_err:
                print(f"[resolve_youtube_mix yt-dlp fallback note] {ydl_err}")

        mix_title = res.get('title')
        if not mix_title or mix_title == 'None':
            if tracks:
                mix_title = f"Mix - {tracks[0]['title']}"
            else:
                mix_title = "YouTube Mix"

        return {
            'name': mix_title,
            'tracks': tracks
        }
    except Exception as e:
        print("YouTube Mix resolve error:", e)
        return None

def resolve_youtube_playlist(playlist_id, video_id=None, limit=100):
    is_mix = False
    if playlist_id:
        if playlist_id.startswith('RD') or playlist_id.startswith('RDAMVM') or playlist_id.startswith('RDMM') or playlist_id.startswith('RDEM') or playlist_id.startswith('RDCLAK') or playlist_id.startswith('RDQM'):
            is_mix = True
    if is_mix or (video_id and not playlist_id):
        mix_res = resolve_youtube_mix(playlist_id=playlist_id, video_id=video_id, limit=limit)
        if mix_res and mix_res.get('tracks'):
            return mix_res

    try:
        url = f"https://www.youtube.com/playlist?list={playlist_id}"
        headers = {
            'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/91.0.4472.124 Safari/537.36',
            'Accept-Language': 'en-US,en;q=0.9'
        }
        req = urllib.request.Request(url, headers=headers)
        with urllib.request.urlopen(req, timeout=10) as res:
            html = res.read().decode('utf-8')
            
        start_str = 'var ytInitialData = '
        start_idx = html.find(start_str)
        if start_idx == -1:
            start_str = 'ytInitialData = '
            start_idx = html.find(start_str)
            
        if start_idx != -1:
            # extract json
            idx = html.find('{', start_idx)
            brace_count = 0
            in_string = False
            escape = False
            raw_json = None
            for i in range(idx, len(html)):
                char = html[i]
                if escape:
                    escape = False
                    continue
                if char == '\\':
                    escape = True
                    continue
                if char == '"':
                    in_string = not in_string
                    continue
                if not in_string:
                    if char == '{':
                        brace_count += 1
                    elif char == '}':
                        brace_count -= 1
                        if brace_count == 0:
                            raw_json = html[idx:i+1]
                            break
            if raw_json:
                data = json.loads(raw_json)
                title = find_playlist_title(data)
                tracks = find_youtube_playlist_videos(data)
                if tracks:
                    return {
                        'name': title,
                        'tracks': tracks[:limit]
                    }
    except Exception as e:
        print("YouTube playlist resolve error:", e)

    # Fallback to get_watch_playlist
    mix_res = resolve_youtube_mix(playlist_id=playlist_id, video_id=video_id, limit=limit)
    if mix_res and mix_res.get('tracks'):
        return mix_res

    return None


def resolve_spotify_track(track_id):
    config = read_config()
    client_id = config.get('spotifyClientId')
    client_secret = config.get('spotifyClientSecret')
    token = get_spotify_access_token(client_id, client_secret)
    
    if token:
        try:
            url = f"https://api.spotify.com/v1/tracks/{track_id}"
            req = urllib.request.Request(url, headers={'Authorization': f'Bearer {token}'})
            with urllib.request.urlopen(req, timeout=10) as res:
                t = json.loads(res.read().decode('utf-8'))
            artists = ", ".join([a['name'] for a in t['artists']])
            thumbnail = t['album']['images'][0]['url'] if t['album']['images'] else ''
            return {
                'id': t['id'],
                'title': t['name'],
                'artist': artists,
                'duration': format_duration_ms(t['duration_ms']),
                'thumbnail': thumbnail,
                'url': t['external_urls']['spotify'],
                'platform': 'spotify',
                'previewUrl': t.get('preview_url'),
                'albumId': t.get('album', {}).get('id'),
                'albumName': t.get('album', {}).get('name')
            }
        except Exception as e:
            print("Spotify API track fetch failed, falling back to scrape:", e)
            
    # Fallback 1: Try Spotify Embed track scraping (requires no credentials)
    try:
        embed_url = f"https://open.spotify.com/embed/track/{track_id}"
        embed_headers = {
            'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/91.0.4472.124 Safari/537.36'
        }
        req_embed = urllib.request.Request(embed_url, headers=embed_headers)
        with urllib.request.urlopen(req_embed, timeout=8) as res_embed:
            html_embed = res_embed.read().decode('utf-8')
        m = re.search(r'<script id="__NEXT_DATA__"[^>]*>(.*?)</script>', html_embed, re.DOTALL)
        if m:
            data = json.loads(m.group(1))
            entity = data.get('props', {}).get('pageProps', {}).get('state', {}).get('data', {}).get('entity', {})
            if entity:
                title = entity.get('title') or entity.get('name') or 'Spotify Track'
                artists_list = entity.get('artists') or []
                artist = entity.get('subtitle') or ", ".join([a.get('name', '') for a in artists_list if isinstance(a, dict) and a.get('name')]) or 'Unknown Artist'
                duration_ms = entity.get('duration', 180000)
                cover_sources = (entity.get('coverArt') or {}).get('sources', []) or (entity.get('visualIdentity') or {}).get('image', [])
                if cover_sources:
                    cover_sources_sorted = sorted(cover_sources, key=lambda im: im.get('maxWidth', 0) or im.get('width', 0), reverse=True)
                    cover_art = cover_sources_sorted[0].get('url', '')
                else:
                    cover_art = ''
                preview_url = entity.get('audioPreview', {}).get('url') if entity.get('audioPreview') else None
                return {
                    'id': track_id,
                    'title': title,
                    'artist': artist,
                    'duration': format_duration_ms(duration_ms),
                    'thumbnail': cover_art,
                    'url': f"https://open.spotify.com/track/{track_id}",
                    'platform': 'spotify',
                    'previewUrl': preview_url
                }
    except Exception as e:
        print("Spotify embed track scrape fallback error:", e)

    # Fallback 2: scrape Spotify track page
    try:
        url = f"https://open.spotify.com/track/{track_id}"
        headers = {
            'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/91.0.4472.124 Safari/537.36'
        }
        req = urllib.request.Request(url, headers=headers)
        with urllib.request.urlopen(req, timeout=10) as res:
            html = res.read().decode('utf-8')
            
        title_match = re.search(r'<meta\s+property="og:title"\s+content="([^"]+)"', html)
        desc_match = re.search(r'<meta\s+property="og:description"\s+content="([^"]+)"', html)
        image_match = re.search(r'<meta\s+property="og:image"\s+content="([^"]+)"', html)
        
        title = title_match.group(1) if title_match else 'Spotify Track'
        desc = desc_match.group(1) if desc_match else ''
        thumbnail = image_match.group(1) if image_match else ''
        
        artist = 'Unknown Artist'
        if desc:
            parts = desc.split(" · ")
            if len(parts) >= 2:
                artist = parts[1]
            elif "by " in desc:
                artist = desc.split("by ")[1].split(" on Spotify")[0].strip()
                
        return {
            'id': track_id,
            'title': title,
            'artist': artist,
            'duration': '3:00',
            'thumbnail': thumbnail,
            'url': url,
            'platform': 'spotify'
        }
    except Exception as e:
        print("Spotify scrape resolve error:", e)
        return None

YOUTUBE_AUDIO_CACHE = {}
_YOUTUBE_RESOLVE_LOCKS = {}
_YOUTUBE_LOCKS_GUARD = threading.Lock()

def get_youtube_audio_url(video_id, force_refresh=False, return_headers=False):
    if not video_id or not VALID_TRACK_ID_RE.match(video_id):
        return (None, {}) if return_headers else None
    now = time.time()
    if not force_refresh and video_id in YOUTUBE_AUDIO_CACHE:
        cached_url, cached_headers, exp = YOUTUBE_AUDIO_CACHE[video_id]
        if now < exp:
            return (cached_url, cached_headers) if return_headers else cached_url

    # Single-flight coalescing: if another request is already extracting this video_id, wait on its event
    with _YOUTUBE_LOCKS_GUARD:
        if video_id in _YOUTUBE_RESOLVE_LOCKS:
            leader_event = _YOUTUBE_RESOLVE_LOCKS[video_id]
            is_leader = False
        else:
            leader_event = threading.Event()
            _YOUTUBE_RESOLVE_LOCKS[video_id] = leader_event
            is_leader = True

    if not is_leader:
        # Wait up to 14 seconds for the leader extraction to finish
        leader_event.wait(timeout=14)
        if video_id in YOUTUBE_AUDIO_CACHE:
            cached_url, cached_headers, exp = YOUTUBE_AUDIO_CACHE[video_id]
            if time.time() < exp:
                return (cached_url, cached_headers) if return_headers else cached_url
        return (None, {}) if return_headers else None

    try:
        # Primary: yt-dlp fast stream extraction
        try:
            import yt_dlp
            ydl_opts = {
                'format': '140/bestaudio[ext=m4a][protocol^=http]/bestaudio[protocol^=http]/139/bestaudio/best',
                'quiet': True,
                'no_warnings': True,
                'skip_download': True,
                'noplaylist': True,
                'extract_flat': False
            }
            cfile = get_cookies_filepath()
            if os.path.exists(cfile) and os.path.getsize(cfile) > 0:
                ydl_opts['cookiefile'] = cfile
            with yt_dlp.YoutubeDL(ydl_opts) as ydl:
                info = ydl.extract_info(f'https://www.youtube.com/watch?v={video_id}', download=False)
                if info and 'url' in info:
                    url = info['url']
                    headers = info.get('http_headers', {})
                    YOUTUBE_AUDIO_CACHE[video_id] = (url, headers, time.time() + 3600)
                    return (url, headers) if return_headers else url
        except Exception as e:
            cat, actionable = classify_playback_error(e)
            record_playback_diagnostic(video_id, cat, actionable)
            print(f"[get_youtube_audio_url diagnostic] video_id={video_id} category={cat}")

        return (None, {}) if return_headers else None
    finally:
        with _YOUTUBE_LOCKS_GUARD:
            if video_id in _YOUTUBE_RESOLVE_LOCKS:
                leader_event.set()
                del _YOUTUBE_RESOLVE_LOCKS[video_id]

def scrape_spotify_embed_entity(entity_type, entity_id, limit=100):
    """Scrape public Spotify embed page (__NEXT_DATA__) for playlists or albums without API auth or Premium."""
    try:
        url = f"https://open.spotify.com/embed/{entity_type}/{entity_id}"
        headers = {
            'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36'
        }
        req = urllib.request.Request(url, headers=headers)
        with urllib.request.urlopen(req, timeout=10) as res:
            html = res.read().decode('utf-8')

        m = re.search(r'<script id="__NEXT_DATA__"[^>]*>(.*?)</script>', html, re.DOTALL)
        if not m:
            return None

        data = json.loads(m.group(1))
        entity = data.get('props', {}).get('pageProps', {}).get('state', {}).get('data', {}).get('entity', {})
        if not entity:
            return None

        default_name = 'Imported Spotify Album' if entity_type == 'album' else ('Spotify Artist' if entity_type == 'artist' else 'Imported Spotify Playlist')
        name = entity.get('title') or entity.get('name') or default_name
        subtitle = entity.get('subtitle') or ''
        cover_sources = (entity.get('coverArt') or {}).get('sources', []) or (entity.get('visualIdentity') or {}).get('image', [])
        if cover_sources:
            cover_sources_sorted = sorted(cover_sources, key=lambda im: im.get('maxWidth', 0) or im.get('width', 0), reverse=True)
            cover_art = cover_sources_sorted[0].get('url', '')
        else:
            cover_art = ''
        track_list = entity.get('trackList', [])

        tracks = []
        seen_track_ids = set()
        seen_track_keys = set()
        total_encountered = 0
        failed_items = []

        for t in track_list:
            total_encountered += 1
            t_id = t.get('uri', '').replace('spotify:track:', '') or t.get('id', '')
            t_title = t.get('title', '')
            t_artist = t.get('subtitle') or (name if entity_type == 'artist' else (subtitle if entity_type == 'album' else '')) or 'Unknown Artist'
            duration_ms = t.get('duration', 180000)
            preview_url = t.get('audioPreview', {}).get('url') if t.get('audioPreview') else None

            if not t_title:
                failed_items.append({'index': total_encountered, 'id': t_id, 'reason': 'Missing track metadata'})
                continue

            t_key = normalize_track_key(t_title, t_artist)
            if (t_id and t_id in seen_track_ids) or (t_key in seen_track_keys):
                continue
            if t_id:
                seen_track_ids.add(t_id)
            seen_track_keys.add(t_key)

            track_obj = {
                'id': t_id,
                'title': t_title,
                'artist': t_artist,
                'duration': format_duration_ms(duration_ms),
                'thumbnail': cover_art or 'https://images.unsplash.com/photo-1614613535308-eb5fbd3d2c17?q=80&w=200&auto=format&fit=crop',
                'url': f"https://open.spotify.com/track/{t_id}",
                'platform': 'spotify',
                'previewUrl': preview_url
            }
            if entity_type == 'album':
                track_obj['album'] = name
                track_obj['albumId'] = entity_id
                track_obj['albumName'] = name
            tracks.append(track_obj)
            if len(tracks) >= limit:
                break

        if tracks:
            return {
                'name': name,
                'artist': subtitle,
                'thumbnail': cover_art,
                'tracks': tracks,
                'total_encountered': total_encountered,
                'imported_count': len(tracks),
                'failed_items': failed_items
            }
    except Exception as e:
        print(f"Spotify embed {entity_type} scrape failed:", e)
    return None

def scrape_spotify_embed_playlist(playlist_id, limit=100):
    return scrape_spotify_embed_entity('playlist', playlist_id, limit=limit)

def scrape_spotify_embed_album(album_id, limit=100):
    return scrape_spotify_embed_entity('album', album_id, limit=limit)

def resolve_spotify_playlist(playlist_id, limit=500, user_id=None):
    config = read_config(user_id)
    client_id = config.get('spotifyClientId')
    client_secret = config.get('spotifyClientSecret')
    token = get_spotify_user_token(user_id) or get_spotify_access_token(client_id, client_secret)
    api_error_result = None

    if token:
        try:
            url = f"https://api.spotify.com/v1/playlists/{playlist_id}"
            req = urllib.request.Request(url, headers={'Authorization': f'Bearer {token}'})
            with urllib.request.urlopen(req, timeout=10) as res:
                playlist_data = json.loads(res.read().decode('utf-8'))
                
            name = playlist_data.get('name', 'Imported Spotify Playlist')
            tracks = []
            seen_track_ids = set()
            seen_track_keys = set()
            total_encountered = 0
            failed_items = []
            
            tracks_obj = playlist_data.get('tracks', {})
            items = tracks_obj.get('items', [])
            next_url = tracks_obj.get('next')
            
            while True:
                for item in items:
                    total_encountered += 1
                    t = item.get('track')
                    if not t:
                        failed_items.append({'index': total_encountered, 'reason': 'Track unavailable or deleted in region'})
                        continue
                    t_id = t.get('id')
                    artists = ", ".join([a['name'] for a in t.get('artists', [])])
                    title = t.get('name', '')
                    t_key = normalize_track_key(title, artists)

                    # Deduplication
                    if (t_id and t_id in seen_track_ids) or (t_key in seen_track_keys):
                        continue
                    if t_id:
                        seen_track_ids.add(t_id)
                    seen_track_keys.add(t_key)

                    thumbnail = t.get('album', {}).get('images', [{}])[0].get('url', 'https://images.unsplash.com/photo-1614613535308-eb5fbd3d2c17?q=80&w=200&auto=format&fit=crop')
                    
                    tracks.append({
                        'id': t_id,
                        'title': title,
                        'artist': artists,
                        'duration': format_duration_ms(t.get('duration_ms', 180000)),
                        'thumbnail': thumbnail,
                        'url': t.get('external_urls', {}).get('spotify', ''),
                        'platform': 'spotify',
                        'previewUrl': t.get('preview_url'),
                        'albumId': t.get('album', {}).get('id') if t.get('album') else None,
                        'albumName': t.get('album', {}).get('name') if t.get('album') else None
                    })
                    if len(tracks) >= limit:
                        break
                
                if len(tracks) >= limit or not next_url:
                    break
                    
                try:
                    req_next = urllib.request.Request(next_url, headers={'Authorization': f'Bearer {token}'})
                    with urllib.request.urlopen(req_next, timeout=10) as res_next:
                        next_data = json.loads(res_next.read().decode('utf-8'))
                    items = next_data.get('items', [])
                    next_url = next_data.get('next')
                except Exception:
                    break
                    
            if tracks:
                return {
                    'name': name,
                    'tracks': tracks,
                    'total_encountered': total_encountered,
                    'imported_count': len(tracks),
                    'failed_items': failed_items
                }
        except urllib.error.HTTPError as he:
            err_body = ''
            try:
                err_body = he.read().decode('utf-8')
            except Exception:
                pass
            if he.code == 403 or 'user not registered' in err_body.lower():
                api_error_result = {
                    'name': 'Spotify Playlist',
                    'tracks': [],
                    'error': 'Spotify Developer Mode Restriction: Public playlists still import without Premium, but private playlists require a Spotify Premium Developer app or making the playlist public.',
                    'dev_mode_restricted': True
                }
            elif he.code == 404:
                api_error_result = {
                    'name': 'Spotify Playlist',
                    'tracks': [],
                    'error': 'Spotify playlist not found or private. Make sure the playlist is set to Public (or connect Spotify PKCE in Settings).',
                    'is_private': True
                }
            print("Spotify API playlist fetch failed, falling back to embed scrape:", he)
        except Exception as e:
            print("Spotify API playlist fetch failed, falling back to embed scrape:", e)

    # Always try public Spotify embed scraping before giving up (works without Spotify Premium or API keys!)
    embed_res = scrape_spotify_embed_playlist(playlist_id, limit=limit)
    if embed_res and embed_res.get('tracks'):
        return embed_res

    if api_error_result:
        return api_error_result

    return None

def resolve_soundcloud_track(url):
    try:
        headers = {
            'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/91.0.4472.124 Safari/537.36'
        }
        req = urllib.request.Request(url, headers=headers)
        with urllib.request.urlopen(req, timeout=10) as res:
            html = res.read().decode('utf-8')
            
        title_match = re.search(r'<meta\s+property="og:title"\s+content="([^"]+)"', html)
        artist_match = re.search(r'<meta\s+property="twitter:creator"\s+content="([^"]+)"', html)
        image_match = re.search(r'<meta\s+property="og:image"\s+content="([^"]+)"', html)
        
        title = title_match.group(1) if title_match else 'SoundCloud Track'
        artist = artist_match.group(1) if artist_match else 'SoundCloud Uploader'
        thumbnail = image_match.group(1) if image_match else ''
        
        yt_search_query = f"{title} {artist} soundcloud"
        yt_results = search_youtube(yt_search_query, limit=1)
        
        if yt_results:
            song = yt_results[0]
            song['title'] = title
            song['artist'] = artist
            song['thumbnail'] = thumbnail or song['thumbnail']
            song['platform'] = 'soundcloud'
            song['url'] = url
            song['isFallback'] = True
            return song
        else:
            return {
                'id': url.split('/')[-1],
                'title': title,
                'artist': artist,
                'duration': '3:00',
                'thumbnail': thumbnail,
                'url': url,
                'platform': 'soundcloud',
                'isFallback': True
            }
    except Exception as e:
        print("SoundCloud track resolve error:", e)
        return None

def resolve_soundcloud_playlist(url, limit=100):
    try:
        headers = {
            'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/91.0.4472.124 Safari/537.36'
        }
        req = urllib.request.Request(url, headers=headers)
        with urllib.request.urlopen(req, timeout=10) as res:
            html = res.read().decode('utf-8')
            
        name_match = re.search(r'<meta\s+property="og:title"\s+content="([^"]+)"', html)
        playlist_name = name_match.group(1) if name_match else 'SoundCloud Playlist'
        
        # Tracks inside noscript look like: <a href="/username/track-slug">Track Title</a>
        tracks = []
        links = re.findall(r'<a\s+href="\/([a-zA-Z0-9_-]+)\/([a-zA-Z0-9_-]+)">([^<]+)<\/a>', html)
        
        seen_urls = set()
        for artist_slug, track_slug, title in links:
            if artist_slug in ['discover', 'stream', 'upload', 'search', 'terms', 'privacy', 'pages']:
                continue
            if track_slug in ['sets']:
                continue
                
            track_url = f"https://soundcloud.com/{artist_slug}/{track_slug}"
            if track_url in seen_urls:
                continue
            seen_urls.add(track_url)
            
            title = re.sub(r'soundcloud|official audio|remix', '', title, flags=re.I).strip()
            
            tracks.append({
                'id': track_slug,
                'title': title,
                'artist': artist_slug.replace('-', ' ').title(),
                'duration': '3:00',
                'thumbnail': 'https://images.unsplash.com/photo-1614613535308-eb5fbd3d2c17?q=80&w=200&auto=format&fit=crop',
                'url': track_url,
                'platform': 'soundcloud',
                'isFallback': True
            })
            if len(tracks) >= limit:
                break
            
        return {
            'name': playlist_name,
            'tracks': tracks
        }
    except Exception as e:
        print("SoundCloud playlist resolve error:", e)
        return None

# --- OFFLINE ENGINE HELPERS ---

def read_offline_index():
    if os.path.exists(OFFLINE_INDEX_FILE):
        try:
            with open(OFFLINE_INDEX_FILE, 'r', encoding='utf-8') as f:
                data = json.load(f)
                if not isinstance(data, dict):
                    data = {}
                if 'settings' not in data:
                    data['settings'] = {'smartCacheEnabled': False, 'smartCacheLimit': 200}
                if 'tracks' not in data:
                    data['tracks'] = {}
                return data
        except Exception as e:
            print("Failed to read offline index:", e)
    return {
        'settings': {'smartCacheEnabled': False, 'smartCacheLimit': 200},
        'tracks': {}
    }

def write_offline_index(data):
    try:
        temp_file = OFFLINE_INDEX_FILE + '.tmp'
        with open(temp_file, 'w', encoding='utf-8') as f:
            json.dump(data, f, indent=2, ensure_ascii=False)
        if os.path.exists(OFFLINE_INDEX_FILE):
            os.replace(temp_file, OFFLINE_INDEX_FILE)
        else:
            os.rename(temp_file, OFFLINE_INDEX_FILE)
    except Exception as e:
        print("Failed to write offline index:", e)

def evict_lru_cache(index_data):
    settings = index_data.get('settings', {})
    limit = int(settings.get('smartCacheLimit', 200))
    tracks = index_data.get('tracks', {})
    
    cached_items = [(k, v) for k, v in tracks.items() if v.get('isCache', False)]
    if len(cached_items) > limit:
        cached_items.sort(key=lambda item: item[1].get('lastPlayedAt', 0))
        num_to_remove = len(cached_items) - limit
        for i in range(num_to_remove):
            song_id, track_info = cached_items[i]
            filepath = track_info.get('filepath')
            if filepath and os.path.exists(filepath):
                try:
                    os.remove(filepath)
                except Exception as err:
                    print(f"Error removing cached file {filepath}:", err)
            if song_id in tracks:
                del tracks[song_id]

def get_offline_stats():
    index = read_offline_index()
    tracks = index.get('tracks', {})
    total_bytes = 0
    cache_bytes = 0
    perm_bytes = 0
    cache_count = 0
    perm_count = 0
    
    to_delete = []
    for sid, t in tracks.items():
        fp = t.get('filepath')
        if fp and os.path.exists(fp):
            try:
                size = os.path.getsize(fp)
                t['size'] = size
                total_bytes += size
                if t.get('isCache', False):
                    cache_bytes += size
                    cache_count += 1
                else:
                    perm_bytes += size
                    perm_count += 1
            except Exception:
                pass
        else:
            to_delete.append(sid)
            
    if to_delete:
        for sid in to_delete:
            del tracks[sid]
        write_offline_index(index)
        
    return {
        'totalBytes': total_bytes,
        'cacheBytes': cache_bytes,
        'permanentBytes': perm_bytes,
        'cacheCount': cache_count,
        'permanentCount': perm_count,
        'totalCount': len(tracks),
        'settings': index.get('settings', {'smartCacheEnabled': False, 'smartCacheLimit': 200})
    }

def download_track_offline(song_data, is_cache=False):
    import yt_dlp
    
    song_id = song_data.get('id')
    if not song_id:
        return {'success': False, 'error': 'Track ID is required'}

    index = read_offline_index()
    existing = index.get('tracks', {}).get(song_id)

    # Check if already downloaded on disk
    if existing and existing.get('filepath') and os.path.exists(existing['filepath']):
        if existing.get('isCache', False) and not is_cache:
            existing['isCache'] = False
        existing['lastPlayedAt'] = int(time.time())
        write_offline_index(index)
        return {'success': True, 'track': existing, 'alreadyDownloaded': True}

    target_url = None
    platform = song_data.get('platform', 'youtube')
    url = song_data.get('url', '')

    if platform == 'youtube' and song_id:
        target_url = f"https://www.youtube.com/watch?v={song_id}"
    elif url and 'soundcloud.com' in url:
        title = song_data.get('title', '')
        artist = song_data.get('artist', '')
        yt_match = search_youtube(f"{title} {artist}", limit=1)
        if yt_match and yt_match[0].get('id'):
            target_url = f"https://www.youtube.com/watch?v={yt_match[0]['id']}"
        else:
            target_url = url
    else:
        title = song_data.get('title', '')
        artist = song_data.get('artist', '')
        yt_match = search_youtube(f"{title} {artist}", limit=1)
        if yt_match and yt_match[0].get('id'):
            target_url = f"https://www.youtube.com/watch?v={yt_match[0]['id']}"
        else:
            target_url = f"ytsearch1:{title} {artist}"

    safe_id = re.sub(r'[^a-zA-Z0-9_-]', '_', str(song_id))
    outtmpl = os.path.join(DOWNLOADS_DIR, f"{safe_id}.%(ext)s")

    ydl_opts = {
        'format': 'ba/b',
        'outtmpl': outtmpl,
        'quiet': True,
        'no_warnings': True,
        'noplaylist': True
    }
    cfile = get_cookies_filepath()
    if os.path.exists(cfile) and os.path.getsize(cfile) > 0:
        ydl_opts['cookiefile'] = cfile

    try:
        with yt_dlp.YoutubeDL(ydl_opts) as ydl:
            info = ydl.extract_info(target_url, download=True)
            if isinstance(info, dict) and 'entries' in info and info['entries']:
                info = info['entries'][0]
            
            ext = info.get('ext', 'mp4') if isinstance(info, dict) else 'mp4'
            actual_filename = f"{safe_id}.{ext}"
            actual_filepath = os.path.join(DOWNLOADS_DIR, actual_filename)
            
            if not os.path.exists(actual_filepath):
                import glob
                matches = glob.glob(os.path.join(DOWNLOADS_DIR, f"{safe_id}.*"))
                matches = [m for m in matches if not m.endswith('.json') and not m.endswith('.tmp')]
                if matches:
                    actual_filepath = matches[0]
                    actual_filename = os.path.basename(actual_filepath)
                else:
                    return {'success': False, 'error': 'Downloaded file not found on disk'}

            file_size = os.path.getsize(actual_filepath)
            now = int(time.time())

            track_record = {
                'id': song_id,
                'title': song_data.get('title') or (info.get('title') if isinstance(info, dict) else 'Unknown Track'),
                'artist': song_data.get('artist') or (info.get('uploader') or info.get('channel') if isinstance(info, dict) else 'Unknown Artist'),
                'duration': song_data.get('duration') or (format_duration_ms(info.get('duration', 180) * 1000) if isinstance(info, dict) else '3:00'),
                'thumbnail': song_data.get('thumbnail') or (info.get('thumbnail') if isinstance(info, dict) else ''),
                'platform': platform,
                'url': url or target_url,
                'filename': actual_filename,
                'filepath': actual_filepath,
                'size': file_size,
                'isCache': bool(is_cache),
                'downloadedAt': now,
                'lastPlayedAt': now
            }

            index['tracks'][song_id] = track_record
            if is_cache:
                evict_lru_cache(index)
            write_offline_index(index)

            return {'success': True, 'track': track_record}
    except Exception as e:
        err_str = str(e)
        is_bot_challenge = any(k in err_str.lower() for k in [
            'sign in to confirm', 'bot', 'confirm you\'re not a bot',
            'cookies', 'sabr', 'po token', 'http error 429'
        ])
        print(f"Error downloading track {song_id}:", e)
        return {'success': False, 'error': err_str, 'isBotChallenge': is_bot_challenge}

def delete_offline_track(song_id):
    index = read_offline_index()
    song_id = str(song_id)
    tracks = index.get('tracks', {})
    found_key = None
    if song_id in tracks:
        found_key = song_id
    else:
        for k in tracks:
            if str(k) == song_id:
                found_key = k
                break
    if found_key:
        track_info = tracks[found_key]
        filepath = track_info.get('filepath')
        if filepath and os.path.exists(filepath):
            try:
                os.remove(filepath)
            except Exception as e:
                print(f"Error deleting file {filepath}:", e)
        # Also clean up any possible leftover files with safe_id
        safe_id = re.sub(r'[^a-zA-Z0-9_-]', '_', song_id)
        import glob
        for extra in glob.glob(os.path.join(DOWNLOADS_DIR, f"{safe_id}.*")):
            if not extra.endswith('.json'):
                try:
                    os.remove(extra)
                except Exception:
                    pass
        del tracks[found_key]
        write_offline_index(index)
        return True
    return False

def clear_offline_storage(clear_type='cache'):
    index = read_offline_index()
    tracks = index.get('tracks', {})
    to_delete = []
    
    for sid, t in list(tracks.items()):
        is_cache = t.get('isCache', False)
        if clear_type == 'all' or (clear_type == 'cache' and is_cache) or (clear_type == 'permanent' and not is_cache):
            fp = t.get('filepath')
            if fp and os.path.exists(fp):
                try:
                    os.remove(fp)
                except Exception as e:
                    print(f"Error deleting file {fp}:", e)
            safe_id = re.sub(r'[^a-zA-Z0-9_-]', '_', str(sid))
            import glob
            for extra in glob.glob(os.path.join(DOWNLOADS_DIR, f"{safe_id}.*")):
                if not extra.endswith('.json'):
                    try:
                        os.remove(extra)
                    except Exception:
                        pass
            to_delete.append(sid)
            
    for sid in to_delete:
        if sid in tracks:
            del tracks[sid]

    # If all, clean up any stray media files in DOWNLOADS_DIR
    if clear_type == 'all':
        import glob
        for extra in glob.glob(os.path.join(DOWNLOADS_DIR, "*")):
            if os.path.isfile(extra) and not extra.endswith('.json'):
                try:
                    os.remove(extra)
                except Exception:
                    pass
        
    write_offline_index(index)
    return len(to_delete)

# HTTP Request Handler Class
class AetherPlayerHandler(SimpleHTTPRequestHandler):
    def translate_path(self, path):
        # Serve static files from 'public' folder directly
        root = PUBLIC_DIR
        # Remove query parameters if present
        parsed_path = urllib.parse.urlparse(path).path
        return os.path.join(root, *parsed_path.split('/'))

    def end_headers(self):
        self.send_header('Cache-Control', 'no-store, no-cache, must-revalidate, max-age=0')
        self.send_header('Pragma', 'no-cache')
        self.send_header('Expires', '0')
        super().end_headers()

    def is_safe_host_header(self):
        """DNS rebinding protection: Validate Host header matches loopback, local IP, or configured hosts."""
        host_hdr = self.headers.get('Host', '').strip()
        if not host_hdr:
            return False
        if host_hdr.startswith('['):
            raw_host = host_hdr.split(']')[0].strip('[')
        elif ':' in host_hdr:
            raw_host = host_hdr.split(':')[0].strip()
        else:
            raw_host = host_hdr.strip()

        h_lower = raw_host.lower()

        # 1. Loopback addresses
        if h_lower in ('localhost', '127.0.0.1', '::1'):
            return True
        try:
            if ipaddress.ip_address(h_lower).is_loopback:
                return True
        except ValueError:
            pass

        # 2. Local machine IP
        try:
            local_ip = get_local_ip()
            if local_ip and h_lower == local_ip.lower():
                return True
        except Exception:
            pass

        # 3. Configured HOST env var
        bind_h = get_bind_host().lower()
        if bind_h not in ('0.0.0.0', '::') and h_lower == bind_h:
            return True

        # 4. Explicit ALLOWED_HOSTS
        allowed_hosts = [x.strip().lower() for x in os.environ.get('ALLOWED_HOSTS', '').split(',') if x.strip()]
        if h_lower in allowed_hosts:
            return True

        # 5. Behind trusted reverse proxy: Check X-Forwarded-Host if present against allowed hosts
        if os.environ.get('TRUST_PROXIES', '').lower() in ('1', 'true', 'yes'):
            xf_host = self.headers.get('X-Forwarded-Host', '').strip().lower()
            if xf_host:
                xf_clean = xf_host.split(':')[0].strip('[]')
                if xf_clean in ('localhost', '127.0.0.1', '::1') or xf_clean in allowed_hosts:
                    return True

        return False

    def get_allowed_origin(self):
        """Strict same-origin CORS: Only allow matching origin or trusted origins."""
        origin = self.headers.get('Origin', '').strip()
        if not origin or origin.lower() == 'null':
            return None
        try:
            parsed = urllib.parse.urlparse(origin)
            hostname = (parsed.hostname or '').lower()
            if not hostname:
                if parsed.scheme in ('app', 'file'):
                    return origin
                return None

            # 1. Loopback origins
            if hostname in ('localhost', '127.0.0.1', '::1') or hostname.startswith('127.'):
                return origin

            # 2. Local machine IP
            local_ip = get_local_ip()
            if local_ip and hostname == local_ip.lower():
                return origin

            # 3. Configured bind host
            bind_h = get_bind_host().lower()
            if bind_h not in ('0.0.0.0', '::') and hostname == bind_h:
                return origin

            # 4. Explicit ALLOWED_HOSTS
            allowed_hosts = [x.strip().lower() for x in os.environ.get('ALLOWED_HOSTS', '').split(',') if x.strip()]
            if hostname in allowed_hosts:
                return origin

            # 5. Desktop webview schemes
            if parsed.scheme in ('app', 'file'):
                return origin
        except Exception:
            pass
        return None

    def send_header(self, keyword, value):
        if keyword.lower() == 'access-control-allow-origin':
            allowed_origin = self.get_allowed_origin()
            if allowed_origin:
                super().send_header('Access-Control-Allow-Origin', allowed_origin)
                super().send_header('Access-Control-Allow-Credentials', 'true')
            return
        super().send_header(keyword, value)

    def get_client_ip(self):
        """Determine client IP, honoring X-Forwarded-For only when TRUST_PROXIES is enabled."""
        trust_proxies = os.environ.get('TRUST_PROXIES', '').lower() in ('1', 'true', 'yes')
        if trust_proxies:
            xff = self.headers.get('X-Forwarded-For')
            if xff:
                parts = [p.strip() for p in xff.split(',') if p.strip()]
                if parts:
                    return parts[0]
            x_real_ip = self.headers.get('X-Real-IP')
            if x_real_ip and x_real_ip.strip():
                return x_real_ip.strip()
        return self.client_address[0] if self.client_address else '127.0.0.1'

    def check_access_token(self):
        """Validate access token via cookie, Authorization header, X-Aether-Token, or query param."""
        if not is_auth_required():
            return True

        # 1. Authorization: Bearer <token>
        auth_hdr = self.headers.get('Authorization', '').strip()
        if auth_hdr.lower().startswith('bearer '):
            candidate = auth_hdr[7:].strip()
            if validate_auth_token(candidate):
                return True

        # 2. X-Aether-Token header
        custom_hdr = self.headers.get('X-Aether-Token', '').strip()
        if custom_hdr and validate_auth_token(custom_hdr):
            return True

        # 3. Cookie: aether_token=<token>
        cookie_hdr = self.headers.get('Cookie', '')
        if cookie_hdr:
            for part in cookie_hdr.split(';'):
                part = part.strip()
                if part.startswith('aether_token='):
                    candidate = part.split('=', 1)[1].strip()
                    if validate_auth_token(candidate):
                        return True

        # 4. Query param ?token=<token>
        try:
            parsed = urllib.parse.urlparse(self.path)
            qs = urllib.parse.parse_qs(parsed.query)
            if 'token' in qs and qs['token']:
                candidate = qs['token'][0].strip()
                if validate_auth_token(candidate):
                    return True
        except Exception:
            pass

        return False

    def is_csrf_safe(self):
        """Verify custom header on state-changing requests to defeat CSRF."""
        if self.command in ('GET', 'HEAD', 'OPTIONS'):
            return True
        if self.headers.get('X-Requested-With') == 'XMLHttpRequest':
            return True
        if self.headers.get('X-Aether-Token'):
            return True
        if self.headers.get('X-CSRF-Protection'):
            return True
        if self.headers.get('Authorization'):
            return True
        sec_fetch_site = self.headers.get('Sec-Fetch-Site', '').lower()
        if sec_fetch_site in ('same-origin', 'none'):
            return True
        return False

    def get_user_id(self):
        """Retrieve sanitized user identifier for per-user isolation."""
        uid = self.headers.get('X-User-Id', '').strip()
        if not uid:
            cookie_hdr = self.headers.get('Cookie', '')
            if cookie_hdr:
                for part in cookie_hdr.split(';'):
                    part = part.strip()
                    if part.startswith('aether_user_id='):
                        uid = part.split('=', 1)[1].strip()
                        break
        return sanitize_user_id(uid)

    def do_OPTIONS(self):
        if not self.is_safe_host_header():
            self.send_error(400, "Invalid Host header (DNS rebinding protection)")
            return
        origin = self.headers.get('Origin', '').strip()
        allowed_origin = self.get_allowed_origin() if origin else None
        if origin and not allowed_origin:
            self.send_error(403, "Forbidden cross-origin preflight")
            return
        self.send_response(200)
        if allowed_origin:
            self.send_header('Access-Control-Allow-Origin', allowed_origin)
            self.send_header('Access-Control-Allow-Credentials', 'true')
        self.send_header('Access-Control-Allow-Methods', 'GET, POST, DELETE, OPTIONS, HEAD')
        self.send_header('Access-Control-Allow-Headers', 'Content-Type, Range, Authorization, X-Requested-With, X-Aether-Token, X-User-Id, X-CSRF-Protection')
        self.end_headers()

    def do_HEAD(self):
        if not self.is_safe_host_header():
            self.send_error(400, "Invalid Host header (DNS rebinding protection)")
            return
        url_parsed = urllib.parse.urlparse(self.path)
        path = url_parsed.path
        if is_auth_required():
            if path.startswith('/api/') or path.startswith('/uploads/'):
                if not self.check_access_token():
                    self.send_error(401, "Unauthorized: Access token required")
                    return
        if path == '/api/stream/proxy':
            client_ip = self.get_client_ip()
            if not STREAM_PROXY_RATE_LIMITER.is_allowed(client_ip):
                self.send_error(429, "Too Many Requests")
                return
            query_params = urllib.parse.parse_qs(url_parsed.query)
            video_id = query_params.get('id', [''])[0].strip()
            if not video_id or not VALID_TRACK_ID_RE.match(video_id):
                self.send_error(400, "Invalid video ID format")
                return
            audio_url, upstream_headers = get_youtube_audio_url(video_id, return_headers=True)
            if audio_url and is_safe_stream_url(audio_url):
                ct = 'audio/mp4'
                cl = None
                try:
                    head_headers = {
                        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
                    }
                    if upstream_headers:
                        head_headers.update(upstream_headers)
                    head_req = urllib.request.Request(audio_url, headers=head_headers, method='HEAD')
                    with urllib.request.urlopen(head_req, timeout=5) as head_resp:
                        ct = head_resp.headers.get('Content-Type') or ct
                        cl = head_resp.headers.get('Content-Length')
                except Exception:
                    pass
                self.send_response(200)
                self.send_header('Content-Type', ct)
                if cl and cl.isdigit():
                    self.send_header('Content-Length', cl)
                self.send_header('Accept-Ranges', 'bytes')
                self.send_header('Access-Control-Allow-Origin', '*')
                self.end_headers()
                return
            else:
                self.send_error(404, "Audio stream not found")
                return
        super().do_HEAD()

    def do_GET(self):
        if not self.is_safe_host_header():
            self.send_error(400, "Invalid Host header (DNS rebinding protection)")
            return

        # Check WebSocket upgrade attempts
        if self.headers.get('Upgrade', '').lower() == 'websocket':
            origin = self.headers.get('Origin', '')
            allowed_origin = self.get_allowed_origin()
            if not origin or not allowed_origin:
                self.send_response(403)
                self.send_header('Content-Type', 'application/json')
                self.end_headers()
                self.wfile.write(b'{"error": "Forbidden: WebSocket origin rejected"}')
                return
            if is_auth_required() and not self.check_access_token():
                self.send_response(401)
                self.send_header('Content-Type', 'application/json')
                self.end_headers()
                self.wfile.write(b'{"error": "Unauthorized: WebSocket token required"}')
                return
            self.send_response(501)
            self.send_header('Content-Type', 'application/json')
            self.end_headers()
            self.wfile.write(b'{"error": "WebSocket protocol not implemented"}')
            return

        url_parsed = urllib.parse.urlparse(self.path)
        query_params = urllib.parse.parse_qs(url_parsed.query)
        path = url_parsed.path

        # Handle direct token login via /?token=<token> or /login?token=<token>
        if path in ('/', '/login', '/index.html') and 'token' in query_params and query_params['token']:
            candidate_token = query_params['token'][0].strip()
            if validate_auth_token(candidate_token):
                self.send_response(302)
                self.send_header('Location', '/')
                self.send_header('Set-Cookie', f'aether_token={candidate_token}; Path=/; HttpOnly; SameSite=Strict; Max-Age=31536000')
                self.end_headers()
                return
            else:
                self.send_response(401)
                self.send_header('Content-Type', 'application/json')
                self.end_headers()
                self.wfile.write(b'{"error": "Invalid access token"}')
                return

        # Token requirement for non-loopback hosts
        if is_auth_required():
            if path.startswith('/api/') or path.startswith('/uploads/'):
                if not self.check_access_token():
                    self.send_response(401)
                    self.send_header('Content-Type', 'application/json')
                    self.send_header('WWW-Authenticate', 'Bearer realm="AetherPlayer"')
                    self.end_headers()
                    self.wfile.write(b'{"error": "Unauthorized: Access token required"}')
                    return
            elif path in ('/', '/index.html') and not self.check_access_token():
                self.send_response(401)
                self.send_header('Content-Type', 'text/html; charset=utf-8')
                self.end_headers()
                login_page = """<!DOCTYPE html>
<html>
<head>
    <meta charset="utf-8">
    <title>AetherPlayer - Authentication Required</title>
    <style>
        body { font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif; background: #0c0d11; color: #fff; display: flex; align-items: center; justify-content: center; height: 100vh; margin: 0; }
        .card { background: #16181f; border: 1px solid rgba(255,255,255,0.1); border-radius: 16px; padding: 32px; max-width: 440px; text-align: center; box-shadow: 0 10px 40px rgba(0,0,0,0.5); }
        h2 { margin-top: 0; color: #00e5ff; }
        p { color: #8a8d9b; font-size: 14px; line-height: 1.5; margin-bottom: 24px; }
        input { width: 100%; box-sizing: border-box; padding: 12px 16px; border-radius: 8px; border: 1px solid rgba(255,255,255,0.15); background: rgba(0,0,0,0.3); color: #fff; font-size: 14px; margin-bottom: 16px; outline: none; }
        input:focus { border-color: #00e5ff; }
        button { width: 100%; padding: 12px; border-radius: 8px; border: none; background: #00e5ff; color: #000; font-weight: bold; font-size: 15px; cursor: pointer; }
        button:hover { background: #00b4d8; }
    </style>
</head>
<body>
    <div class="card">
        <h2>AetherPlayer Security</h2>
        <p>This server is configured for remote network access. Please paste the 32-byte access token shown on your server startup console to proceed.</p>
        <form method="GET" action="/">
            <input type="password" name="token" placeholder="Paste 32-byte access token here" autofocus required />
            <button type="submit">Unlock Player</button>
        </form>
    </div>
</body>
</html>"""
                self.wfile.write(login_page.encode('utf-8'))
                return

        # Intercept and serve uploaded assets manually (safeguards writeable directory paths on Android)
        if path.startswith('/uploads/'):
            filename = os.path.basename(path.split('/uploads/', 1)[1])
            filepath = os.path.join(UPLOADS_DIR, filename)
            if os.path.exists(filepath):
                self.send_response(200)
                self.send_header('Access-Control-Allow-Origin', '*')
                if filepath.lower().endswith('.png'):
                    self.send_header('Content-Type', 'image/png')
                elif filepath.lower().endswith(('.jpg', '.jpeg')):
                    self.send_header('Content-Type', 'image/jpeg')
                else:
                    self.send_header('Content-Type', 'application/octet-stream')
                self.send_header('Content-Length', os.path.getsize(filepath))
                self.end_headers()
                with open(filepath, 'rb') as f:
                    self.wfile.write(f.read())
            else:
                self.send_error(404, "File not found")
            return

        # Offline Audio Streaming & Tracks Management
        if path == '/api/offline/tracks':
            self.send_response(200)
            self.send_header('Content-Type', 'application/json')
            self.send_header('Access-Control-Allow-Origin', '*')
            self.end_headers()
            stats = get_offline_stats()
            index = read_offline_index()
            track_list = list(index.get('tracks', {}).values())
            track_list.sort(key=lambda t: t.get('lastPlayedAt', 0), reverse=True)
            res = {
                'tracks': track_list,
                'stats': stats,
                'settings': stats.get('settings', {'smartCacheEnabled': False, 'smartCacheLimit': 200})
            }
            self.wfile.write(json.dumps(res, ensure_ascii=False).encode('utf-8'))
            return

        elif path == '/api/offline/audio' or path == '/api/offline/stream':
            song_id = query_params.get('id', [''])[0].strip()
            if not song_id:
                self.send_error(400, "Track ID required")
                return

            index = read_offline_index()
            track_info = index.get('tracks', {}).get(song_id)
            if not track_info or not track_info.get('filepath') or not os.path.exists(track_info['filepath']):
                safe_id = re.sub(r'[^a-zA-Z0-9_-]', '_', str(song_id))
                import glob
                matches = glob.glob(os.path.join(DOWNLOADS_DIR, f"{safe_id}.*"))
                matches = [m for m in matches if not m.endswith('.json') and not m.endswith('.tmp')]
                if matches and os.path.exists(matches[0]):
                    filepath = matches[0]
                else:
                    self.send_error(404, "Offline audio file not found")
                    return
            else:
                filepath = track_info['filepath']

            if track_info:
                track_info['lastPlayedAt'] = int(time.time())
                write_offline_index(index)

            ext = os.path.splitext(filepath)[1].lower()
            if ext in ('.mp4', '.m4a'):
                content_type = 'audio/mp4'
            elif ext == '.webm':
                content_type = 'audio/webm'
            elif ext == '.mp3':
                content_type = 'audio/mpeg'
            elif ext == '.ogg':
                content_type = 'audio/ogg'
            elif ext == '.opus':
                content_type = 'audio/opus'
            else:
                content_type = 'application/octet-stream'

            file_size = os.path.getsize(filepath)
            range_header = self.headers.get('Range')

            if range_header:
                range_match = re.match(r'bytes=(\d+)-(\d*)', range_header)
                if range_match:
                    start = int(range_match.group(1))
                    end = int(range_match.group(2)) if range_match.group(2) else file_size - 1
                    end = min(end, file_size - 1)
                    length = end - start + 1

                    self.send_response(206)
                    self.send_header('Content-Type', content_type)
                    self.send_header('Content-Range', f'bytes {start}-{end}/{file_size}')
                    self.send_header('Content-Length', str(length))
                    self.send_header('Accept-Ranges', 'bytes')
                    self.send_header('Access-Control-Allow-Origin', '*')
                    self.end_headers()

                    with open(filepath, 'rb') as f:
                        f.seek(start)
                        chunk_size = 65536
                        remaining = length
                        while remaining > 0:
                            to_read = min(remaining, chunk_size)
                            chunk = f.read(to_read)
                            if not chunk:
                                break
                            self.wfile.write(chunk)
                            remaining -= len(chunk)
                    return

            self.send_response(200)
            self.send_header('Content-Type', content_type)
            self.send_header('Content-Length', str(file_size))
            self.send_header('Accept-Ranges', 'bytes')
            self.send_header('Access-Control-Allow-Origin', '*')
            self.end_headers()

            with open(filepath, 'rb') as f:
                chunk_size = 65536
                while True:
                    chunk = f.read(chunk_size)
                    if not chunk:
                        break
                    self.wfile.write(chunk)
            return

        # API Endpoints
        elif path == '/api/youtube/cookies':
            self.send_response(200)
            self.send_header('Content-Type', 'application/json')
            self.send_header('Access-Control-Allow-Origin', '*')
            self.end_headers()
            cfile = get_cookies_filepath()
            has_cookies = os.path.exists(cfile) and os.path.getsize(cfile) > 0
            size = os.path.getsize(cfile) if has_cookies else 0
            res = {
                'hasCookies': has_cookies,
                'size': size,
                'path': os.path.basename(cfile) if has_cookies else None
            }
            self.wfile.write(json.dumps(res).encode('utf-8'))
            return

        elif path == '/api/settings':
            self.send_response(200)
            self.send_header('Content-Type', 'application/json')
            self.send_header('Access-Control-Allow-Origin', '*')
            self.end_headers()
            user_id = self.get_user_id()
            config = read_config(user_id)
            # Mask API keys and credentials: never return full secrets to the browser
            res = {
                'spotifyClientId': config.get('spotifyClientId', ''),
                'spotifyClientSecret': '••••••••••••••••' if config.get('spotifyClientSecret') else '',
                'spotifyClientSecretConfigured': bool(config.get('spotifyClientSecret')),
                'lastfmApiKey': '••••••••••••••••' if config.get('lastfmApiKey') else '',
                'lastfmApiKeyConfigured': bool(config.get('lastfmApiKey')),
                'listenbrainzUsername': config.get('listenbrainzUsername', ''),
                'hasSpotifyPkce': bool(config.get('spotifyUserAccessToken') or config.get('spotifyUserRefreshToken')),
                'username': config.get('username', 'Music Enthusiast'),
                'avatar': config.get('avatar', 'https://images.unsplash.com/photo-1535713875002-d1d0cf377fde?q=80&w=200&auto=format&fit=crop'),
                'currentTheme': config.get('currentTheme', None),
                'customThemes': config.get('customThemes', []),
                'removedTrackPenalties': config.get('removedTrackPenalties', {})
            }
            self.wfile.write(json.dumps(res).encode('utf-8'))
            return

        elif path == '/api/spotify/pkce/status':
            self.send_response(200)
            self.send_header('Content-Type', 'application/json')
            self.send_header('Access-Control-Allow-Origin', '*')
            self.end_headers()
            user_id = self.get_user_id()
            config = read_config(user_id)
            tok = get_spotify_user_token(user_id)
            res = {
                'authenticated': bool(tok),
                'hasRefreshToken': bool(config.get('spotifyUserRefreshToken'))
            }
            self.wfile.write(json.dumps(res).encode('utf-8'))
            return

        elif path == '/api/spotify/pkce/verifier':
            self.send_response(200)
            self.send_header('Content-Type', 'application/json')
            self.send_header('Access-Control-Allow-Origin', '*')
            self.end_headers()
            state_key = query_params.get('state', [''])[0].strip()
            verifier_val = None
            if state_key:
                now = time.time()
                with PENDING_PKCE_LOCK:
                    if state_key in PENDING_PKCE_VERIFIERS:
                        val, ts = PENDING_PKCE_VERIFIERS.pop(state_key)
                        if now - ts < 600:
                            verifier_val = val
            self.wfile.write(json.dumps({'verifier': verifier_val}).encode('utf-8'))
            return

        elif path == '/api/spotify/callback':
            self.send_response(200)
            self.send_header('Content-Type', 'text/html; charset=utf-8')
            self.end_headers()
            callback_html = """<!DOCTYPE html>
<html>
<head>
    <meta charset="utf-8">
    <title>Spotify Authorization</title>
    <style>
        body { font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif; background: #121214; color: #fff; text-align: center; padding: 40px; }
        .card { background: #1f1f23; border: 1px solid #333; border-radius: 12px; max-width: 480px; margin: 0 auto; padding: 30px; }
        h2 { margin-top: 0; color: #1db954; }
        p { color: #aaa; font-size: 14px; }
    </style>
</head>
<body>
    <div class="card">
        <h2>Connecting to Spotify...</h2>
        <p id="statusMsg">Exchanging authorization code for access token...</p>
    </div>
    <script>
        (async function() {
            const statusEl = document.getElementById('statusMsg');
            const params = new URLSearchParams(window.location.search);
            const code = params.get('code');
            const error = params.get('error');
            let verifier = localStorage.getItem('spotify_pkce_verifier');
            const stateParam = params.get('state');
            if (!verifier && stateParam) {
                try {
                    const vResp = await fetch('/api/spotify/pkce/verifier?state=' + encodeURIComponent(stateParam));
                    if (vResp.ok) {
                        const vData = await vResp.json();
                        if (vData && vData.verifier) {
                            verifier = vData.verifier;
                        }
                    }
                } catch (e) {}
            }

            if (error) {
                statusEl.textContent = 'Spotify authorization denied: ' + error;
                return;
            }
            if (!code) {
                statusEl.textContent = 'No authorization code found in request.';
                return;
            }
            if (!verifier) {
                statusEl.textContent = 'Missing PKCE code verifier in local storage. Please initiate login again from AetherPlayer.';
                return;
            }

            try {
                let redirectOrigin = window.location.origin;
                if (window.location.hostname === 'localhost') {
                    redirectOrigin = redirectOrigin.replace('localhost', '127.0.0.1');
                }
                const resp = await fetch('/api/spotify/pkce/token', {
                    method: 'POST',
                    headers: {
                        'Content-Type': 'application/json',
                        'X-Requested-With': 'XMLHttpRequest'
                    },
                    body: JSON.stringify({
                        code: code,
                        code_verifier: verifier,
                        redirect_uri: redirectOrigin + '/api/spotify/callback'
                    })
                });
                const resData = await resp.json();
                if (resData.success) {
                    localStorage.removeItem('spotify_pkce_verifier');
                    statusEl.innerHTML = '<span style="color:#1db954;">✓ Successfully connected!</span><br><br>Returning to AetherPlayer...';
                    if (window.opener) {
                        try { window.opener.postMessage({ type: 'spotify_pkce_connected' }, '*'); } catch (e) {}
                        setTimeout(() => window.close(), 1200);
                    } else {
                        setTimeout(() => { window.location.href = '/'; }, 1500);
                    }
                } else {
                    statusEl.textContent = 'Token exchange failed: ' + (resData.error || 'Unknown error');
                }
            } catch (err) {
                statusEl.textContent = 'Network error: ' + err.message;
            }
        })();
    </script>
</body>
</html>"""
            self.wfile.write(callback_html.encode('utf-8'))
            return
            
        elif path == '/api/backup':
            self.send_response(200)
            self.send_header('Content-Type', 'application/json')
            self.send_header('Access-Control-Allow-Origin', '*')
            self.end_headers()
            user_id = self.get_user_id()
            bfile = get_backup_file(user_id)
            if os.path.exists(bfile):
                try:
                    with open(bfile, 'r', encoding='utf-8') as f:
                        self.wfile.write(f.read().encode('utf-8'))
                except Exception:
                    self.wfile.write(b'[]')
            else:
                self.wfile.write(b'[]')
            return

        elif path == '/api/ping':
            self.send_response(200)
            self.send_header('Content-Type', 'application/json')
            self.send_header('Access-Control-Allow-Origin', '*')
            self.end_headers()
            self.wfile.write(b'{"status": "ok", "app": "AetherPlayer"}')
            return

        elif path == '/api/track-match':
            title = query_params.get('title', [''])[0].strip()
            artist = query_params.get('artist', [''])[0].strip()
            dur_str = query_params.get('duration', [''])[0].strip()
            dur_sec = parse_duration_seconds(dur_str)
            matched, conf = match_track_to_youtube(title, artist, target_duration_sec=dur_sec)
            self.send_response(200)
            self.send_header('Content-Type', 'application/json')
            self.send_header('Access-Control-Allow-Origin', '*')
            self.end_headers()
            self.wfile.write(json.dumps({"match": matched, "confidence": conf}).encode('utf-8'))
            return

        elif path == '/api/lyrics':
            title = query_params.get('title', [''])[0].strip()
            artist = query_params.get('artist', [''])[0].strip()

            if not title:
                self.send_response(400)
                self.end_headers()
                self.wfile.write(b'{"error": "Title required"}')
                return

            self.send_response(200)
            self.send_header('Content-Type', 'application/json')
            self.send_header('Access-Control-Allow-Origin', '*')
            self.end_headers()

            # Clean noisy YouTube/platform metadata into clean artist and track title
            clean_title, clean_artist = clean_track_metadata_for_lyrics(title, artist)

            # 1. Check in-memory cache first
            cached = get_cached_lyrics(clean_title, clean_artist)
            if cached:
                self.wfile.write(json.dumps(cached).encode('utf-8'))
                return

            global LYRICS_RATE_LIMIT_COOLDOWN
            now = time.time()
            if now < LYRICS_RATE_LIMIT_COOLDOWN:
                # Still in cooldown period from previous 429
                self.wfile.write(b'{"error": "Lyrics service is temporarily busy. Will retry shortly...", "isRateLimited": true}')
                return

            lrclib_headers = {
                'User-Agent': 'AetherPlayer/1.0 (https://github.com/ssprata/Multi-music-tool; contact: desktop-app)'
            }

            try:
                # 2. Try exact matching using LrcLib API /api/get
                get_url = f"https://lrclib.net/api/get?track_name={urllib.parse.quote(clean_title)}"
                if clean_artist:
                    get_url += f"&artist_name={urllib.parse.quote(clean_artist)}"
                
                req = urllib.request.Request(get_url, headers=lrclib_headers)
                try:
                    with urllib.request.urlopen(req, timeout=5) as res:
                        data = json.loads(res.read().decode('utf-8'))
                        result = {
                            'synced': bool(data.get('syncedLyrics')),
                            'lyrics': data.get('plainLyrics', ''),
                            'syncedLyrics': data.get('syncedLyrics', '')
                        }
                        set_cached_lyrics(clean_title, clean_artist, result)
                        self.wfile.write(json.dumps(result).encode('utf-8'))
                        return
                except urllib.error.HTTPError as he:
                    if he.code == 429:
                        LYRICS_RATE_LIMIT_COOLDOWN = time.time() + 45
                        self.wfile.write(b'{"error": "Lyrics service is busy right now. Will retry shortly...", "isRateLimited": true}')
                        return
                    elif he.code != 404:
                        raise he

                # 3. Try search/fuzzy matching if exact match was 404
                search_query = f"{clean_title} {clean_artist}".strip()
                search_url = f"https://lrclib.net/api/search?q={urllib.parse.quote(search_query)}"
                req_search = urllib.request.Request(search_url, headers=lrclib_headers)
                try:
                    with urllib.request.urlopen(req_search, timeout=6) as res_search:
                        search_results = json.loads(res_search.read().decode('utf-8'))
                        if search_results and len(search_results) > 0:
                            best_match = search_results[0]
                            result = {
                                'synced': bool(best_match.get('syncedLyrics')),
                                'lyrics': best_match.get('plainLyrics', ''),
                                'syncedLyrics': best_match.get('syncedLyrics', '')
                            }
                            set_cached_lyrics(clean_title, clean_artist, result)
                            self.wfile.write(json.dumps(result).encode('utf-8'))
                            return
                except urllib.error.HTTPError as he:
                    if he.code == 429:
                        LYRICS_RATE_LIMIT_COOLDOWN = time.time() + 45
                        self.wfile.write(b'{"error": "Lyrics service is busy right now. Will retry shortly...", "isRateLimited": true}')
                        return

                self.wfile.write(b'{"error": "No lyrics found for this song."}')
            except Exception as err:
                print("Lyrics search error:", err)
                if "429" in str(err):
                    LYRICS_RATE_LIMIT_COOLDOWN = time.time() + 45
                    self.wfile.write(b'{"error": "Lyrics service is busy right now. Will retry shortly...", "isRateLimited": true}')
                else:
                    self.wfile.write(b'{"error": "Could not retrieve lyrics."}')
            return


        elif path == '/api/recommendations':
            title = query_params.get('title', [''])[0].strip()
            artist = query_params.get('artist', [''])[0].strip()
            platform = query_params.get('platform', [''])[0].strip()
            track_id = query_params.get('track_id', [''])[0].strip()
            try:
                limit_val = int(query_params.get('limit', ['15'])[0])
            except ValueError:
                limit_val = 15
            exclude_ids = query_params.get('exclude_ids', [''])[0].strip()
            try:
                raw_exp = float(query_params.get('exploration', ['0.5'])[0])
                exploration_val = raw_exp / 100.0 if raw_exp > 1.0 else raw_exp
                exploration_val = max(0.0, min(1.0, exploration_val))
            except (ValueError, TypeError):
                exploration_val = 0.5
            negative_artists = query_params.get('negative_artists', [''])[0].strip()
            
            self.send_response(200)
            self.send_header('Content-Type', 'application/json')
            self.send_header('Access-Control-Allow-Origin', '*')
            self.end_headers()
            
            recommendations = []
            spotify_pool = []
            yt_pool = []
            lb_pool = []
            lfm_pool = []

            user_id = self.get_user_id()
            config = read_config(user_id)
            removed_penalties = config.get('removedTrackPenalties') or {}

            from concurrent.futures import ThreadPoolExecutor
            def _fetch_yt_pool():
                try:
                    target_video_id = None
                    if track_id and len(track_id) == 11:
                        target_video_id = track_id
                    if not target_video_id and (title or artist):
                        search_results = search_youtube(f"{title} {artist}", limit=1)
                        if search_results:
                            target_video_id = search_results[0].get('id')
                    if target_video_id:
                        return get_related_tracks(target_video_id, platform=platform, seed_title=title, seed_artist=artist, limit=limit_val, exclude_ids=exclude_ids, exploration=exploration_val, negative_artists=negative_artists, removed_penalties=removed_penalties)
                except Exception as e:
                    print("YouTube Music related vibe recommendations failed:", e)
                return []

            with ThreadPoolExecutor(max_workers=3) as rec_pool_exec:
                yt_future = rec_pool_exec.submit(_fetch_yt_pool)
                lb_future = rec_pool_exec.submit(get_listenbrainz_recommendations, artist, title, 10) if exploration_val >= 0.4 else None
                lfm_future = rec_pool_exec.submit(get_lastfm_recommendations, title, artist, 10) if exploration_val >= 0.4 else None

                # Try Spotify Recommendations API only if playing platform is Spotify
                if platform == 'spotify':
                    client_id = config.get('spotifyClientId')
                    client_secret = config.get('spotifyClientSecret')
                    if client_id and client_secret:
                        try:
                            token = get_spotify_user_token(user_id) or get_spotify_access_token(client_id, client_secret)
                            if token:
                                seed_id = track_id
                                if not seed_id or not (len(seed_id) == 22 and seed_id.isalnum()):
                                    search_url = f"https://api.spotify.com/v1/search?q={urllib.parse.quote(title + ' ' + artist)}&type=track&limit=1"
                                    req = urllib.request.Request(search_url, headers={'Authorization': f'Bearer {token}'})
                                    with urllib.request.urlopen(req, timeout=5) as res:
                                        search_data = json.loads(res.read().decode('utf-8'))
                                        tracks = search_data.get('tracks', {}).get('items', [])
                                        if tracks:
                                            seed_id = tracks[0].get('id')

                                if seed_id and len(seed_id) == 22 and seed_id.isalnum():
                                    recommend_url = f"https://api.spotify.com/v1/recommendations?seed_tracks={seed_id}&limit=20"
                                    req = urllib.request.Request(recommend_url, headers={'Authorization': f'Bearer {token}'})
                                    with urllib.request.urlopen(req, timeout=6) as res:
                                        recommend_data = json.loads(res.read().decode('utf-8'))
                                        for track in recommend_data.get('tracks', []):
                                            t_name = track.get('name', '')
                                            t_id = track.get('id', '')
                                            if exclude_ids and t_id in exclude_ids:
                                                continue
                                            if is_vibe_polluted(t_name, seed_title=title, seed_artist=artist):
                                                continue
                                            artists = [a.get('name') for a in track.get('artists', [])]
                                            artist_str = ", ".join(artists) if artists else 'Unknown Artist'
                                            duration_ms = track.get('duration_ms', 0)
                                            images = track.get('album', {}).get('images', [])
                                            thumbnail = images[0].get('url') if images else ''

                                            sp_rank = len(spotify_pool)
                                            sp_score = 0.96 if (sp_rank < 3 or (artist and artist.strip().lower() in artist_str.lower())) else 0.86
                                            if not is_track_filtered_by_removal(removed_penalties, track_id=t_id, title=t_name, artist=artist_str, match_score=sp_score):
                                                spotify_pool.append({
                                                    'id': t_id,
                                                    'title': t_name,
                                                    'artist': artist_str,
                                                    'duration': format_duration_ms(duration_ms),
                                                    'thumbnail': thumbnail,
                                                    'url': f"https://open.spotify.com/track/{track.get('id')}",
                                                    'platform': 'spotify',
                                                    'matchScore': sp_score
                                                })
                        except Exception as e:
                            print("Spotify recommendations failed:", e)

                yt_pool = yt_future.result()
                if lb_future:
                    lb_pool = lb_future.result()
                if lfm_future:
                    lfm_pool = lfm_future.result()

            # Combine pools with exploration slider and diversity weighting
            extra_candidates = lb_pool + lfm_pool
            neg_set = {x.strip().lower() for x in negative_artists.split(',') if x.strip()} if isinstance(negative_artists, str) else (set(negative_artists) if negative_artists else set())

            seen_rec_keys = set()
            artist_rec_counts = {}
            recommendations = []

            # Determine primary vs alternative quotas based on exploration slider (0.0 to 1.0)
            if extra_candidates and exploration_val >= 0.4:
                alt_ratio = min(0.5, (exploration_val - 0.2) * 0.5)
                alt_target = max(1, int(limit_val * alt_ratio))
                primary_target = limit_val - alt_target
            else:
                primary_target = limit_val
                alt_target = 0

            primary_candidates = spotify_pool if (platform == 'spotify' and spotify_pool) else yt_pool

            # 1. Fill primary quota
            for song in primary_candidates:
                if len(recommendations) >= primary_target:
                    break
                s_key = normalize_track_key(song.get('title', ''), song.get('artist', ''))
                s_artist = (song.get('artist') or '').split(',')[0].strip().lower()
                if s_key in seen_rec_keys:
                    continue
                if neg_set and s_artist in neg_set:
                    continue
                rep_cap = 1 if exploration_val >= 0.7 else 2
                if artist_rec_counts.get(s_artist, 0) >= rep_cap:
                    continue
                seen_rec_keys.add(s_key)
                artist_rec_counts[s_artist] = artist_rec_counts.get(s_artist, 0) + 1
                recommendations.append(song)

            # 2. Blend in alternative discovery candidates from ListenBrainz / Last.fm
            if extra_candidates:
                for cand in extra_candidates:
                    if len(recommendations) >= limit_val:
                        break
                    c_title = cand.get('title', '')
                    c_artist = cand.get('artist', '')
                    c_key = normalize_track_key(c_title, c_artist)
                    main_art = c_artist.split(',')[0].strip().lower()
                    if c_key in seen_rec_keys:
                        continue
                    if neg_set and main_art in neg_set:
                        continue
                    if is_vibe_polluted(c_title, seed_title=title, seed_artist=artist):
                        continue
                    if is_track_filtered_by_removal(removed_penalties, track_id='', title=c_title, artist=c_artist, match_score=0.75):
                        continue
                    rep_cap = 1 if exploration_val >= 0.7 else 2
                    if artist_rec_counts.get(main_art, 0) >= rep_cap:
                        continue

                    yt_match = search_youtube(f"{c_title} {c_artist}", limit=1)
                    if yt_match and yt_match[0].get('id'):
                        song_obj = yt_match[0]
                        if is_track_filtered_by_removal(removed_penalties, track_id=song_obj.get('id', ''), title=song_obj.get('title', c_title), artist=song_obj.get('artist', c_artist), match_score=0.75):
                            continue
                        song_obj['platform'] = platform if platform in ('youtube', 'spotify') else 'youtube'
                        song_obj['matchScore'] = 0.75
                        if platform == 'spotify':
                            song_obj['isFallback'] = True
                        seen_rec_keys.add(c_key)
                        artist_rec_counts[main_art] = artist_rec_counts.get(main_art, 0) + 1
                        recommendations.append(song_obj)

            # 3. If still below limit_val, fill remainder from primary pool
            if len(recommendations) < limit_val:
                for song in primary_candidates:
                    if len(recommendations) >= limit_val:
                        break
                    s_key = normalize_track_key(song.get('title', ''), song.get('artist', ''))
                    if s_key not in seen_rec_keys:
                        seen_rec_keys.add(s_key)
                        recommendations.append(song)

            print(f"[Recommendations Pool] youtube={len(yt_pool)}, spotify={len(spotify_pool)}, listenbrainz={len(lb_pool)}, lastfm={len(lfm_pool)} | Total merged={len(recommendations)} (exploration={exploration_val:.2f})")
            self.wfile.write(json.dumps(recommendations).encode('utf-8'))
            return

        elif path == '/api/resolve-link':
            client_ip = self.get_client_ip()
            if not LINK_RESOLVE_RATE_LIMITER.is_allowed(client_ip):
                self.send_response(429)
                self.end_headers()
                self.wfile.write(b'{"error": "Too Many Requests"}')
                return

            url = query_params.get('url', [''])[0].strip()
            if not url:
                self.send_response(400)
                self.end_headers()
                self.wfile.write(b'{"error": "URL required"}')
                return

            is_spotify_uri = bool(re.match(r'^spotify:(?:track|playlist|album):[a-zA-Z0-9]+$', url))
            if not is_spotify_uri and not is_safe_redirect_url(url):
                self.send_response(400)
                self.end_headers()
                self.wfile.write(b'{"error": "Target URL host is not permitted"}')
                return
            
            limit_val = 100
            if 'limit' in query_params:
                try:
                    limit_val = int(query_params.get('limit')[0])
                    if limit_val <= 0:
                        limit_val = 100
                    if limit_val > 2000:
                        limit_val = 2000
                except (ValueError, TypeError):
                    limit_val = 100

            # Resolve redirects first (e.g. mobile soundcloud, youtu.be, spotify.link, spoti.fi)
            if any(d in url for d in ('on.soundcloud.com', 'youtu.be', 'spotify.link', 'spoti.fi')):
                url = resolve_redirect(url)
                
            self.send_response(200)
            self.send_header('Content-Type', 'application/json')
            self.send_header('Access-Control-Allow-Origin', '*')
            self.end_headers()
            
            # 1. Spotify Track Link
            if SPOTIFY_TRACK_RE.search(url):
                track_id = SPOTIFY_TRACK_RE.search(url).group(1)
                res_track = resolve_spotify_track(track_id)
                if res_track:
                    self.wfile.write(json.dumps({'type': 'track', 'song': res_track}).encode('utf-8'))
                else:
                    self.wfile.write(b'{"error": "Failed to resolve Spotify track"}')
                return
                
            # 2. Spotify Playlist Link
            elif SPOTIFY_PLAYLIST_RE.search(url):
                playlist_id = SPOTIFY_PLAYLIST_RE.search(url).group(1)
                user_id = self.get_user_id()
                res_playlist = resolve_spotify_playlist(playlist_id, limit=limit_val, user_id=user_id)
                if res_playlist:
                    self.wfile.write(json.dumps({
                        'type': 'playlist', 
                        'name': res_playlist['name'], 
                        'songs': res_playlist['tracks'], 
                        'error': res_playlist.get('error'),
                        'dev_mode_restricted': res_playlist.get('dev_mode_restricted', False),
                        'is_private': res_playlist.get('is_private', False),
                        'total_encountered': res_playlist.get('total_encountered', len(res_playlist['tracks'])),
                        'imported_count': res_playlist.get('imported_count', len(res_playlist['tracks'])),
                        'failed_items': res_playlist.get('failed_items', [])
                    }).encode('utf-8'))
                else:
                    self.wfile.write(b'{"error": "Failed to resolve Spotify playlist"}')
                return

            # 2b. Spotify Album Link (import as playlist without Premium)
            elif SPOTIFY_ALBUM_RE.search(url):
                album_id = SPOTIFY_ALBUM_RE.search(url).group(1)
                res_album = scrape_spotify_embed_album(album_id, limit=limit_val)
                if res_album and res_album.get('tracks'):
                    self.wfile.write(json.dumps({
                        'type': 'playlist',
                        'name': res_album['name'],
                        'songs': res_album['tracks'],
                        'total_encountered': res_album.get('total_encountered', len(res_album['tracks'])),
                        'imported_count': res_album.get('imported_count', len(res_album['tracks'])),
                        'failed_items': res_album.get('failed_items', [])
                    }).encode('utf-8'))
                else:
                    self.wfile.write(b'{"error": "Failed to resolve Spotify album"}')
                return
                
            # 3. YouTube Playlist / Mix Link
            elif 'list=' in url or YOUTUBE_PLAYLIST_RE.search(url):
                playlist_match = YOUTUBE_PLAYLIST_RE.search(url)
                playlist_id = playlist_match.group(1) if playlist_match else None
                if not playlist_id:
                    parsed_qs = urllib.parse.parse_qs(urllib.parse.urlparse(url).query)
                    playlist_id = parsed_qs.get('list', [None])[0]
                    
                video_id = None
                v_match = YOUTUBE_VIDEO_RE.search(url)
                if v_match:
                    video_id = v_match.group(1)
                else:
                    parsed_qs = urllib.parse.parse_qs(urllib.parse.urlparse(url).query)
                    video_id = parsed_qs.get('v', [None])[0]

                if playlist_id:
                    res_playlist = resolve_youtube_playlist(playlist_id, video_id=video_id, limit=limit_val)
                    if res_playlist and res_playlist.get('tracks'):
                        self.wfile.write(json.dumps({
                            'type': 'playlist', 
                            'name': res_playlist['name'], 
                            'songs': res_playlist['tracks']
                        }).encode('utf-8'))
                    else:
                        self.wfile.write(b'{"error": "Failed to resolve YouTube playlist/mix"}')
                else:
                    self.wfile.write(b'{"error": "Invalid YouTube playlist ID"}')
                return
                
            # 4. YouTube Video Link
            elif YOUTUBE_VIDEO_RE.search(url):
                video_id = YOUTUBE_VIDEO_RE.search(url).group(1)
                allow_mix = query_params.get('allow_mix', ['0'])[0] in ('1', 'true', 'True')
                if allow_mix:
                    res_mix = resolve_youtube_mix(playlist_id=None, video_id=video_id, limit=limit_val)
                    if res_mix and res_mix.get('tracks'):
                        self.wfile.write(json.dumps({
                            'type': 'playlist', 
                            'name': res_mix['name'], 
                            'songs': res_mix['tracks']
                        }).encode('utf-8'))
                        return

                res_track = resolve_youtube_video(video_id)
                if res_track:
                    self.wfile.write(json.dumps({'type': 'track', 'song': res_track, 'can_mix': True}).encode('utf-8'))
                else:
                    self.wfile.write(b'{"error": "Failed to resolve YouTube video"}')
                return
                
            # 5. SoundCloud Playlist Link
            elif SOUNDCLOUD_PLAYLIST_RE.search(url):
                res_playlist = resolve_soundcloud_playlist(url, limit=limit_val)
                if res_playlist:
                    self.wfile.write(json.dumps({
                        'type': 'playlist', 
                        'name': res_playlist['name'], 
                        'songs': res_playlist['tracks']
                    }).encode('utf-8'))
                else:
                    self.wfile.write(b'{"error": "Failed to resolve SoundCloud playlist"}')
                return
                
            # 6. SoundCloud Track Link
            elif SOUNDCLOUD_TRACK_RE.search(url):
                res_track = resolve_soundcloud_track(url)
                if res_track:
                    self.wfile.write(json.dumps({'type': 'track', 'song': res_track}).encode('utf-8'))
                else:
                    self.wfile.write(b'{"error": "Failed to resolve SoundCloud track"}')
                return
                
            else:
                self.wfile.write(b'{"error": "Unsupported URL format. Please paste a valid YouTube, Spotify, or SoundCloud track/playlist link."}')
                return

        elif path == '/api/search':
            q = query_params.get('q', [''])[0]
            platform_str = query_params.get('platform', ['youtube,spotify,soundcloud'])[0]
            search_type = query_params.get('type', ['track'])[0]
            platforms = platform_str.split(',')

            if not q:
                self.send_response(400)
                self.end_headers()
                self.wfile.write(b'{"error": "Query required"}')
                return

            self.send_response(200)
            self.send_header('Content-Type', 'application/json')
            self.send_header('Access-Control-Allow-Origin', '*')
            self.end_headers()

            if search_type == 'track':
                results = []
                
                # YouTube search
                if 'youtube' in platforms:
                    results.extend(search_youtube(q))
                    
                # Spotify search
                if 'spotify' in platforms:
                    results.extend(search_spotify(q))

                # SoundCloud proxy search
                if 'soundcloud' in platforms:
                    sc_results = search_youtube(q + ' soundcloud', limit=15)
                    for song in sc_results:
                        song['platform'] = 'soundcloud'
                        song['isFallback'] = True
                        song['title'] = re.sub(r'soundcloud|official audio|remix', '', song['title'], flags=re.I).strip()
                    results.extend(sc_results)

                self.wfile.write(json.dumps(results).encode('utf-8'))
                return
                
            elif search_type == 'all':
                tracks = []
                albums = []
                artists = []
                
                # Spotify search (with guaranteed catalog/YouTube Music fallback when API fails or returns 403)
                if 'spotify' in platforms:
                    config = read_config()
                    client_id = config.get('spotifyClientId')
                    client_secret = config.get('spotifyClientSecret')
                    token = get_spotify_user_token(self.get_user_id()) or get_spotify_access_token(client_id, client_secret)
                    spotify_api_ok = False
                    
                    if token:
                        try:
                            url = f"https://api.spotify.com/v1/search?q={urllib.parse.quote(q)}&type=track,album,artist&limit=10"
                            req = urllib.request.Request(url, headers={'Authorization': f'Bearer {token}'})
                            with urllib.request.urlopen(req, timeout=8) as res:
                                data = json.loads(res.read().decode('utf-8'))
                                
                            sp_tracks = []
                            for t in data.get('tracks', {}).get('items', []):
                                artists_str = ", ".join([a['name'] for a in t['artists']])
                                thumbnail = t['album']['images'][0]['url'] if t['album']['images'] else ''
                                sp_tracks.append({
                                    'id': t['id'],
                                    'title': t['name'],
                                    'artist': artists_str,
                                    'duration': format_duration_ms(t['duration_ms']),
                                    'thumbnail': thumbnail,
                                    'url': t['external_urls']['spotify'],
                                    'platform': 'spotify',
                                    'previewUrl': t.get('preview_url'),
                                    'albumId': t.get('album', {}).get('id'),
                                    'albumName': t.get('album', {}).get('name')
                                })
                                
                            sp_albums = []
                            for al in data.get('albums', {}).get('items', []):
                                al_artists = ", ".join([a['name'] for a in al['artists']])
                                al_thumb = al['images'][0]['url'] if al['images'] else ''
                                sp_albums.append({
                                    'id': al['id'],
                                    'title': al['name'],
                                    'artist': al_artists,
                                    'thumbnail': al_thumb,
                                    'url': al['external_urls']['spotify'],
                                    'platform': 'spotify',
                                    'year': al.get('release_date', '')[:4],
                                    'type': 'album'
                                })
                                
                            sp_artists = []
                            for art in data.get('artists', {}).get('items', []):
                                art_thumb = art['images'][0]['url'] if art['images'] else ''
                                sp_artists.append({
                                    'id': art['id'],
                                    'title': art['name'],
                                    'thumbnail': art_thumb,
                                    'url': art['external_urls']['spotify'],
                                    'platform': 'spotify',
                                    'type': 'artist'
                                })

                            if sp_tracks or sp_albums or sp_artists:
                                tracks.extend(sp_tracks)
                                albums.extend(sp_albums)
                                artists.extend(sp_artists)
                                spotify_api_ok = True
                        except Exception as e:
                            print("Spotify type=all search failed, using catalog fallback:", e)

                    if not spotify_api_ok:
                        # Fallback for Spotify when API is unconfigured or restricted (403/Dev Mode/No Premium)
                        try:
                            tracks.extend(search_spotify_catalog_fallback(q, limit=15))
                            
                            yt_albums = ytmusic.search(q, filter="albums", limit=10)
                            for al in yt_albums:
                                al_artists = ", ".join([a['name'] for a in al.get('artists', [])])
                                al_thumb = al.get('thumbnails', [{}])[-1].get('url', '') if al.get('thumbnails') else ''
                                albums.append({
                                    'id': al.get('browseId'),
                                    'title': al.get('title'),
                                    'artist': al_artists,
                                    'thumbnail': al_thumb,
                                    'url': f"https://music.youtube.com/browse/{al.get('browseId')}",
                                    'platform': 'spotify',
                                    'year': al.get('year', ''),
                                    'type': 'album',
                                    'isFallback': True
                                })
                                
                            yt_artists = ytmusic.search(q, filter="artists", limit=10)
                            for art in yt_artists:
                                art_thumb = art.get('thumbnails', [{}])[-1].get('url', '') if art.get('thumbnails') else ''
                                artists.append({
                                    'id': art.get('browseId'),
                                    'title': art.get('artist'),
                                    'thumbnail': art_thumb,
                                    'url': f"https://music.youtube.com/channel/{art.get('browseId')}",
                                    'platform': 'spotify',
                                    'type': 'artist',
                                    'isFallback': True
                                })
                        except Exception as e:
                            print("Spotify fallback type=all search failed:", e)

                # YouTube Music
                if 'youtube' in platforms:
                    try:
                        yt_tracks = search_youtube(q, limit=15)
                        tracks.extend(yt_tracks)
                        
                        yt_albums = ytmusic.search(q, filter="albums", limit=10)
                        for al in yt_albums:
                            al_artists = ", ".join([a['name'] for a in al.get('artists', [])])
                            al_thumb = al.get('thumbnails', [{}])[-1].get('url', '') if al.get('thumbnails') else ''
                            albums.append({
                                'id': al.get('browseId'),
                                'title': al.get('title'),
                                'artist': al_artists,
                                'thumbnail': al_thumb,
                                'url': f"https://music.youtube.com/browse/{al.get('browseId')}",
                                'platform': 'youtube',
                                'year': al.get('year', ''),
                                'type': 'album'
                            })
                            
                        yt_artists = ytmusic.search(q, filter="artists", limit=10)
                        for art in yt_artists:
                            art_thumb = art.get('thumbnails', [{}])[-1].get('url', '') if art.get('thumbnails') else ''
                            artists.append({
                                'id': art.get('browseId'),
                                'title': art.get('artist'),
                                'thumbnail': art_thumb,
                                'url': f"https://music.youtube.com/channel/{art.get('browseId')}",
                                'platform': 'youtube',
                                'type': 'artist'
                            })
                    except Exception as e:
                        print("YouTube Music type=all search failed:", e)

                # SoundCloud
                if 'soundcloud' in platforms:
                    try:
                        sc_results = search_youtube(q + ' soundcloud', limit=15)
                        for song in sc_results:
                            song['platform'] = 'soundcloud'
                            song['isFallback'] = True
                            song['title'] = re.sub(r'soundcloud|official audio|remix', '', song['title'], flags=re.I).strip()
                            tracks.append(song)
                    except Exception as e:
                        print("SoundCloud fallback search failed:", e)
                        
                res_payload = {
                    'tracks': tracks,
                    'albums': albums,
                    'artists': artists
                }
                self.wfile.write(json.dumps(res_payload).encode('utf-8'))
                return

        elif path == '/api/history':
            self.send_response(200)
            self.send_header('Content-Type', 'application/json')
            self.send_header('Access-Control-Allow-Origin', '*')
            self.end_headers()
            history = read_history(self.get_user_id())
            self.wfile.write(json.dumps(history).encode('utf-8'))
            return

        elif path == '/api/most-listened-week':
            self.send_response(200)
            self.send_header('Content-Type', 'application/json')
            self.send_header('Access-Control-Allow-Origin', '*')
            self.end_headers()
            top_tracks = get_most_listened_this_week()
            self.wfile.write(json.dumps(top_tracks).encode('utf-8'))
            return

        elif path == '/api/queue-session':
            self.send_response(200)
            self.send_header('Content-Type', 'application/json')
            self.send_header('Access-Control-Allow-Origin', '*')
            self.end_headers()
            session = read_queue_session(self.get_user_id())
            self.wfile.write(json.dumps(session or {}).encode('utf-8'))
            return

        elif path == '/api/dashboard-recommendations':
            self.send_response(200)
            self.send_header('Content-Type', 'application/json')
            self.send_header('Access-Control-Allow-Origin', '*')
            self.end_headers()
            
            history = read_history()
            tracks = []
            
            # Get Spotify token if credentials exist
            config = read_config()
            client_id = config.get('spotifyClientId')
            client_secret = config.get('spotifyClientSecret')
            token = get_spotify_access_token(client_id, client_secret)
            
            # Extract recently played tracks/artists
            recent_spotify_tracks = [t for t in history if t.get('platform') == 'spotify'][:3]
            recent_yt_tracks = [t for t in history if t.get('platform') == 'youtube'][:3]
            recent_artists = list(set([t.get('artist') for t in history if t.get('artist')]))[:3]
            
            print(f"Recommendations request: recent_spotify={len(recent_spotify_tracks)}, recent_yt={len(recent_yt_tracks)}, token={token is not None}")
            
            if token and recent_spotify_tracks:
                try:
                    seed_tracks = ",".join([t['id'] for t in recent_spotify_tracks])
                    url = f"https://api.spotify.com/v1/recommendations?seed_tracks={seed_tracks}&limit=20"
                    req = urllib.request.Request(url, headers={'Authorization': f'Bearer {token}'})
                    with urllib.request.urlopen(req, timeout=8) as res:
                        rec_data = json.loads(res.read().decode('utf-8'))
                    for t in rec_data.get('tracks', []):
                        artists_str = ", ".join([a['name'] for a in t['artists']])
                        thumbnail = t['album']['images'][0]['url'] if t['album']['images'] else ''
                        tracks.append({
                            'id': t['id'],
                            'title': t['name'],
                            'artist': artists_str,
                            'duration': format_duration_ms(t['duration_ms']),
                            'thumbnail': thumbnail,
                            'url': t['external_urls']['spotify'],
                            'platform': 'spotify',
                            'previewUrl': t.get('preview_url'),
                            'albumId': t['album']['id'],
                            'albumName': t['album']['name']
                        })
                except Exception as e:
                    print("Spotify recommendations failed, falling back:", e)
            
            if not tracks and recent_yt_tracks:
                print("Running YouTube Music recommendations for:", recent_yt_tracks[0]['id'])
                try:
                    recent_vid = recent_yt_tracks[0]['id']
                    recent_title = recent_yt_tracks[0].get('title', '')
                    recent_artist = recent_yt_tracks[0].get('artist', '')
                    watch_list = ytmusic.get_watch_playlist(videoId=recent_vid, radio=True, limit=25)
                    print("Watch playlist returned tracks count:", len(watch_list.get('tracks', [])))
                    for t in watch_list.get('tracks', []):
                        if t.get('videoId') == recent_vid:
                            continue
                        t_title = t.get('title', 'Unknown Track')
                        if is_vibe_polluted(t_title, seed_title=recent_title, seed_artist=recent_artist):
                            continue
                        t_thumb = ''
                        t_thumbs = t.get('thumbnail', [])
                        if isinstance(t_thumbs, list) and t_thumbs:
                            t_thumb = t_thumbs[-1].get('url', '')
                        elif isinstance(t_thumbs, dict):
                            t_thumb = t_thumbs.get('url', '')
                            
                        t_artists = t.get('artists', [])
                        t_artist = ", ".join([a['name'] for a in t_artists]) if isinstance(t_artists, list) else t.get('author', 'Unknown')
                        
                        t_dur = t.get('length', '3:00')
                        
                        t_album = t.get('album', {})
                        t_album_id = t_album.get('id') if isinstance(t_album, dict) else None
                        t_album_name = t_album.get('name') if isinstance(t_album, dict) else None
                        
                        clean_title = re.sub(r'\s*[\(\[][^\]\)]*(official|video|lyric|audio|hd|4k|hq)[^\]\)]*[\)\]]\s*', '', t_title, flags=re.I).strip()
                        clean_title = re.sub(r'\s*-\s*topic\s*$', '', clean_title, flags=re.I).strip()
                        
                        tracks.append({
                            'id': t.get('videoId'),
                            'title': clean_title or t_title,
                            'artist': t_artist,
                            'duration': t_dur,
                            'thumbnail': t_thumb,
                            'url': f"https://music.youtube.com/watch?v={t.get('videoId')}",
                            'platform': 'youtube',
                            'albumId': t_album_id,
                            'albumName': t_album_name
                        })
                        if len(tracks) >= 15:
                            break
                except Exception as e:
                    print("YouTube Music related watch playlist recommendations failed:", e)
                    
            if not tracks:
                try:
                    query_term = recent_artists[0] + " songs" if recent_artists else "popular songs hits"
                    trending = search_youtube(query_term, limit=15)
                    tracks.extend(trending)
                except Exception as e:
                    print("Trending fallback recommendations failed:", e)
                    
            self.wfile.write(json.dumps(tracks).encode('utf-8'))
            return

        elif path == '/api/mixes':
            self.send_response(200)
            self.send_header('Content-Type', 'application/json')
            self.send_header('Access-Control-Allow-Origin', '*')
            self.end_headers()
            
            history = read_history()
            
            artists = [t.get('artist', '') for t in history if t.get('artist')]
            from collections import Counter
            artist_counts = Counter(artists)
            top_artists = [item[0] for item in artist_counts.most_common(5)]
            
            seed_artists_1 = ["Daft Punk", "Disclosure", "Fred again.."]
            seed_artists_2 = ["Kendrick Lamar", "Drake", "Travis Scott"]
            seed_artists_3 = ["Coldplay", "The Neighbourhood", "Arctic Monkeys"]
            
            if top_artists:
                if len(top_artists) > 0: seed_artists_1 = [top_artists[0]]
                if len(top_artists) > 1: seed_artists_2 = [top_artists[1]]
                if len(top_artists) > 2: seed_artists_3 = [top_artists[2]]
                
            mix1_tracks = []
            mix2_tracks = []
            mix3_tracks = []
            discover_tracks = []
            
            try:
                mix1_tracks = search_youtube(f"{seed_artists_1[0]} mix", limit=10)
            except Exception:
                pass
            try:
                mix2_tracks = search_youtube(f"{seed_artists_2[0]} mix", limit=10)
            except Exception:
                pass
            try:
                mix3_tracks = search_youtube(f"{seed_artists_3[0]} mix", limit=10)
            except Exception:
                pass
                
            if not mix1_tracks: mix1_tracks = search_youtube("Electronic mix", limit=10)
            if not mix2_tracks: mix2_tracks = search_youtube("Rap mix", limit=10)
            if not mix3_tracks: mix3_tracks = search_youtube("Indie Pop mix", limit=10)
            
            try:
                discover_query = f"{top_artists[0] if top_artists else 'Daft Punk'} recommendations"
                discover_tracks = search_youtube(discover_query, limit=12)
            except Exception:
                discover_tracks = search_youtube("new discover music weekly", limit=12)
                
            mixes = [
                {
                    'id': 'daily-mix-1',
                    'name': 'Daily Mix 1',
                    'description': f"Featuring {', '.join(seed_artists_1[:2]) if len(seed_artists_1) > 1 else seed_artists_1[0]} and more.",
                    'thumbnail': 'https://images.unsplash.com/photo-1618005182384-a83a8bd57fbe?q=80&w=250&auto=format&fit=crop',
                    'tracks': mix1_tracks
                },
                {
                    'id': 'daily-mix-2',
                     'name': 'Daily Mix 2',
                     'description': f"Featuring {', '.join(seed_artists_2[:2]) if len(seed_artists_2) > 1 else seed_artists_2[0]} and more.",
                     'thumbnail': 'https://images.unsplash.com/photo-1571172703734-4322a669acf9?q=80&w=250&auto=format&fit=crop',
                     'tracks': mix2_tracks
                },
                {
                     'id': 'daily-mix-3',
                     'name': 'Daily Mix 3',
                     'description': f"Featuring {', '.join(seed_artists_3[:2]) if len(seed_artists_3) > 1 else seed_artists_3[0]} and more.",
                     'thumbnail': 'https://images.unsplash.com/photo-1514525253161-7a46d19cd819?q=80&w=250&auto=format&fit=crop',
                     'tracks': mix3_tracks
                },
                {
                     'id': 'discover-weekly',
                     'name': 'Discover Weekly',
                     'description': "Your weekly mixtape of fresh vibes and hidden gems.",
                     'thumbnail': 'https://images.unsplash.com/photo-1508700115892-45ecd05ae2ad?q=80&w=250&auto=format&fit=crop',
                     'tracks': discover_tracks
                }
            ]
            
            self.wfile.write(json.dumps(mixes).encode('utf-8'))
            return

        elif path == '/api/related-videos':
            self.send_response(200)
            self.send_header('Content-Type', 'application/json')
            self.send_header('Access-Control-Allow-Origin', '*')
            self.end_headers()
            
            title = query_params.get('title', [''])[0].strip()
            artist = query_params.get('artist', [''])[0].strip()
            
            videos = []
            if title:
                try:
                    search_query = f"{title} {artist} official music video"
                    yt_videos = ytmusic.search(search_query, filter="videos", limit=5)
                    for v in yt_videos:
                        v_artists = ", ".join([a['name'] for a in v.get('artists', [])]) if v.get('artists') else 'YouTube'
                        v_thumb = v.get('thumbnails', [{}])[-1].get('url', '') if v.get('thumbnails') else ''
                        videos.append({
                            'id': v.get('videoId'),
                            'title': v.get('title'),
                            'artist': v_artists,
                            'thumbnail': v_thumb,
                            'duration': v.get('duration') or '4:00',
                            'views': v.get('views', '1M views')
                        })
                except Exception as e:
                    print("Failed to fetch related videos:", e)
            
            self.wfile.write(json.dumps(videos).encode('utf-8'))
            return

        elif path == '/api/album':
            album_id = query_params.get('id', [''])[0].strip()
            platform = query_params.get('platform', [''])[0].strip()
            
            if not album_id or not platform:
                self.send_response(400)
                self.end_headers()
                self.wfile.write(b'{"error": "id and platform required"}')
                return
                
            self.send_response(200)
            self.send_header('Content-Type', 'application/json')
            self.send_header('Access-Control-Allow-Origin', '*')
            self.end_headers()
            
            # Fetch Spotify album (with embed fallback when API is restricted/no Premium)
            if platform == 'spotify':
                config = read_config()
                client_id = config.get('spotifyClientId')
                client_secret = config.get('spotifyClientSecret')
                token = get_spotify_access_token(client_id, client_secret)
                
                is_spotify_id = len(album_id) == 22 and album_id.isalnum()
                
                if token and is_spotify_id:
                    try:
                        url = f"https://api.spotify.com/v1/albums/{album_id}"
                        req = urllib.request.Request(url, headers={'Authorization': f'Bearer {token}'})
                        with urllib.request.urlopen(req, timeout=8) as res:
                            album_data = json.loads(res.read().decode('utf-8'))
                            
                        artists = ", ".join([a['name'] for a in album_data['artists']])
                        thumbnail = album_data['images'][0]['url'] if album_data['images'] else ''
                        
                        tracks = []
                        for t in album_data.get('tracks', {}).get('items', []):
                            t_artists = ", ".join([a['name'] for a in t['artists']])
                            tracks.append({
                                'id': t['id'],
                                'title': t['name'],
                                'artist': t_artists,
                                'duration': format_duration_ms(t['duration_ms']),
                                'thumbnail': thumbnail,
                                'url': t['external_urls']['spotify'],
                                'platform': 'spotify',
                                'previewUrl': t.get('preview_url'),
                                'album': album_data['name'],
                                'albumId': album_data['id'],
                                'albumName': album_data['name']
                            })
                            
                        res_obj = {
                            'title': album_data['name'],
                            'artist': artists,
                            'thumbnail': thumbnail,
                            'platform': 'spotify',
                            'year': album_data.get('release_date', '')[:4],
                            'tracks': tracks
                        }
                        self.wfile.write(json.dumps(res_obj).encode('utf-8'))
                        return
                    except Exception as e:
                        print("Failed to fetch Spotify album via API, trying embed fallback:", e)

                if is_spotify_id:
                    embed_album = scrape_spotify_embed_album(album_id, limit=100)
                    if embed_album and embed_album.get('tracks'):
                        res_obj = {
                            'title': embed_album['name'],
                            'artist': embed_album.get('artist', ''),
                            'thumbnail': embed_album.get('thumbnail', ''),
                            'platform': 'spotify',
                            'year': '',
                            'tracks': embed_album['tracks']
                        }
                        self.wfile.write(json.dumps(res_obj).encode('utf-8'))
                        return
                    self.wfile.write(b'{"error": "Could not load this Spotify album."}')
                    return
                
            # YouTube Music album retrieval (also fallback for proxied Spotify albums)
            try:
                album_data = ytmusic.get_album(album_id)
                artists = ", ".join([a['name'] for a in album_data.get('artists', [])])
                thumbnail = album_data.get('thumbnails', [{}])[-1].get('url', '') if album_data.get('thumbnails') else ''
                
                tracks = []
                for t in album_data.get('tracks', []):
                    t_artists = ", ".join([a['name'] for a in t.get('artists', [])]) if t.get('artists') else artists
                    duration_sec = t.get('duration_seconds')
                    duration_str = t.get('duration') or (format_duration_ms(duration_sec * 1000) if duration_sec else '3:00')
                    
                    tracks.append({
                        'id': t.get('videoId'),
                        'title': t.get('title', 'Unknown Track'),
                        'artist': t_artists,
                        'duration': duration_str,
                        'thumbnail': thumbnail,
                        'url': f"https://music.youtube.com/watch?v={t.get('videoId')}",
                        'platform': platform if platform == 'spotify' else 'youtube',
                        'isFallback': True if platform == 'spotify' else False,
                        'album': album_data.get('title'),
                        'albumId': album_data.get('albumId') or album_id,
                        'albumName': album_data.get('title')
                    })
                    
                res_obj = {
                    'title': album_data.get('title'),
                    'artist': artists,
                    'thumbnail': thumbnail,
                    'platform': platform,
                    'year': album_data.get('year', ''),
                    'tracks': tracks
                }
                self.wfile.write(json.dumps(res_obj).encode('utf-8'))
            except Exception as e:
                print("Failed to fetch YouTube Music album:", e)
                self.wfile.write(json.dumps({'error': f'Failed to fetch album details: {str(e)}'}).encode('utf-8'))
            return

        elif path == '/api/artist':
            name = query_params.get('name', [''])[0].strip()
            platform = query_params.get('platform', ['spotify'])[0].strip()
            artist_id = query_params.get('id', [''])[0].strip()
            
            if not name and not artist_id:
                self.send_response(400)
                self.end_headers()
                self.wfile.write(b'{"error": "name or id required"}')
                return
                
            self.send_response(200)
            self.send_header('Content-Type', 'application/json')
            self.send_header('Access-Control-Allow-Origin', '*')
            self.end_headers()
            
            # 1. SPOTIFY
            if platform == 'spotify':
                config = read_config()
                client_id = config.get('spotifyClientId')
                client_secret = config.get('spotifyClientSecret')
                token = get_spotify_user_token(self.get_user_id()) or get_spotify_access_token(client_id, client_secret)
                
                is_spotify_id = artist_id and len(artist_id) == 22 and artist_id.isalnum()
                
                if token:
                    try:
                        # Find Spotify Artist ID if not given
                        if not is_spotify_id and name:
                            search_url = f"https://api.spotify.com/v1/search?q=artist:{urllib.parse.quote(name)}&type=artist&limit=1"
                            req = urllib.request.Request(search_url, headers={'Authorization': f'Bearer {token}'})
                            with urllib.request.urlopen(req, timeout=8) as res:
                                search_data = json.loads(res.read().decode('utf-8'))
                            items = search_data.get('artists', {}).get('items', [])
                            if items:
                                artist_id = items[0].get('id')
                                is_spotify_id = True
                                
                        if is_spotify_id:
                            # Get Artist Details
                            detail_url = f"https://api.spotify.com/v1/artists/{artist_id}"
                            req_det = urllib.request.Request(detail_url, headers={'Authorization': f'Bearer {token}'})
                            with urllib.request.urlopen(req_det, timeout=8) as res_det:
                                artist_det = json.loads(res_det.read().decode('utf-8'))
                                
                            name = artist_det.get('name')
                            thumbnail = artist_det.get('images', [{}])[0].get('url', '') if artist_det.get('images') else ''
                            followers = artist_det.get('followers', {}).get('total', 0)
                            genres = ", ".join(artist_det.get('genres', []))
                            
                            # Get Top Tracks
                            tracks_url = f"https://api.spotify.com/v1/artists/{artist_id}/top-tracks?market=US"
                            req_tr = urllib.request.Request(tracks_url, headers={'Authorization': f'Bearer {token}'})
                            with urllib.request.urlopen(req_tr, timeout=8) as res_tr:
                                tracks_data = json.loads(res_tr.read().decode('utf-8'))
                                
                            tracks = []
                            for t in tracks_data.get('tracks', []):
                                t_artists = ", ".join([a['name'] for a in t['artists']])
                                t_thumb = t['album']['images'][0]['url'] if t['album']['images'] else thumbnail
                                tracks.append({
                                    'id': t['id'],
                                    'title': t['name'],
                                    'artist': t_artists,
                                    'duration': format_duration_ms(t['duration_ms']),
                                    'thumbnail': t_thumb,
                                    'url': t['external_urls']['spotify'],
                                    'platform': 'spotify',
                                    'previewUrl': t.get('preview_url'),
                                    'album': t['album']['name'],
                                    'albumId': t.get('album', {}).get('id'),
                                    'albumName': t.get('album', {}).get('name')
                                })
                                
                            # Get Albums (up to 50 albums & singles)
                            albums_url = f"https://api.spotify.com/v1/artists/{artist_id}/albums?limit=50&include_groups=album,single"
                            req_al = urllib.request.Request(albums_url, headers={'Authorization': f'Bearer {token}'})
                            with urllib.request.urlopen(req_al, timeout=8) as res_al:
                                albums_data = json.loads(res_al.read().decode('utf-8'))
                                
                            albums = []
                            for al in albums_data.get('items', []):
                                al_artists = ", ".join([a['name'] for a in al['artists']])
                                al_thumb = al['images'][0]['url'] if al['images'] else ''
                                albums.append({
                                    'id': al['id'],
                                    'title': al['name'],
                                    'artist': al_artists,
                                    'thumbnail': al_thumb,
                                    'url': al['external_urls']['spotify'],
                                    'platform': 'spotify',
                                    'year': al.get('release_date', '')[:4],
                                    'type': 'album'
                                })
                                
                            res_obj = {
                                'id': artist_id,
                                'name': name,
                                'thumbnail': thumbnail,
                                'platform': 'spotify',
                                'followers': f"{followers:,} followers" if followers else "",
                                'description': f"Genres: {genres}" if genres else "Spotify Artist",
                                'tracks': tracks,
                                'albums': albums
                            }
                            self.wfile.write(json.dumps(res_obj).encode('utf-8'))
                            return
                    except Exception as e:
                        print("Spotify artist fetch failed:", e)
                        
                # Fallback: Spotify not configured or failed - try Spotify embed artist scrape + YouTube Music
                embed_artist = None
                if is_spotify_id:
                    embed_artist = scrape_spotify_embed_entity('artist', artist_id, limit=20)
                    if embed_artist and not name:
                        name = embed_artist.get('name') or ''
                try:
                    # Search YTMusic for artist by name
                    search_results = ytmusic.search(name, filter="artists", limit=1) if name else []
                    if search_results:
                        yt_artist_id = search_results[0].get('browseId')
                        artist_data = ytmusic.get_artist(yt_artist_id)
                        
                        tracks = []
                        songs_list = artist_data.get('songs', {}).get('results', [])
                        for t in songs_list:
                            t_artists = ", ".join([a['name'] for a in t.get('artists', [])]) if t.get('artists') else name
                            album = t.get('album', {})
                            album_id = album.get('id') if isinstance(album, dict) else None
                            album_name = album.get('name') if isinstance(album, dict) else None
                            tracks.append({
                                'id': t.get('videoId'),
                                'title': t.get('title'),
                                'artist': t_artists,
                                'duration': t.get('duration') or '3:00',
                                'thumbnail': t.get('thumbnails', [{}])[-1].get('url', '') if t.get('thumbnails') else '',
                                'url': f"https://music.youtube.com/watch?v={t.get('videoId')}",
                                'platform': 'spotify',
                                'isFallback': True,
                                'albumId': album_id,
                                'albumName': album_name
                            })
                            
                        albums = []
                        albums_list = artist_data.get('albums', {}).get('results', [])
                        for al in albums_list:
                            albums.append({
                                'id': al.get('browseId'),
                                'title': al.get('title'),
                                'artist': name,
                                'thumbnail': al.get('thumbnails', [{}])[-1].get('url', '') if al.get('thumbnails') else '',
                                'url': f"https://music.youtube.com/browse/{al.get('browseId')}",
                                'platform': 'spotify',
                                'year': al.get('year', ''),
                                'type': 'album',
                                'isFallback': True
                            })
                            
                        res_obj = {
                            'id': yt_artist_id,
                            'name': artist_data.get('name', name),
                            'thumbnail': artist_data.get('thumbnails', [{}])[-1].get('url', '') if artist_data.get('thumbnails') else (embed_artist.get('thumbnail', '') if embed_artist else ''),
                            'platform': 'spotify',
                            'followers': artist_data.get('subscribers', 'Fallback Profile'),
                            'description': artist_data.get('description', 'Spotify proxy profile via YouTube Music'),
                            'tracks': tracks if tracks else (embed_artist.get('tracks', []) if embed_artist else []),
                            'albums': albums
                        }
                        self.wfile.write(json.dumps(res_obj).encode('utf-8'))
                        return
                except Exception as fallback_err:
                    print("Artist spotify fallback error:", fallback_err)

                if embed_artist and embed_artist.get('tracks'):
                    self.wfile.write(json.dumps({
                        'id': artist_id,
                        'name': embed_artist.get('name', name),
                        'thumbnail': embed_artist.get('thumbnail', ''),
                        'platform': 'spotify',
                        'followers': '',
                        'description': 'Spotify Artist (Embed Profile)',
                        'tracks': embed_artist.get('tracks', []),
                        'albums': []
                    }).encode('utf-8'))
                    return
                
                # Ultimate fallback
                self.wfile.write(json.dumps({
                    'name': name,
                    'thumbnail': '',
                    'platform': 'spotify',
                    'description': 'Could not retrieve Spotify profile.',
                    'tracks': [],
                    'albums': []
                }).encode('utf-8'))
                return

            # 2. YOUTUBE MUSIC
            elif platform == 'youtube':
                try:
                    is_yt_id = artist_id and (artist_id.startswith('UC') or artist_id.startswith('FE') or artist_id.startswith('MP'))
                    if not is_yt_id and name:
                        # Search for artist first
                        search_results = ytmusic.search(name, filter="artists", limit=1)
                        if search_results:
                            artist_id = search_results[0].get('browseId')
                            
                    if artist_id:
                        artist_data = ytmusic.get_artist(artist_id)
                        
                        tracks = []
                        songs_list = artist_data.get('songs', {}).get('results', [])
                        for t in songs_list:
                            t_artists = ", ".join([a['name'] for a in t.get('artists', [])]) if t.get('artists') else artist_data.get('name')
                            album = t.get('album', {})
                            album_id = album.get('id') if isinstance(album, dict) else None
                            album_name = album.get('name') if isinstance(album, dict) else None
                            tracks.append({
                                'id': t.get('videoId'),
                                'title': t.get('title'),
                                'artist': t_artists,
                                'duration': t.get('duration') or '3:00',
                                'thumbnail': t.get('thumbnails', [{}])[-1].get('url', '') if t.get('thumbnails') else '',
                                'url': f"https://music.youtube.com/watch?v={t.get('videoId')}",
                                'platform': 'youtube',
                                'albumId': album_id,
                                'albumName': album_name
                            })
                            
                        albums = []
                        albums_list = artist_data.get('albums', {}).get('results', [])
                        for al in albums_list:
                            albums.append({
                                'id': al.get('browseId'),
                                'title': al.get('title'),
                                'artist': artist_data.get('name'),
                                'thumbnail': al.get('thumbnails', [{}])[-1].get('url', '') if al.get('thumbnails') else '',
                                'url': f"https://music.youtube.com/browse/{al.get('browseId')}",
                                'platform': 'youtube',
                                'year': al.get('year', ''),
                                'type': 'album'
                            })
                            
                        singles_list = artist_data.get('singles', {}).get('results', [])
                        for sg in singles_list:
                            albums.append({
                                'id': sg.get('browseId'),
                                'title': sg.get('title'),
                                'artist': artist_data.get('name'),
                                'thumbnail': sg.get('thumbnails', [{}])[-1].get('url', '') if sg.get('thumbnails') else '',
                                'url': f"https://music.youtube.com/browse/{sg.get('browseId')}",
                                'platform': 'youtube',
                                'year': sg.get('year', ''),
                                'type': 'single'
                            })
                            
                        res_obj = {
                            'id': artist_id,
                            'name': artist_data.get('name'),
                            'thumbnail': artist_data.get('thumbnails', [{}])[-1].get('url', '') if artist_data.get('thumbnails') else '',
                            'platform': 'youtube',
                            'followers': artist_data.get('subscribers', ''),
                            'description': artist_data.get('description', 'YouTube Music Artist'),
                            'tracks': tracks,
                            'albums': albums
                        }
                        self.wfile.write(json.dumps(res_obj).encode('utf-8'))
                        return
                except Exception as e:
                    print("YouTube Music artist fetch error:", e)
                    
                # Fail
                self.wfile.write(json.dumps({
                    'name': name,
                    'thumbnail': '',
                    'platform': 'youtube',
                    'description': 'Could not retrieve YouTube Music profile.',
                    'tracks': [],
                    'albums': []
                }).encode('utf-8'))
                return

            # 3. SOUNDCLOUD
            elif platform == 'soundcloud':
                try:
                    sc_results = search_youtube(name + ' soundcloud', limit=15)
                    tracks = []
                    for song in sc_results:
                        song['platform'] = 'soundcloud'
                        song['isFallback'] = True
                        song['title'] = re.sub(r'soundcloud|official audio|remix', '', song['title'], flags=re.I).strip()
                        tracks.append(song)
                        
                    thumb = tracks[0].get('thumbnail', '') if tracks else ''
                    res_obj = {
                        'name': name,
                        'thumbnail': thumb,
                        'platform': 'soundcloud',
                        'followers': 'SoundCloud Artist',
                        'description': 'SoundCloud proxy tracks via YouTube search',
                        'tracks': tracks,
                        'albums': []
                    }
                    self.wfile.write(json.dumps(res_obj).encode('utf-8'))
                except Exception as e:
                    print("SoundCloud artist fetch error:", e)
                    self.wfile.write(json.dumps({
                        'name': name,
                        'thumbnail': '',
                        'platform': 'soundcloud',
                        'description': 'Could not retrieve SoundCloud profile.',
                        'tracks': [],
                        'albums': []
                    }).encode('utf-8'))
                return

        elif path == '/api/stream/proxy':
            video_id = query_params.get('id', [''])[0].strip()
            if not video_id or not VALID_TRACK_ID_RE.match(video_id):
                self.send_error(400, "Invalid or missing video ID format")
                return

            client_ip = self.get_client_ip()
            if not STREAM_PROXY_RATE_LIMITER.is_allowed(client_ip):
                self.send_error(429, "Too Many Requests")
                return

            # Check manual override cache
            overrides = load_track_match_overrides()
            if video_id in overrides:
                cand_id = overrides[video_id]
                if VALID_TRACK_ID_RE.match(cand_id):
                    video_id = cand_id
            elif len(video_id) != 11 or video_id.startswith('itunes_'):
                title = query_params.get('title', [''])[0].strip()
                artist = query_params.get('artist', [''])[0].strip()
                dur_str = query_params.get('duration', [''])[0].strip()
                dur_sec = parse_duration_seconds(dur_str)
                if title:
                    matched, conf = match_track_to_youtube(title, artist, target_duration_sec=dur_sec)
                    if matched and matched.get('id') and VALID_TRACK_ID_RE.match(matched['id']):
                        video_id = matched['id']

            force_refresh_flag = query_params.get('refresh', ['0'])[0] in ('1', 'true', 'True')
            audio_url, upstream_headers = get_youtube_audio_url(video_id, force_refresh=force_refresh_flag, return_headers=True)
            if not audio_url:
                # Fallback: if initial video_id fails and title/artist are given, try alternative YouTube match
                title = query_params.get('title', [''])[0].strip()
                artist = query_params.get('artist', [''])[0].strip()
                if title:
                    matched, conf = match_track_to_youtube(title, artist)
                    if matched and matched.get('id') and matched['id'] != video_id and VALID_TRACK_ID_RE.match(matched['id']):
                        video_id = matched['id']
                        audio_url, upstream_headers = get_youtube_audio_url(video_id, force_refresh=force_refresh_flag, return_headers=True)

            if not audio_url:
                self.send_error(404, "Audio stream not found")
                return

            req_headers = {
                "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
            }
            if upstream_headers:
                req_headers.update(upstream_headers)
            range_header = self.headers.get('Range')
            has_range_request = False
            initial_start = 0
            initial_end = ''
            if range_header:
                req_headers["Range"] = range_header
                rm = re.match(r'bytes\s*=\s*(\d+)-(\d*)', range_header.strip(), re.IGNORECASE)
                if rm:
                    has_range_request = True
                    initial_start = int(rm.group(1))
                    initial_end = rm.group(2) or ''

            # Stream with seamless mid-stream byte-range continuation & safe header tracking
            # (never send HTTP headers or error responses after body bytes have started)
            headers_sent = False
            bytes_sent = 0
            expected_total = None
            max_stream_bytes = 200 * 1024 * 1024  # 200 MB maximum audio stream size cap
            chunk_size = 65536
            url_refreshed = False

            for attempt in range(4):
                if not audio_url or not is_safe_stream_url(audio_url):
                    if not headers_sent:
                        self.send_error(403, "Audio stream destination disallowed")
                    return

                attempt_headers = dict(req_headers)
                if headers_sent:
                    cont_start = initial_start + bytes_sent
                    attempt_headers["Range"] = f"bytes={cont_start}-{initial_end}"

                try:
                    upstream_req = urllib.request.Request(audio_url, headers=attempt_headers)
                    with urllib.request.urlopen(upstream_req, timeout=25) as upstream_resp:
                        status_code = upstream_resp.status
                        if not headers_sent:
                            cl_hdr = upstream_resp.headers.get('Content-Length')
                            total_len = int(cl_hdr) if (cl_hdr and cl_hdr.isdigit()) else None

                            # If client asked for a specific byte range (start > 0 or explicit end)
                            # and upstream ignored Range and returned 200 OK, slice & synthesize 206
                            if has_range_request and status_code == 200 and (initial_start > 0 or initial_end != ''):
                                if total_len is not None and initial_start >= total_len:
                                    self.send_response(416)
                                    self.send_header('Content-Range', f'bytes */{total_len}')
                                    self.send_header('Accept-Ranges', 'bytes')
                                    self.send_header('Access-Control-Allow-Origin', '*')
                                    self.end_headers()
                                    return

                                end_byte = None
                                if initial_end != '':
                                    end_byte = int(initial_end)
                                    if total_len is not None:
                                        end_byte = min(end_byte, total_len - 1)
                                elif total_len is not None:
                                    end_byte = total_len - 1

                                if end_byte is not None and end_byte < initial_start:
                                    self.send_response(416)
                                    if total_len is not None:
                                        self.send_header('Content-Range', f'bytes */{total_len}')
                                    self.send_header('Accept-Ranges', 'bytes')
                                    self.send_header('Access-Control-Allow-Origin', '*')
                                    self.end_headers()
                                    return

                                to_skip = initial_start
                                skipped_eof = False
                                skip_dropped = False
                                while to_skip > 0:
                                    try:
                                        skipped = upstream_resp.read(min(chunk_size, to_skip))
                                    except (ConnectionResetError, ConnectionAbortedError, BrokenPipeError, TimeoutError, OSError):
                                        skipped = b''
                                        skip_dropped = True
                                    if not skipped:
                                        skipped_eof = True
                                        break
                                    to_skip -= len(skipped)
                                if skipped_eof and to_skip > 0:
                                    if skip_dropped or (total_len is not None and initial_start < total_len):
                                        if attempt < 3:
                                            print(f"[Stream Proxy] Upstream dropped during initial seek skip ({initial_start - to_skip}/{initial_start}) for {video_id}, retrying...")
                                            continue
                                        break
                                    self.send_response(416)
                                    if total_len is not None:
                                        self.send_header('Content-Range', f'bytes */{total_len}')
                                    self.send_header('Accept-Ranges', 'bytes')
                                    self.send_header('Access-Control-Allow-Origin', '*')
                                    self.end_headers()
                                    return

                                self.send_response(206)
                                ct = upstream_resp.headers.get('Content-Type')
                                if ct:
                                    self.send_header('Content-Type', ct)
                                if end_byte is not None:
                                    part_len = end_byte - initial_start + 1
                                    total_str = str(total_len) if total_len is not None else '*'
                                    self.send_header('Content-Range', f'bytes {initial_start}-{end_byte}/{total_str}')
                                    self.send_header('Content-Length', str(part_len))
                                    expected_total = part_len
                                else:
                                    self.send_header('Content-Range', f'bytes {initial_start}-/*')
                                self.send_header('Accept-Ranges', 'bytes')
                                self.send_header('Access-Control-Allow-Origin', '*')
                                self.send_header('Access-Control-Allow-Headers', 'Range, Content-Type')
                                self.send_header('Access-Control-Expose-Headers', 'Content-Length, Content-Range, Accept-Ranges')
                                self.end_headers()
                                headers_sent = True
                            else:
                                self.send_response(status_code)
                                for header_name in ['Content-Type', 'Content-Range', 'Content-Length', 'Accept-Ranges']:
                                    val = upstream_resp.headers.get(header_name)
                                    if val:
                                        self.send_header(header_name, val)
                                if not upstream_resp.headers.get('Accept-Ranges'):
                                    self.send_header('Accept-Ranges', 'bytes')
                                self.send_header('Access-Control-Allow-Origin', '*')
                                self.send_header('Access-Control-Allow-Headers', 'Range, Content-Type')
                                self.send_header('Access-Control-Expose-Headers', 'Content-Length, Content-Range, Accept-Ranges')
                                self.end_headers()
                                headers_sent = True

                                if total_len is not None:
                                    expected_total = total_len
                                elif has_range_request and initial_end != '':
                                    expected_total = max(0, int(initial_end) - initial_start + 1)
                        else:
                            # Continuation request after partial delivery: if upstream ignored Range and returned 200,
                            # skip already-sent bytes so audio never repeats/corrupts
                            if status_code == 200:
                                to_skip = initial_start + bytes_sent
                                skip_dropped = False
                                while to_skip > 0:
                                    try:
                                        skipped = upstream_resp.read(min(chunk_size, to_skip))
                                    except (ConnectionResetError, ConnectionAbortedError, BrokenPipeError, TimeoutError, OSError):
                                        skipped = b''
                                        skip_dropped = True
                                    if not skipped:
                                        break
                                    to_skip -= len(skipped)
                                if to_skip > 0:
                                    if attempt < 3 and (skip_dropped or expected_total is None or bytes_sent < expected_total):
                                        print(f"[Stream Proxy] Upstream dropped during continuation skip for {video_id}, retrying...")
                                        continue
                                    return

                        upstream_dropped = False
                        while True:
                            read_len = chunk_size
                            if expected_total is not None:
                                remaining = expected_total - bytes_sent
                                if remaining <= 0:
                                    return
                                read_len = min(chunk_size, remaining)
                            try:
                                chunk = upstream_resp.read(read_len)
                            except (ConnectionResetError, ConnectionAbortedError, BrokenPipeError, TimeoutError, OSError):
                                upstream_dropped = True
                                break
                            if not chunk:
                                break
                            if bytes_sent + len(chunk) > max_stream_bytes:
                                print(f"[Stream Proxy] Stream size cap reached ({bytes_sent} bytes), terminating.")
                                return
                            try:
                                self.wfile.write(chunk)
                                bytes_sent += len(chunk)
                            except (ConnectionResetError, ConnectionAbortedError, BrokenPipeError):
                                # Client closed connection or sought elsewhere
                                return

                    # If upstream closed early or reset mid-stream, seamlessly resume remaining bytes via Range
                    if attempt < 3 and (upstream_dropped or (expected_total is not None and bytes_sent < expected_total)):
                        print(f"[Stream Proxy] Upstream ended early ({bytes_sent}/{expected_total or '?'} bytes) for {video_id}, resuming range...")
                        continue
                    return

                except urllib.error.HTTPError as he:
                    if he.code == 416 and not headers_sent:
                        self.send_response(416)
                        cr = he.headers.get('Content-Range') if he.headers else None
                        if cr:
                            self.send_header('Content-Range', cr)
                        self.send_header('Accept-Ranges', 'bytes')
                        self.send_header('Access-Control-Allow-Origin', '*')
                        self.end_headers()
                        return
                    if he.code in (403, 404, 410) and not url_refreshed:
                        print(f"[Stream Proxy] Upstream returned {he.code} for {video_id}, re-resolving fresh stream URL...")
                        url_refreshed = True
                        YOUTUBE_AUDIO_CACHE.pop(video_id, None)
                        audio_url, upstream_headers = get_youtube_audio_url(video_id, force_refresh=True, return_headers=True)
                        if upstream_headers:
                            req_headers.update(upstream_headers)
                        if audio_url:
                            continue
                    print(f"[Stream Proxy HTTPError] {he.code}: {he}")
                    break
                except (ConnectionResetError, ConnectionAbortedError, BrokenPipeError):
                    return
                except Exception as e:
                    print(f"[Stream Proxy Error] {e}")
                    if attempt < 3:
                        if not url_refreshed and not headers_sent:
                            url_refreshed = True
                            YOUTUBE_AUDIO_CACHE.pop(video_id, None)
                            audio_url, upstream_headers = get_youtube_audio_url(video_id, force_refresh=True, return_headers=True)
                            if upstream_headers:
                                req_headers.update(upstream_headers)
                        elif headers_sent:
                            # Mid-stream timeout or socket drop: continue via byte-range
                            continue
                        if audio_url:
                            continue
                    break

            if not headers_sent and not self.wfile.closed:
                try:
                    self.send_error(502, "Proxy stream error")
                except Exception:
                    pass
            return

        elif path == '/api/stream-url' or path == '/api/stream':
            client_ip = self.get_client_ip()
            if not STREAM_PROXY_RATE_LIMITER.is_allowed(client_ip):
                self.send_response(429)
                self.end_headers()
                self.wfile.write(b'{"error": "Too Many Requests"}')
                return

            video_id = query_params.get('id', [''])[0].strip()
            if not video_id or not VALID_TRACK_ID_RE.match(video_id):
                self.send_response(400)
                self.end_headers()
                self.wfile.write(b'{"error": "Invalid or missing video ID format"}')
                return

            audio_url = get_youtube_audio_url(video_id)
            if not audio_url or not is_safe_stream_url(audio_url):
                with PLAYBACK_DIAGNOSTICS_LOCK:
                    matching = [d for d in PLAYBACK_DIAGNOSTICS if d.get('video_id') == video_id]
                    diag = matching[-1] if matching else None
                cat = diag.get('category', 'not_found') if diag else 'not_found'
                actionable = diag.get('message', 'Audio stream not found or extraction failed') if diag else 'Audio stream not found or extraction failed'
                self.send_response(404)
                self.send_header('Content-Type', 'application/json')
                self.send_header('Access-Control-Allow-Origin', '*')
                self.end_headers()
                self.wfile.write(json.dumps({
                    'error': 'Audio stream not found or invalid',
                    'category': cat,
                    'actionable_message': actionable,
                    'video_id': video_id
                }).encode('utf-8'))
                return

            if path == '/api/stream':
                # Redirect to direct audio stream URL
                self.send_response(302)
                self.send_header('Location', audio_url)
                self.send_header('Access-Control-Allow-Origin', '*')
                self.end_headers()
                return
            else:
                self.send_response(200)
                self.send_header('Content-Type', 'application/json')
                self.send_header('Access-Control-Allow-Origin', '*')
                self.end_headers()
                self.wfile.write(json.dumps({'url': audio_url}).encode('utf-8'))
                return

        elif path == '/api/diagnostics/playback':
            self.send_response(200)
            self.send_header('Content-Type', 'application/json')
            self.send_header('Access-Control-Allow-Origin', '*')
            self.end_headers()
            with PLAYBACK_DIAGNOSTICS_LOCK:
                diags = list(PLAYBACK_DIAGNOSTICS)
            self.wfile.write(json.dumps({'diagnostics': diags}).encode('utf-8'))
            return

        # Serve static file using standard class
        super().do_GET()

    def do_POST(self):
        if not self.is_safe_host_header():
            self.send_error(400, "Invalid Host header (DNS rebinding protection)")
            return

        url_parsed = urllib.parse.urlparse(self.path)
        path = url_parsed.path

        if is_auth_required() and not self.check_access_token():
            self.send_response(401)
            self.send_header('Content-Type', 'application/json')
            self.send_header('WWW-Authenticate', 'Bearer realm="AetherPlayer"')
            self.end_headers()
            self.wfile.write(b'{"error": "Unauthorized: Access token required"}')
            return

        if not self.is_csrf_safe():
            self.send_response(403)
            self.send_header('Content-Type', 'application/json')
            self.end_headers()
            self.wfile.write(b'{"error": "Forbidden: CSRF protection check failed"}')
            return

        content_length_str = self.headers.get('Content-Length', '0')
        try:
            content_length = int(content_length_str)
            if content_length < 0:
                self.send_error(400, "Negative Content-Length")
                return
            if content_length > 50 * 1024 * 1024:
                self.send_error(413, "Payload Too Large")
                return
        except ValueError:
            self.send_error(400, "Invalid Content-Length header")
            return

        post_data = self.rfile.read(content_length).decode('utf-8', errors='ignore')

        self.send_response(200)
        self.send_header('Content-Type', 'application/json')
        self.send_header('Access-Control-Allow-Origin', '*')
        self.end_headers()

        if path == '/api/track-match/override':
            try:
                data = json.loads(post_data)
                target_id = data.get('target_id')
                matched_yt_id = data.get('matched_yt_id')
                if target_id and matched_yt_id:
                    save_track_match_override(target_id, matched_yt_id)
                    self.wfile.write(b'{"success": true}')
                else:
                    self.wfile.write(b'{"success": false, "error": "Missing target_id or matched_yt_id"}')
            except Exception as e:
                self.wfile.write(json.dumps({"success": False, "error": str(e)}).encode('utf-8'))
            return

        if path == '/api/history':
            try:
                data = json.loads(post_data)
                user_id = self.get_user_id()
                
                # Append to rolling weekly play history with timestamp for momentum decay ranking
                append_weekly_play(data)

                history = read_history(user_id)
                
                # Remove prior entries of the same item ID to bubble it to the top of recents
                item_id = data.get('id')
                if item_id:
                    history = [h for h in history if h.get('id') != item_id]
                
                data['timestamp'] = int(time.time())
                history.insert(0, data)
                
                # Cap history log length
                history = history[:200]
                
                write_history(history, user_id)
                self.wfile.write(b'{"success": true}')
            except Exception as e:
                print("Failed to save history:", e)
                self.wfile.write(f'{{"success": false, "error": "{str(e)}"}}'.encode('utf-8'))
            return

        elif path == '/api/queue-session':
            try:
                data = json.loads(post_data)
                user_id = self.get_user_id()
                write_queue_session(data, user_id)
                self.wfile.write(b'{"success": true}')
            except Exception as e:
                self.wfile.write(f'{{"success": false, "error": "{str(e)}"}}'.encode('utf-8'))
            return

        elif path == '/api/settings':
            try:
                data = json.loads(post_data)
                user_id = self.get_user_id()
                config = read_config(user_id)
                if 'spotifyClientId' in data:
                    config['spotifyClientId'] = str(data['spotifyClientId']).strip()
                if 'spotifyClientSecret' in data:
                    val = str(data['spotifyClientSecret']).strip()
                    if val and not val.startswith('•'):
                        config['spotifyClientSecret'] = val
                    elif val == '':
                        config.pop('spotifyClientSecret', None)
                if 'lastfmApiKey' in data:
                    val = str(data['lastfmApiKey']).strip()
                    if val and not val.startswith('•'):
                        config['lastfmApiKey'] = val
                    elif val == '':
                        config.pop('lastfmApiKey', None)
                if 'listenbrainzUsername' in data:
                    config['listenbrainzUsername'] = str(data['listenbrainzUsername']).strip()
                if 'username' in data: config['username'] = data['username']
                if 'avatar' in data: config['avatar'] = data['avatar']
                if 'currentTheme' in data: config['currentTheme'] = data['currentTheme']
                if 'customThemes' in data: config['customThemes'] = data['customThemes']
                if 'removedTrackPenalties' in data and isinstance(data['removedTrackPenalties'], dict):
                    sanitized_penalties = {}
                    for k, v in list(data['removedTrackPenalties'].items())[:500]:
                        if not isinstance(k, str) or len(k) > 200 or not isinstance(v, dict):
                            continue
                        cnt = max(0, min(100, int(v.get('count', 0) or 0)))
                        if cnt <= 0:
                            continue
                        ids_list = [str(i)[:64] for i in (v.get('ids') or []) if isinstance(i, str)][:10]
                        sanitized_penalties[k] = {
                            'count': cnt,
                            'ids': ids_list,
                            'title': str(v.get('title', ''))[:200],
                            'artist': str(v.get('artist', ''))[:200],
                            'updatedAt': int(v.get('updatedAt', 0) or 0)
                        }
                    config['removedTrackPenalties'] = sanitized_penalties
                write_config(config, user_id)
                self.wfile.write(b'{"success": true, "message": "Settings saved"}')
            except Exception as e:
                self.wfile.write(f'{{"success": false, "error": "{str(e)}"}}'.encode('utf-8'))
            return

        elif path == '/api/playlist/retry-items':
            try:
                data = json.loads(post_data)
                items = data.get('items', [])
                recovered = []
                seen_recovered_ids = set()
                for it in items:
                    title = it.get('title', '').strip()
                    artist = it.get('artist', '').strip()
                    item_id = it.get('id', '')
                    matched = None
                    if title:
                        matched, conf = match_track_to_youtube(title, artist)
                    elif item_id and len(item_id) == 11 and VALID_TRACK_ID_RE.match(item_id):
                        matched = resolve_youtube_video(item_id)
                    if matched and matched.get('id') and matched['id'] not in seen_recovered_ids:
                        seen_recovered_ids.add(matched['id'])
                        recovered.append(matched)
                self.wfile.write(json.dumps({'success': True, 'recovered_tracks': recovered}).encode('utf-8'))
            except Exception as e:
                self.wfile.write(json.dumps({'success': False, 'error': str(e)}).encode('utf-8'))
            return

        elif path == '/api/spotify/pkce/verifier':
            try:
                data = json.loads(post_data)
                state_key = data.get('state', '').strip()
                verifier_val = data.get('verifier', '').strip()
                if state_key and verifier_val:
                    now = time.time()
                    with PENDING_PKCE_LOCK:
                        # Clean up stale entries (>600s)
                        expired = [k for k, (_, ts) in PENDING_PKCE_VERIFIERS.items() if now - ts > 600]
                        for k in expired:
                            PENDING_PKCE_VERIFIERS.pop(k, None)
                        PENDING_PKCE_VERIFIERS[state_key] = (verifier_val, now)
                    self.wfile.write(b'{"success": true}')
                else:
                    self.wfile.write(b'{"success": false, "error": "Invalid state or verifier"}')
            except Exception as e:
                self.wfile.write(json.dumps({'success': False, 'error': str(e)}).encode('utf-8'))
            return

        elif path == '/api/spotify/pkce/token':
            try:
                data = json.loads(post_data)
                code = data.get('code')
                verifier = data.get('code_verifier')
                redirect_uri = data.get('redirect_uri') or get_spotify_redirect_uri()
                user_id = self.get_user_id()
                config = read_config(user_id)
                client_id = data.get('client_id') or config.get('spotifyClientId') or DEFAULT_SPOTIFY_CLIENT_ID
                
                if not code or not verifier or not client_id:
                    self.wfile.write(b'{"success": false, "error": "Missing code, code_verifier, or client_id"}')
                    return
                
                token_payload = urllib.parse.urlencode({
                    'grant_type': 'authorization_code',
                    'code': code,
                    'redirect_uri': redirect_uri,
                    'client_id': client_id,
                    'code_verifier': verifier
                }).encode('utf-8')
                
                token_req = urllib.request.Request(
                    'https://accounts.spotify.com/api/token',
                    data=token_payload,
                    headers={'Content-Type': 'application/x-www-form-urlencoded'}
                )
                with urllib.request.urlopen(token_req, timeout=10) as token_res:
                    token_data = json.loads(token_res.read().decode('utf-8'))
                    
                user_token = token_data.get('access_token')
                refresh_token = token_data.get('refresh_token')
                expires_in = token_data.get('expires_in', 3600)
                
                if user_token:
                    config['spotifyUserAccessToken'] = user_token
                    config['spotifyTokenExpiresAt'] = int(time.time()) + expires_in
                    if refresh_token:
                        config['spotifyUserRefreshToken'] = refresh_token
                    write_config(config, user_id)
                    self.wfile.write(json.dumps({"success": True, "expires_in": expires_in}).encode('utf-8'))
                else:
                    self.wfile.write(json.dumps({"success": False, "error": token_data.get("error_description", "Token exchange failed")}).encode('utf-8'))
            except Exception as e:
                self.wfile.write(json.dumps({"success": False, "error": str(e)}).encode('utf-8'))
            return

        elif path == '/api/youtube/cookies':
            try:
                data = json.loads(post_data)
                content = data.get('content', '')
                if not content or not content.strip():
                    self.wfile.write(b'{"success": false, "error": "Cookie content cannot be empty"}')
                    return
                with open(COOKIES_FILE, 'w', encoding='utf-8') as f:
                    f.write(content.strip() + '\n')
                self.wfile.write(b'{"success": true, "message": "Cookies saved successfully"}')
            except Exception as e:
                self.wfile.write(json.dumps({'success': False, 'error': str(e)}).encode('utf-8'))
            return

        elif path == '/api/youtube/cookies/delete':
            try:
                cfile = get_cookies_filepath()
                if os.path.exists(cfile):
                    os.remove(cfile)
                if os.path.exists(COOKIES_FILE):
                    os.remove(COOKIES_FILE)
                self.wfile.write(b'{"success": true, "message": "Cookies removed"}')
            except Exception as e:
                self.wfile.write(json.dumps({'success': False, 'error': str(e)}).encode('utf-8'))
            return

        elif path == '/api/backup':
            try:
                data = json.loads(post_data)
                user_id = self.get_user_id()
                bfile = get_backup_file(user_id)
                with open(bfile, 'w', encoding='utf-8') as f:
                    json.dump(data, f, indent=2, ensure_ascii=False)
                self.wfile.write(b'{"success": true, "message": "Backup stored"}')
            except Exception as e:
                self.wfile.write(f'{{"success": false, "error": "{str(e)}"}}'.encode('utf-8'))
            return

        elif path == '/api/export-playlists':
            try:
                import datetime
                date_str = datetime.date.today().isoformat()
                filename = f"playlists_backup_{date_str}.json"
                
                playlists_data = None
                if post_data and post_data.strip():
                    try:
                        playlists_data = json.loads(post_data)
                    except Exception:
                        pass
                user_id = self.get_user_id()
                bfile = get_backup_file(user_id)
                if playlists_data is None and os.path.exists(bfile):
                    try:
                        with open(bfile, 'r', encoding='utf-8') as bf:
                            playlists_data = json.load(bf)
                    except Exception:
                        pass
                if playlists_data is None:
                    playlists_data = []

                saved_to_disk = False
                saved_path = ""
                # In standalone desktop mode, save directly to user's standard Downloads folder
                try:
                    downloads_folder = os.path.join(os.path.expanduser('~'), 'Downloads')
                    if os.path.exists(downloads_folder) and os.path.isdir(downloads_folder):
                        target_path = os.path.join(downloads_folder, filename)
                        with open(target_path, 'w', encoding='utf-8') as out_f:
                            json.dump(playlists_data, out_f, indent=2, ensure_ascii=False)
                        saved_to_disk = True
                        saved_path = target_path
                except Exception as ex:
                    print("Could not write to user Downloads folder:", ex)

                res_obj = {
                    'success': True,
                    'filename': filename,
                    'savedToDownloads': saved_to_disk,
                    'savedPath': saved_path
                }
                self.wfile.write(json.dumps(res_obj, ensure_ascii=False).encode('utf-8'))
            except Exception as e:
                self.wfile.write(json.dumps({'success': False, 'error': str(e)}).encode('utf-8'))

        elif path == '/api/upload-bg' or path == '/api/upload-avatar':
            try:
                data = json.loads(post_data)
                img_data_url = data.get('image', '')
                orig_filename = data.get('filename', 'upload.jpg')
                
                # Split off data:image/png;base64, header
                header, base64_data = img_data_url.split(',', 1)
                img_bytes = base64.b64decode(base64_data)
                
                # Generate safe unique filename
                ext = os.path.splitext(orig_filename)[1]
                if not ext:
                    ext = '.jpg'
                import random
                safe_name = f"{'bg' if 'bg' in path else 'avatar'}-{int(time.time())}-{random.randint(1000,9999)}{ext}"
                dest_path = os.path.join(UPLOADS_DIR, safe_name)
                
                with open(dest_path, 'wb') as f:
                    f.write(img_bytes)
                
                file_url = f"/uploads/{safe_name}"
                res = {'success': True, 'fileUrl': file_url}
                self.wfile.write(json.dumps(res).encode('utf-8'))
            except Exception as e:
                print("Upload failed:", e)
                self.wfile.write(f'{{"success": false, "error": "{str(e)}"}}'.encode('utf-8'))

        elif path == '/api/offline/download':
            try:
                data = json.loads(post_data)
                song = data.get('song', {})
                is_cache = bool(data.get('isCache', False))
                res = download_track_offline(song, is_cache=is_cache)
                self.wfile.write(json.dumps(res, ensure_ascii=False).encode('utf-8'))
            except Exception as e:
                self.wfile.write(json.dumps({'success': False, 'error': str(e)}).encode('utf-8'))
            return

        elif path == '/api/offline/settings':
            try:
                data = json.loads(post_data)
                index = read_offline_index()
                if 'smartCacheEnabled' in data:
                    index['settings']['smartCacheEnabled'] = bool(data['smartCacheEnabled'])
                if 'smartCacheLimit' in data:
                    index['settings']['smartCacheLimit'] = int(data['smartCacheLimit'])
                write_offline_index(index)
                self.wfile.write(b'{"success": true}')
            except Exception as e:
                self.wfile.write(json.dumps({'success': False, 'error': str(e)}).encode('utf-8'))
            return

        elif path == '/api/offline/delete':
            try:
                data = json.loads(post_data)
                song_id = data.get('id')
                if song_id and delete_offline_track(song_id):
                    self.wfile.write(b'{"success": true}')
                else:
                    self.wfile.write(b'{"success": false, "error": "Track not found or failed to delete"}')
            except Exception as e:
                self.wfile.write(json.dumps({'success': False, 'error': str(e)}).encode('utf-8'))
            return

        elif path == '/api/offline/clear':
            try:
                data = json.loads(post_data)
                clear_type = data.get('type', 'cache')
                count = clear_offline_storage(clear_type)
                self.wfile.write(json.dumps({'success': True, 'deletedCount': count}).encode('utf-8'))
            except Exception as e:
                self.wfile.write(json.dumps({'success': False, 'error': str(e)}).encode('utf-8'))
            return

    def do_DELETE(self):
        if not self.is_safe_host_header():
            self.send_error(400, "Invalid Host header (DNS rebinding protection)")
            return

        url_parsed = urllib.parse.urlparse(self.path)
        path = url_parsed.path
        query_params = urllib.parse.parse_qs(url_parsed.query)

        if is_auth_required() and not self.check_access_token():
            self.send_response(401)
            self.send_header('Content-Type', 'application/json')
            self.send_header('WWW-Authenticate', 'Bearer realm="AetherPlayer"')
            self.end_headers()
            self.wfile.write(b'{"error": "Unauthorized: Access token required"}')
            return

        if not self.is_csrf_safe():
            self.send_response(403)
            self.send_header('Content-Type', 'application/json')
            self.end_headers()
            self.wfile.write(b'{"error": "Forbidden: CSRF protection check failed"}')
            return

        self.send_response(200)
        self.send_header('Content-Type', 'application/json')
        self.send_header('Access-Control-Allow-Origin', '*')
        self.end_headers()

        if path == '/api/offline/track':
            song_id = query_params.get('id', [''])[0].strip()
            if song_id and delete_offline_track(song_id):
                self.wfile.write(b'{"success": true}')
            else:
                self.wfile.write(b'{"success": false, "error": "Track not found"}')
            return

        elif path == '/api/youtube/cookies':
            try:
                cfile = get_cookies_filepath()
                if os.path.exists(cfile):
                    os.remove(cfile)
                if os.path.exists(COOKIES_FILE):
                    os.remove(COOKIES_FILE)
                self.wfile.write(b'{"success": true, "message": "Cookies removed"}')
            except Exception as e:
                self.wfile.write(json.dumps({'success': False, 'error': str(e)}).encode('utf-8'))
            return

        self.wfile.write(b'{"error": "Endpoint not found"}')

def get_local_ip():
    import socket
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(("8.8.8.8", 80))
        ip = s.getsockname()[0]
        s.close()
        return ip
    except Exception:
        return "127.0.0.1"

def start_android_server():
    try:
        class ReusableServer(BaseHTTPServer):
            allow_reuse_address = True
            daemon_threads = True

        server_address = ('127.0.0.1', PORT)
        httpd = ReusableServer(server_address, AetherPlayerHandler)
        print("AetherPlayer Android server is running!")
        httpd.serve_forever()
    except OSError as e:
        if e.errno == 98 or "already in use" in str(e).lower():
            print("Server is already running on port", PORT)
            return
        raise e

def run_server(port=None):
    if port is None:
        port = int(os.environ.get('PORT', PORT))
    
    # Allow configuring bind host via HOST environment variable (default: 127.0.0.1)
    host = get_bind_host()

    class ReusableServer(BaseHTTPServer):
        allow_reuse_address = True
        daemon_threads = True

    server_address = (host, port)
    httpd = ReusableServer(server_address, AetherPlayerHandler)
    bind_desc = host if host else "127.0.0.1 (local loopback)"
    print(f"AetherPlayer server is running on port {port} (bound to: {bind_desc})!")
    print(f"  - Local access:   http://127.0.0.1:{port}")
    if is_auth_required():
        token = get_server_auth_token()
        local_ip = get_local_ip()
        print("\n========================================================")
        print(f"[SECURITY] Non-loopback bind detected ({host}). Authentication is required.")
        print(f"  - One-time Direct Login URL: http://{local_ip}:{port}/?token={token}")
        print(f"  - Access Token: {token}")
        print("========================================================\n")
    elif not host or host == '0.0.0.0':
        print(f"  - Network access: http://{get_local_ip()}:{port}")
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        print("\nStopping server.")
        httpd.server_close()

if __name__ == '__main__':
    run_server()
