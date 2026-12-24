const assert = require('assert');
const fs = require('fs');
const vm = require('vm');

// ============================================================================
// MOCK ENVIRONMENT FOR REAL BROWSER ENGINE EXECUTION IN NODE.JS
// ============================================================================

class MockAudioParam {
  constructor(initialValue = 0) {
    this.value = initialValue;
    this.scheduledCalls = [];
    this.curve = null;
  }
  setValueAtTime(val, time) {
    this.value = val;
    this.scheduledCalls.push({ method: 'setValueAtTime', val, time });
  }
  setTargetAtTime(target, time, timeConstant) {
    this.value = target;
    this.scheduledCalls.push({ method: 'setTargetAtTime', target, time, timeConstant });
  }
  cancelScheduledValues(time) {
    this.scheduledCalls.push({ method: 'cancelScheduledValues', time });
  }
  setValueCurveAtTime(values, time, duration) {
    this.scheduledCalls.push({ method: 'setValueCurveAtTime', values, time, duration });
    this.curve = values;
  }
}

class MockAudioNode {
  constructor() {
    this.connectedTo = [];
  }
  connect(dest) {
    this.connectedTo.push(dest);
    return dest;
  }
  disconnect() {
    this.connectedTo = [];
  }
}

class MockGainNode extends MockAudioNode {
  constructor() {
    super();
    this.gain = new MockAudioParam(1.0);
  }
}

class MockBiquadFilterNode extends MockAudioNode {
  constructor() {
    super();
    this.type = 'lowpass';
    this.frequency = new MockAudioParam(350);
    this.gain = new MockAudioParam(0);
    this.Q = new MockAudioParam(1.0);
  }
}

class MockDynamicsCompressorNode extends MockAudioNode {
  constructor() {
    super();
    this.threshold = new MockAudioParam(-1.0);
    this.knee = new MockAudioParam(3.0);
    this.ratio = new MockAudioParam(20.0);
    this.attack = new MockAudioParam(0.002);
    this.release = new MockAudioParam(0.1);
  }
}

class MockAudioContext {
  constructor() {
    this.currentTime = 0;
    this.state = 'running';
    this.destination = new MockAudioNode();
  }
  createGain() { return new MockGainNode(); }
  createBiquadFilter() { return new MockBiquadFilterNode(); }
  createDynamicsCompressor() { return new MockDynamicsCompressorNode(); }
  createMediaElementSource(el) { return new MockAudioNode(); }
  resume() { this.state = 'running'; return Promise.resolve(); }
  suspend() { this.state = 'suspended'; return Promise.resolve(); }
}

class MockAudio {
  constructor() {
    this.src = '';
    this.currentTime = 0;
    this.paused = true;
    this.volume = 1.0;
    this.crossOrigin = '';
    this.preload = '';
    this.eventListeners = {};
  }
  addEventListener(evt, fn) {
    this.eventListeners[evt] = this.eventListeners[evt] || [];
    this.eventListeners[evt].push(fn);
  }
  removeEventListener(evt, fn) {
    if (this.eventListeners[evt]) {
      this.eventListeners[evt] = this.eventListeners[evt].filter(f => f !== fn);
    }
  }
  play() {
    this.paused = false;
    return Promise.resolve();
  }
  pause() {
    this.paused = true;
  }
  load() {}
  removeAttribute(attr) {
    if (attr === 'src') this.src = '';
  }
}

const mockElement = () => ({
  addEventListener: () => {},
  removeEventListener: () => {},
  classList: { add: () => {}, remove: () => {}, contains: () => false, toggle: () => {} },
  style: { setProperty: () => {} },
  appendChild: () => {},
  setAttribute: () => {},
  getAttribute: () => '',
  getContext: () => null,
  querySelector: () => null,
  querySelectorAll: () => []
});

const listeners = {};
const sandbox = {
  console,
  setTimeout,
  clearTimeout,
  setInterval,
  clearInterval,
  Float32Array,
  Math,
  JSON,
  Date,
  Array,
  Object,
  Set,
  Map,
  Audio: MockAudio,
  AudioContext: MockAudioContext,
  webkitAudioContext: MockAudioContext,
  fetch: (url, opts) => Promise.resolve({ ok: true, status: 200, json: () => Promise.resolve([]) }),
  window: {},
  module: { exports: {} },
  exports: {},
  addEventListener: (t, fn) => { listeners[t] = listeners[t] || []; listeners[t].push(fn); },
  removeEventListener: () => {},
  dispatchEvent: (evt) => {
    (listeners[evt.type] || []).forEach(fn => fn(evt));
    return true;
  },
  document: {
    hidden: false,
    visibilityState: 'visible',
    addEventListener: () => {},
    removeEventListener: () => {},
    dispatchEvent: () => true,
    getElementById: () => mockElement(),
    querySelector: () => mockElement(),
    querySelectorAll: () => [],
    createElement: () => mockElement(),
    createDocumentFragment: () => mockElement(),
    body: mockElement()
  },
  navigator: { userAgent: 'node', onLine: true },
  location: { href: 'http://localhost:3000' },
  localStorage: { getItem: () => null, setItem: () => {}, removeItem: () => {} },
  CustomEvent: class CustomEvent { constructor(type, detail) { this.type = type; this.detail = detail; } }
};
sandbox.window = sandbox;
sandbox.global = sandbox;

