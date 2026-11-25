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
    body: mockElement()
  },
  navigator: { userAgent: 'node' },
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

console.log('\n============================================================');
console.log('ALL 8 REAL AUDIO ENGINE AND STATE MACHINE TESTS PASSED!');
console.log('============================================================\n');

process.exit(0);
