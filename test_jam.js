/**
 * Comprehensive Verification Suite for AetherJam Modular Sync Engine
 * 
 * Verifies all core synchronization invariants:
 * 1. Expected-position computation (playing vs paused, null anchor fallback)
 * 2. Mid-song load-delay compensation
 * 3. NTP-style clock offset estimation with RTT sampling
 * 4. Real Three-tier continuous drift correction (<150ms, 150ms-1.5s nudge, >1.5s hard seek)
 * 5. Monotonic seq conflict resolution (reject stale seq, accept higher seq)
 * 6. Authoritative state retention & No-echo feedback loop
 * 7. Universal play / pause / seek propagation across two clients
 * 8. Single-writer track-end queue advance with atomic leader election
 * 9. Host departure and member handover without duplicate Firestore field errors
 * 10. Shared Queue synchronization: Add, Remove, Reorder across room
 * 11. Resync on stream load failure / error recovery
 * 12. Security & sanitization (malicious avatar schemes stripped)
 * 13. Complete listener and timer cleanup on leave
 */

const assert = require('assert');
const fs = require('fs');
const vm = require('vm');

console.log('=== RUNNING AETHER JAM VERIFICATION TEST SUITE ===\n');

// ----------------------------------------------------------------------------
// MOCK DOM & WEB AUDIO ENVIRONMENT
// ----------------------------------------------------------------------------

class MockAudioElement {
  constructor() {
    this.src = 'https://stream.example.com/audio.mp3';
    this.currentTime = 0;
    this.duration = 180;
    this.paused = true;
    this.playbackRate = 1.0;
    this._jamHooked = false;
    this.listeners = {};
    this.error = null;
  }
  addEventListener(evt, fn) {
    this.listeners[evt] = this.listeners[evt] || [];
    this.listeners[evt].push(fn);
  }
  removeEventListener(evt, fn) {
    if (this.listeners[evt]) {
      this.listeners[evt] = this.listeners[evt].filter(f => f !== fn);
    }
  }
  dispatchEvent(evt) {
    const list = this.listeners[evt.type] || [];
    list.forEach(fn => fn(evt));
  }
  play() {
    this.paused = false;
    return Promise.resolve();
  }
  pause() {
    this.paused = true;
  }
}

class MockAudioContext {
  constructor() {
    this.state = 'running';
    this.currentTime = 0;
  }
  resume() {
    this.state = 'running';
    return Promise.resolve();
  }
}

class MockFirestore {
  constructor() {
    this.collections = {};
    this.listeners = {};
    this.serverTime = 1700000000000;
  }

  collection(name) {
    if (!this.collections[name]) {
      this.collections[name] = {};
    }
    const col = this.collections[name];

    return {
      doc: (id) => {
        return {
          id,
          get: async () => {
            const data = col[id];
            return {
              exists: !!data,
              data: () => data ? JSON.parse(JSON.stringify(data)) : null
            };
          },
          set: async (val) => {
            col[id] = this._resolveValues(val);
            this._notify(name, id, col[id]);
          },
          update: async (patch) => {
            if (!col[id]) col[id] = {};
            this._applyUpdate(col[id], patch);
            this._notify(name, id, col[id]);
          },
          delete: async () => {
            delete col[id];
            this._notify(name, id, null);
          },
          onSnapshot: (callback) => {
            const key = `${name}/${id}`;
            this.listeners[key] = this.listeners[key] || [];
            this.listeners[key].push(callback);
            if (col[id] !== undefined) {
              callback({
                exists: !!col[id],
                data: () => col[id] ? JSON.parse(JSON.stringify(col[id])) : null
              });
            }
            return () => {
              this.listeners[key] = this.listeners[key].filter(cb => cb !== callback);
            };
          }
        };
      }
    };
  }

  async runTransaction(txFunc) {
    const tx = {
      get: async (docRef) => {
        return docRef.get();
      },
      update: (docRef, patch) => {
        docRef.update(patch);
      },
      set: (docRef, val) => {
        docRef.set(val);
      },
      delete: (docRef) => {
        docRef.delete();
      }
    };
    return await txFunc(tx);
  }

  _resolveValues(val) {
    if (!val || typeof val !== 'object') return val;
    const copy = Array.isArray(val) ? [] : {};
    for (const k of Object.keys(val)) {
      const v = val[k];
      if (v && v.__isServerTimestamp) {
        copy[k] = { toMillis: () => this.serverTime, seconds: Math.floor(this.serverTime / 1000) };
      } else if (v && typeof v === 'object') {
        copy[k] = this._resolveValues(v);
      } else {
        copy[k] = v;
      }
    }
    return copy;
  }

  _applyUpdate(target, patch) {
    // Enforce real Firestore SDK constraint: cannot specify both ancestor and subfield path
    const keys = Object.keys(patch);
    for (const key of keys) {
      const parts = key.split('.');
      if (parts.length > 1) {
        const rootKey = parts[0];
        if (keys.includes(rootKey)) {
          throw new Error(`InvalidArgumentError: Field "${rootKey}" specified more than once (cannot specify both ancestor and field path in same update)`);
        }
      }
    }

    for (const key of keys) {
      const val = patch[key];
      if (val && val.__isServerTimestamp) {
        this._setNested(target, key, { toMillis: () => this.serverTime, seconds: Math.floor(this.serverTime / 1000) });
      } else if (val && val.__isIncrement) {
        const cur = this._getNested(target, key) || 0;
        this._setNested(target, key, cur + val.amount);
      } else if (val && val.__isDelete) {
        this._deleteNested(target, key);
      } else {
        this._setNested(target, key, this._resolveValues(val));
      }
    }
  }

  _setNested(obj, path, val) {
    const parts = path.split('.');
    let cur = obj;
    for (let i = 0; i < parts.length - 1; i++) {
      if (!cur[parts[i]] || typeof cur[parts[i]] !== 'object') cur[parts[i]] = {};
      cur = cur[parts[i]];
    }
    cur[parts[parts.length - 1]] = val;
  }

  _getNested(obj, path) {
    const parts = path.split('.');
    let cur = obj;
    for (const p of parts) {
      if (!cur || typeof cur !== 'object') return undefined;
      cur = cur[p];
    }
    return cur;
  }

  _deleteNested(obj, path) {
    const parts = path.split('.');
    let cur = obj;
    for (let i = 0; i < parts.length - 1; i++) {
      if (!cur || !cur[parts[i]]) return;
      cur = cur[parts[i]];
    }
    delete cur[parts[parts.length - 1]];
  }

  _notify(colName, docId, data) {
    const key = `${colName}/${docId}`;
    const list = this.listeners[key] || [];
    list.forEach(cb => {
      cb({
        exists: !!data,
        data: () => data ? JSON.parse(JSON.stringify(data)) : null
      });
    });
  }
}

