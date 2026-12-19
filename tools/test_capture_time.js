'use strict';

const assert = require('node:assert/strict');
const test = require('node:test');
const captureTime = require('../lookout-data/capture-time.js');

const cameraId = captureTime.VERIFIED_NIMS_CAMERA;
const newestImageDT = '2026-12-18T18:00:05.000Z';
const frame = {
  camId: cameraId,
  filename: `${cameraId}___2026-12-18T18-00-05Z.jpg`,
  timestamp: '2026-12-18T18-00-05Z'
};

test('normalizes the provider camera timestamp and filename timestamp to the same instant', () => {
  assert.equal(
    captureTime.normalizeNimsTimestamp(newestImageDT),
    '2026-12-18T18:00:05.000Z'
  );
  assert.equal(
    captureTime.normalizeNimsTimestamp(frame.timestamp),
    '2026-12-18T18:00:05.000Z'
  );
});

test('accepts only the exact Staney frame matching the camera metadata timestamp', () => {
  assert.deepEqual(captureTime.selectNimsFrame(cameraId, newestImageDT, [frame]), {
    cameraId,
    filename: frame.filename,
    timestamp: '2026-12-18T18:00:05.000Z'
  });
  assert.equal(captureTime.selectNimsFrame('OTHER_CAMERA', newestImageDT, [frame]), null);
  assert.equal(captureTime.selectNimsFrame(cameraId, '2026-12-18T19:00:05Z', [frame]), null);
  assert.equal(captureTime.selectNimsFrame(cameraId, newestImageDT, [{ ...frame, camId: 'OTHER_CAMERA' }]), null);
  assert.equal(captureTime.selectNimsFrame(cameraId, newestImageDT, [{ ...frame, filename: `${cameraId}___2026-12-18T18-01-05Z.jpg` }]), null);
  assert.equal(captureTime.selectNimsFrame(cameraId, newestImageDT, [frame, frame]), null);
});

test('rejects late loads when camera, generation, or displayed image changed', () => {
  const request = { cameraId: 'cam-1', generation: 7, src: 'https://example.test/frame.jpg' };
  assert.equal(captureTime.frameMatches(request, { ...request }), true);
  assert.equal(captureTime.frameMatches(request, { ...request, cameraId: 'cam-2' }), false);
  assert.equal(captureTime.frameMatches(request, { ...request, generation: 8 }), false);
  assert.equal(captureTime.frameMatches(request, { ...request, src: 'https://example.test/other.jpg' }), false);
});

test('uses verified provider time, then exact-frame load time, otherwise unknown', () => {
  assert.deepEqual(captureTime.resolveDisplayTime({
    captureTime: Date.parse(newestImageDT),
    captureBasis: 'provider',
    frameMatches: false
  }), {
    kind: 'capture',
    time: Date.parse(newestImageDT),
    basis: 'provider'
  });

  assert.deepEqual(captureTime.resolveDisplayTime({
    captureTime: Date.parse(newestImageDT),
    captureBasis: 'USGS NIMS matched frame',
    nimsCameraId: cameraId,
    verifiedNims: true,
    frameMatches: true,
    loadedAt: 1000
  }), {
    kind: 'capture',
    time: Date.parse(newestImageDT),
    basis: 'USGS NIMS matched frame'
  });

  assert.deepEqual(captureTime.resolveDisplayTime({
    captureTime: Date.parse(newestImageDT),
    nimsCameraId: cameraId,
    verifiedNims: false,
    frameMatches: true,
    loadedAt: 1000
  }), { kind: 'loaded', time: 1000, basis: 'load' });

  assert.deepEqual(captureTime.resolveDisplayTime({
    loadedAt: 1000,
    frameMatches: false
  }), { kind: 'unknown', time: null, basis: '' });
  assert.deepEqual(captureTime.resolveDisplayTime(), { kind: 'unknown', time: null, basis: '' });
});