// Load real public/app.js code directly into sandbox
const appCode = fs.readFileSync('public/app.js', 'utf8');
vm.createContext(sandbox);
vm.runInContext(appCode, sandbox);

// Extract real components from app.js execution
const AetherAudioEngine = sandbox.AetherAudioEngine || sandbox.window.AetherAudioEngine;
const AetherPlaybackStateMachine = sandbox.AetherPlaybackStateMachine || sandbox.window.AetherPlaybackStateMachine;
const PlaybackState = sandbox.PlaybackState || sandbox.window.PlaybackState;
const AetherPreviewController = sandbox.AetherPreviewController || sandbox.window.AetherPreviewController;
const state = sandbox.window.state || sandbox.state;
const playNext = sandbox.playNext || sandbox.window.playNext;
const togglePlayPause = sandbox.togglePlayPause || sandbox.window.togglePlayPause;
const seekToPercentage = sandbox.seekToPercentage || sandbox.window.seekToPercentage;

assert(state, 'state must be exported from app.js');
assert(playNext, 'Real playNext must be imported from app.js');
assert(togglePlayPause, 'Real togglePlayPause must be imported from app.js');
assert(seekToPercentage, 'Real seekToPercentage must be imported from app.js');

assert(AetherAudioEngine, 'Real AetherAudioEngine must be imported from app.js');
assert(AetherPlaybackStateMachine, 'Real AetherPlaybackStateMachine must be imported from app.js');
assert(PlaybackState, 'Real PlaybackState must be imported from app.js');
assert(AetherPreviewController, 'Real AetherPreviewController must be imported from app.js');

console.log('=== RUNNING REAL AETHER ENGINE TEST SUITE ===');

// ============================================================================
// TEST 1: Real Equal-Power Crossfade Math & DSP Automation
// ============================================================================
console.log('\n[Test 1] Testing Real Equal-Power Crossfade curves from AetherAudioEngine...');
AetherAudioEngine.init();
assert.strictEqual(AetherAudioEngine.initialized, true, 'Engine must initialize');
assert.strictEqual(AetherAudioEngine.activeDeckId, 'A', 'Default active deck must be A');
assert.strictEqual(AetherAudioEngine.deckA.gainNode.gain.value, 1.0, 'Deck A initial gain must be 1.0');
assert.strictEqual(AetherAudioEngine.deckB.gainNode.gain.value, 0.0, 'Deck B initial gain must be 0.0');

// Execute real crossfade
AetherAudioEngine.executeCrossfade({ duration: 8, curveType: 'equal_power' });
const outCurve = AetherAudioEngine.deckA.gainNode.gain.curve;
const inCurve = AetherAudioEngine.deckB.gainNode.gain.curve;

assert(outCurve && inCurve, 'executeCrossfade must schedule Float32Array curves');
assert.strictEqual(outCurve.length, 60, 'Crossfade curve should contain 60 steps');
assert.strictEqual(inCurve.length, 60, 'Crossfade curve should contain 60 steps');

for (let i = 0; i < 60; i++) {
  const sumOfSquares = Math.pow(outCurve[i], 2) + Math.pow(inCurve[i], 2);
  assert(Math.abs(sumOfSquares - 1.0) < 0.0001, `Equal power law violated at step ${i}: ${sumOfSquares}`);
}
assert.strictEqual(outCurve[0], 1.0, 'Outgoing starts at 1.0');
assert.strictEqual(inCurve[0], 0.0, 'Incoming starts at 0.0');
assert(outCurve[59] < 0.0001, 'Outgoing ends at 0.0');
assert(inCurve[59] >= 0.9999, 'Incoming ends at 1.0');
console.log(' -> PASSED: Real AudioEngine generates verified equal-power curves (0dB acoustic dip)');

// ============================================================================
// TEST 2: Real Playback State Machine Transitions & Invariants
// ============================================================================
console.log('\n[Test 2] Testing Real AetherPlaybackStateMachine transitions...');
AetherPlaybackStateMachine.current = PlaybackState.IDLE;

