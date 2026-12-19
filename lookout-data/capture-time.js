(function (root, factory) {
  const api = factory();
  if (typeof module === 'object' && module.exports) module.exports = api;
  root.LookoutCaptureTime = api;
})(globalThis, function () {
  'use strict';

  const VERIFIED_NIMS_CAMERA = 'AK_Staney_C_nr_Klawock';

  function normalizeNimsTimestamp(raw) {
    if (typeof raw !== 'string') return null;
    const canonical = raw.replace(
      /^(\d{4}-\d{2}-\d{2})T(\d{2})-(\d{2})-(\d{2})(\.\d+)?Z$/,
      (_all, date, hour, minute, second, fraction) =>
        `${date}T${hour}:${minute}:${second}${fraction || ''}Z`
    );
    const ms = Date.parse(canonical);
    if (!Number.isFinite(ms)) return null;
    const iso = new Date(ms).toISOString();
    return /Z$/.test(canonical) && iso.slice(0, 19) !== canonical.slice(0, 19) ? null : iso;
  }

  function selectNimsFrame(cameraId, newestImageDT, rows) {
    if (cameraId !== VERIFIED_NIMS_CAMERA || !Array.isArray(rows)) return null;
    const timestamp = normalizeNimsTimestamp(newestImageDT);
    if (!timestamp) return null;
    const prefix = `${cameraId}___`;
    const matches = rows.filter(row => {
      if (row?.camId !== cameraId || normalizeNimsTimestamp(row.timestamp) !== timestamp) return false;
      if (typeof row.filename !== 'string' || !/^[A-Za-z0-9_.()\-]{1,240}\.jpe?g$/i.test(row.filename) || row.filename.includes('..')) return false;
      if (!row.filename.startsWith(prefix)) return false;
      const stamp = row.filename.match(/(20\d{2}-\d{2}-\d{2}T\d{2}-\d{2}-\d{2}Z)\.jpe?g$/i)?.[1];
      return normalizeNimsTimestamp(stamp) === timestamp;
    });
    return matches.length === 1 ? { cameraId, filename: matches[0].filename, timestamp } : null;
  }

  function frameMatches(request, current) {
    return Boolean(request && current &&
      request.cameraId && request.cameraId === current.cameraId &&
      request.generation === current.generation &&
      request.src && request.src === current.src);
  }

  function resolveDisplayTime({
    captureTime,
    captureBasis = 'provider',
    loadedAt,
    frameMatches: matches = false,
    nimsCameraId = null,
    verifiedNims = false
  } = {}) {
    const capture = typeof captureTime === 'number' ? captureTime : Date.parse(captureTime);
    const allowedNimsCapture = nimsCameraId === null ||
      (nimsCameraId === VERIFIED_NIMS_CAMERA && verifiedNims && matches);
    if (Number.isFinite(capture) && allowedNimsCapture) {
      return { kind: 'capture', time: capture, basis: captureBasis };
    }

    const loaded = typeof loadedAt === 'number' ? loadedAt : Date.parse(loadedAt);
    if (matches && Number.isFinite(loaded)) return { kind: 'loaded', time: loaded, basis: 'load' };
    return { kind: 'unknown', time: null, basis: '' };
  }

  return Object.freeze({
    VERIFIED_NIMS_CAMERA,
    normalizeNimsTimestamp,
    selectNimsFrame,
    frameMatches,
    resolveDisplayTime
  });
});
