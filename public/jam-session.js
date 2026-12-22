/**
 * AetherJam - Rebuilt High-Fidelity Collaborative Jam Session Engine (v3.0.0)
 * 
 * Features:
 * - Real-time synchronized music listening with sub-300ms drift precision
 * - Authoritative Firestore room data model at jams/{jamId} with monotonic seq counter
 * - Mid-song joiner delay compensation without interrupting the leader
 * - NTP-style clock offset estimation against Firestore server time
 * - Universal equal control: shared play, pause, seek, and track change with transaction atomicity
 * - Continuous three-tier drift correction (<150ms tight, 150ms-1.5s rate nudge, >1.5s hard seek)
 * - Single-writer track-end queue advance with leader election and fallback
 * - Automatic host handover on departure, heartbeat presence, room expiration, and member caps
 * - Strict XSS prevention, zero IP-bound stream URL leaks, and browser autoplay unlocks
 */

(function(root) {
  'use strict';

  const MAX_MEMBERS = 20;
  const HEARTBEAT_INTERVAL_MS = 15000;
  const DRIFT_CHECK_INTERVAL_MS = 3000;
  const CLOCK_SYNC_INTERVAL_MS = 300000; // 5 minutes
  const MEMBER_STALE_THRESHOLD_MS = 45000;
  const ROOM_EXPIRY_MS = 24 * 60 * 60 * 1000; // 24 hours

  function escapeHtml(str) {
    if (!str || typeof str !== 'string') return '';
    return str
      .replace(/&/g, '&amp;')
      .replace(/</g, '&lt;')
      .replace(/>/g, '&gt;')
      .replace(/"/g, '&quot;')
      .replace(/'/g, '&#39;');
  }

  function sanitizeAvatarUrl(url) {
    if (!url || typeof url !== 'string') return '';
    const trimmed = url.trim();
    if (trimmed.length > 500) return '';
    if (/^(https?:\/\/|\/[^\/\\])/i.test(trimmed)) {
      return trimmed;
    }
    return '';
  }

  const AetherJam = {
    // Session State
    isActive: false,
    isHost: false,
    jamCode: null,
    hostId: null,
    participants: [],
    currentPlayback: null,
    sharedQueue: [],
    currentQueueIndex: 0,
    controlMode: 'everyone', // 'everyone' | 'host_only'

    // Timing & Synchronization
    _clockOffset: 0,
    _lastClockSync: 0,
    _lastAppliedSeq: 0,
    _myLastWrittenSeq: 0,
    _myParticipantId: null,

    // --- CONCURRENCY & FLOW FLAGS ---
    _isApplyingRemote: false,
    _isRemoteLoadInFlight: false,
    _isBuffering: false,
    _isSeeking: false,
    _isTransitioning: false,
    _isPreviewActive: false,
    _savedDjTransitionEnabled: null,
    _consecutiveDriftCount: 0,
    _syncStatus: 'in_sync', // 'in_sync' | 'syncing' | 'desync'

    // Active Timers & Subscriptions
    _unsubscribe: null,
    _heartbeatTimer: null,
    _driftCheckTimer: null,
    _clockSyncTimer: null,
    _seekDebounceTimer: null,
    _lastToastMessage: '',
    _lastToastTime: 0,

    // --- INITIALIZATION ---

    init() {
      this._myParticipantId = this.getParticipantId();
      this.setupPlayerEventListeners();
      this.setupAudioEngineHooks();
      this.setupUIEventListeners();
      this.checkUrlForJamInvite();
      this.updatePillUI();
      console.log('[AetherJam] Engine v3.0 initialized. Device/User ID:', this._myParticipantId);
    },

    getParticipantId() {
      if (typeof fbAuth !== 'undefined' && fbAuth && fbAuth.currentUser && fbAuth.currentUser.uid) {
        return fbAuth.currentUser.uid;
      }
      let id = (typeof localStorage !== 'undefined') ? localStorage.getItem('aether_jam_device_id') : null;
      if (!id) {
        if (typeof CloudSync !== 'undefined' && typeof CloudSync.getDeviceId === 'function') {
          id = CloudSync.getDeviceId();
        } else {
          id = 'jam_usr_' + Math.random().toString(36).substring(2, 10);
        }
        try { localStorage.setItem('aether_jam_device_id', id); } catch (e) {}
      }
      return id;
    },

    getUserInfo() {
      let username = 'Music Friend';
      let avatar = '';
      if (typeof state !== 'undefined' && state.profile) {
        if (state.profile.username) username = String(state.profile.username).substring(0, 30);
        if (state.profile.avatar) avatar = String(state.profile.avatar);
      }
      return { username, avatar };
    },

    async ensureAuth() {
      if (typeof firebase === 'undefined' || !fbAuth) {
        if (typeof initFirebase === 'function') initFirebase();
      }
      if (!fbAuth) {
        throw new Error('Firebase Auth unavailable. Check internet connection.');
      }
      if (!fbAuth.currentUser) {
        try {
          if (firebase.auth && firebase.auth.Auth && firebase.auth.Auth.Persistence) {
            try {
              await fbAuth.setPersistence(firebase.auth.Auth.Persistence.LOCAL);
            } catch (pErr) {
              try {
                await fbAuth.setPersistence(firebase.auth.Auth.Persistence.SESSION);
              } catch (sErr) {}
            }
          }
          await fbAuth.signInAnonymously();
        } catch (authErr) {
          console.error('[AetherJam] Anonymous sign-in error:', authErr);
          if (authErr && authErr.code === 'auth/network-request-failed') {
            throw new Error('Auth network request failed. Please check your network connection or verify Anonymous Sign-in is enabled in Firebase Console.');
          }
          throw authErr;
        }
      }
      if (fbAuth.currentUser) {
        this._myParticipantId = fbAuth.currentUser.uid;
      }
      return fbAuth.currentUser;
    },

    canControl() {
      if (!this.isActive) return false;
      if (this.isHost) return true;
      return (this.controlMode === 'everyone');
    },

    // --- ROOM CODE GENERATOR ---

    generateRoomCode() {
      // 8-character unguessable alphanumeric room code (32^8 = 1.099 trillion combinations)
      const chars = '23456789ABCDEFGHJKLMNPQRSTUVWXYZ';
      let code = '';
      if (typeof crypto !== 'undefined' && crypto.getRandomValues) {
        const bytes = new Uint8Array(8);
        crypto.getRandomValues(bytes);
        for (let i = 0; i < 8; i++) {
          code += chars[bytes[i] % chars.length];
        }
      } else {
        for (let i = 0; i < 8; i++) {
          code += chars.charAt(Math.floor(Math.random() * chars.length));
        }
      }
      return code;
    },

    // --- NTP-STYLE CLOCK OFFSET ESTIMATION ---

    async calibrateClockOffset(numSamples = 3) {
      if (typeof fbDb === 'undefined' || !fbDb) return 0;
      const samples = [];
      const userDocId = this._myParticipantId || this.getParticipantId();

      for (let i = 0; i < numSamples; i++) {
        const clientSendTime = Date.now();
        try {
          const syncDocRef = fbDb.collection('time_sync').doc(userDocId);
          await syncDocRef.set({
            t: firebase.firestore.FieldValue.serverTimestamp(),
            clientSend: clientSendTime
          });
          const snap = await syncDocRef.get();
          const clientReceiveTime = Date.now();
          const rtt = Math.max(1, clientReceiveTime - clientSendTime);

          if (snap.exists) {
            const data = snap.data();
            const serverTime = this.timestampToMillis(data.t);
            if (serverTime > 0) {
              // Standard NTP algorithm: offset = serverTime - (clientSendTime + RTT / 2)
              const offset = serverTime - (clientSendTime + (rtt / 2));
              samples.push({ rtt, offset });
            }
          }
        } catch (err) {
          // Fallback: estimate from server header if available
          try {
            const t0 = Date.now();
            const resp = await fetch('/api/search?q=ping', { method: 'HEAD' }).catch(() => null);
            const t1 = Date.now();
            if (resp && resp.headers.get('date')) {
              const serverTime = new Date(resp.headers.get('date')).getTime();
              const rtt = Math.max(1, t1 - t0);
              const offset = serverTime - (t0 + (rtt / 2));
              samples.push({ rtt, offset });
            }
          } catch (e) {}
        }
        if (i < numSamples - 1) {
          await new Promise(r => setTimeout(r, 60));
        }
      }

      if (samples.length > 0) {
        // Choose sample with lowest Round-Trip Time (least network jitter)
        samples.sort((a, b) => a.rtt - b.rtt);
        this._clockOffset = Math.round(samples[0].offset);
        this._lastClockSync = Date.now();
        console.log(`[AetherJam] NTP offset calibrated: ${this._clockOffset}ms (RTT: ${samples[0].rtt}ms)`);
      }
      return this._clockOffset;
    },

    getEstimatedServerTime() {
      return Date.now() + (this._clockOffset || 0);
    },

    timestampToMillis(ts) {
      if (!ts) return 0;
      if (typeof ts.toMillis === 'function') return ts.toMillis();
      if (ts instanceof Date) return ts.getTime();
      if (typeof ts.seconds === 'number') {
        return (ts.seconds * 1000) + Math.round((ts.nanoseconds || 0) / 1000000);
      }
      if (typeof ts === 'number') return ts;
      if (typeof ts === 'string') {
        const parsed = new Date(ts).getTime();
        return isNaN(parsed) ? 0 : parsed;
      }
      return 0;
    },

    computeExpectedPosition(playback, estimatedServerNow) {
      if (!playback) return 0;
      const baseMs = typeof playback.positionMs === 'number' ? playback.positionMs : 0;
      if (playback.status === 'playing') {
        const anchorMs = this.timestampToMillis(playback.anchorTime) || estimatedServerNow;
        const elapsedMs = Math.max(0, estimatedServerNow - anchorMs);
        return (baseMs + elapsedMs) / 1000;
      }
      return baseMs / 1000;
    },

    // --- TRACK SANITIZATION (ZERO LEAKAGE OF MACHINE-BOUND URLS) ---

    sanitizeTrack(song) {
      if (!song || typeof song !== 'object') return null;
      const title = String(song.title || 'Unknown Track').trim().substring(0, 200) || 'Unknown Track';
      const artist = String(song.artist || 'Unknown Artist').trim().substring(0, 200) || 'Unknown Artist';
      let id = String(song.id || '').trim().substring(0, 128);
      if (!id) {
        id = ('trk_' + title + '_' + artist).replace(/[^a-zA-Z0-9_-]/g, '_').substring(0, 128) || 'trk_unknown';
      }
      return {
        id: id,
        title: title,
        artist: artist,
        album: String(song.album || song.albumName || '').substring(0, 200),
        thumbnail: String(song.thumbnail || '').substring(0, 500),
        duration: String(song.duration || '3:00').substring(0, 16),
        platform: String(song.platform || 'youtube').substring(0, 32)
      };
    },

    _disableDjTransitionsForJam() {
      if (typeof state !== 'undefined') {
        if (this._savedDjTransitionEnabled === null) {
          this._savedDjTransitionEnabled = state.djTransitionEnabled;
        }
        state.djTransitionEnabled = false;
        state.isExecutingTransition = false;
      }
      if (typeof window !== 'undefined' && window.AetherAudioEngine && typeof window.AetherAudioEngine.cancelCrossfade === 'function') {
        try { window.AetherAudioEngine.cancelCrossfade(); } catch (e) {}
      }
      if (typeof AetherDjStudio !== 'undefined') {
        if (typeof AetherDjStudio.closeModal === 'function') {
          try { AetherDjStudio.closeModal(); } catch (e) {}
        }
        if (typeof AetherDjStudio.updateToggleUI === 'function') {
          try { AetherDjStudio.updateToggleUI(); } catch (e) {}
        }
      }
      if (typeof updateDjTransitionIndicator === 'function') {
        try { updateDjTransitionIndicator(typeof state !== 'undefined' ? state.currentSong : null); } catch (e) {}
      }
      if (typeof window !== 'undefined' && typeof window.dispatchEvent === 'function' && typeof CustomEvent !== 'undefined') {
        try { window.dispatchEvent(new CustomEvent('aether:jamstate', { detail: { active: true } })); } catch (e) {}
      }
    },

    // --- ROOM CREATION (HOST) ---

    async createJam() {
      if (typeof fbDb === 'undefined' || !fbDb) {
        this._showToast('Firebase connection is offline');
        return;
      }

      if (this.isActive && this.jamCode) {
        await this.leaveJam(false);
      } else if (this.isActive) {
        this.cleanup();
        this.resetState();
        this.updatePillUI();
        this.renderJamModal();
      }

      try {
        await this.ensureAuth();
        await this.calibrateClockOffset(3);

        const { username, avatar } = this.getUserInfo();
        const code = this.generateRoomCode();
        const serverNow = this.getEstimatedServerTime();

        const currentTrack = (typeof state !== 'undefined' && state.currentSong)
          ? this.sanitizeTrack(state.currentSong)
          : null;
        const rawQueue = (typeof state !== 'undefined' && Array.isArray(state.playQueue))
          ? state.playQueue
          : [];
        const sanitizedQueue = rawQueue.slice(0, 100).map(t => this.sanitizeTrack(t)).filter(Boolean);
        const queueIdx = (typeof state !== 'undefined' && typeof state.currentQueueIndex === 'number')
          ? Math.max(0, state.currentQueueIndex)
          : 0;
        const isPlaying = (typeof state !== 'undefined' && !!state.isPlaying);
        const playbackPos = (typeof state !== 'undefined' && state.playbackPosition)
          ? Math.max(0, state.playbackPosition)
          : 0;

        const myMemberObj = {
          id: this._myParticipantId,
          name: username,
          avatar: avatar,
          isHost: true,
          joinedAt: serverNow,
          lastSeen: serverNow
        };

        const initialPlayback = {
          trackRef: currentTrack,
          status: isPlaying ? 'playing' : 'paused',
          positionMs: Math.max(0, Math.round(playbackPos * 1000)),
          anchorTime: firebase.firestore.FieldValue.serverTimestamp(),
          seq: 1,
          updatedBy: this._myParticipantId
        };

        const roomPayload = {
          jamId: code,
          hostId: this._myParticipantId,
          createdAt: firebase.firestore.FieldValue.serverTimestamp(),
          expiresAt: serverNow + ROOM_EXPIRY_MS,
          controlMode: 'everyone',
          memberCount: 1,
          members: {
            [this._myParticipantId]: myMemberObj
          },
          playback: initialPlayback,
          queue: sanitizedQueue,
          currentQueueIndex: queueIdx,
          lastUpdated: firebase.firestore.FieldValue.serverTimestamp()
        };

        this._showToast('Creating Jam room...');
        await fbDb.collection('jams').doc(code).set(roomPayload);

        this.isActive = true;
        this.isHost = true;
        this.jamCode = code;
        this.hostId = this._myParticipantId;
        this.controlMode = 'everyone';
        this.participants = [myMemberObj];
        this.currentPlayback = initialPlayback;
        this.sharedQueue = sanitizedQueue;
        this.currentQueueIndex = queueIdx;
        this._lastAppliedSeq = 1;
        this._myLastWrittenSeq = 1;

        // In Jam mode, disable autonomous local DJ transitions so they cannot interfere with shared playback
        this._disableDjTransitionsForJam();

        this.startRealtimeListener(code);
        this.startHeartbeat(code);
        this.startDriftCorrection();
        this.startClockSyncTimer();
        this.updatePillUI();
        this.renderJamModal();

        this._showToast(`Jam Session ${code} active!`);
      } catch (err) {
        console.error('[AetherJam] Error creating jam:', err);
        this.resetState();
        this.updatePillUI();
        this.renderJamModal();
        this._showToast('Failed to create Jam: ' + (err.message || 'Check network'));
      }
    },

    // --- JOIN JAM ROOM (GUEST) ---

    async joinJam(rawCode) {
      if (!rawCode) return;
      let code = rawCode.trim().toUpperCase();
      if (code.startsWith('JAM-')) {
        code = code.substring(4);
      } else if (code.startsWith('JAM') && code.length > 8) {
        code = code.substring(3);
      }
      code = code.replace(/[^A-Z0-9]/g, '');
      if (code.length < 8) {
        this._showToast('Jam code must be at least 8 characters');
        return;
      }

      if (typeof fbDb === 'undefined' || !fbDb) {
        this._showToast('Firebase connection is offline');
        return;
      }

      if (this.isActive && this.jamCode && this.jamCode !== code) {
        await this.leaveJam(false);
      } else if (this.isActive && this.jamCode === code) {
        this.openJamModal();
        return;
      } else if (this.isActive) {
        this.cleanup();
        this.resetState();
        this.updatePillUI();
        this.renderJamModal();
      }

      try {
        this._showToast('Connecting to Jam...');
        await this.ensureAuth();
        await this.calibrateClockOffset(3);

        const docRef = fbDb.collection('jams').doc(code);
        const snapshot = await docRef.get();

        if (!snapshot.exists) {
          this._showToast(`Jam room "${code}" not found`);
          return;
        }

        const data = snapshot.data();
        if (data.status === 'ended') {
          this._showToast('This Jam session has ended.');
          return;
        }

        const serverNow = this.getEstimatedServerTime();
        if (data.expiresAt && serverNow > data.expiresAt) {
          this._showToast('This Jam room has expired.');
          return;
        }

        // Check member cap
        const existingMembersMap = (data.members && typeof data.members === 'object') ? data.members : {};
        const existingMembers = Object.values(existingMembersMap);
        const alreadyInMembers = !!existingMembersMap[this._myParticipantId];
        if (existingMembers.length >= MAX_MEMBERS && !alreadyInMembers) {
          this._showToast(`Room is full (max ${MAX_MEMBERS} listeners)`);
          return;
        }

        const { username, avatar } = this.getUserInfo();
        const myMemberObj = {
          id: this._myParticipantId,
          name: username,
          avatar: avatar,
          isHost: (data.hostId === this._myParticipantId),
          joinedAt: alreadyInMembers && existingMembersMap[this._myParticipantId].joinedAt
            ? existingMembersMap[this._myParticipantId].joinedAt
            : serverNow,
          lastSeen: serverNow
        };

        // GUEST DOES NOT WRITE PLAYBACK OR QUEUE. The leader keeps playing untouched!
        const joinUpdate = {
          [`members.${this._myParticipantId}`]: myMemberObj
        };
        if (!alreadyInMembers) {
          joinUpdate.memberCount = firebase.firestore.FieldValue.increment(1);
        }
        await docRef.update(joinUpdate);

        this.isActive = true;
        this.isHost = (data.hostId === this._myParticipantId);
        this.jamCode = code;
        this.hostId = data.hostId;
        this.controlMode = data.controlMode || 'everyone';
        this.participants = [...existingMembers.filter(m => m.id !== this._myParticipantId), myMemberObj];
        this.currentPlayback = data.playback || null;
        this.sharedQueue = Array.isArray(data.queue) ? data.queue : [];
        this.currentQueueIndex = typeof data.currentQueueIndex === 'number' ? data.currentQueueIndex : 0;
        this._lastAppliedSeq = (data.playback && typeof data.playback.seq === 'number') ? data.playback.seq : 0;

        // Disable local DJ transitions completely during Jam mode
        this._disableDjTransitionsForJam();

        // Synchronize local player ONCE to the live room timeline before attaching snapshot listener
        // so the initial snapshot echo doesn't trigger a duplicate playTrack() call
        this.applyRemoteUpdate(data, true);

        this.startRealtimeListener(code);
        this.startHeartbeat(code);
        this.startDriftCorrection();
        this.startClockSyncTimer();
        this.updatePillUI();
        this.renderJamModal();

        const hostName = (data.members && data.members[data.hostId] && data.members[data.hostId].name) || 'Host';
        this._showToast(`Joined Jam ${code}! Listening with ${hostName}`);
      } catch (err) {
        console.error('[AetherJam] Error joining jam:', err);
        this.resetState();
        this._showToast('Could not join Jam: ' + (err.message || 'Check network'));
      }
    },

    // --- LEAVE / END JAM ROOM ---

    async leaveJam(endForEveryone = false) {
      if (!this.isActive || !this.jamCode) return;
      const code = this.jamCode;
      const wasHost = this.isHost;

      if (wasHost && endForEveryone) {
        await this.endJam();
        return;
      }

      this.cleanup();

      try {
        if (typeof fbDb !== 'undefined' && fbDb) {
          const docRef = fbDb.collection('jams').doc(code);
          await fbDb.runTransaction(async (transaction) => {
            const doc = await transaction.get(docRef);
            if (!doc.exists) return;
            const data = doc.data();
            const members = { ...(data.members || {}) };
            delete members[this._myParticipantId];

            const remaining = Object.values(members);
            if (remaining.length === 0) {
              // Delete empty room
              transaction.delete(docRef);
              return;
            }

            const updatePayload = {
              members: members,
              memberCount: remaining.length
            };

            // Host Handover: If host leaves, promote next member by joinedAt
            if (wasHost || data.hostId === this._myParticipantId) {
              remaining.sort((a, b) => (a.joinedAt || 0) - (b.joinedAt || 0));
              const newHost = remaining[0];
              newHost.isHost = true;
              members[newHost.id] = newHost;
              updatePayload.hostId = newHost.id;
            }

            transaction.update(docRef, updatePayload);
          });
        }
      } catch (err) {
        console.warn('[AetherJam] Error during leave:', err);
      }

      this.resetState();
      this.updatePillUI();
      this.renderJamModal();
      this._showToast('Left Jam session');
    },

    async endJam() {
      if (!this.jamCode) return;
      const code = this.jamCode;

      try {
        if (typeof fbDb !== 'undefined' && fbDb) {
          await fbDb.collection('jams').doc(code).update({
            status: 'ended',
            lastUpdated: firebase.firestore.FieldValue.serverTimestamp()
          });
        }
      } catch (err) {
        console.warn('[AetherJam] Error ending jam:', err);
      }

      this.cleanup();
      this.resetState();
      this.updatePillUI();
      this.renderJamModal();
      this._showToast('Jam session ended');
    },

    // --- REALTIME FIRESTORE LISTENER ---

    startRealtimeListener(code) {
      this.stopRealtimeListener();
      if (typeof fbDb === 'undefined' || !fbDb) return;

      const docRef = fbDb.collection('jams').doc(code);
      this._unsubscribe = docRef.onSnapshot((doc) => {
        if (!doc.exists) {
          this._showToast('Jam room was closed');
          this.cleanup();
          this.resetState();
          this.updatePillUI();
          this.renderJamModal();
          return;
        }

        const data = doc.data();
        if (!data) return;

        if (data.status === 'ended') {
          this._showToast('Jam room ended by the host');
          this.cleanup();
          this.resetState();
          this.updatePillUI();
          this.renderJamModal();
          return;
        }

        // Update participants list using server-calibrated clock
        if (data.members && typeof data.members === 'object') {
          const serverNow = this.getEstimatedServerTime();
          this.participants = Object.values(data.members).filter(p => (serverNow - (p.lastSeen || 0)) < MEMBER_STALE_THRESHOLD_MS);
          this.updatePillUI();
          this.updateParticipantsUI();
        }

        // Host promotion check: did I become host?
        if (data.hostId && data.hostId === this._myParticipantId && !this.isHost) {
          this.isHost = true;
          this.hostId = this._myParticipantId;
          this._showToast('You are now the Jam Room Host!');
          this.renderJamModal();
        } else if (data.hostId) {
          this.hostId = data.hostId;
        }

        if (data.controlMode) {
          this.controlMode = data.controlMode;
        }

        // Detect whether playback or queue actually changed (ignore pure member heartbeat/join updates)
        let playbackChanged = false;
        let queueChanged = false;

        if (Array.isArray(data.queue)) {
          const prevQueueIds = (this.sharedQueue || []).map(t => t.id).join(',');
          const nextQueueIds = data.queue.map(t => t.id).join(',');
          if (prevQueueIds !== nextQueueIds) {
            queueChanged = true;
          }
          this.sharedQueue = data.queue;
        }
        if (typeof data.currentQueueIndex === 'number') {
          if (this.currentQueueIndex !== data.currentQueueIndex) {
            queueChanged = true;
          }
          this.currentQueueIndex = data.currentQueueIndex;
        }

        // Monotonic seq check: ignore older or duplicate snapshots
        if (data.playback) {
          const incomingSeq = typeof data.playback.seq === 'number' ? data.playback.seq : 0;
          if (incomingSeq < this._lastAppliedSeq) {
            return; // Ignore stale sequence
          }

          const isEcho = (data.playback.updatedBy === this._myParticipantId && incomingSeq === this._myLastWrittenSeq);
          const hadNoPlayback = !this.currentPlayback;
          playbackChanged = hadNoPlayback || (incomingSeq > this._lastAppliedSeq);

          // Authoritative state update: always store latest resolved playback and sequence
          this._lastAppliedSeq = incomingSeq;
          this.currentPlayback = data.playback;

          // Echo filter: ignore snapshot echo resulting from this client's own write (already applied locally)
          if (isEcho) {
            if (queueChanged && typeof state !== 'undefined') {
              if (window.AetherPlayer && typeof window.AetherPlayer.setQueue === 'function') {
                window.AetherPlayer.setQueue(this.sharedQueue);
              } else {
                state.playQueue = this.sharedQueue;
                if (typeof renderQueueUI === 'function') renderQueueUI();
              }
            }
            return;
          }
        }

        // Ignore pure member join/heartbeat snapshots when neither playback nor queue changed
        if (!playbackChanged && !queueChanged) {
          return;
        }

        // If only the shared queue changed (without a playback seq bump), sync queue only
        if (!playbackChanged && queueChanged) {
          if (typeof state !== 'undefined' && Array.isArray(this.sharedQueue)) {
            if (window.AetherPlayer && typeof window.AetherPlayer.setQueue === 'function') {
              window.AetherPlayer.setQueue(this.sharedQueue);
            } else {
              state.playQueue = this.sharedQueue;
              if (typeof renderQueueUI === 'function') renderQueueUI();
            }
          }
          return;
        }

        // Apply remote update to local player
        this.applyRemoteUpdate(data, false);
      }, (err) => {
        console.warn('[AetherJam] Snapshot error:', err);
      });
    },

    stopRealtimeListener() {
      if (this._unsubscribe) {
        this._unsubscribe();
        this._unsubscribe = null;
      }
    },

    // --- APPLY REMOTE UPDATE ---

    applyRemoteUpdate(data, isInitial = false) {
      if (!data || !data.playback) return;
      const playback = data.playback;
      this._isApplyingRemote = true;

      try {
        const incomingSeq = typeof playback.seq === 'number' ? playback.seq : 0;
        this._lastAppliedSeq = incomingSeq;
        this.currentPlayback = playback;

        // 1. Synchronize Shared Queue
        if (Array.isArray(data.queue)) {
          this.sharedQueue = data.queue;
          if (typeof state !== 'undefined') {
            const currentIds = (state.playQueue || []).map(t => t.id).join(',');
            const remoteIds = data.queue.map(t => t.id).join(',');
            if (currentIds !== remoteIds || isInitial) {
              if (window.AetherPlayer && typeof window.AetherPlayer.setQueue === 'function') {
                window.AetherPlayer.setQueue(data.queue);
              } else {
                state.playQueue = data.queue;
                if (typeof renderQueueUI === 'function') renderQueueUI();
              }
            }
          }
        }

        if (typeof data.currentQueueIndex === 'number') {
          this.currentQueueIndex = data.currentQueueIndex;
        }

        // 2. Compute live expected position using calibrated server time
        const estimatedServerNow = this.getEstimatedServerTime();
        const expectedSec = this.computeExpectedPosition(playback, estimatedServerNow);
        const remoteSong = playback.trackRef;
        const localSong = (typeof state !== 'undefined') ? state.currentSong : null;
        const isDifferentSong = remoteSong && (!localSong || localSong.id !== remoteSong.id);
        const isRemotePlaying = (playback.status === 'playing');

        // 3. Track Change Handling
        if (isDifferentSong || (isInitial && remoteSong)) {
          console.log('[AetherJam] Remote track change to:', remoteSong.title, 'at', expectedSec.toFixed(2), 'status:', playback.status);
          this._isBuffering = true;
          this._isRemoteLoadInFlight = true;

          const qIdx = typeof data.currentQueueIndex === 'number' ? data.currentQueueIndex : 0;

          if (!isRemotePlaying) {
            // Paused: load without auto-playing
            if (window.AetherPlayer && typeof window.AetherPlayer.loadPausedTrack === 'function') {
              window.AetherPlayer.loadPausedTrack(remoteSong, qIdx, expectedSec);
            } else if (window.AetherPlayer && typeof window.AetherPlayer.playTrack === 'function') {
              window.AetherPlayer.playTrack(remoteSong, qIdx, expectedSec, { silent: true });
              setTimeout(() => { this.executePlaybackPause(); }, 60);
            }
            this._isBuffering = false;
            this._isRemoteLoadInFlight = false;
            this._showToast(`Paused: ${remoteSong.title}`);
          } else {
            // Playing: load and prepare load-delay compensation
            const startLoadTime = Date.now();
            if (window.AetherPlayer && typeof window.AetherPlayer.playTrack === 'function') {
              window.AetherPlayer.playTrack(remoteSong, qIdx, expectedSec, { silent: true });
            } else if (typeof playSong === 'function') {
              playSong(remoteSong, qIdx, { silent: true });
            }

            // Clean up any pending buffer listeners from earlier track changes
            if (this._onReadyCleanup) {
              this._onReadyCleanup();
              this._onReadyCleanup = null;
            }

            // Once buffered (trackready), recompute position at that exact instant to compensate for load delay
            const onReadyCompensation = () => {
              const bufferDurationMs = Date.now() - startLoadTime;
              const liveServerTime = this.getEstimatedServerTime();
              const liveExpectedSec = this.computeExpectedPosition(playback, liveServerTime);
              const currentLocalSec = this.getLocalCurrentTime();
              const drift = Math.abs(currentLocalSec - liveExpectedSec);

              console.log(`[AetherJam] Buffering finished in ${bufferDurationMs}ms. Target: ${liveExpectedSec.toFixed(2)}s, actual: ${currentLocalSec.toFixed(2)}s`);

              if (drift > 0.15) {
                this.executeSeek(liveExpectedSec);
              }
              this._isBuffering = false;
              setTimeout(() => {
                this._isRemoteLoadInFlight = false;
              }, 500);
              this._onReadyCleanup = null;
            };

            window.addEventListener('aether:trackready', onReadyCompensation, { once: true });
            this._onReadyCleanup = () => {
              window.removeEventListener('aether:trackready', onReadyCompensation);
              this._isBuffering = false;
              this._isRemoteLoadInFlight = false;
            };
            setTimeout(() => {
              if (this._isBuffering) {
                this._isBuffering = false;
              }
              if (this._isRemoteLoadInFlight) {
                this._isRemoteLoadInFlight = false;
              }
            }, 12000); // safety fallback for slow stream extraction

            this._showToast(`Now playing: ${remoteSong.title}`);
            this.verifyAutoplay();
          }
          return;
        }

        // 4. Play / Pause Synchronization
        const isLocalPlaying = (typeof state !== 'undefined') ? !!state.isPlaying : false;

        if (isRemotePlaying && !isLocalPlaying) {
          console.log('[AetherJam] Remote resumed playback at', expectedSec.toFixed(2));
          const audio = this.getAudioElement();
          const hasLoadedStream = (audio && !!audio.src) || (typeof ytPlayer !== 'undefined' && ytPlayer && typeof ytPlayer.getPlayerState === 'function' && ytPlayer.getPlayerState() !== -1);
          if (!hasLoadedStream && remoteSong) {
            // Track was loaded in paused state (no stream attached yet); start at expectedSec
            this._isBuffering = true;
            this._isRemoteLoadInFlight = true;
            const qIdx = typeof data.currentQueueIndex === 'number' ? data.currentQueueIndex : 0;
            if (window.AetherPlayer && typeof window.AetherPlayer.playTrack === 'function') {
              window.AetherPlayer.playTrack(remoteSong, qIdx, expectedSec, { silent: true });
            }
            setTimeout(() => {
              this._isBuffering = false;
              this._isRemoteLoadInFlight = false;
            }, 1500);
          } else {
            this.executeSeek(expectedSec);
            this.executePlaybackResume();
          }
          this._showToast('Playback resumed');
        } else if (!isRemotePlaying && isLocalPlaying) {
          console.log('[AetherJam] Remote paused playback at', expectedSec.toFixed(2));
          this.executeSeek(expectedSec);
          this.executePlaybackPause();
          this._restorePlaybackRate();
          this._showToast('Playback paused');
        } else if (isRemotePlaying && isLocalPlaying) {
          // Both playing: check for severe desync (>1.5s), only when anchorTime is resolved
          const hasResolvedAnchor = this.timestampToMillis(playback.anchorTime) > 0;
          if (hasResolvedAnchor) {
            const currentLocalSec = this.getLocalCurrentTime();
            const drift = Math.abs(currentLocalSec - expectedSec);
            if (drift > 1.5) {
              console.log(`[AetherJam] Desync detected (${drift.toFixed(2)}s) -> seeking to ${expectedSec.toFixed(2)}s`);
              this.executeSeek(expectedSec);
            }
          }
        } else if (!isRemotePlaying && !isLocalPlaying) {
          // Both paused: sync playhead position if remote user seeks while paused
          const currentLocalSec = this.getLocalCurrentTime();
          const drift = Math.abs(currentLocalSec - expectedSec);
          if (drift > 0.2) {
            console.log(`[AetherJam] Paused seek detected (${currentLocalSec.toFixed(2)}s -> ${expectedSec.toFixed(2)}s)`);
            this.executeSeek(expectedSec);
          }
        }
      } catch (err) {
        console.warn('[AetherJam] Error applying remote update:', err);
      } finally {
        setTimeout(() => {
          this._isApplyingRemote = false;
        }, 400);
      }
    },

    // --- OUTBOUND BROADCAST ACTIONS (TRANSACTIONS WITH MONOTONIC SEQ) ---

    async broadcastPlay(song, positionSec) {
      if (!this.isActive || !this.canControl() || !this.jamCode) return;
      const targetPos = typeof positionSec === 'number' ? positionSec : this.getLocalCurrentTime();
      const posMs = Math.round(targetPos * 1000);

      try {
        const docRef = fbDb.collection('jams').doc(this.jamCode);
        await fbDb.runTransaction(async (transaction) => {
          const doc = await transaction.get(docRef);
          if (!doc.exists) return;
          const data = doc.data();
          if (data.status === 'ended') return;

          const currentSeq = (data.playback && typeof data.playback.seq === 'number') ? data.playback.seq : 0;
          const newSeq = currentSeq + 1;
          this._myLastWrittenSeq = newSeq;
          this._lastAppliedSeq = newSeq;

          const newPlayback = {
            trackRef: (data.playback && data.playback.trackRef) || (song ? this.sanitizeTrack(song) : null),
            status: 'playing',
            positionMs: posMs,
            anchorTime: firebase.firestore.FieldValue.serverTimestamp(),
            seq: newSeq,
            updatedBy: this._myParticipantId
          };

          transaction.update(docRef, {
            playback: newPlayback,
            lastUpdated: firebase.firestore.FieldValue.serverTimestamp()
          });
        });
        console.log('[AetherJam] Broadcast PLAY event at', targetPos.toFixed(2));
      } catch (err) {
        console.warn('[AetherJam] Broadcast play error:', err);
      }
    },

    async broadcastPause(positionSec) {
      if (!this.isActive || !this.canControl() || !this.jamCode) return;
      const targetPos = typeof positionSec === 'number' ? positionSec : this.getLocalCurrentTime();
      const posMs = Math.round(targetPos * 1000);

      try {
        const docRef = fbDb.collection('jams').doc(this.jamCode);
        await fbDb.runTransaction(async (transaction) => {
          const doc = await transaction.get(docRef);
          if (!doc.exists) return;
          const data = doc.data();
          if (data.status === 'ended') return;

          const currentSeq = (data.playback && typeof data.playback.seq === 'number') ? data.playback.seq : 0;
          const newSeq = currentSeq + 1;
          this._myLastWrittenSeq = newSeq;
          this._lastAppliedSeq = newSeq;

          const newPlayback = {
            trackRef: data.playback ? data.playback.trackRef : null,
            status: 'paused',
            positionMs: posMs,
            anchorTime: firebase.firestore.FieldValue.serverTimestamp(),
            seq: newSeq,
            updatedBy: this._myParticipantId
          };

          transaction.update(docRef, {
            playback: newPlayback,
            lastUpdated: firebase.firestore.FieldValue.serverTimestamp()
          });
        });
        console.log('[AetherJam] Broadcast PAUSE event at', targetPos.toFixed(2));
      } catch (err) {
        console.warn('[AetherJam] Broadcast pause error:', err);
      }
    },

    async broadcastSeek(positionSec) {
      if (!this.isActive || !this.canControl() || !this.jamCode) return;
      const posMs = Math.round(positionSec * 1000);

      try {
        const docRef = fbDb.collection('jams').doc(this.jamCode);
        await fbDb.runTransaction(async (transaction) => {
          const doc = await transaction.get(docRef);
          if (!doc.exists) return;
          const data = doc.data();
          if (data.status === 'ended') return;

          const currentSeq = (data.playback && typeof data.playback.seq === 'number') ? data.playback.seq : 0;
          const newSeq = currentSeq + 1;
          this._myLastWrittenSeq = newSeq;
          this._lastAppliedSeq = newSeq;

          const prevStatus = (data.playback && data.playback.status) || 'playing';
          const newPlayback = {
            trackRef: data.playback ? data.playback.trackRef : null,
            status: prevStatus,
            positionMs: posMs,
            anchorTime: firebase.firestore.FieldValue.serverTimestamp(),
            seq: newSeq,
            updatedBy: this._myParticipantId
          };

          transaction.update(docRef, {
            playback: newPlayback,
            lastUpdated: firebase.firestore.FieldValue.serverTimestamp()
          });
        });
        console.log('[AetherJam] Broadcast SEEK event to', positionSec.toFixed(2));
      } catch (err) {
        console.warn('[AetherJam] Broadcast seek error:', err);
      }
    },

    async broadcastTrackChange(song, queueIndex) {
      if (!this.isActive || !this.canControl() || !this.jamCode) return;
      const sanitizedSong = this.sanitizeTrack(song);
      if (!sanitizedSong) return;

      const rawQueue = (typeof state !== 'undefined' && Array.isArray(state.playQueue)) ? state.playQueue : [];
      const sanitizedQueue = rawQueue.slice(0, 100).map(t => this.sanitizeTrack(t)).filter(Boolean);

      try {
        const docRef = fbDb.collection('jams').doc(this.jamCode);
        await fbDb.runTransaction(async (transaction) => {
          const doc = await transaction.get(docRef);
          if (!doc.exists) return;
          const data = doc.data();
          if (data.status === 'ended') return;

          const currentSeq = (data.playback && typeof data.playback.seq === 'number') ? data.playback.seq : 0;
          const newSeq = currentSeq + 1;
          this._myLastWrittenSeq = newSeq;
          this._lastAppliedSeq = newSeq;

          const newPlayback = {
            trackRef: sanitizedSong,
            status: 'playing',
            positionMs: 0,
            anchorTime: firebase.firestore.FieldValue.serverTimestamp(),
            seq: newSeq,
            updatedBy: this._myParticipantId
          };

          transaction.update(docRef, {
            currentQueueIndex: queueIndex || 0,
            playback: newPlayback,
            queue: sanitizedQueue,
            lastUpdated: firebase.firestore.FieldValue.serverTimestamp()
          });
        });
        console.log('[AetherJam] Broadcast TRACK CHANGE:', sanitizedSong.title);
      } catch (err) {
        console.warn('[AetherJam] Broadcast track change error:', err);
      }
    },

    // --- SINGLE-WRITER TRACK ADVANCE (AT NATURAL TRACK END) ---

    isDesignatedAdvanceLeader() {
      if (!this.isActive || !this.participants || this.participants.length === 0) return false;
      const serverNow = this.getEstimatedServerTime();
      const active = this.participants.filter(p => (serverNow - (p.lastSeen || 0)) < MEMBER_STALE_THRESHOLD_MS);
      if (active.length === 0) return true;

      const activeHost = active.find(p => p.id === this.hostId);
      if (activeHost) {
        return (this._myParticipantId === this.hostId);
      }
      // If host is absent, lowest active member id is elected leader
      const sortedIds = active.map(p => p.id).sort();
      return (this._myParticipantId === sortedIds[0]);
    },

    async advanceTrackOnEnd(endedSongId) {
      if (!this.isActive || !this.jamCode) return;
      if (!this.isDesignatedAdvanceLeader()) {
        console.log('[AetherJam] Not designated queue advance leader; waiting for leader update');
        return;
      }

      console.log('[AetherJam] Designated leader advancing queue in transaction...');
      try {
        const docRef = fbDb.collection('jams').doc(this.jamCode);
        await fbDb.runTransaction(async (transaction) => {
          const doc = await transaction.get(docRef);
          if (!doc.exists) return;
          const data = doc.data();
          if (data.status === 'ended') return;

          // If track already advanced, do not advance twice!
          if (data.playback && data.playback.trackRef && data.playback.trackRef.id !== endedSongId) {
            console.log('[AetherJam] Track already advanced by another event; skipping advance');
            return;
          }

          const queue = Array.isArray(data.queue) ? data.queue : [];
          const nextIdx = (typeof data.currentQueueIndex === 'number' ? data.currentQueueIndex : 0) + 1;

          if (nextIdx < queue.length) {
            const nextTrack = queue[nextIdx];
            const currentSeq = (data.playback && typeof data.playback.seq === 'number') ? data.playback.seq : 0;
            const newSeq = currentSeq + 1;
            this._myLastWrittenSeq = newSeq;
            this._lastAppliedSeq = newSeq;

            transaction.update(docRef, {
              currentQueueIndex: nextIdx,
              playback: {
                trackRef: nextTrack,
                status: 'playing',
                positionMs: 0,
                anchorTime: firebase.firestore.FieldValue.serverTimestamp(),
                seq: newSeq,
                updatedBy: this._myParticipantId
              },
              lastUpdated: firebase.firestore.FieldValue.serverTimestamp()
            });
            console.log('[AetherJam] Leader advanced queue to index:', nextIdx, nextTrack.title);
          } else {
            // Queue ended
            const currentSeq = (data.playback && typeof data.playback.seq === 'number') ? data.playback.seq : 0;
            const newSeq = currentSeq + 1;
            this._myLastWrittenSeq = newSeq;
            this._lastAppliedSeq = newSeq;

            transaction.update(docRef, {
              playback: {
                trackRef: data.playback ? data.playback.trackRef : null,
                status: 'paused',
                positionMs: 0,
                anchorTime: firebase.firestore.FieldValue.serverTimestamp(),
                seq: newSeq,
                updatedBy: this._myParticipantId
              },
              lastUpdated: firebase.firestore.FieldValue.serverTimestamp()
            });
          }
        });
      } catch (err) {
        console.warn('[AetherJam] Error advancing track on end:', err);
      }
    },

    // --- SHARED QUEUE SYNCHRONIZATION (ADD, REMOVE, REORDER) ---

    async broadcastQueue(newQueue, newIndex) {
      if (!this.isActive || !this.canControl() || !this.jamCode) return;
      if (!Array.isArray(newQueue)) return;
      const sanitized = newQueue.slice(0, 100).map(t => this.sanitizeTrack(t)).filter(Boolean);
      const idx = typeof newIndex === 'number' ? newIndex : this.currentQueueIndex;

      try {
        const docRef = fbDb.collection('jams').doc(this.jamCode);
        await fbDb.runTransaction(async (transaction) => {
          const doc = await transaction.get(docRef);
          if (!doc.exists) return;
          const data = doc.data();
          if (data.status === 'ended') return;

          transaction.update(docRef, {
            queue: sanitized,
            currentQueueIndex: Math.min(idx, Math.max(0, sanitized.length - 1)),
            lastUpdated: firebase.firestore.FieldValue.serverTimestamp()
          });
        });
        this.sharedQueue = sanitized;
        this.currentQueueIndex = idx;
      } catch (err) {
        console.warn('[AetherJam] Error broadcasting queue:', err);
      }
    },

    async addToQueue(track) {
      const sanitized = this.sanitizeTrack(track);
      if (!sanitized) return;
      const newQueue = [...(this.sharedQueue || []), sanitized].slice(0, 100);
      await this.broadcastQueue(newQueue, this.currentQueueIndex);
      this._showToast(`Added to Jam queue: ${sanitized.title}`);
    },

    async removeFromQueue(index) {
      if (!Array.isArray(this.sharedQueue) || index < 0 || index >= this.sharedQueue.length) return;
      const newQueue = [...this.sharedQueue];
      const removed = newQueue.splice(index, 1)[0];
      let newIdx = this.currentQueueIndex;
      if (index < this.currentQueueIndex) {
        newIdx = Math.max(0, this.currentQueueIndex - 1);
      }
      await this.broadcastQueue(newQueue, newIdx);
      if (removed) {
        this._showToast(`Removed from Jam queue: ${removed.title}`);
      }
    },

    async reorderQueue(fromIndex, toIndex) {
      if (!Array.isArray(this.sharedQueue)) return;
      if (fromIndex < 0 || fromIndex >= this.sharedQueue.length) return;
      if (toIndex < 0 || toIndex >= this.sharedQueue.length) return;
      const newQueue = [...this.sharedQueue];
      const [item] = newQueue.splice(fromIndex, 1);
      newQueue.splice(toIndex, 0, item);
      await this.broadcastQueue(newQueue, this.currentQueueIndex);
    },

    // --- CONTINUOUS DRIFT CORRECTION ---

    checkDrift() {
      if (!this.isActive || !this.currentPlayback) return { action: 'none', drift: 0, absDrift: 0 };
      if (this.isHost) {
        // Host is the authoritative time source of truth and must never self-seek back to stale estimates
        this._restorePlaybackRate();
        this._syncStatus = 'in_sync';
        this._consecutiveDriftCount = 0;
        return { action: 'none', drift: 0, absDrift: 0 };
      }
      if (this._isApplyingRemote || this._isRemoteLoadInFlight || this._isBuffering || this._isSeeking || this._isTransitioning) {
        return { action: 'paused', drift: 0, absDrift: 0 };
      }
      if (this.currentPlayback.status !== 'playing') {
        return { action: 'paused', drift: 0, absDrift: 0 };
      }
      if (!this.timestampToMillis(this.currentPlayback.anchorTime)) {
        // Wait for Firestore serverTimestamp anchor to resolve before computing elapsed drift
        return { action: 'paused', drift: 0, absDrift: 0 };
      }

      if (typeof state !== 'undefined' && state._isRecoveringStream) {
        return { action: 'paused', drift: 0, absDrift: 0 };
      }

      const isYtPlayback = (typeof state !== 'undefined' && state.currentPlaybackType === 'youtube');
      const audio = this.getAudioElement();
      if (!isYtPlayback && audio && typeof audio.readyState === 'number' && audio.readyState < 2) {
        return { action: 'paused', drift: 0, absDrift: 0 };
      }
      if (isYtPlayback && typeof ytPlayer !== 'undefined' && ytPlayer) {
        if (typeof ytPlayer.getPlayerState === 'function') {
          try {
            const ytState = ytPlayer.getPlayerState();
            if (ytState !== 1) return { action: 'paused', drift: 0, absDrift: 0 };
          } catch (e) {}
        }
        if (typeof ytPlayer.getCurrentTime === 'function') {
          try {
            const ytCur = ytPlayer.getCurrentTime();
            if (typeof ytCur !== 'number' || !isFinite(ytCur) || ytCur < 0) {
              return { action: 'paused', drift: 0, absDrift: 0 };
            }
          } catch (e) {}
        }
      }

      const estimatedServerNow = this.getEstimatedServerTime();
      const expectedSec = this.computeExpectedPosition(this.currentPlayback, estimatedServerNow);
      const currentSec = this.getLocalCurrentTime();
      const drift = currentSec - expectedSec; // > 0: ahead; < 0: behind
      const absDrift = Math.abs(drift);

      // 1. Tight sync: under 150ms -> perfect, keep rate 1.0
      if (absDrift < 0.15) {
        if (!isYtPlayback && audio && audio.playbackRate !== 1.0) {
          audio.playbackRate = 1.0;
        }
        this._syncStatus = 'in_sync';
        this._consecutiveDriftCount = 0;
        this.updateSyncIndicatorUI();
        return { action: 'none', drift, absDrift };
      }

      // 2. Mild drift: 150ms to 1.5s -> gentle rate nudge (0.97x to 1.03x) for HTML5 audio
      if (absDrift >= 0.15 && absDrift <= 1.5) {
        this._syncStatus = 'syncing';
        this.updateSyncIndicatorUI();
        if (!isYtPlayback && audio) {
          if (drift < 0) {
            // Local audio behind -> gently speed up by 3%
            if (audio.playbackRate !== 1.03) {
              audio.playbackRate = 1.03;
              console.log(`[AetherJam] Drift nudge: Behind by ${absDrift.toFixed(2)}s -> rate 1.03x`);
            }
            return { action: 'nudge_up', drift, absDrift };
          } else {
            // Local audio ahead -> gently slow down by 3%
            if (audio.playbackRate !== 0.97) {
              audio.playbackRate = 0.97;
              console.log(`[AetherJam] Drift nudge: Ahead by ${absDrift.toFixed(2)}s -> rate 0.97x`);
            }
            return { action: 'nudge_down', drift, absDrift };
          }
        }
        return { action: 'syncing', drift, absDrift };
      }

      // 3. Severe desync: > 1.5s -> hard seek
      if (absDrift > 1.5) {
        console.log(`[AetherJam] Severe drift desync (${absDrift.toFixed(2)}s) -> seeking to ${expectedSec.toFixed(2)}s`);
        this._restorePlaybackRate();
        this.executeSeek(expectedSec);
        this._consecutiveDriftCount++;
        if (this._consecutiveDriftCount >= 2) {
          this._syncStatus = 'desync';
          this.updateSyncIndicatorUI();
        }
        return { action: 'hard_seek', drift, absDrift };
      }

      return { action: 'none', drift, absDrift };
    },

    startDriftCorrection() {
      this.stopDriftCorrection();
      this._driftCheckTimer = setInterval(() => {
        this.checkDrift();
      }, DRIFT_CHECK_INTERVAL_MS);
    },

    stopDriftCorrection() {
      if (this._driftCheckTimer) {
        clearInterval(this._driftCheckTimer);
        this._driftCheckTimer = null;
      }
      this._restorePlaybackRate();
    },

    resync() {
      if (!this.isActive || !this.currentPlayback) return;
      this._restorePlaybackRate();

      const remoteSong = this.currentPlayback.trackRef;
      const localSong = (typeof state !== 'undefined') ? state.currentSong : null;
      const audio = this.getAudioElement();
      const isYtPlayback = (typeof state !== 'undefined' && state.currentPlaybackType === 'youtube');
      const needsReload = remoteSong && (!localSong || localSong.id !== remoteSong.id || (!isYtPlayback && (!audio || !audio.src || (audio.error != null))));

      if (needsReload) {
        console.log('[AetherJam] Resync: reloading remote track');
        this.applyRemoteUpdate({
          playback: this.currentPlayback,
          queue: this.sharedQueue,
          currentQueueIndex: this.currentQueueIndex
        }, true);
      } else {
        const estimatedServerNow = this.getEstimatedServerTime();
        const expectedSec = this.computeExpectedPosition(this.currentPlayback, estimatedServerNow);
        this.executeSeek(expectedSec);
        if (this.currentPlayback.status === 'playing') {
          this.executePlaybackResume();
        }
      }

      this._syncStatus = 'in_sync';
      this._consecutiveDriftCount = 0;
      this.updateSyncIndicatorUI();
      this._showToast('Resynced to Jam playback');
    },

    _restorePlaybackRate() {
      const audio = this.getAudioElement();
      if (audio && audio.playbackRate !== 1.0) {
        audio.playbackRate = 1.0;
      }
    },

    // --- HEARTBEAT & HOST HANDOVER ---

    startHeartbeat(code) {
      this.stopHeartbeat();
      this._heartbeatTimer = setInterval(async () => {
        if (!this.isActive || !this.jamCode || typeof fbDb === 'undefined' || !fbDb) return;
        try {
          const serverNow = this.getEstimatedServerTime();
          const docRef = fbDb.collection('jams').doc(code);
          const snap = await docRef.get();
          if (!snap.exists) return;
          const data = snap.data();
          if (data.status === 'ended') return;

          // Check if room expired
          if (data.expiresAt && serverNow > data.expiresAt) {
            console.log('[AetherJam] Room expired; closing room');
            this.leaveJam();
            return;
          }

          // Update self ping using server-calibrated timestamp
          await docRef.update({
            [`members.${this._myParticipantId}.lastSeen`]: serverNow
          });

          // Check stale members
          const members = data.members || {};
          const staleIds = Object.keys(members).filter(id => (serverNow - (members[id].lastSeen || 0)) >= MEMBER_STALE_THRESHOLD_MS);

          // If Host is stale, trigger handover to lowest active member
          const hostIsStale = staleIds.includes(data.hostId);
          if (hostIsStale) {
            const activeIds = Object.keys(members).filter(id => !staleIds.includes(id)).sort();
            if (activeIds.length > 0 && activeIds[0] === this._myParticipantId) {
              console.log('[AetherJam] Host is stale; claiming host role via handover');
              const updates = {
                hostId: this._myParticipantId,
                memberCount: activeIds.length,
                [`members.${this._myParticipantId}.isHost`]: true,
                [`members.${data.hostId}`]: firebase.firestore.FieldValue.delete()
              };
              await docRef.update(updates);
            }
          }

          // If I am host, prune stale members
          if (this.isHost && staleIds.length > 0) {
            const updates = {};
            let prunedCount = 0;
            staleIds.forEach(sid => {
              if (sid !== this._myParticipantId) {
                updates[`members.${sid}`] = firebase.firestore.FieldValue.delete();
                prunedCount++;
              }
            });
            if (prunedCount > 0) {
              updates.memberCount = Math.max(1, Object.keys(members).length - prunedCount);
            }
            if (Object.keys(updates).length > 0) {
              await docRef.update(updates);
            }
          }
        } catch (err) {
          console.warn('[AetherJam] Heartbeat update error:', err);
        }
      }, HEARTBEAT_INTERVAL_MS);
    },

    stopHeartbeat() {
      if (this._heartbeatTimer) {
        clearInterval(this._heartbeatTimer);
        this._heartbeatTimer = null;
      }
    },

    startClockSyncTimer() {
      this.stopClockSyncTimer();
      this._clockSyncTimer = setInterval(() => {
        if (this.isActive) {
          this.calibrateClockOffset(2);
        }
      }, CLOCK_SYNC_INTERVAL_MS);
    },

    stopClockSyncTimer() {
      if (this._clockSyncTimer) {
        clearInterval(this._clockSyncTimer);
        this._clockSyncTimer = null;
      }
    },

    // --- EVENT HOOKS ---

    setupPlayerEventListeners() {
      // 1. Play / Pause
      window.addEventListener('aether:playbackstate', (e) => {
        if (!this.isActive || this._isApplyingRemote || this._isRemoteLoadInFlight || this._isPreviewActive) return;
        if (!this.canControl()) {
          this._showToast('Only the Jam host can control playback');
          setTimeout(() => { if (this.isActive && !this._isApplyingRemote) this.resync(); }, 150);
          return;
        }
        const { isPlaying, position } = e.detail || {};
        const pos = typeof position === 'number' ? position : this.getLocalCurrentTime();

        if (isPlaying) {
          this.broadcastPlay(typeof state !== 'undefined' ? state.currentSong : null, pos);
        } else {
          this.broadcastPause(pos);
        }
      });

      // 2. Track Change
      window.addEventListener('aether:trackchange', (e) => {
        if (!this.isActive || this._isApplyingRemote || this._isRemoteLoadInFlight || this._isPreviewActive) return;
        const { song, index, isNaturalEnd } = e.detail || {};
        if (!song) return;

        if (isNaturalEnd) {
          if (this.isDesignatedAdvanceLeader()) {
            this.advanceTrackOnEnd(song.id);
          }
          return;
        }

        if (!this.canControl()) {
          this._showToast('Only the Jam host can change tracks');
          setTimeout(() => { if (this.isActive && !this._isApplyingRemote) this.resync(); }, 150);
          return;
        }

        // Natural track completion guard: non-leaders must not broadcast automatic track changes
        const isNearEnd = (typeof state !== 'undefined' && state.duration > 0 && Math.abs((state.playbackPosition || 0) - state.duration) < 2.5);
        if (isNearEnd && !this.isDesignatedAdvanceLeader()) {
          console.log('[AetherJam] Non-leader suppressed local auto-advance track change');
          return;
        }

        this.broadcastTrackChange(song, index || 0);
      });

      // 3. User Seek (debounced to scrubber release)
      window.addEventListener('aether:seek', (e) => {
        if (!this.isActive || this._isApplyingRemote || this._isRemoteLoadInFlight || this._isPreviewActive) return;
        if (!this.canControl()) {
          this._showToast('Only the Jam host can seek');
          setTimeout(() => { if (this.isActive && !this._isApplyingRemote) this.resync(); }, 150);
          return;
        }
        const { position } = e.detail || {};
        if (typeof position === 'number') {
          clearTimeout(this._seekDebounceTimer);
          this._seekDebounceTimer = setTimeout(() => {
            this.broadcastSeek(position);
          }, 100);
        }
      });

      // 4. Preview Protection
      window.addEventListener('aether:previewstate', (e) => {
        this._isPreviewActive = !!(e.detail && e.detail.active);
      });

      // 5. Autoplay Blocked Unlock
      window.addEventListener('aether:autoplayblocked', () => {
        if (this.isActive && this.currentPlayback && this.currentPlayback.status === 'playing') {
          this.showAutoplayBanner();
        }
      });
    },

    setupAudioEngineHooks() {
      const attachToElement = (audio) => {
        if (!audio || audio._jamHooked) return;
        audio._jamHooked = true;

        // Natural track completion (leader election enforces single writer)
        audio.addEventListener('ended', () => {
          if (audio !== this.getAudioElement()) return;
          if (this.isActive && !this._isApplyingRemote && !this._isRemoteLoadInFlight && !this._isPreviewActive) {
            // Guard against premature stream EOF mid-song
            const realDur = (typeof audio.duration === 'number' && isFinite(audio.duration) && audio.duration > 0) ? audio.duration : 0;
            if (realDur > 30 && audio.currentTime > 3 && audio.currentTime < realDur - 8) {
              return;
            }
            if (this.isDesignatedAdvanceLeader()) {
              const currentId = (this.currentPlayback && this.currentPlayback.trackRef)
                ? this.currentPlayback.trackRef.id
                : (typeof state !== 'undefined' && state.currentSong ? state.currentSong.id : null);
              if (currentId) {
                this.advanceTrackOnEnd(currentId);
              }
            }
          }
        });

        // Audio error handler
        audio.addEventListener('error', () => {
          if (audio !== this.getAudioElement()) return;
          if (this.isActive) {
            this._showToast('Audio stream error. Click Resync to retry.');
            this._syncStatus = 'desync';
            this.updateSyncIndicatorUI();
          }
        });
      };

      const hook = () => {
        const engine = typeof window !== 'undefined' ? window.AetherAudioEngine : null;
        if (engine && engine.deckA && engine.deckB) {
          attachToElement(engine.deckA.audio);
          attachToElement(engine.deckB.audio);
          if (engine.deckA.audio && engine.deckA.audio._jamHooked && engine.deckB.audio && engine.deckB.audio._jamHooked) {
            if (this._hookInterval) {
              clearInterval(this._hookInterval);
              this._hookInterval = null;
            }
          }
          return;
        }
        const audio = this.getAudioElement();
        if (audio) {
          attachToElement(audio);
          if (this._hookInterval) {
            clearInterval(this._hookInterval);
            this._hookInterval = null;
          }
        }
      };

      hook();
      const audio = this.getAudioElement();
      if (!audio || !audio._jamHooked) {
        this._hookInterval = setInterval(hook, 2000);
      }
    },

    // --- LOCAL EXECUTION HELPERS ---

    getLocalCurrentTime() {
      if (typeof state !== 'undefined' && state.currentPlaybackType === 'youtube' && typeof ytPlayer !== 'undefined' && ytPlayer && typeof ytPlayer.getCurrentTime === 'function') {
        try {
          const ytSec = ytPlayer.getCurrentTime();
          if (typeof ytSec === 'number' && isFinite(ytSec) && ytSec >= 0) return ytSec;
        } catch (e) {}
      }
      const audio = this.getAudioElement();
      if (audio && audio.src && typeof audio.currentTime === 'number' && isFinite(audio.currentTime) && audio.currentTime >= 0) return audio.currentTime;
      if (typeof state !== 'undefined' && typeof state.playbackPosition === 'number' && isFinite(state.playbackPosition) && state.playbackPosition >= 0) return state.playbackPosition;
      return 0;
    },

    getAudioElement() {
      return (window.AetherAudioEngine && window.AetherAudioEngine.audioElement) ||
             (typeof activeAudio !== 'undefined' ? activeAudio : null);
    },

    executeSeek(seconds) {
      if (typeof seconds !== 'number' || !isFinite(seconds) || seconds < 0) return;
      const prev = this._isApplyingRemote;
      this._isApplyingRemote = true;
      this._isSeeking = true;
      try {
        if (window.AetherPlayer && typeof window.AetherPlayer.seek === 'function') {
          window.AetherPlayer.seek(seconds);
        } else if (typeof state !== 'undefined' && state.duration && typeof seekToPercentage === 'function') {
          seekToPercentage(seconds / state.duration);
        }
      } finally {
        setTimeout(() => {
          this._isApplyingRemote = prev;
          this._isSeeking = false;
        }, 300);
      }
    },

    executePlaybackResume() {
      const prev = this._isApplyingRemote;
      this._isApplyingRemote = true;
      try {
        if (window.AetherPlayer && typeof window.AetherPlayer.resume === 'function') {
          window.AetherPlayer.resume();
        } else if (typeof togglePlayPause === 'function') {
          togglePlayPause();
        }
      } finally {
        setTimeout(() => { this._isApplyingRemote = prev; }, 300);
      }
    },

    executePlaybackPause() {
      const prev = this._isApplyingRemote;
      this._isApplyingRemote = true;
      try {
        if (window.AetherPlayer && typeof window.AetherPlayer.pause === 'function') {
          window.AetherPlayer.pause();
        } else if (typeof togglePlayPause === 'function') {
          togglePlayPause();
        }
      } finally {
        setTimeout(() => { this._isApplyingRemote = prev; }, 300);
      }
    },

    // --- AUTOPLAY UNLOCK BANNER ---

    verifyAutoplay() {
      const check = () => {
        if (!this.isActive) return;
        const isSuspended = window.AetherAudioEngine && window.AetherAudioEngine.ctx && window.AetherAudioEngine.ctx.state === 'suspended';
        const audio = this.getAudioElement();
        const isBlocked = this.currentPlayback && this.currentPlayback.status === 'playing' && !this._isBuffering && (
          (audio && audio.paused) ||
          (typeof state !== 'undefined' && !state.isPlaying)
        );

        if (isSuspended || isBlocked) {
          this.showAutoplayBanner();
        } else {
          this.hideAutoplayBanner();
        }
      };

      setTimeout(check, 1200);
      setTimeout(check, 3500);
    },

    showAutoplayBanner() {
      let banner = document.getElementById('jamAutoplayBanner');
      if (!banner) {
        banner = document.createElement('div');
        banner.id = 'jamAutoplayBanner';
        banner.className = 'jam-autoplay-banner';
        banner.innerHTML = `
          <div class="jam-autoplay-content">
            <span class="jam-autoplay-icon">🔊</span>
            <span>Audio paused by browser policy. Tap to sync audio with Jam room</span>
            <button class="btn btn-sm btn-primary" id="btnJamTapToSync">Tap to Join</button>
          </div>
        `;
        document.body.appendChild(banner);
        banner.querySelector('#btnJamTapToSync').addEventListener('click', async () => {
          if (window.AetherAudioEngine && window.AetherAudioEngine.ctx && window.AetherAudioEngine.ctx.state === 'suspended') {
            await window.AetherAudioEngine.ctx.resume().catch(() => {});
          }
          const audio = this.getAudioElement();
          const remoteTrack = this.currentPlayback && this.currentPlayback.trackRef;
          const localSong = (typeof state !== 'undefined') ? state.currentSong : null;
          if (!audio || !audio.src || (remoteTrack && (!localSong || localSong.id !== remoteTrack.id))) {
            this.resync();
          } else {
            try { await audio.play(); } catch (e) {}
            this.executePlaybackResume();
            if (this.currentPlayback) {
              const liveExpected = this.computeExpectedPosition(this.currentPlayback, this.getEstimatedServerTime());
              this.executeSeek(liveExpected);
            }
          }
          this.hideAutoplayBanner();
        });
      }
      banner.style.display = 'flex';
    },

    hideAutoplayBanner() {
      const banner = document.getElementById('jamAutoplayBanner');
      if (banner) banner.style.display = 'none';
    },

    // --- CLEANUP & RESET ---

    cleanup() {
      this.stopRealtimeListener();
      this.stopHeartbeat();
      this.stopDriftCorrection();
      this.stopClockSyncTimer();
      this.hideAutoplayBanner();
      clearTimeout(this._seekDebounceTimer);
      if (this._onReadyCleanup) {
        this._onReadyCleanup();
        this._onReadyCleanup = null;
      }
      if (this._hookInterval) {
        clearInterval(this._hookInterval);
        this._hookInterval = null;
      }

      this._restorePlaybackRate();

      // Clear active flag BEFORE refreshing DJ UI so buttons unlock immediately
      this.isActive = false;

      // Restore saved local DJ transition setting
      if (this._savedDjTransitionEnabled !== null && typeof state !== 'undefined') {
        state.djTransitionEnabled = this._savedDjTransitionEnabled;
        this._savedDjTransitionEnabled = null;
      }
      if (typeof AetherDjStudio !== 'undefined' && typeof AetherDjStudio.updateToggleUI === 'function') {
        try { AetherDjStudio.updateToggleUI(); } catch (e) {}
      }
      if (typeof updateDjTransitionIndicator === 'function') {
        try { updateDjTransitionIndicator(typeof state !== 'undefined' ? state.currentSong : null); } catch (e) {}
      }
      if (typeof window !== 'undefined' && typeof window.dispatchEvent === 'function' && typeof CustomEvent !== 'undefined') {
        try { window.dispatchEvent(new CustomEvent('aether:jamstate', { detail: { active: false } })); } catch (e) {}
      }
    },

    resetState() {
      this.isActive = false;
      this.isHost = false;
      this.jamCode = null;
      this.hostId = null;
      this.participants = [];
      this.currentPlayback = null;
      this.sharedQueue = [];
      this.currentQueueIndex = 0;
      this._lastAppliedSeq = 0;
      this._myLastWrittenSeq = 0;
      this._isApplyingRemote = false;
      this._isRemoteLoadInFlight = false;
      this._isBuffering = false;
      this._isSeeking = false;
      this._isTransitioning = false;
      this._syncStatus = 'in_sync';
      this._consecutiveDriftCount = 0;
    },

    // --- UI EVENT LISTENERS & RENDERING ---

    setupUIEventListeners() {
      // Top bar header Jam button
      const btnHeaderJam = document.getElementById('btnHeaderJam');
      if (btnHeaderJam) {
        btnHeaderJam.addEventListener('click', () => {
          this.openJamModal();
        });
      }

      // Modal close button
      const btnCloseJam = document.getElementById('btnCloseJamModal');
      if (btnCloseJam) {
        btnCloseJam.addEventListener('click', () => {
          this.closeJamModal();
        });
      }

      // Modal background click
      const modalJam = document.getElementById('modalJamSession');
      if (modalJam) {
        modalJam.addEventListener('click', (e) => {
          if (e.target === modalJam) this.closeJamModal();
        });
      }

      // Start Jam Button
      const btnStart = document.getElementById('btnStartJamSession');
      if (btnStart) {
        btnStart.addEventListener('click', () => {
          this.createJam();
        });
      }

      // Join Jam Button & Input
      const btnJoin = document.getElementById('btnJoinJamSession');
      const inputCode = document.getElementById('inputJamCode');
      if (btnJoin && inputCode) {
        btnJoin.addEventListener('click', () => {
          this.joinJam(inputCode.value);
        });
        inputCode.addEventListener('keyup', (e) => {
          if (e.key === 'Enter') this.joinJam(inputCode.value);
        });
      }

      // Copy Code Button
      const btnCopyCode = document.getElementById('btnCopyJamCode');
      if (btnCopyCode) {
        btnCopyCode.addEventListener('click', () => {
          if (this.jamCode) {
            navigator.clipboard.writeText(this.jamCode).then(() => {
              this._showToast(`Copied code: ${this.jamCode}`);
            });
          }
        });
      }

      // Copy Invite Link Button
      const btnCopyLink = document.getElementById('btnCopyJamLink');
      if (btnCopyLink) {
        btnCopyLink.addEventListener('click', () => {
          if (this.jamCode) {
            const url = `${window.location.origin}${window.location.pathname}?jam=${this.jamCode}`;
            navigator.clipboard.writeText(url).then(() => {
              this._showToast('Copied Jam Invite Link!');
            });
          }
        });
      }

      // Leave Button
      const btnLeave = document.getElementById('btnLeaveJamSession');
      if (btnLeave) {
        btnLeave.addEventListener('click', () => {
          this.leaveJam(false);
        });
      }

      // End Jam Button (Host only)
      const btnEnd = document.getElementById('btnEndJamSession');
      if (btnEnd) {
        btnEnd.addEventListener('click', () => {
          if (confirm('End this Jam Session for all listeners?')) {
            this.leaveJam(true);
          }
        });
      }

      // Resync Button
      const btnResync = document.getElementById('btnJamResync');
      if (btnResync) {
        btnResync.addEventListener('click', () => {
          this.resync();
        });
      }

      // Permissions Toggle
      const toggleHostOnly = document.getElementById('toggleJamHostOnly');
      if (toggleHostOnly) {
        toggleHostOnly.addEventListener('change', async (e) => {
          if (!this.isHost || !this.jamCode) return;
          const newMode = e.target.checked ? 'host_only' : 'everyone';
          this.controlMode = newMode;
          try {
            if (typeof fbDb !== 'undefined' && fbDb) {
              await fbDb.collection('jams').doc(this.jamCode).update({
                controlMode: newMode,
                lastUpdated: firebase.firestore.FieldValue.serverTimestamp()
              });
            }
          } catch (err) {}
        });
      }
    },

    openJamModal() {
      const modal = document.getElementById('modalJamSession');
      if (modal) {
        modal.classList.add('active');
        modal.style.display = 'flex';
        this.renderJamModal();
      }
    },

    closeJamModal() {
      const modal = document.getElementById('modalJamSession');
      if (modal) {
        modal.classList.remove('active');
        modal.style.display = 'none';
      }
    },

    renderJamModal() {
      const idleView = document.getElementById('jamViewIdle');
      const activeView = document.getElementById('jamViewActive');
      const displayCode = document.getElementById('jamActiveCodeDisplay');
      const toggleHost = document.getElementById('toggleJamHostOnly');
      const btnEnd = document.getElementById('btnEndJamSession');

      if (!this.isActive) {
        if (idleView) idleView.style.display = 'block';
        if (activeView) activeView.style.display = 'none';
      } else {
        if (idleView) idleView.style.display = 'none';
        if (activeView) activeView.style.display = 'block';
        if (displayCode) displayCode.textContent = this.jamCode || 'JAM-XXXXXXXX';
        if (toggleHost) {
          toggleHost.checked = (this.controlMode === 'host_only');
          toggleHost.disabled = !this.isHost;
        }
        if (btnEnd) {
          btnEnd.style.display = this.isHost ? 'inline-flex' : 'none';
        }
        this.updateParticipantsUI();
        this.renderQrCode();
        this.updateSyncIndicatorUI();
      }
    },

    renderQrCode() {
      const qrContainer = document.getElementById('jamQrContainer');
      if (!qrContainer || !this.jamCode) return;
      qrContainer.innerHTML = '';

      const url = `${window.location.origin}${window.location.pathname}?jam=${this.jamCode}`;
      if (typeof QRCode !== 'undefined') {
        try {
          new QRCode(qrContainer, {
            text: url,
            width: 140,
            height: 140,
            colorDark: '#0f0c1c',
            colorLight: '#ffffff',
            correctLevel: QRCode.CorrectLevel.M
          });
        } catch (e) {
          console.warn('[AetherJam] QR render failed:', e);
        }
      }
    },

    updatePillUI() {
      const pill = document.getElementById('btnHeaderJam');
      const txt = document.getElementById('txtHeaderJam');
      const playerIndicator = document.getElementById('playerJamIndicator');

      if (!pill) return;
      if (this.isActive) {
        pill.classList.add('jam-active');
        const count = this.participants.length || 1;
        if (txt) txt.textContent = `Jam (${count})`;
        if (playerIndicator) {
          playerIndicator.style.display = 'inline-flex';
          playerIndicator.textContent = `Jam • ${count} in sync`;
        }
      } else {
        pill.classList.remove('jam-active');
        if (txt) txt.textContent = 'Jam';
        if (playerIndicator) {
          playerIndicator.style.display = 'none';
        }
      }
    },

    updateSyncIndicatorUI() {
      const countBadge = document.getElementById('jamListenerCountBadge');
      if (countBadge) {
        const count = this.participants.length || 1;
        let syncText = 'In sync';
        if (this._syncStatus === 'syncing') syncText = 'Syncing...';
        if (this._syncStatus === 'desync') syncText = 'Drift detected (Tap Resync)';

        countBadge.textContent = `${count} Listener${count > 1 ? 's' : ''} • ${syncText}`;
      }
    },

    updateParticipantsUI() {
      const list = document.getElementById('jamParticipantsList');
      if (!list) return;

      list.innerHTML = '';
      this.participants.forEach(p => {
        const row = document.createElement('div');
        row.className = 'jam-participant-row';

        const isMe = (p.id === this._myParticipantId);
        const nameText = escapeHtml(p.name || 'Friend') + (isMe ? ' (You)' : '');
        const roleText = p.isHost ? 'Host' : 'Guest';
        const safeAvatar = sanitizeAvatarUrl(p.avatar);
        const avatarHtml = safeAvatar
          ? `<img src="${escapeHtml(safeAvatar)}" alt="" onerror="this.style.display='none'">`
          : `<div class="jam-avatar-letter">${escapeHtml((p.name || 'M').charAt(0).toUpperCase())}</div>`;

        row.innerHTML = `
          <div class="jam-participant-info">
            <div class="jam-participant-avatar">${avatarHtml}</div>
            <div>
              <span class="jam-participant-name">${nameText}</span>
              <span class="jam-participant-role">${roleText}</span>
            </div>
          </div>
        `;
        list.appendChild(row);
      });
    },

    checkUrlForJamInvite() {
      try {
        if (typeof window === 'undefined' || !window.location) return;
        const params = new URLSearchParams(window.location.search);
        const jamParam = params.get('jam');
        if (jamParam) {
          setTimeout(() => {
            this.joinJam(jamParam);
          }, 800);
        }
      } catch (e) {}
    },

    _showToast(msg) {
      const now = Date.now();
      if (msg === this._lastToastMessage && (now - this._lastToastTime < 2500)) return;
      this._lastToastMessage = msg;
      this._lastToastTime = now;
      if (typeof showToast === 'function') {
        showToast(msg);
      }
    }
  };

  root.AetherJam = AetherJam;
  if (typeof window !== 'undefined') window.AetherJam = AetherJam;
  if (typeof globalThis !== 'undefined') globalThis.AetherJam = AetherJam;

  if (typeof module !== 'undefined' && module.exports) {
    module.exports = AetherJam;
  }

  // Auto-initialize in browser
  if (typeof document !== 'undefined') {
    if (document.readyState === 'loading') {
      document.addEventListener('DOMContentLoaded', () => AetherJam.init());
    } else {
      AetherJam.init();
    }
  }
})(typeof window !== 'undefined' ? window : global);