AetherPlaybackStateMachine.transition(PlaybackState.LOADING);
assert.strictEqual(AetherPlaybackStateMachine.current, PlaybackState.LOADING);

AetherPlaybackStateMachine.transition(PlaybackState.PLAYING);
assert.strictEqual(AetherPlaybackStateMachine.current, PlaybackState.PLAYING);

AetherPlaybackStateMachine.transition(PlaybackState.BUFFERING);
assert.strictEqual(AetherPlaybackStateMachine.current, PlaybackState.BUFFERING);

AetherPlaybackStateMachine.transition(PlaybackState.PLAYING);
assert.strictEqual(AetherPlaybackStateMachine.current, PlaybackState.PLAYING);

AetherPlaybackStateMachine.transition(PlaybackState.PAUSED);
assert.strictEqual(AetherPlaybackStateMachine.current, PlaybackState.PAUSED);

AetherPlaybackStateMachine.transition(PlaybackState.PLAYING);
assert.strictEqual(AetherPlaybackStateMachine.current, PlaybackState.PLAYING);
console.log(' -> PASSED: State machine transitions valid and non-blocking');

// ============================================================================
// TEST 3: Skip During An Active Transition
// ============================================================================
console.log('\n[Test 3] Testing Skip during an active crossfade transition using real playNext()...');
AetherAudioEngine.activeDeckId = 'A';
state.playQueue = [
  { id: 'song1', title: 'Track 1', artist: 'Artist 1', duration: '3:00' },
  { id: 'song2', title: 'Track 2', artist: 'Artist 2', duration: '3:00' }
];
state.currentQueueIndex = 0;
state.currentSong = state.playQueue[0];
state.isPlaying = true;
state.skippedTrackIds = new Set();
state.skippedArtists = new Set();

AetherAudioEngine.executeCrossfade({ duration: 10, curveType: 'bass_swap' });
assert(AetherAudioEngine.crossfadeTimer !== null, 'Crossfade timer must be active during transition');

// Trigger real playNext()
playNext();

assert.strictEqual(AetherAudioEngine.crossfadeTimer, null, 'Crossfade timer must be cleared immediately on skip');
assert.strictEqual(AetherAudioEngine.deckA.gainNode.gain.value, 1.0, 'Active Deck A gain snapped back to 1.0');
assert.strictEqual(AetherAudioEngine.deckB.gainNode.gain.value, 0.0, 'Inactive Deck B silenced to 0.0');
assert(state.skippedTrackIds.has('song1'), 'Manually skipped song recorded in skippedTrackIds');
assert(state.skippedArtists.has('Artist 1'), 'Manually skipped artist recorded in skippedArtists');
console.log(' -> PASSED: Real playNext() cleanly cancels ongoing transition and records negative signals');

// ============================================================================
// TEST 4: Pause During An Active Transition
// ============================================================================
console.log('\n[Test 4] Testing Pause during an active crossfade transition using real togglePlayPause()...');
AetherAudioEngine.activeDeckId = 'A';
state.currentSong = { id: 'song1', title: 'Track 1', artist: 'Artist 1', duration: '3:00' };
state.isPlaying = true;
AetherPlaybackStateMachine.transition(PlaybackState.PLAYING);
AetherAudioEngine.executeCrossfade({ duration: 10, curveType: 'equal_power' });
assert(AetherAudioEngine.crossfadeTimer !== null, 'Crossfade timer must be active');

// Call real togglePlayPause()
togglePlayPause();

assert.strictEqual(state.isPlaying, false, 'State isPlaying must be false');
assert.strictEqual(AetherPlaybackStateMachine.current, PlaybackState.PAUSED, 'State must transition to PAUSED');
assert.strictEqual(AetherAudioEngine.crossfadeTimer, null, 'Crossfade timer must be cleared on pause');
assert.strictEqual(AetherAudioEngine.deckA.audio.paused, true, 'Deck A audio must be paused');
assert.strictEqual(AetherAudioEngine.deckB.audio.paused, true, 'Deck B audio must be paused');
console.log(' -> PASSED: Real togglePlayPause() halts audio on both decks and clears crossfade timer cleanly');

// ============================================================================
// TEST 5: Seek During An Active Transition
// ============================================================================
console.log('\n[Test 5] Testing Seek during an active crossfade transition using real seekToPercentage()...');
state.duration = 200;
state.isExecutingTransition = true;
AetherAudioEngine.executeCrossfade({ duration: 10, curveType: 'equal_power' });
assert(AetherAudioEngine.crossfadeTimer !== null, 'Crossfade timer must be active');

// Call real seekToPercentage(0.6)
seekToPercentage(0.6);

