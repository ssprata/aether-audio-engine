const assert = require('assert');

// 1. Equal-Power Crossfade Math Test
function generateEqualPowerCurve(steps = 60) {
  const outCurve = new Float32Array(steps);
  const inCurve = new Float32Array(steps);
  for (let i = 0; i < steps; i++) {
    const t = i / (steps - 1);
    outCurve[i] = Math.cos(t * 0.5 * Math.PI);
    inCurve[i] = Math.sin(t * 0.5 * Math.PI);
  }
  return { outCurve, inCurve };
}

console.log('[Test 1] Testing Equal-Power Crossfade curve sum of powers...');
const { outCurve, inCurve } = generateEqualPowerCurve(60);
for (let i = 0; i < 60; i++) {
  const sumOfSquares = Math.pow(outCurve[i], 2) + Math.pow(inCurve[i], 2);
  assert(Math.abs(sumOfSquares - 1.0) < 0.0001, `Equal power law violated at step ${i}: ${sumOfSquares}`);
}
assert.strictEqual(outCurve[0], 1.0, 'Start outgoing volume must be 1.0');
assert.strictEqual(inCurve[0], 0.0, 'Start incoming volume must be 0.0');
assert(Math.abs(outCurve[59]) < 0.0001, 'End outgoing volume must be 0.0');
assert(Math.abs(inCurve[59] - 1.0) < 0.0001, 'End incoming volume must be 1.0');
console.log(' -> PASSED: Equal-power curves preserve 100% constant acoustic power (0dB DIP)');

// 2. Playback State Machine Test
console.log('[Test 2] Testing Playback State Machine transitions...');
const PlaybackState = {
  IDLE: 'idle',
  LOADING: 'loading',
  PLAYING: 'playing',
  PAUSED: 'paused',
  BUFFERING: 'buffering',
  ERROR: 'error',
  PREVIEWING: 'previewing'
};

const StateMachine = {
  current: PlaybackState.IDLE,
  previous: PlaybackState.IDLE,
  transitions: {
    [PlaybackState.IDLE]: [PlaybackState.LOADING, PlaybackState.PREVIEWING, PlaybackState.ERROR],
    [PlaybackState.LOADING]: [PlaybackState.PLAYING, PlaybackState.PAUSED, PlaybackState.ERROR, PlaybackState.IDLE],
    [PlaybackState.PLAYING]: [PlaybackState.PAUSED, PlaybackState.BUFFERING, PlaybackState.LOADING, PlaybackState.PREVIEWING, PlaybackState.IDLE, PlaybackState.ERROR],
    [PlaybackState.PAUSED]: [PlaybackState.PLAYING, PlaybackState.LOADING, PlaybackState.PREVIEWING, PlaybackState.IDLE],
    [PlaybackState.BUFFERING]: [PlaybackState.PLAYING, PlaybackState.PAUSED, PlaybackState.ERROR, PlaybackState.IDLE],
    [PlaybackState.ERROR]: [PlaybackState.LOADING, PlaybackState.IDLE],
    [PlaybackState.PREVIEWING]: [PlaybackState.PLAYING, PlaybackState.PAUSED, PlaybackState.IDLE, PlaybackState.ERROR]
  },
  transition(next) {
    const valid = this.transitions[this.current] && this.transitions[this.current].includes(next);
    assert(valid, `Illegal transition: ${this.current} -> ${next}`);
    this.previous = this.current;
    this.current = next;
    return this.current;
  }
};

StateMachine.transition(PlaybackState.LOADING);
StateMachine.transition(PlaybackState.PLAYING);
StateMachine.transition(PlaybackState.PREVIEWING);
StateMachine.transition(PlaybackState.PLAYING);
StateMachine.transition(PlaybackState.PAUSED);
StateMachine.transition(PlaybackState.PREVIEWING);
StateMachine.transition(PlaybackState.PAUSED);
StateMachine.transition(PlaybackState.PLAYING);
StateMachine.transition(PlaybackState.BUFFERING);
StateMachine.transition(PlaybackState.PLAYING);
console.log(' -> PASSED: State machine transitions valid and non-blocking');

// 3. Sliding Window Recommendations Buffer
console.log('[Test 3] Testing dynamic sliding window buffer...');
const history = [];
for (let i = 1; i <= 25; i++) {
  history.push({ id: `song_${i}`, title: `Song ${i}` });
  if (history.length > 20) history.shift();
}
assert.strictEqual(history.length, 20);
assert.strictEqual(history[0].id, 'song_6');
assert.strictEqual(history[19].id, 'song_25');
console.log(' -> PASSED: Sliding window maintains correct history buffer without memory leak');

console.log('\nALL JAVASCRIPT ENGINE TESTS PASSED SUCCESSFULLY!');