function createSandbox(participantId = 'usr_test_1', mockDb = null) {
  const db = mockDb || new MockFirestore();
  const mockAudio = new MockAudioElement();
  const mockCtx = new MockAudioContext();

  const windowListeners = {};
  const docListeners = {};

  const makeMockElement = (id = 'el') => ({
    id,
    style: {},
    classList: { add: () => {}, remove: () => {} },
    addEventListener: () => {},
    textContent: '',
    value: '',
    innerHTML: '',
    appendChild: () => {}
  });

  const sandbox = {
    console: {
      log: () => {},
      warn: () => {},
      error: () => {}
    },
    setTimeout: setTimeout,
    clearTimeout: clearTimeout,
    setInterval: setInterval,
    clearInterval: clearInterval,
    Date: Date,
    Math: Math,
    JSON: JSON,
    Array: Array,
    Object: Object,
    String: String,
    Number: Number,
    Boolean: Boolean,
    Promise: Promise,
    localStorage: {
      _store: {},
      getItem: function(k) { return this._store[k] || null; },
      setItem: function(k, v) { this._store[k] = String(v); },
      removeItem: function(k) { delete this._store[k]; }
    },
    navigator: {
      clipboard: {
        writeText: () => Promise.resolve()
      }
    },
    window: {
      location: { origin: 'http://localhost:5000', pathname: '/', search: '' },
      addEventListener: (evt, fn) => {
        windowListeners[evt] = windowListeners[evt] || [];
        windowListeners[evt].push(fn);
      },
      removeEventListener: (evt, fn) => {
        if (windowListeners[evt]) {
          windowListeners[evt] = windowListeners[evt].filter(f => f !== fn);
        }
      },
      dispatchEvent: (evt) => {
        const list = windowListeners[evt.type] || [];
        list.forEach(fn => fn(evt));
      },
      AetherAudioEngine: {
        ctx: mockCtx,
        audioElement: mockAudio
      },
      AetherPlayer: {
        playTrack: (song, idx, start) => {
          sandbox.state.currentSong = song;
          sandbox.state.currentQueueIndex = idx;
          sandbox.state.isPlaying = true;
          mockAudio.currentTime = start || 0;
          mockAudio.paused = false;
        },
        loadPausedTrack: (song, idx, start) => {
          sandbox.state.currentSong = song;
          sandbox.state.currentQueueIndex = idx;
          sandbox.state.isPlaying = false;
          mockAudio.currentTime = start || 0;
          mockAudio.paused = true;
        },
        pause: () => {
          sandbox.state.isPlaying = false;
          mockAudio.paused = true;
        },
        resume: () => {
          sandbox.state.isPlaying = true;
          mockAudio.paused = false;
        },
        seek: (sec) => {
          mockAudio.currentTime = sec;
          sandbox.state.playbackPosition = sec;
        },
        setQueue: (q) => {
          sandbox.state.playQueue = q;
        }
      }
    },
    document: {
      readyState: 'complete',
      getElementById: (id) => makeMockElement(id),
      createElement: (tag) => makeMockElement(tag),
      body: makeMockElement('body'),
      addEventListener: (evt, fn) => {
        docListeners[evt] = docListeners[evt] || [];
        docListeners[evt].push(fn);
      }
    },
    fbDb: db,
    fbAuth: {
      currentUser: { uid: participantId },
      signInAnonymously: () => Promise.resolve()
    },
    firebase: {
      firestore: {
        FieldValue: {
          serverTimestamp: () => ({ __isServerTimestamp: true }),
          increment: (n) => ({ __isIncrement: true, amount: n }),
          delete: () => ({ __isDelete: true })
        }
      }
    },
    state: {
      isPlaying: false,
      playbackPosition: 0,
      duration: 180,
      currentSong: { id: 'track_1', title: 'Song 1', artist: 'Artist 1', duration: '3:00' },
      playQueue: [{ id: 'track_1', title: 'Song 1', artist: 'Artist 1' }],
      currentQueueIndex: 0,
      djTransitionEnabled: true,
      profile: { username: 'Tester', avatar: '' }
    },
    showToast: () => {}
  };

  sandbox.global = sandbox;
  sandbox.CustomEvent = class CustomEvent {
    constructor(type, init = {}) {
      this.type = type;
      this.detail = init.detail || {};
    }
  };

  const context = vm.createContext(sandbox);
  const code = fs.readFileSync('./public/jam-session.js', 'utf8');
  vm.runInContext(code, context);

  return { sandbox, db, mockAudio };
}