assert.strictEqual(state.playbackPosition, 120, 'Position must be 60% of 200s = 120s');
assert.strictEqual(AetherAudioEngine.crossfadeTimer, null, 'Crossfade timer must be cleared on seek');
assert(AetherAudioEngine.deckA.gainNode && AetherAudioEngine.deckB.gainNode, 'Audio graphs remain intact');
console.log(' -> PASSED: Real seekToPercentage() moves playhead, cancels ongoing transition, and preserves DSP graph');

// ============================================================================
// TEST 6: Preview Spam Protection & Volume Ducking Coherence
// ============================================================================
console.log('\n[Test 6] Testing Preview Spam protection (rapid trigger requests)...');
state.isPlaying = true;
state.volume = 80;
AetherPlaybackStateMachine.transition(PlaybackState.PLAYING);

// Trigger 5 rapid preview calls in immediate sequence
const previewUrls = [
  'https://cdn.example.com/prev1.mp3',
  'https://cdn.example.com/prev2.mp3',
  'https://cdn.example.com/prev3.mp3',
  'https://cdn.example.com/prev4.mp3',
  'https://cdn.example.com/prev5.mp3'
];

for (const url of previewUrls) {
  AetherPreviewController.playPreview(url, { title: 'Spam Track', artist: 'Spam Artist' });
  assert.strictEqual(AetherPlaybackStateMachine.current, PlaybackState.PREVIEWING, 'State should be PREVIEWING');
  assert.strictEqual(AetherPreviewController.isDucked, true, 'Volume must be ducked');
}

// Master volume should only have saved original volume once, not compounding ducked values
assert.strictEqual(AetherPreviewController.savedMainVolume, 0.8, 'Saved main volume must remain original 0.8');
assert.strictEqual(AetherPreviewController.activePreviewUrl, 'https://cdn.example.com/prev5.mp3', 'Last preview URL must be active');

// Stop preview and verify volume & state restoration
AetherPreviewController.stopPreview();
assert.strictEqual(AetherPreviewController.isDucked, false, 'Ducking must be released');
assert.strictEqual(AetherPreviewController.activePreviewUrl, null, 'Active preview url cleared');
assert.strictEqual(AetherPlaybackStateMachine.current, PlaybackState.PLAYING, 'State machine must restore to PLAYING');
console.log(' -> PASSED: Rapid preview spam handles single ducking invariant and restores cleanly');

// ============================================================================
// TEST 7: Preview During A Crossfade
// ============================================================================
console.log('\n[Test 7] Testing Preview during an active crossfade...');
state.isPlaying = true;
state.volume = 75;
AetherPlaybackStateMachine.transition(PlaybackState.PLAYING);

// Deck A -> Deck B crossfade running
AetherAudioEngine.executeCrossfade({ duration: 12, curveType: 'equal_power' });
assert(AetherAudioEngine.crossfadeTimer !== null, 'Crossfade is actively running');

// Preview starts in the middle of the crossfade
AetherPreviewController.playPreview('https://cdn.example.com/crossfade_preview.mp3', { title: 'Crossfade Preview' });
assert.strictEqual(AetherPreviewController.isDucked, true, 'Master gain ducked for preview');
assert.strictEqual(AetherPlaybackStateMachine.current, PlaybackState.PREVIEWING, 'State machine in PREVIEWING');

// Preview ends
AetherPreviewController.stopPreview();
assert.strictEqual(AetherPreviewController.isDucked, false, 'Master gain restored');
assert.strictEqual(AetherPlaybackStateMachine.current, PlaybackState.PLAYING, 'State machine returned to PLAYING');
AetherAudioEngine.cancelCrossfade();
console.log(' -> PASSED: Preview during crossfade ducks master volume and returns cleanly without breaking transitions');

// ============================================================================
// TEST 8: Skip Signal Invariant (Natural Finish vs Manual Skip)
// ============================================================================
console.log('\n[Test 8] Testing Natural track completion does NOT record negative signals...');
state.skippedArtists = new Set();
state.skippedTrackIds = new Set();
state.currentSong = { id: 'good_song_123', title: 'Beloved Song', artist: 'Beloved Artist' };
playNext(true); // Natural completion
assert.strictEqual(state.skippedArtists.has('Beloved Artist'), false, 'Naturally completed artist must NOT be marked skipped');
assert.strictEqual(state.skippedTrackIds.has('good_song_123'), false, 'Naturally completed track must NOT be marked skipped');
console.log(' -> PASSED: Natural track completion preserves clean recommendation signals');

