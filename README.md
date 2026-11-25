# AetherPlayer - Multi-Source Music Hub & Theme Creator

AetherPlayer is a personalizable music player and streaming interface that aggregates searches and audio streams from YouTube, Spotify, and SoundCloud into a unified desktop environment. It features a real-time visual customization engine (glassmorphism, neon glow, adjustable layouts, screen filters), playlist management with automatic local backups, and cloud synchronization.

---

## Features

### Unified Multi-Source Search & Playback
- Search queries across YouTube, Spotify, and SoundCloud simultaneously from a single search interface.
- Toggle individual platform filters on or off.
- Direct embedded playback without requiring external browser tabs.

### Visual Theme Creator
- Customize colors: primary accent, text, glass backgrounds, and glowing neon edges.
- Slider adjustments: border radius, backdrop glass blur, neon glow intensity, brightness, and contrast.
- Layout switching: swap sidebar between left and right, or position the player bar at the bottom or top.
- Preset management: save and load custom visual themes.
- Custom assets: upload custom background images and profile avatars.

### Playlist Management & Backup
- Create, reorder, edit, and manage custom playlists.
- Export and import playlists to and from JSON format.
- Automated local backups (`playlists_backup.json`) with one-click restore.
- Optional Firebase Cloud Sync for multi-device access.

---

## Quick Start (Standalone Windows App)

The fastest way to use AetherPlayer on Windows is using the pre-built standalone executable:

1. Download `AetherPlayer.exe` (or the portable zip archive) from the GitHub Releases page.
2. Run `AetherPlayer.exe`.
3. If Windows SmartScreen displays a warning on first run, select **More info** and click **Run anyway**.

No Python or Node.js runtime installation is required for the standalone executable.

---

## Running from Source

If you want to run or modify the source code locally, you will need Python 3.10+ (or Node.js).

### Option A: Python Desktop Runner (Recommended)

1. Clone the repository:
   ```bash
   git clone https://github.com/ssprata/Multi-music-tool.git
   cd Multi-music-tool
   ```

2. Install the required Python dependencies:
   ```bash
   pip install pywebview ytmusicapi yt-dlp
   ```

3. Launch the desktop application:
   ```bash
   python desktop.py
   ```
   Alternatively, run `AetherPlayer.bat` or run the standalone server directly via `python server.py`.

### Option B: Node.js Runner

1. Install project dependencies:
   ```bash
   npm install
   ```

2. Start the server:
   ```bash
   npm start
   ```

3. Open your browser and navigate to:
   ```
   http://localhost:3000
   ```

---

## Spotify API Integration (Optional)

By default, Spotify searches fall back to YouTube audio for playback. To fetch direct Spotify track and album metadata:

1. Visit the [Spotify Developer Dashboard](https://developer.spotify.com/dashboard).
2. Create an application to get your **Client ID** and **Client Secret**.
3. Open the **User Profile** tab in AetherPlayer, enter your credentials, and click **Save Credentials**.

Credentials are saved locally in `config.json`, which is excluded from version control.

---

## Android Version

An Android build configuration is available under the `android/` directory. For instructions on opening and compiling the APK with Android Studio, refer to [android/README.md](android/README.md).

---

## Network Security & Remote Access (LAN, Tailscale & Reverse Proxies)

By default, AetherPlayer binds strictly to loopback (`127.0.0.1:3000`), protecting against unauthorized local network access and DNS rebinding attacks.

### Enabling Remote / LAN Access Safely

To access AetherPlayer from other devices on your local network (Wi-Fi) or over a secure VPN like Tailscale:

1. **Set `HOST` to your desired IP or interface**:
   - To bind to all interfaces: `set HOST=0.0.0.0` (PowerShell: `$env:HOST="0.0.0.0"`, Linux/macOS: `export HOST="0.0.0.0"`).
   - Or bind specifically to your Tailscale IP: `set HOST=100.x.y.z`.
2. **Access Token Requirement**:
   - When binding to any non-loopback host, AetherPlayer **automatically requires authentication** on all `/api/*`, `/uploads/*`, and WebSocket endpoints.
   - On first run, a secure 32-byte cryptographic token is generated and saved to `.auth_token` (excluded from git).
   - When the server starts, it prints a one-time direct login URL containing your token:
     ```
     One-time Direct Login URL: http://<ip>:3000/?token=<your-32-byte-token>
     ```
   - Opening this URL in your mobile or remote browser automatically sets a secure `HttpOnly`, `SameSite=Strict` cookie, authenticating your session without exposing the token in subsequent requests.

### Running Behind a Reverse Proxy or Tunnel (Cloudflare Tunnel, Caddy, Nginx)

If hosting behind a reverse proxy or tunnel:
- **DNS Rebinding Protection (`ALLOWED_HOSTS`)**: Specify trusted domain names or Tailscale machine names:
  ```bash
  export ALLOWED_HOSTS="myplayer.tailscale.net,music.example.com"
  ```
- **Rate Limiting Behind Proxies (`TRUST_PROXIES`)**:
  Rate limiting tracks client IPs to prevent API spam. By default, untrusted `X-Forwarded-For` headers are ignored to prevent spoofing. When running behind a trusted reverse proxy, enable forwarding:
  ```bash
  export TRUST_PROXIES=true
  ```

### Spotify OAuth (PKCE) on Remote Devices

- **Local Machine**: Spotify PKCE authentication requires `http://127.0.0.1:3000/api/spotify/callback` configured in your Spotify Developer Dashboard. Spotify explicitly disallows `localhost`.
- **Remote Devices / Mobile**: Spotify strictly forbids non-loopback HTTP redirects. To log in with Spotify PKCE from another device, you must access AetherPlayer through an HTTPS domain or tunnel (e.g., Cloudflare Tunnel or Tailscale Funnel) and register `https://<your-domain>/api/spotify/callback` in your Spotify Developer Dashboard.

---

## License

This project is licensed under the MIT License.