async function runAllTests() {
  // ----------------------------------------------------------------------------
  // TEST 1: EXPECTED-POSITION COMPUTATION (PLAYING VS PAUSED)
  // ----------------------------------------------------------------------------
  {
    console.log('[Test 1] Testing Expected-Position computation...');
    const { sandbox } = createSandbox();
    const jam = sandbox.window.AetherJam || sandbox.AetherJam;

    // Case A: Paused state -> positionMs is constant, ignores elapsed time
    const pausedPlayback = {
      status: 'paused',
      positionMs: 45000,
      anchorTime: 1000000000
    };
    const pausedExpected = jam.computeExpectedPosition(pausedPlayback, 1000050000);
    assert.strictEqual(pausedExpected, 45.0, 'Paused position must equal positionMs / 1000 regardless of serverNow');

    // Case B: Playing state -> positionMs + elapsed server time
    const playingPlayback = {
      status: 'playing',
      positionMs: 30000,
      anchorTime: { toMillis: () => 1000000 }
    };
    const serverNow = 1000000 + 12500; // 12.5 seconds elapsed
    const playingExpected = jam.computeExpectedPosition(playingPlayback, serverNow);
    assert.strictEqual(playingExpected, 42.5, 'Playing position must equal (positionMs + elapsed) / 1000');

    // Case C: Null anchorTime fallback
    const nullAnchorPlayback = {
      status: 'playing',
      positionMs: 10000,
      anchorTime: null
    };
    const nullExpected = jam.computeExpectedPosition(nullAnchorPlayback, 1000000);
    assert.strictEqual(nullExpected, 10.0, 'Null anchor should fall back gracefully without NaN');

    console.log(' -> PASSED: Expected-position computation verified for playing, paused, and fallback states.');
  }

  // ----------------------------------------------------------------------------
  // TEST 2: MID-SONG LOAD-DELAY COMPENSATION
  // ----------------------------------------------------------------------------
  {
    console.log('[Test 2] Testing Mid-song Joiner Load-Delay Compensation...');
    const { sandbox, mockAudio } = createSandbox('joiner_user');
    const jam = sandbox.window.AetherJam || sandbox.AetherJam;

    const T0 = 2000000;
    const initialPlayback = {
      trackRef: { id: 'live_song', title: 'Live Song', artist: 'Artist', duration: '3:00' },
      status: 'playing',
      positionMs: 20000,
      anchorTime: { toMillis: () => T0 },
      seq: 1,
      updatedBy: 'host_user'
    };

    jam._clockOffset = 0;
    const originalDateNow = Date.now;
    Date.now = () => T0 + 5000;

    jam.applyRemoteUpdate({
      playback: initialPlayback,
      queue: [initialPlayback.trackRef],
      currentQueueIndex: 0
    }, true);

    // 2.4 seconds pass while track is buffering
    Date.now = () => T0 + 7400; // 7.4 seconds total elapsed

    // Simulate audio engine track ready event
    sandbox.window.dispatchEvent(new sandbox.CustomEvent('aether:trackready', {
      detail: { duration: 180, position: 0 }
    }));

    // Target position: 20.0s + 7.4s elapsed = 27.4s
    assert.strictEqual(mockAudio.currentTime, 27.4, 'Seek should compensate for buffering delay and land exactly at live position (27.4s)');

    Date.now = originalDateNow;
    console.log(' -> PASSED: Mid-song joiner successfully compensated for 2.4s buffer delay and snapped to 27.4s.');
  }

  // ----------------------------------------------------------------------------
  // TEST 3: NTP-STYLE CLOCK OFFSET ESTIMATION
  // ----------------------------------------------------------------------------
  {
    console.log('[Test 3] Testing NTP Clock Offset Estimation with RTT sampling...');
    const { sandbox, db } = createSandbox('client_usr');
    const jam = sandbox.window.AetherJam || sandbox.AetherJam;

    db.serverTime = 1700005000;
    sandbox.Date.now = () => 1700000000; // Client is 5000ms behind server

    await jam.calibrateClockOffset(1);
    const estimatedServer = jam.getEstimatedServerTime();
    const diff = Math.abs(estimatedServer - db.serverTime);

    assert.ok(diff < 50, `Calibrated estimated server time (${estimatedServer}) must be within 50ms of real server time (${db.serverTime})`);
    console.log(' -> PASSED: NTP clock offset estimation successfully neutralized 5000ms system clock skew.');
  }

  // ----------------------------------------------------------------------------
  // TEST 4: REAL THREE-TIER CONTINUOUS DRIFT CORRECTION VIA jam.checkDrift()
  // ----------------------------------------------------------------------------
  {
    console.log('[Test 4] Testing Three-Tier Drift Correction thresholds via jam.checkDrift()...');
    const { sandbox, mockAudio } = createSandbox('listener');
    const jam = sandbox.window.AetherJam || sandbox.AetherJam;

    jam.isActive = true;
    jam.currentPlayback = {
      status: 'playing',
      positionMs: 30000,
      anchorTime: 1000000
    };
    jam.getEstimatedServerTime = () => 1000000 + 10000; // Expected: 30 + 10 = 40.0s

    // Tier 1: Drift under 150ms -> perfect sync (rate 1.0, action: 'none')
    mockAudio.currentTime = 40.08;
    mockAudio.playbackRate = 1.0;
    const resTier1 = jam.checkDrift();
    assert.strictEqual(mockAudio.playbackRate, 1.0, 'Tier 1 drift (<150ms): Playback rate must remain 1.0');
    assert.strictEqual(resTier1.action, 'none', 'Tier 1 action must be "none"');
    assert.strictEqual(jam._syncStatus, 'in_sync', 'Sync status must be in_sync');

    // Tier 2: Drift 150ms to 1.5s behind (-500ms) -> rate nudge up to 1.03x
    mockAudio.currentTime = 39.5;
    const resTier2Behind = jam.checkDrift();
    assert.strictEqual(mockAudio.playbackRate, 1.03, 'Tier 2 drift behind: Playback rate must be nudged to 1.03x');
    assert.strictEqual(resTier2Behind.action, 'nudge_up', 'Tier 2 behind action must be "nudge_up"');
    assert.strictEqual(jam._syncStatus, 'syncing', 'Sync status must be syncing');

    // Tier 2: Drift 150ms to 1.5s ahead (+400ms) -> rate nudge down to 0.97x
    mockAudio.currentTime = 40.4;
    const resTier2Ahead = jam.checkDrift();
    assert.strictEqual(mockAudio.playbackRate, 0.97, 'Tier 2 drift ahead: Playback rate must be nudged to 0.97x');
    assert.strictEqual(resTier2Ahead.action, 'nudge_down', 'Tier 2 ahead action must be "nudge_down"');

    // Tier 3: Severe drift > 1.5s -> hard seek to target position (40.0s) and rate restored to 1.0
    mockAudio.currentTime = 36.0;
    const resTier3 = jam.checkDrift();
    assert.strictEqual(mockAudio.currentTime, 40.0, 'Tier 3 drift: Hard seek must snap playhead to 40.0s');
    assert.strictEqual(mockAudio.playbackRate, 1.0, 'Tier 3 drift: Rate must be restored to 1.0 on hard seek');
    assert.strictEqual(resTier3.action, 'hard_seek', 'Tier 3 action must be "hard_seek"');

    // Paused state guard: drift check must pause when playback is paused or buffering
    jam._isBuffering = true;
    const resBuffering = jam.checkDrift();
    assert.strictEqual(resBuffering.action, 'paused', 'Drift correction must pause during buffering');
    jam._isBuffering = false;

    console.log(' -> PASSED: Real three-tier drift thresholds verified via jam.checkDrift().');
  }

  // ----------------------------------------------------------------------------
  // TEST 5: MONOTONIC SEQ CONFLICT RESOLUTION
  // ----------------------------------------------------------------------------
  {
    console.log('[Test 5] Testing Monotonic seq conflict resolution via snapshot listener...');
    const sharedDb = new MockFirestore();
    const { sandbox } = createSandbox('client_seq', sharedDb);
    const jam = sandbox.window.AetherJam || sandbox.AetherJam;

    jam.isActive = true;
    jam.jamCode = 'SEQ_ROOM';
    jam._lastAppliedSeq = 5;

    // Initialize document in DB
    await sharedDb.collection('jams').doc('SEQ_ROOM').set({
      playback: { seq: 5, trackRef: { id: 'track_5', title: 'Track 5' } }
    });

    jam.startRealtimeListener('SEQ_ROOM');

    // Stale update (seq = 4 < 5) -> MUST BE REJECTED
    await sharedDb.collection('jams').doc('SEQ_ROOM').update({
      playback: {
        trackRef: { id: 'stale_track', title: 'Stale Track' },
        status: 'playing',
        positionMs: 10000,
        seq: 4,
        updatedBy: 'other_user'
      }
    });

    assert.strictEqual(jam._lastAppliedSeq, 5, 'Stale seq 4 must be ignored; lastAppliedSeq remains 5');
    assert.strictEqual(jam.currentPlayback.trackRef.id !== 'stale_track', true, 'Stale track must not be applied');

    // Fresh update (seq = 6 > 5) -> MUST BE ACCEPTED
    await sharedDb.collection('jams').doc('SEQ_ROOM').update({
      playback: {
        trackRef: { id: 'fresh_track', title: 'Fresh Track', duration: '3:00' },
        status: 'playing',
        positionMs: 15000,
        seq: 6,
        updatedBy: 'other_user'
      }
    });

    assert.strictEqual(jam._lastAppliedSeq, 6, 'Fresh packet with higher seq must update _lastAppliedSeq to 6');
    assert.strictEqual(jam.currentPlayback.trackRef.id, 'fresh_track', 'Fresh track must be applied');

    jam.cleanup();
    console.log(' -> PASSED: Stale updates rejected and higher monotonic seq accepted.');
  }

  // ----------------------------------------------------------------------------
  // TEST 6: AUTHORITATIVE STATE & NO ECHO LOOP INVARIANT
  // ----------------------------------------------------------------------------
  {
    console.log('[Test 6] Testing Authoritative State Retention & No-Echo-Loop Invariant...');
    const sharedDb = new MockFirestore();
    const { sandbox, mockAudio } = createSandbox('user_me', sharedDb);
    const jam = sandbox.window.AetherJam || sandbox.AetherJam;

    jam.isActive = true;
    jam.jamCode = 'ECHO_ROOM';
    jam._myParticipantId = 'user_me';
    jam._myLastWrittenSeq = 8;
    jam._lastAppliedSeq = 7;

    await sharedDb.collection('jams').doc('ECHO_ROOM').set({
      playback: {
        trackRef: { id: 'initial_song', title: 'Initial' },
        status: 'playing',
        positionMs: 1000,
        seq: 7,
        updatedBy: 'user_other'
      }
    });

    jam.startRealtimeListener('ECHO_ROOM');

    // Simulate writer's own echo returning with resolved server timestamp
    mockAudio.currentTime = 5.0;
    let seekCalled = false;
    sandbox.window.AetherPlayer.seek = () => { seekCalled = true; };

    await sharedDb.collection('jams').doc('ECHO_ROOM').update({
      playback: {
        trackRef: { id: 'song_a', title: 'Song A' },
        status: 'playing',
        positionMs: 5000,
        seq: 8,
        updatedBy: 'user_me'
      }
    });

    // 1. Authoritative playback object MUST be stored so drift correction has latest data
    assert.strictEqual(jam.currentPlayback.trackRef.id, 'song_a', 'Echo snapshot must update internal currentPlayback');
    assert.strictEqual(jam._lastAppliedSeq, 8, '_lastAppliedSeq must be updated to 8');

    // 2. Local audio controls MUST NOT be re-executed (no echo loop!)
    assert.strictEqual(seekCalled, false, 'Echo snapshot must NOT re-trigger local seek or playback changes');

    jam.cleanup();
    console.log(' -> PASSED: Local snapshot echoes update authoritative state without triggering feedback loops.');
  }

  // ----------------------------------------------------------------------------
  // TEST 7: UNIVERSAL CONTROL PROPAGATION (PAUSE / PLAY / SEEK)
  // ----------------------------------------------------------------------------
  {
    console.log('[Test 7] Testing Universal Play/Pause/Seek Propagation between two clients...');
    const sharedDb = new MockFirestore();
    const clientA = createSandbox('client_alice', sharedDb);
    const clientB = createSandbox('client_bob', sharedDb);

    const jamA = clientA.sandbox.window.AetherJam;
    const jamB = clientB.sandbox.window.AetherJam;

    // Alice creates room
    await jamA.createJam();
    const roomCode = jamA.jamCode;
    assert.ok(roomCode && roomCode.length >= 8, 'Room code must be at least 8 characters');

    // Bob joins room
    await jamB.joinJam(roomCode);
    assert.strictEqual(jamB.isActive, true, 'Bob must successfully join Alice room');

    // Alice is playing
    clientA.mockAudio.paused = false;
    clientA.sandbox.state.isPlaying = true;

    // Bob pauses playback at 55.4s
    await jamB.broadcastPause(55.4);

    // Verify room document has paused state at 55.4s
    const roomDocAfterPause = await sharedDb.collection('jams').doc(roomCode).get();
    assert.strictEqual(roomDocAfterPause.data().playback.status, 'paused', 'Room state must be paused');
    assert.strictEqual(roomDocAfterPause.data().playback.positionMs, 55400, 'Position must be 55400ms');

    // Verify Alice's audio element received the pause event!
    assert.strictEqual(clientA.mockAudio.paused, true, "Alice audio element must be paused by Bob's broadcast");

    // Alice seeks to 120.0s
    await jamA.broadcastSeek(120.0);
    const roomDocAfterSeek = await sharedDb.collection('jams').doc(roomCode).get();
    assert.strictEqual(roomDocAfterSeek.data().playback.positionMs, 120000, 'Position must be updated to 120000ms');

    // Verify Bob's audio element received the seek position!
    assert.strictEqual(clientB.mockAudio.currentTime, 120.0, "Bob audio element must receive Alice's seek to 120.0s");

    jamA.cleanup();
    jamB.cleanup();
    console.log(' -> PASSED: Universal control actions propagate across multiple participants deterministically.');
  }

  // ----------------------------------------------------------------------------
  // TEST 8: SINGLE-WRITER TRACK ADVANCE
  // ----------------------------------------------------------------------------
  {
    console.log('[Test 8] Testing Single-Writer Track-End Queue Advance...');
    const sharedDb = new MockFirestore();
    const host = createSandbox('host_charlie', sharedDb);
    const guest = createSandbox('guest_dave', sharedDb);

    const jamHost = host.sandbox.window.AetherJam;
    const jamGuest = guest.sandbox.window.AetherJam;

    await jamHost.createJam();
    const code = jamHost.jamCode;
    await jamGuest.joinJam(code);

    const queue = [
      { id: 'song_1', title: 'First Song', duration: '3:00' },
      { id: 'song_2', title: 'Second Song', duration: '3:00' }
    ];
    await sharedDb.collection('jams').doc(code).update({
      queue: queue,
      currentQueueIndex: 0,
      'playback.trackRef': queue[0]
    });

    assert.strictEqual(jamHost.isDesignatedAdvanceLeader(), true, 'Host must be designated advance leader');
    assert.strictEqual(jamGuest.isDesignatedAdvanceLeader(), false, 'Guest must NOT be designated advance leader');

    // Guest attempts track advance -> should be rejected
    await jamGuest.advanceTrackOnEnd('song_1');
    const docAfterGuest = await sharedDb.collection('jams').doc(code).get();
    assert.strictEqual(docAfterGuest.data().currentQueueIndex, 0, 'Guest must not advance queue');

    // Host advances track -> advances queue to song_2
    await jamHost.advanceTrackOnEnd('song_1');
    const docAfterHost = await sharedDb.collection('jams').doc(code).get();
    assert.strictEqual(docAfterHost.data().currentQueueIndex, 1, 'Host must advance queue to next track');
    assert.strictEqual(docAfterHost.data().playback.trackRef.id, 'song_2', 'Playback must switch to song_2');

    jamHost.cleanup();
    jamGuest.cleanup();
    console.log(' -> PASSED: Single-writer leader election prevents duplicate queue advance.');
  }

  // ----------------------------------------------------------------------------
  // TEST 9: HOST DEPARTURE AND MEMBER HANDOVER (NO FIRESTORE INVALID ARG ERROR)
  // ----------------------------------------------------------------------------
  {
    console.log('[Test 9] Testing Host Departure and Handover without Firestore error...');
    const sharedDb = new MockFirestore();
    const host = createSandbox('host_1', sharedDb);
    const guest1 = createSandbox('guest_1', sharedDb);
    const guest2 = createSandbox('guest_2', sharedDb);

    const jamHost = host.sandbox.window.AetherJam;
    const jamG1 = guest1.sandbox.window.AetherJam;
    const jamG2 = guest2.sandbox.window.AetherJam;

    await jamHost.createJam();
    const code = jamHost.jamCode;
    await jamG1.joinJam(code);
    await jamG2.joinJam(code);

    // Host leaves room -> must NOT throw InvalidArgumentError
    let leaveError = null;
    try {
      await jamHost.leaveJam(false);
    } catch (e) {
      leaveError = e;
    }
    assert.strictEqual(leaveError, null, 'Host leave must execute cleanly without Firestore update payload conflict');

    const roomDoc = await sharedDb.collection('jams').doc(code).get();
    assert.strictEqual(roomDoc.data().hostId, 'guest_1', 'Next member must be promoted to new hostId');
    assert.strictEqual(roomDoc.data().members['host_1'], undefined, 'Leaving host must be removed from members');
    assert.strictEqual(roomDoc.data().members['guest_1'].isHost, true, 'Promoted member must have isHost=true');

    jamG1.cleanup();
    jamG2.cleanup();
    console.log(' -> PASSED: Host handover promoted remaining member cleanly without Firestore errors.');
  }

  // ----------------------------------------------------------------------------
  // TEST 10: SHARED QUEUE SYNCHRONIZATION (ADD, REMOVE, REORDER)
  // ----------------------------------------------------------------------------
  {
    console.log('[Test 10] Testing Shared Queue Synchronization (Add, Remove, Reorder)...');
    const sharedDb = new MockFirestore();
    const clientA = createSandbox('user_q1', sharedDb);
    const clientB = createSandbox('user_q2', sharedDb);

    const jamA = clientA.sandbox.window.AetherJam;
    const jamB = clientB.sandbox.window.AetherJam;

    await jamA.createJam();
    const code = jamA.jamCode;
    await jamB.joinJam(code);

    // 1. Add to queue
    const extraSong = { id: 'extra_1', title: 'Extra Track', artist: 'Artist X', duration: '3:30' };
    await jamB.addToQueue(extraSong);

    const docAfterAdd = await sharedDb.collection('jams').doc(code).get();
    const qAfterAdd = docAfterAdd.data().queue;
    assert.strictEqual(qAfterAdd.some(t => t.id === 'extra_1'), true, 'Extra track must be in shared queue');

    // 2. Remove from queue
    await jamA.removeFromQueue(qAfterAdd.length - 1);
    const docAfterRemove = await sharedDb.collection('jams').doc(code).get();
    assert.strictEqual(docAfterRemove.data().queue.some(t => t.id === 'extra_1'), false, 'Extra track must be removed');

    // 3. Reorder queue
    const t1 = { id: 't1', title: 'T1' };
    const t2 = { id: 't2', title: 'T2' };
    await jamA.broadcastQueue([t1, t2], 0);
    await jamA.reorderQueue(0, 1);
    const docAfterReorder = await sharedDb.collection('jams').doc(code).get();
    assert.strictEqual(docAfterReorder.data().queue[0].id, 't2', 'Reordered queue must place t2 first');

    jamA.cleanup();
    jamB.cleanup();
    console.log(' -> PASSED: Shared queue add, remove, and reorder synchronized across room.');
  }

  // ----------------------------------------------------------------------------
  // TEST 11: RESYNC ON STREAM LOAD FAILURE
  // ----------------------------------------------------------------------------
  {
    console.log('[Test 11] Testing Resync on Stream Load Failure / Error Recovery...');
    const { sandbox, mockAudio } = createSandbox('resync_user');
    const jam = sandbox.window.AetherJam || sandbox.AetherJam;

    jam.isActive = true;
    jam.currentPlayback = {
      trackRef: { id: 'remote_song', title: 'Remote Song', artist: 'Artist', duration: '3:00' },
      status: 'playing',
      positionMs: 25000,
      anchorTime: 1000000
    };
    jam.sharedQueue = [jam.currentPlayback.trackRef];
    jam.currentQueueIndex = 0;

    // Simulate audio error / uninitialized track
    mockAudio.error = { code: 4, message: 'Format error' };
    sandbox.state.currentSong = null;

    let reloadedTrack = null;
    sandbox.window.AetherPlayer.playTrack = (song) => {
      reloadedTrack = song;
      mockAudio.error = null;
      mockAudio.src = 'https://stream.example.com/fresh.mp3';
      sandbox.state.currentSong = song;
    };

    jam.resync();

    assert.strictEqual(reloadedTrack && reloadedTrack.id, 'remote_song', 'Resync must reload track when audio is in error state');
    assert.strictEqual(jam._syncStatus, 'in_sync', 'Sync status must return to in_sync');

    jam.cleanup();
    console.log(' -> PASSED: Resync on stream load failure reloads remote track cleanly.');
  }

  // ----------------------------------------------------------------------------
  // TEST 12: SECURITY & URL SANITIZATION
  // ----------------------------------------------------------------------------
  {
    console.log('[Test 12] Testing Security & Avatar URL Sanitization...');
    const { sandbox } = createSandbox('security_tester');
    const jam = sandbox.window.AetherJam || sandbox.AetherJam;

    // 1. Test Track Sanitizer (Must strip stream URLs)
    const dirtyTrack = {
      id: 'song_secure',
      title: '<b>Test</b>',
      artist: 'Artist',
      url: 'https://secret.stream.url/audio.mp3',
      streamUrl: 'https://secret.stream.url/audio.mp3',
      audioUrl: 'https://secret.stream.url/audio.mp3'
    };
    const cleanTrack = jam.sanitizeTrack(dirtyTrack);
    assert.strictEqual(cleanTrack.url, undefined, 'Sanitized track must not contain url');
    assert.strictEqual(cleanTrack.streamUrl, undefined, 'Sanitized track must not contain streamUrl');
    assert.strictEqual(cleanTrack.audioUrl, undefined, 'Sanitized track must not contain audioUrl');

    // 2. Test Avatar Sanitization
    jam.participants = [
      { id: 'u1', name: 'Safe User', avatar: 'https://example.com/pic.jpg', isHost: true },
      { id: 'u2', name: 'Malicious User', avatar: 'javascript:alert(1)', isHost: false }
    ];

    let renderedHtml = '';
    sandbox.document.getElementById = (id) => {
      if (id === 'jamParticipantsList') {
        return {
          innerHTML: '',
          appendChild: (el) => { renderedHtml += el.innerHTML; }
        };
      }
      return { style: {}, textContent: '', classList: { add: () => {}, remove: () => {} } };
    };

    jam.updateParticipantsUI();
    assert.strictEqual(renderedHtml.includes('javascript:alert(1)'), false, 'Malicious javascript: avatar URL must be stripped');
    assert.strictEqual(renderedHtml.includes('https://example.com/pic.jpg'), true, 'Safe avatar URL must be preserved');

    jam.cleanup();
    console.log(' -> PASSED: Security rules and XSS protections verified.');
  }

  // ----------------------------------------------------------------------------
  // TEST 13: LISTENER & TIMER CLEANUP ON LEAVE
  // ----------------------------------------------------------------------------
  {
    console.log('[Test 13] Testing Detach of all Listeners and Timers on Leave...');
    const { sandbox, mockAudio } = createSandbox('cleanup_test');
    const jam = sandbox.window.AetherJam || sandbox.AetherJam;

    jam.isActive = true;
    jam.jamCode = 'ROOM1234';
    jam._heartbeatTimer = setInterval(() => {}, 1000);
    jam._driftCheckTimer = setInterval(() => {}, 1000);
    jam._clockSyncTimer = setInterval(() => {}, 1000);
    jam._savedDjTransitionEnabled = true;
    jam._onReadyCleanup = () => {};
    mockAudio.playbackRate = 1.03;

    jam.cleanup();

    assert.strictEqual(jam._heartbeatTimer, null, '_heartbeatTimer must be cleared');
    assert.strictEqual(jam._driftCheckTimer, null, '_driftCheckTimer must be cleared');
    assert.strictEqual(jam._clockSyncTimer, null, '_clockSyncTimer must be cleared');
    assert.strictEqual(jam._onReadyCleanup, null, '_onReadyCleanup must be cleared');
    assert.strictEqual(mockAudio.playbackRate, 1.0, 'playbackRate must be restored to 1.0');
    assert.strictEqual(sandbox.state.djTransitionEnabled, true, 'DJ transition enabled state must be restored');

    console.log(' -> PASSED: Complete teardown and resource cleanup verified.');
  }

  // ----------------------------------------------------------------------------
  // TEST 14: SINGLE PLAYTRACK ON CONNECT + NO HEARTBEAT RE-APPLY + NO CLOCK SKEW HIJACK
  // ----------------------------------------------------------------------------
  {
    console.log('[Test 14] Testing Connect single-play, heartbeat isolation, and clock-skew resilience...');
    const sharedDb = new MockFirestore();
    const host = createSandbox('host_conn', sharedDb);
    const guest = createSandbox('guest_conn', sharedDb);

    // Simulate 120-second clock skew on guest vs server
    sharedDb.serverTime = 1700000120000;
    host.sandbox.Date.now = () => 1700000120000;
    guest.sandbox.Date.now = () => 1700000000000; // 120s behind!

    const jamH = host.sandbox.window.AetherJam;
    const jamG = guest.sandbox.window.AetherJam;

    host.sandbox.state.isPlaying = true;
    host.sandbox.state.playbackPosition = 35;
    await jamH.createJam();
    const code = jamH.jamCode;

    let guestPlayCalls = 0;
    guest.sandbox.window.AetherPlayer.playTrack = (song, idx, start) => {
      guestPlayCalls++;
      guest.sandbox.state.currentSong = song;
      guest.sandbox.state.currentQueueIndex = idx;
      guest.sandbox.state.isPlaying = true;
      guest.mockAudio.currentTime = start || 0;
      guest.mockAudio.paused = false;
    };

    await jamG.joinJam(code);

    // 1. Must call playTrack EXACTLY ONCE on join (not twice from listener + joinJam!)
    assert.strictEqual(guestPlayCalls, 1, 'joinJam must invoke playTrack exactly once, not twice');

    // 2. Host must NOT be treated as stale despite 120s client clock skew
    assert.strictEqual(jamG.participants.some(p => p.id === 'host_conn'), true, 'Host must remain active in participants despite client clock skew');
    assert.strictEqual(jamG.isHost, false, 'Guest must NOT hijack host role on clock skew');

    // 3. Re-joining with same UID must NOT double-increment memberCount
    await jamG.joinJam(code);
    const docAfterRejoin = await sharedDb.collection('jams').doc(code).get();
    assert.strictEqual(docAfterRejoin.data().memberCount, 2, 'Rejoin with same UID must not inflate memberCount');

    // 4. Member heartbeat update (same playback seq) must NOT trigger applyRemoteUpdate on other clients
    let guestApplyCalls = 0;
    const origApply = jamG.applyRemoteUpdate.bind(jamG);
    jamG.applyRemoteUpdate = (...args) => {
      guestApplyCalls++;
      return origApply(...args);
    };
    await sharedDb.collection('jams').doc(code).update({
      'members.host_conn.lastSeen': sharedDb.serverTime + 5000
    });
    assert.strictEqual(guestApplyCalls, 0, 'Pure member heartbeat update must NOT trigger applyRemoteUpdate');

    // 5. Slow buffering (>500ms) must NOT leak aether:seek back to room
    const seqBeforeSeekLeak = (await sharedDb.collection('jams').doc(code).get()).data().playback.seq;
    guest.sandbox.window.dispatchEvent(new guest.sandbox.CustomEvent('aether:seek', { detail: { position: 99 } }));
    await new Promise(r => setTimeout(r, 150));
    const seqAfterSeekLeak = (await sharedDb.collection('jams').doc(code).get()).data().playback.seq;
    assert.strictEqual(seqAfterSeekLeak, seqBeforeSeekLeak, 'Outbound seek must be suppressed while remote load is in flight');

    jamH.cleanup();
    jamG.cleanup();
    console.log(' -> PASSED: Single playTrack on connect, heartbeat isolation, and clock-skew resilience verified.');
  }

  // ----------------------------------------------------------------------------
  // TEST 15: DJ TRANSITIONS LOCKED OFF DURING JAM & RESTORED ON LEAVE
  // ----------------------------------------------------------------------------
  {
    console.log('[Test 15] Testing DJ transitions disabled during Jam and restored on leave...');
    const sharedDb = new MockFirestore();
    const host = createSandbox('host_dj', sharedDb);
    const guest = createSandbox('guest_dj', sharedDb);

    host.sandbox.state.djTransitionEnabled = true;
    guest.sandbox.state.djTransitionEnabled = true;

    let guestUiActiveDuringRestore = null;
    guest.sandbox.AetherDjStudio = {
      closeModal: () => {},
      updateToggleUI: () => { guestUiActiveDuringRestore = guest.sandbox.window.AetherJam.isActive; }
    };
    let hostUiActiveDuringRestore = null;
    host.sandbox.AetherDjStudio = {
      closeModal: () => {},
      updateToggleUI: () => { hostUiActiveDuringRestore = host.sandbox.window.AetherJam.isActive; }
    };

    const jamH = host.sandbox.window.AetherJam;
    const jamG = guest.sandbox.window.AetherJam;

    await jamH.createJam();
    assert.strictEqual(host.sandbox.state.djTransitionEnabled, false, 'Host DJ transitions must be disabled during Jam');

    await jamG.joinJam(jamH.jamCode);
    assert.strictEqual(guest.sandbox.state.djTransitionEnabled, false, 'Guest DJ transitions must be disabled during Jam');

    await jamG.leaveJam(false);
    assert.strictEqual(guest.sandbox.state.djTransitionEnabled, true, 'Guest DJ transitions must restore after leaving Jam');
    assert.strictEqual(guestUiActiveDuringRestore, false, 'Guest DJ UI update must see isActive===false when restoring');

    await jamH.leaveJam(true);
    assert.strictEqual(host.sandbox.state.djTransitionEnabled, true, 'Host DJ transitions must restore after ending Jam');
    assert.strictEqual(hostUiActiveDuringRestore, false, 'Host DJ UI update must see isActive===false when restoring');

    console.log(' -> PASSED: DJ transitions disabled during Jam and cleanly restored on leave.');
  }

  // ----------------------------------------------------------------------------
  // TEST 16: PAUSED JAM JOIN & RESUME AT EXPECTED POSITION + ENDED ROOM CLEANUP
  // ----------------------------------------------------------------------------
  {
    console.log('[Test 16] Testing paused Jam join -> resume position & clean room end...');
    const sharedDb = new MockFirestore();
    const host = createSandbox('host_pause', sharedDb);
    const guest = createSandbox('guest_pause', sharedDb);

    host.sandbox.state.currentSong = { id: 'trk_paused_1', title: 'Paused Song', artist: 'Artist', duration: '4:00', platform: 'youtube' };
    host.sandbox.state.isPlaying = false;
    host.sandbox.state.playbackPosition = 90;

    const jamH = host.sandbox.window.AetherJam;
    const jamG = guest.sandbox.window.AetherJam;

    await jamH.createJam();
    const code = jamH.jamCode;

    // Guest joins while paused -> no audio src loaded yet
    guest.mockAudio.src = '';
    let guestResumedStartTime = null;
    guest.sandbox.window.AetherPlayer.playTrack = (song, idx, startTime) => {
      guestResumedStartTime = startTime;
      guest.sandbox.state.currentSong = song;
      guest.sandbox.state.isPlaying = true;
      guest.mockAudio.src = '/api/stream/proxy?id=' + song.id;
      guest.mockAudio.paused = false;
      guest.mockAudio.currentTime = startTime || 0;
    };

    await jamG.joinJam(code);
    assert.strictEqual(guest.sandbox.state.isPlaying, false, 'Guest must remain paused after joining paused Jam');

    // Host resumes playback from 90s
    await jamH.broadcastPlay(host.sandbox.state.currentSong, 90);
    assert(guestResumedStartTime !== null && Math.abs(guestResumedStartTime - 90) < 1.5, 'Guest resuming from paused Jam must start at ~90s, not 0s');

    // Host ends Jam -> guest cleans up without leaving isActive true
    await jamH.leaveJam(true);
    assert.strictEqual(jamG.isActive, false, 'Guest must cleanly deactivate when host ends Jam');

    console.log(' -> PASSED: Paused Jam join/resume position and ended-room cleanup verified.');
  }

  // ----------------------------------------------------------------------------
  // TEST 17: CALLING createJam() WHILE ALREADY ACTIVE (REGRESSION FOR TDZ ReferenceError)
  // ----------------------------------------------------------------------------
  {
    console.log('[Test 17] Testing createJam() while already in an active Jam...');
    const sharedDb = new MockFirestore();
    const userA = createSandbox('user_recreate_a', sharedDb);
    const userB = createSandbox('user_recreate_b', sharedDb);

    const jamA = userA.sandbox.window.AetherJam;
    const jamB = userB.sandbox.window.AetherJam;

    // 1. Host creates first Jam, guest joins
    await jamA.createJam();
    const firstCode = jamA.jamCode;
    assert.ok(firstCode && firstCode.length >= 8, 'First Jam room should be created');
    await jamB.joinJam(firstCode);

    // 2. Host calls createJam() again while active -> must cleanly leave first room & create a new one without ReferenceError
    await jamA.createJam();
    const secondCode = jamA.jamCode;
    assert.ok(secondCode && secondCode.length >= 8, 'Second Jam room should be created');
    assert.notStrictEqual(secondCode, firstCode, 'Second Jam room should have a fresh room code');
    assert.strictEqual(jamA.isActive, true, 'User A must remain active in the new Jam');
    assert.strictEqual(jamA.isHost, true, 'User A must be host of the new Jam');

    // First room should have handed over host to userB
    const firstRoomDoc = await sharedDb.collection('jams').doc(firstCode).get();
    assert.strictEqual(firstRoomDoc.exists, true, 'First room should still exist with remaining guest');
    assert.strictEqual(firstRoomDoc.data().hostId, 'user_recreate_b', 'Remaining guest should become host of first room');

    // 3. Guest also calls createJam() while active in first room -> leaves first room (deleting it since empty) & creates new room
    await jamB.createJam();
    const thirdCode = jamB.jamCode;
    assert.ok(thirdCode && thirdCode.length >= 8, 'Guest calling createJam() while active must create new room');
    assert.notStrictEqual(thirdCode, firstCode, 'New room code must differ from left room');
    assert.strictEqual(jamB.isActive, true, 'User B must be active in new Jam');
    assert.strictEqual(jamB.isHost, true, 'User B must be host of new Jam');
    const firstRoomAfterAllLeft = await sharedDb.collection('jams').doc(firstCode).get();
    assert.strictEqual(firstRoomAfterAllLeft.exists, false, 'Empty first room should be deleted after last member leaves');

    // 4. Edge case: isActive=true with missing jamCode should still recover cleanly without throwing
    jamA.isActive = true;
    jamA.jamCode = null;
    await jamA.createJam();
    assert.strictEqual(jamA.isActive, true, 'createJam() with isActive=true and null jamCode should recover cleanly');
    assert.ok(jamA.jamCode && jamA.jamCode.length >= 8, 'Recovered createJam() should produce a valid jamCode');

    // 5. Edge case: joinJam() with isActive=true and null jamCode cleans up stale state before joining
    const targetCode = jamA.jamCode;
    jamB.isActive = true;
    jamB.jamCode = null;
    await jamB.joinJam(targetCode);
    assert.strictEqual(jamB.isActive, true, 'joinJam() with isActive=true and null jamCode should join cleanly');
    assert.strictEqual(jamB.jamCode, targetCode, 'joinJam() should attach to target room code');

    jamA.cleanup();
    jamB.cleanup();
    console.log(' -> PASSED: Calling createJam() while already active cleanly leaves previous Jam and creates new room.');
  }

  // ----------------------------------------------------------------------------
  // TEST 18: HOST MUST NOT SELF-SEEK & UNRESOLVED ANCHOR MUST NOT LOOP GUEST
  // ----------------------------------------------------------------------------
  {
    console.log('[Test 18] Testing Host no-self-seek, unresolved anchorTime guard, and YT IFrame getLocalCurrentTime...');
    const { sandbox, mockAudio } = createSandbox('host_no_loop');
    const jam = sandbox.window.AetherJam || sandbox.AetherJam;

    // 1. Host must NEVER self-seek or nudge playbackRate in checkDrift()
    jam.isActive = true;
    jam.isHost = true;
    jam.currentPlayback = {
      status: 'playing',
      positionMs: 0,
      anchorTime: null
    };
    mockAudio.currentTime = 12.0;
    mockAudio.readyState = 4;
    let hostSeekCalled = false;
    sandbox.window.AetherPlayer.seek = () => { hostSeekCalled = true; };

    const hostDriftRes = jam.checkDrift();
    assert.strictEqual(hostDriftRes.action, 'none', 'Host checkDrift() must return action="none" and never self-seek');
    assert.strictEqual(hostSeekCalled, false, 'Host must NEVER call seek on itself during checkDrift()');

    // 2. Guest with unresolved anchorTime (null) must pause drift check instead of looping back to positionMs
    jam.isHost = false;
    jam.currentPlayback = {
      status: 'playing',
      positionMs: 0,
      anchorTime: null
    };
    mockAudio.currentTime = 12.0;
    let guestSeekCalled = false;
    sandbox.window.AetherPlayer.seek = () => { guestSeekCalled = true; };

    const guestNullAnchorRes = jam.checkDrift();
    assert.strictEqual(guestNullAnchorRes.action, 'paused', 'Guest must pause drift check when anchorTime is unresolved');
    assert.strictEqual(guestSeekCalled, false, 'Guest must NOT hard-seek back to 0:00 when anchorTime is null');

    // 3. applyRemoteUpdate with unresolved anchorTime must NOT hard-seek playing client back to positionMs
    sandbox.state.currentSong = { id: 'track_1', title: 'Song 1', artist: 'Artist 1', duration: '3:00' };
    sandbox.state.isPlaying = true;
    jam.applyRemoteUpdate({
      playback: {
        trackRef: { id: 'track_1', title: 'Song 1', artist: 'Artist 1', duration: '3:00' },
        status: 'playing',
        positionMs: 0,
        anchorTime: null,
        seq: 2,
        updatedBy: 'other_user'
      }
    }, false);
    assert.strictEqual(guestSeekCalled, false, 'applyRemoteUpdate must NOT seek back to 0 when anchorTime is null');

    // 4. getLocalCurrentTime() must read ytPlayer when currentPlaybackType === 'youtube' even if audio.src is empty
    mockAudio.src = '';
    mockAudio.currentTime = 0;
    sandbox.state.currentPlaybackType = 'youtube';
    sandbox.ytPlayer = { getCurrentTime: () => 42.5 };
    assert.strictEqual(jam.getLocalCurrentTime(), 42.5, 'getLocalCurrentTime must read ytPlayer when currentPlaybackType is youtube');

    // Non-finite ytPlayer.getCurrentTime() falls back cleanly without NaN
    sandbox.ytPlayer = { getCurrentTime: () => undefined, getPlayerState: () => 3 };
    sandbox.state.playbackPosition = 19.0;
    assert.strictEqual(jam.getLocalCurrentTime(), 19.0, 'getLocalCurrentTime must fall back to state.playbackPosition when ytPlayer returns undefined');

    // 5. Guest checkDrift() must pause when ytPlayer is buffering or stream recovery is active
    jam.isHost = false;
    jam.currentPlayback = {
      status: 'playing',
      positionMs: 0,
      anchorTime: Date.now() - 25000
    };
    const ytBufRes = jam.checkDrift();
    assert.strictEqual(ytBufRes.action, 'paused', 'checkDrift must pause while YouTube IFrame is buffering');

    sandbox.state.currentPlaybackType = 'audio';
    sandbox.state._isRecoveringStream = true;
    const recRes = jam.checkDrift();
    assert.strictEqual(recRes.action, 'paused', 'checkDrift must pause while local stream recovery is in progress');
    sandbox.state._isRecoveringStream = false;

    jam.cleanup();
    console.log(' -> PASSED: Host no-self-seek, unresolved anchorTime guard, and YT IFrame time tracking verified.');
  }

  console.log('\n============================================================');
  console.log('ALL 18 AETHER JAM VERIFICATION TESTS PASSED SUCCESSFULLY!');
  console.log('============================================================\n');

  process.exit(0);
}

runAllTests().catch(err => {
  console.error('\nTest Suite Failed with Error:', err);
  process.exit(1);
});