// ============================================================================
// TEST 9: DJ Transition Blocking During Active Jam & Mobile Volume Curve
// ============================================================================
console.log('\n[Test 9] Testing DJ Transition blocking during Jam & 100% unity volume curve...');
sandbox.window.AetherJam = { isActive: true };
state.djTransitionEnabled = true;
const AetherDjStudio = sandbox.AetherDjStudio || sandbox.window.AetherDjStudio;
if (AetherDjStudio) {
  AetherDjStudio.toggleDjTransitionMaster(true);
  assert.strictEqual(state.djTransitionEnabled, false, 'DJ transitions must stay OFF while AetherJam.isActive is true');
}
sandbox.window.AetherJam = { isActive: false };

state.volume = 100;
state.isMuted = false;
sandbox.applyVolume();
assert.strictEqual(AetherAudioEngine.masterGain.gain.value, 1.0, 'Volume 100% must set exact unity gain 1.0');

// Verify mobile detection defaults initial volume to 100% when AndroidAudio is present
sandbox.window.AndroidAudio = {};
assert.strictEqual(sandbox.isMobileDevice(), true, 'AndroidAudio bridge must detect mobile device');
assert.strictEqual(sandbox.getInitialVolume(), 100, 'Mobile initial volume must default to 100%');
delete sandbox.window.AndroidAudio;
console.log(' -> PASSED: DJ transitions blocked during Jam, mobile defaults 100%, and 100% volume yields unity gain 1.0');

// ============================================================================
// TEST 10: iTunes-fallback Spotify track routes via playProxyFallback, not /api/stream/proxy?id=itunes_...
//          & Preview volume restore honors state.volume === 0
// ============================================================================
console.log('\n[Test 10] Testing Spotify iTunes-fallback routing & zero-volume preview restore...');
let searchedUrls = [];
const origFetch = sandbox.fetch;
sandbox.fetch = (url, opts) => {
  searchedUrls.push(String(url));
  if (String(url).includes('/api/search')) {
    return Promise.resolve({
      ok: true,
      status: 200,
      json: () => Promise.resolve([{ id: 'dQw4w9WgXcQ', title: 'Blinding Lights', artist: 'The Weeknd' }])
    });
  }
  return origFetch(url, opts);
};
state.downloadedTrackIds = new Set();
state.smartCacheEnabled = false;
sandbox.playSong({
  id: 'itunes_1488408568',
  title: 'Blinding Lights',
  artist: 'The Weeknd',
  platform: 'spotify',
  isFallback: true,
  duration: '3:20'
}, 0, { silent: true });

setTimeout(async () => {
  assert(
    searchedUrls.some(u => u.includes('/api/search') && u.includes('platform=youtube')),
    'Non-11-char Spotify iTunes fallback track must resolve via /api/search instead of calling stream/proxy?id=itunes_...'
  );
  assert.strictEqual(
    String(AetherAudioEngine.audioElement.src || '').includes('itunes_1488408568'),
    false,
    'Audio src must never be set to /api/stream/proxy?id=itunes_...'
  );

  // Zero-volume preview restore test
  state.volume = 0;
  state.isMuted = false;
  state.isPlaying = true;
  AetherPreviewController.playPreview('https://cdn.example.com/p.mp3', { title: 'Test' });
  AetherPreviewController.stopPreview();
  assert.strictEqual(AetherAudioEngine.masterGain.gain.value, 0, 'Preview stop must restore 0 volume instead of defaulting 0 || 70');
  console.log(' -> PASSED: iTunes-fallback routing and zero-volume preview restore verified');

  // ============================================================================
  // TEST 11: NaN:NaN Time Format Guard & YouTube IFrame / Recovery Position Preservation
  // ============================================================================
  console.log('\n[Test 11] Testing NaN:NaN guard, progress loop fallback, and stream recovery seek...');
  assert.strictEqual(sandbox.formatSeconds(NaN), '0:00', 'formatSeconds(NaN) must return 0:00');
  assert.strictEqual(sandbox.formatSeconds(undefined), '0:00', 'formatSeconds(undefined) must return 0:00');
  assert.strictEqual(sandbox.formatSeconds(null), '0:00', 'formatSeconds(null) must return 0:00');
  assert.strictEqual(sandbox.formatSeconds(-5), '0:00', 'formatSeconds(-5) must return 0:00');
  assert.strictEqual(sandbox.formatSeconds(Infinity), '0:00', 'formatSeconds(Infinity) must return 0:00');
  assert.strictEqual(sandbox.formatSeconds(255), '4:15', 'formatSeconds(255) must return 4:15');

  // Guard seekToPercentage(NaN) and AetherPlayer.seek(NaN)
  state.duration = 255;
  state.playbackPosition = 12;
  seekToPercentage(NaN);
  assert.strictEqual(state.playbackPosition, 12, 'seekToPercentage(NaN) must not overwrite playbackPosition with NaN');
  sandbox.window.AetherPlayer.seek(NaN);
  assert.strictEqual(state.playbackPosition, 12, 'AetherPlayer.seek(NaN) must not overwrite playbackPosition with NaN');

  // Test runSmoothProgressLoop when ytPlayer.getCurrentTime() returns undefined/NaN
  const domElements = {};
  const origGetEl = sandbox.document.getElementById;
  sandbox.document.getElementById = (id) => {
    if (!domElements[id]) domElements[id] = mockElement();
    return domElements[id];
  };
  let ytTimeReads = 0;
  sandbox.__testSetYtTimeReads = () => { ytTimeReads++; };
  vm.runInContext(`
    ytPlayer = {
      getCurrentTime: () => { __testSetYtTimeReads(); return undefined; },
      loadVideoById: () => {},
      playVideo: () => {},
      pauseVideo: () => {},
      stopVideo: () => {},
      setVolume: () => {}
    };
    ytPlayerReady = true;
    cachedPlayerCurrentTimeEl = null;
    cachedMobileNpCurrentTimeEl = null;
    cachedTimelineEl = null;
    cachedMobileTimelineEl = null;
    cachedMiniProgEl = null;
    isUserSeeking = false;
  `, sandbox);
  state.currentPlaybackType = 'youtube';
  state.playbackPosition = 12;
  state.isPlaying = true;
  sandbox.runSmoothProgressLoop();
  assert(ytTimeReads >= 1, 'runSmoothProgressLoop must actually call ytPlayer.getCurrentTime() in youtube mode');
  assert.strictEqual(state.playbackPosition, 12, 'runSmoothProgressLoop must preserve playbackPosition when ytPlayer.getCurrentTime() is undefined');
  assert.strictEqual(domElements['playerCurrentTime'] && domElements['playerCurrentTime'].textContent, '0:12', 'playerCurrentTime must display 0:12 instead of NaN:NaN');

  // Test playYouTubeTrack recovery preserves resume position when seekable expands on canplay
  state._playSeq = (state._playSeq || 0) + 1;
  state.isPlaying = true;
  state.isUserPaused = false;
  state.playbackPosition = 12.5;
  state.duration = 255;
  const deckAudio = AetherAudioEngine.getActiveDeck().audio;
  deckAudio.readyState = 1;
  let seekableEnd = 0;
  deckAudio.seekable = { length: 1, start: () => 0, end: () => seekableEnd };
  deckAudio.currentTime = 0;
  await sandbox.playYouTubeTrack('dQw4w9WgXcQ', 12.5, { silent: true });

  // onloadedmetadata fires while seekableEnd is 0 (< 12.5) -> should wait for canplay instead of losing target 12.5
  deckAudio.duration = 255;
  deckAudio.onloadedmetadata();
  assert.strictEqual(deckAudio.currentTime, 0, 'onloadedmetadata waits when seekable end < pendingSeekTime');

  // Seekable expands and oncanplay fires -> should snap cleanly to 12.5s
  seekableEnd = 30;
  deckAudio.readyState = 3;
  deckAudio.oncanplay();
  assert.strictEqual(deckAudio.currentTime, 12.5, 'oncanplay must apply pendingSeekTime=12.5 once seekable range covers it');

  // Simulate premature EOF at 12.5s -> recovery reloads stream (currentTime resets to 0),
  // progress loop must NOT clobber playbackPosition to 0 while _isRecoveringStream is true
  deckAudio.ended = true;
  const eofPromise = deckAudio.onended();
  state.playbackPosition = 12.5;
  sandbox.runSmoothProgressLoop();
  assert.strictEqual(state.playbackPosition, 12.5, 'Progress loop must not clobber playbackPosition to 0 during stream recovery');
  await eofPromise;

  state.isPlaying = false;
  sandbox.stopActivePlayback();

  // Test: seekable < pendingSeekTime even when readyState >= 3 must wait for onprogress instead of clamping to 0:10
  state._playSeq = (state._playSeq || 0) + 1;
  state.isPlaying = true;
  state.isUserPaused = false;
  state.playbackPosition = 12.5;
  state.duration = 255;
  seekableEnd = 10.6;
  deckAudio.readyState = 3;
  deckAudio.currentTime = 0;
  await sandbox.playYouTubeTrack('dQw4w9WgXcQ', 12.5, { silent: true });
  deckAudio.oncanplay();
  assert.strictEqual(deckAudio.currentTime, 0, 'oncanplay must NOT clamp to 10.6 when seekableEnd < pendingSeekTime even at readyState 3');
  seekableEnd = 30;
  deckAudio.onprogress();
  assert.strictEqual(deckAudio.currentTime, 12.5, 'onprogress must apply pendingSeekTime=12.5 once seekable range covers it');

  // Test: audio.onerror after 3 recoveries must do final 800ms retry at most ONCE, then fall back to YT IFrame (no infinite loop)
  state._playSeq = (state._playSeq || 0) + 1;
  state.isPlaying = true;
  state.isUserPaused = false;
  state.playbackPosition = 12.5;
  state.currentSong = { id: 'errLoopVid1', title: 'Test', artist: 'Test', duration: '4:15', platform: 'youtube' };
  let ytFallbackCalls = [];
  let oldYtResumed = false;
  sandbox.__testPushYtFallback = (vid, st) => { ytFallbackCalls.push({ vid, st }); };
  sandbox.__testSetYtResumed = () => { oldYtResumed = true; };
  vm.runInContext(`
    ytPlayer = {
      getCurrentTime: () => 12.5,
      loadVideoById: (vid, st) => { __testPushYtFallback(vid, st); },
      playVideo: () => { __testSetYtResumed(); },
      pauseVideo: () => {},
      stopVideo: () => {},
      setVolume: () => {}
    };
    ytPlayerReady = true;
  `, sandbox);
  await sandbox.playYouTubeTrack('errLoopVid1', 12.5, { silent: true });
  for (let i = 0; i < 5; i++) {
    if (typeof deckAudio.onerror === 'function') {
      await deckAudio.onerror();
    }
  }
  assert.strictEqual(ytFallbackCalls.length, 1, 'audio.onerror must fall back to YT IFrame after bounded retries instead of looping infinitely');
  assert.strictEqual(ytFallbackCalls[0].vid, 'errLoopVid1');
  assert.strictEqual(ytFallbackCalls[0].st, 12.5, 'IFrame fallback must preserve 12.5s resume position');

  // Test: onPlayerStateChange PAUSED/ENDED must be ignored when active playback is HTML5 audio
  state.currentPlaybackType = 'audio';
  state.isPlaying = true;
  state.isUserPaused = false;
  oldYtResumed = false;
  sandbox.YT = { PlayerState: { PLAYING: 1, PAUSED: 2, ENDED: 0 } };
  sandbox.onPlayerStateChange({ data: 2 });
  await new Promise(r => setTimeout(r, 120));
  assert.strictEqual(oldYtResumed, false, 'Stale YT PAUSED event must NOT resume old YouTube video while audio mode is active');
  const prevSong = state.currentSong;
  sandbox.onPlayerStateChange({ data: 0 });
  assert.strictEqual(state.currentSong, prevSong, 'Stale YT ENDED event must NOT advance track while audio mode is active');

  // Test: playSong resets playbackPosition and safely parses malformed durations without NaN
  state.playbackPosition = 99;
  sandbox.playSong({ id: 'badDurTrack1', title: 'Bad Dur', artist: 'A', duration: '--:--', platform: 'youtube' }, 0, { silent: true });
  assert.strictEqual(state.playbackPosition, 0, 'playSong must reset playbackPosition to 0 when startTime is omitted');
  assert.strictEqual(Number.isFinite(state.duration) && state.duration > 0, true, 'playSong must never set state.duration to NaN');

  state.isPlaying = false;
  sandbox.stopActivePlayback();
  sandbox.document.getElementById = origGetEl;
  console.log(' -> PASSED: NaN:NaN guard, progress loop fallback, and stream recovery seek verified');

  // Test 12: Queue UI render batch cap & non-blocking session persistence on playSong
  console.log('[Test 12] Testing Queue UI batch cap and deferred playback session save...');
  let syncSessionWritesDuringPlay = 0;
  const origSetItem = sandbox.localStorage.setItem;
  sandbox.localStorage.setItem = (k, v) => {
    if (k === 'aether_playback_session') syncSessionWritesDuringPlay++;
    return origSetItem ? origSetItem(k, v) : undefined;
  };
  let renderedChildren = [];
  const origGetElTest12 = sandbox.document.getElementById;
  sandbox.document.getElementById = (id) => {
    if (id === 'spotifyQueueList') {
      return {
        children: renderedChildren,
        set innerHTML(_) { renderedChildren = []; },
        appendChild(node) {
          if (node && Array.isArray(node.children)) {
            renderedChildren.push(...node.children);
          } else {
            renderedChildren.push(node);
          }
        }
      };
    }
    return origGetElTest12(id);
  };
  sandbox.document.createDocumentFragment = () => ({
    children: [],
    appendChild(child) { this.children.push(child); return child; }
  });
  sandbox.document.createElement = () => {
    const el = mockElement();
    el.textContent = '';
    return el;
  };
  state.playQueue = Array.from({ length: 120 }, (_, i) => ({
    id: `largeQ_${i}`,
    title: `Song ${i}`,
    artist: 'Artist',
    duration: '3:00',
    platform: 'youtube'
  }));
  state.currentQueueIndex = 0;
  syncSessionWritesDuringPlay = 0;
  sandbox.playSong(state.playQueue[0], 0, { silent: true });
  assert.strictEqual(syncSessionWritesDuringPlay, 0, 'playSong must defer heavy JSON session serialization off the synchronous input thread');
  assert.strictEqual(renderedChildren.length, 61, 'renderQueueUI must cap initial DOM nodes to 60 upcoming tracks + 1 Show more button');
  state.isPlaying = false;
  sandbox.stopActivePlayback();
  sandbox.document.getElementById = origGetElTest12;
  sandbox.localStorage.setItem = origSetItem;
  console.log(' -> PASSED: Queue UI batch cap and deferred playback session save verified');

  // Test 13: Queue-removal suppression (<95% match) and 3-strike permanent block
  console.log('[Test 13] Testing queue-removal 95% threshold and 3-strike permanent blocklist...');
  state.removedTrackPenalties = {};
  const annoyingTrack = { id: 'bts_swim_id', title: 'SWIM', artist: 'BTS' };

  // Removal 1 & 2: suppressed below 0.95, allowed at >= 0.95
  const c1 = sandbox.recordQueueTrackRemoval(annoyingTrack);
  assert.strictEqual(c1, 1, 'First removal must set strike count to 1');
  assert.strictEqual(sandbox.shouldSuppressRemovedTrack({ ...annoyingTrack, matchScore: 0.75 }), true, '1-strike track below 0.95 must be suppressed');
  assert.strictEqual(sandbox.shouldSuppressRemovedTrack({ ...annoyingTrack, matchScore: 0.95 }), false, '1-strike track at 0.95 matchScore may pass');

  const c2 = sandbox.recordQueueTrackRemoval({ id: 'bts_swim_alt_id', title: 'SWIM', artist: 'BTS' });
  assert.strictEqual(c2, 2, 'Second removal by same normalized title+artist must increment strike count to 2');
  assert.strictEqual(sandbox.shouldSuppressRemovedTrack({ id: 'bts_swim_id', title: 'SWIM', artist: 'BTS', matchScore: 0.94 }), true, '2-strike track below 0.95 must be suppressed');

  // Removal 3: permanently blocked even at 1.00 matchScore
  const c3 = sandbox.recordQueueTrackRemoval(annoyingTrack);
  assert.strictEqual(c3, 3, 'Third removal must reach permanent block threshold 3');
  assert.strictEqual(sandbox.shouldSuppressRemovedTrack({ id: 'other_reupload', title: 'SWIM', artist: 'BTS', matchScore: 1.0 }), true, '3-strike track must be permanently blocked even at 1.0 match');
  console.log(' -> PASSED: Queue-removal 95% suppression and 3-strike permanent blocklist verified');

  // Test 14: Mobile-only loudness boost keeps desktop at 1.0x and boosts AndroidAudio to 1.75x
  console.log('[Test 14] Testing mobile-only loudness boost isolation...');
  delete sandbox.window.AndroidAudio;
  state.volume = 100;
  state.isMuted = false;
  assert.strictEqual(sandbox.isActualMobileAudioDevice(), false, 'Desktop must not trigger mobile audio boost');
  assert.strictEqual(sandbox.getMobileLoudnessMultiplier(), 1.0, 'Desktop loudness multiplier must remain 1.0');
  sandbox.applyVolume();
  assert.strictEqual(AetherAudioEngine.masterGain.gain.value, 1.0, 'Desktop 100% gain must stay exact unity 1.0');

  sandbox.window.AndroidAudio = {};
  assert.strictEqual(sandbox.isActualMobileAudioDevice(), true, 'AndroidAudio bridge must enable mobile audio boost');
  assert.strictEqual(sandbox.getMobileLoudnessMultiplier(), 1.75, 'Mobile loudness multiplier must be 1.75 (+4.9 dB)');
  sandbox.applyVolume();
  assert.strictEqual(AetherAudioEngine.masterGain.gain.value, 1.75, 'Mobile 100% volume must apply 1.75x preamp gain');
  delete sandbox.window.AndroidAudio;
  console.log(' -> PASSED: Mobile-only loudness boost verified with desktop unchanged');

  console.log('\n============================================================');
  console.log('ALL 14 REAL AUDIO ENGINE AND STATE MACHINE TESTS PASSED!');
  console.log('============================================================\n');
  process.exit(0);
}, 30);
