/**
 * VEditor Studio — Interactive Timeline, Player Controller with Big Seeks, and Pipeline Review
 */

function getStudioShell() {
  return document.querySelector('.studio-shell');
}

function isStudioViewOnly() {
  const shell = getStudioShell();
  return Boolean(shell && shell.classList.contains('is-view-only'));
}

function getTalkId() {
  if (typeof window.TALK_ID !== 'undefined' && window.TALK_ID) return window.TALK_ID;
  const shell = getStudioShell();
  if (shell && shell.dataset.talkId) return parseInt(shell.dataset.talkId, 10);
  const parts = window.location.pathname.split('/').filter(Boolean);
  const last = parts.pop();
  return last ? parseInt(last, 10) : null;
}

function getTalkStatus() {
  if (typeof window.TALK_STATUS !== 'undefined' && window.TALK_STATUS) return window.TALK_STATUS;
  const shell = getStudioShell();
  if (shell && shell.dataset.talkStatus) return shell.dataset.talkStatus;
  return '';
}

function getPreviewUrls() {
  if (typeof window.PREVIEW_URLS !== 'undefined' && Array.isArray(window.PREVIEW_URLS)) return window.PREVIEW_URLS;
  const shell = getStudioShell();
  if (shell && shell.dataset.previewUrls) {
    try {
      return JSON.parse(shell.dataset.previewUrls);
    } catch (_) {
      return [];
    }
  }
  return [];
}

function getActiveVideoCategory() {
  const cat = document.getElementById('media-source-select')?.selectedOptions?.[0]?.dataset?.category;
  if (cat) return cat;
  const src = (video && (video.currentSrc || video.src)) || getPreviewUrls()[0] || '';
  return src.includes('/preview/') ? 'preview' : src.includes('/final/') ? 'final' : 'raw';
}

const shellInit = getStudioShell();
if (shellInit) {
  if (typeof window.TALK_ID === 'undefined' && shellInit.dataset.talkId) {
    window.TALK_ID = parseInt(shellInit.dataset.talkId, 10);
  }
  if (typeof window.TALK_STATUS === 'undefined' && shellInit.dataset.talkStatus) {
    window.TALK_STATUS = shellInit.dataset.talkStatus;
  }
  if (typeof window.PREVIEW_URLS === 'undefined' && shellInit.dataset.previewUrls) {
    try {
      window.PREVIEW_URLS = JSON.parse(shellInit.dataset.previewUrls);
    } catch (_) {
      window.PREVIEW_URLS = [];
    }
  }
}

const video = document.getElementById('main-video');
const noPreview = document.getElementById('no-preview-msg');
const timecode = document.getElementById('timecode-display');
const durationDisplay = document.getElementById('duration-display');
const speedSel = document.getElementById('speed-select');
const jumpInput = document.getElementById('jump-time-input');

// Seek buttons
const btnPlay = document.getElementById('btn-play');
const iconPlay = document.getElementById('icon-play');
const iconPause = document.getElementById('icon-pause');
const btnSkipBack = document.getElementById('btn-skip-back');
const btnSkipFwd = document.getElementById('btn-skip-fwd');
const btnSeekBigBack = document.getElementById('btn-seek-big-back');
const btnSeekBigFwd = document.getElementById('btn-seek-big-fwd');
const btnSeekMegaBack = document.getElementById('btn-seek-mega-back');
const btnSeekMegaFwd = document.getElementById('btn-seek-mega-fwd');
const btnPrevFrame = document.getElementById('btn-prev-frame');
const btnNextFrame = document.getElementById('btn-next-frame');
const btnMute = document.getElementById('btn-mute');

// Timeline elements
const tlTrack = document.getElementById('timeline-track');
const tlWaveform = document.getElementById('tl-waveform');
const tlStartMarker = document.getElementById('tl-start-marker');
const tlEndMarker = document.getElementById('tl-end-marker');
const tlPlayhead = document.getElementById('tl-playhead');
const tlScrollbar = document.getElementById('tl-scrollbar');
const tlScrollbarThumb = document.getElementById('tl-scrollbar-thumb');
const btnTlZoomIn = document.getElementById('btn-tl-zoom-in');
const btnTlZoomOut = document.getElementById('btn-tl-zoom-out');
const btnTlZoomFit = document.getElementById('btn-tl-zoom-fit');
const btnTlZoomReset = document.getElementById('btn-tl-zoom-reset');
const tlZoomSlider = document.getElementById('tl-zoom-slider');
const tlZoomBadge = document.getElementById('tl-zoom-badge');
const inputInPoint = document.getElementById('input-in-point');
const inputOutPoint = document.getElementById('input-out-point');
const btnSetIn = document.getElementById('btn-set-in');
const btnSetOut = document.getElementById('btn-set-out');
const btnPlayCut = document.getElementById('btn-play-cut');
const btnAddSegment = document.getElementById('btn-add-segment');
const btnSplitSegment = document.getElementById('btn-split-segment');
const MAX_CUT_SEGMENTS = 50;

let inPointSec = 0;
let outPointSec = 0;
let cutSegments = [];
let activeSegmentIndex = 0;
let boundsEdited = false;
let isPlayingCut = false;
let currentWaveformPeaks = [];
let waveformAbortController = null;
let timelineZoom = 1;
let viewStartSec = 0;
let activeTimelineGestures = 0;
let isTimelineInteracting = false;
let autoFollowPaused = false;

function beginTimelineInteraction() {
  activeTimelineGestures += 1;
  isTimelineInteracting = true;
}

function endTimelineInteraction() {
  activeTimelineGestures = Math.max(0, activeTimelineGestures - 1);
  isTimelineInteracting = activeTimelineGestures > 0;
}

const initShellBounds = getStudioShell();
if (initShellBounds) {
  let loadedSegments = null;
  if (initShellBounds.dataset.cutSegments) {
    try {
      const parsed = JSON.parse(initShellBounds.dataset.cutSegments);
      if (Array.isArray(parsed) && parsed.length > 0) {
        loadedSegments = parsed
          .map(s => ({ start: parseFloat(s.start) || 0, end: parseFloat(s.end) || 0 }))
          .filter(s => s.end > s.start);
      }
    } catch (_) {}
  }

  const start = parseFloat(initShellBounds.dataset.cutStart) || 0;
  const end = parseFloat(initShellBounds.dataset.cutEnd) || 0;

  if (loadedSegments && loadedSegments.length > 0) {
    cutSegments = loadedSegments;
  } else if (end > start) {
    cutSegments = [{ start, end }];
  } else {
    cutSegments = [{ start: 0, end: 0 }];
  }

  if (getActiveVideoCategory() === 'preview') {
    inPointSec = 0;
    outPointSec = Math.max(0, end - start);
    cutSegments = [{ start: inPointSec, end: outPointSec }];
  } else {
    inPointSec = cutSegments[0].start;
    outPointSec = cutSegments[0].end;
  }
}

// ── Timecode Format & Parse ─────────────────────────────────────
function formatTimecode(t) {
  if (!isFinite(t) || isNaN(t) || t < 0) return '00:00:00.00';
  const totalCs = Math.round(t * 100);
  const cs = totalCs % 100;
  const totalS = Math.floor(totalCs / 100);
  const s = totalS % 60;
  const m = Math.floor(totalS / 60) % 60;
  const h = Math.floor(totalS / 3600);
  return [h, m, s].map(v => String(v).padStart(2, '0')).join(':')
    + '.' + String(cs).padStart(2, '0');
}

function parseTimecode(str) {
  if (!str) return 0;
  const parts = str.trim().split(':');
  if (parts.length === 3) {
    const h = parseFloat(parts[0]) || 0;
    const m = parseFloat(parts[1]) || 0;
    const s = parseFloat(parts[2]) || 0;
    return h * 3600 + m * 60 + s;
  }
  if (parts.length === 2) {
    const m = parseFloat(parts[0]) || 0;
    const s = parseFloat(parts[1]) || 0;
    return m * 60 + s;
  }
  return parseFloat(str) || 0;
}

// ── Audio Waveform Rendering ────────────────────────────────────
function drawWaveform() {
  if (!tlWaveform || !tlTrack) return;
  const rect = tlWaveform.getBoundingClientRect();
  const width = Math.floor(rect.width);
  const height = Math.floor(rect.height);
  if (width <= 0 || height <= 0) return;

  const dpr = window.devicePixelRatio || 1;
  tlWaveform.width = width * dpr;
  tlWaveform.height = height * dpr;

  const ctx = tlWaveform.getContext('2d');
  ctx.clearRect(0, 0, tlWaveform.width, tlWaveform.height);
  if (!currentWaveformPeaks || currentWaveformPeaks.length === 0) return;

  ctx.save();
  ctx.scale(dpr, dpr);

  const waveColor = getComputedStyle(document.documentElement).getPropertyValue('--v-primary').trim() || '#2563eb';
  const count = currentWaveformPeaks.length;
  const numPoints = Math.max(30, Math.floor(width / 4));
  const bottomPadding = 0;
  const usableHeight = Math.max(2, height - bottomPadding - 4);
  const win = getViewWindow();
  const startFrac = win.dur > 0 ? win.start / win.dur : 0;
  const spanFrac = win.dur > 0 ? win.viewDur / win.dur : 1;

  const points = [];
  for (let i = 0; i <= numPoints; i++) {
    const x = (i / numPoints) * width;
    const f0 = startFrac + (i / numPoints) * spanFrac;
    const f1 = startFrac + ((i + 1) / numPoints) * spanFrac;
    const pStart = Math.max(0, Math.min(count - 1, Math.floor(f0 * count)));
    const pEnd = Math.max(pStart + 1, Math.min(count, Math.floor(f1 * count)));
    let peak = 0;
    for (let j = pStart; j < pEnd; j++) {
      if (currentWaveformPeaks[j] > peak) peak = currentWaveformPeaks[j];
    }
    const scaled = Math.pow(Math.max(0.02, Math.min(1.0, peak)), 0.72);
    points.push({ x, y: height - bottomPadding - Math.max(2, scaled * usableHeight) });
  }

  if (points.length >= 2) {
    const contour = new Path2D();
    contour.moveTo(points[0].x, points[0].y);
    for (let i = 0; i < points.length - 1; i++) {
      contour.quadraticCurveTo(
        points[i].x,
        points[i].y,
        (points[i].x + points[i + 1].x) / 2,
        (points[i].y + points[i + 1].y) / 2,
      );
    }
    contour.lineTo(points[points.length - 1].x, points[points.length - 1].y);

    const fillPath = new Path2D(contour);
    fillPath.lineTo(width, height - bottomPadding);
    fillPath.lineTo(0, height - bottomPadding);
    fillPath.closePath();

    ctx.fillStyle = waveColor;
    ctx.globalAlpha = 0.28;
    ctx.fill(fillPath);

    ctx.strokeStyle = waveColor;
    ctx.lineWidth = 1.75;
    ctx.globalAlpha = 0.85;
    ctx.stroke(contour);
  }

  ctx.restore();
}

async function loadWaveformForUrl(videoUrl) {
  const talkId = getTalkId();
  if (!talkId || !tlWaveform) return;

  if (waveformAbortController) {
    try {
      waveformAbortController.abort();
    } catch (_) {}
  }
  waveformAbortController = new AbortController();

  let endpoint = `/studio/talks/${talkId}/waveform`;
  if (videoUrl) {
    const match = String(videoUrl).match(/\/media\/\d+\/(?:([^/?#]+)\/)?([^/?#]+)/);
    if (match) {
      const category = match[1] || match[2].replace(/\.mp4$/i, '');
      endpoint += `?category=${encodeURIComponent(category)}&filename=${encodeURIComponent(match[2])}`;
    }
  }

  try {
    const res = await (window.authFetch || fetch)(endpoint, {
      signal: waveformAbortController.signal,
    });
    if (!res.ok) return;
    const data = await res.json();
    if (data && Array.isArray(data.peaks)) {
      currentWaveformPeaks = data.peaks;
      drawWaveform();
    }
  } catch (err) {
    if (err && err.name !== 'AbortError') {
      console.warn('Could not load waveform:', err);
    }
  }
}

function initWaveformListeners() {
  if (!tlWaveform || !tlTrack) return;
  const onResize = () => {
    drawWaveform();
    updateTimelineZoomUI();
  };
  window.addEventListener('resize', onResize);
  if (window.ResizeObserver) {
    const ro = new ResizeObserver(onResize);
    ro.observe(tlTrack);
  }
  if (window.MutationObserver) {
    const mo = new MutationObserver(() => drawWaveform());
    mo.observe(document.documentElement, { attributes: true, attributeFilter: ['data-theme'] });
  }
}

// ── Background Processing States & Viewport Loader ───────────────
const ACTIVE_PROCESSING_STATES = [
  'detecting',
  'cutting',
  'generating_previews',
  'assembling',
  'transcoding',
  'uploading',
];

const STAGE_TITLES = {
  detecting: window.t('Detecting Recording Metadata'),
  cutting: window.t('Cutting Recording Bounds'),
  generating_previews: window.t('Generating Preview Video'),
  assembling: window.t('Assembling Talk Media'),
  transcoding: window.t('Transcoding Broadcast Master'),
  uploading: window.t('Publishing & Uploading Media'),
};

const JOB_KIND_TITLES = {
  detect: window.t('Detecting Recording Metadata'),
  ingest: window.t('Ingesting Video Recording'),
  cut: window.t('Cutting Recording Bounds'),
  preview: window.t('Generating Preview Video'),
  loudness: window.t('Normalizing Audio Loudness'),
  intro: window.t('Generating Intro Bumper'),
  outro: window.t('Generating Outro Bumper'),
  concat: window.t('Concatenating Video Segments'),
  assembly: window.t('Assembling Talk Media'),
  transcode: window.t('Transcoding Broadcast Master'),
  publish: window.t('Publishing & Uploading Media'),
};

const STATUS_LABELS = {
  waiting_for_files: window.t('Waiting for files'),
  detecting: window.t('Detecting'),
  pending_approval: window.t('Pending Review'),
  pending_bounds: window.t('Pending Review'),
  pending_intro_outro: window.t('Pending Bumpers'),
  cutting: window.t('Cutting'),
  generating_previews: window.t('Generating Previews'),
  assembling: window.t('Assembling'),
  transcoding: window.t('Transcoding'),
  uploading: window.t('Uploading'),
  preview: window.t('Preview Ready'),
  needs_work: window.t('Needs Work'),
  done: window.t('Finished'),
  rejected: window.t('Rejected'),
  broken: window.t('Broken'),
};

const JOB_STATUS_LABELS = {
  queued: window.t('Queued'),
  running: window.t('Running'),
  done: window.t('Done'),
  success: window.t('Done'),
  failed: window.t('Failed'),
  broken: window.t('Broken'),
  rejected: window.t('Rejected'),
  cancelled: window.t('Cancelled'),
};

function updateStudioLoader(talkStatus, activeJob) {
  const panel = document.getElementById('player-panel');
  const loader = document.getElementById('studio-viewport-loader');
  if (!loader) return;

  const isProc = ACTIVE_PROCESSING_STATES.includes(talkStatus);
  if (isProc) {
    if (panel) panel.classList.add('is-processing');
    loader.classList.add('is-active');
    if (video) {
      video.pause();
      video.style.display = 'none';
    }
  } else {
    if (panel) panel.classList.remove('is-processing');
    loader.classList.remove('is-active');
    if (video && video.src) {
      video.style.display = 'block';
    }
    return;
  }

  const title = (activeJob && JOB_KIND_TITLES[activeJob.kind])
    || STAGE_TITLES[talkStatus]
    || window.t('Processing Video Pipeline');

  const titleEl = document.getElementById('viewport-loader-title');
  const statusLabel = document.getElementById('viewport-loader-status-label');
  const pctBadge = document.getElementById('viewport-loader-pct');
  const fill = document.getElementById('viewport-loader-fill');
  const timingEl = document.getElementById('viewport-loader-timing');

  if (titleEl) titleEl.textContent = title;
  if (statusLabel) {
    statusLabel.textContent = STATUS_LABELS[talkStatus]
      || (activeJob && JOB_KIND_TITLES[activeJob.kind])
      || (talkStatus || window.t('Processing')).replace(/_/g, ' ');
  }

  if (activeJob) {
    const pct = (activeJob.progress_pct !== null && activeJob.progress_pct !== undefined)
      ? Math.round(activeJob.progress_pct)
      : 0;

    if (pctBadge) pctBadge.textContent = `${pct}%`;
    if (fill) fill.style.width = `${Math.min(100, Math.max(0, pct))}%`;

    if (timingEl) {
      if (
        activeJob.estimated_remaining !== null && activeJob.estimated_remaining !== undefined
        && activeJob.estimated_remaining > 0
      ) {
        const remSec = Math.round(activeJob.estimated_remaining);
        timingEl.textContent = window.nt('~%(num)d second remaining', '~%(num)d seconds remaining', remSec);
      } else if (activeJob.elapsed_time !== null && activeJob.elapsed_time !== undefined) {
        const elSec = Math.round(activeJob.elapsed_time);
        timingEl.textContent = window.nt('%(num)d second elapsed', '%(num)d seconds elapsed', elSec);
      } else {
        timingEl.textContent = '';
      }
    }
  }
}

let pendingApprovalStage = null;

function showStudioLoader(stageOrStatus) {
  pendingApprovalStage = stageOrStatus || getTalkStatus();
  const panel = document.getElementById('player-panel');
  const loader = document.getElementById('studio-viewport-loader');
  if (panel) panel.classList.add('is-processing');
  if (loader) loader.classList.add('is-active');
  if (video) {
    video.pause();
    video.style.display = 'none';
  }
  updateStudioLoader(pendingApprovalStage, { progress_pct: 0 });
}

// ── Video Loading ───────────────────────────────────────────────
window.loadVideoSrc = function(url) {
  if (!video) return;
  if (ACTIVE_PROCESSING_STATES.includes(getTalkStatus())) return;
  video.pause();
  boundsEdited = false;
  timelineZoom = 1;
  viewStartSec = 0;
  video.src = url;
  video.style.display = 'block';
  if (noPreview) noPreview.style.display = 'none';
  video.load();
  video.currentTime = 0;
  video.play().catch(() => {});
  loadWaveformForUrl(url);

  const sourceSelect = document.getElementById('media-source-select');
  if (sourceSelect && sourceSelect.value !== url) {
    sourceSelect.value = url;
  }
  const downloadBtn = document.getElementById('media-download-btn');
  if (downloadBtn && url) {
    downloadBtn.href = url;
  }
};

function initInitialVideo() {
  const currentTalkStatus = getTalkStatus();
  if (ACTIVE_PROCESSING_STATES.includes(currentTalkStatus)) {
    if (video) {
      video.pause();
      video.style.display = 'none';
    }
    updateStudioLoader(currentTalkStatus);
    return;
  }
  const sourceSelect = document.getElementById('media-source-select');
  if (sourceSelect && sourceSelect.value) {
    window.loadVideoSrc(sourceSelect.value);
    return;
  }
  const urls = getPreviewUrls();
  if (Array.isArray(urls) && urls.length > 0) {
    window.loadVideoSrc(urls[0]);
  } else {
    loadWaveformForUrl(null);
  }
}

// ── Timecode Sync & Timeline Markers ────────────────────────────
function getTimelineDuration() {
  if (video && Number.isFinite(video.duration) && video.duration > 0) return video.duration;
  return outPointSec > 0 ? outPointSec : 0;
}

function getMaxTimelineZoom(dur) {
  if (!dur || dur <= 0) return 1;
  return Math.max(1, Math.min(500, dur / 5));
}

function clampTimelineView() {
  const dur = getTimelineDuration();
  if (!dur || dur <= 0) {
    timelineZoom = 1;
    viewStartSec = 0;
    return;
  }
  const maxZoom = getMaxTimelineZoom(dur);
  timelineZoom = Math.max(1, Math.min(maxZoom, timelineZoom));
  if (timelineZoom <= 1.001) {
    timelineZoom = 1;
    viewStartSec = 0;
    return;
  }
  const viewDur = dur / timelineZoom;
  viewStartSec = Math.max(0, Math.min(dur - viewDur, viewStartSec));
}

function getViewWindow() {
  const dur = getTimelineDuration();
  if (!dur || dur <= 0) return { start: 0, end: 0, dur: 0, viewDur: 0 };
  clampTimelineView();
  const viewDur = dur / timelineZoom;
  return { start: viewStartSec, end: viewStartSec + viewDur, dur, viewDur };
}

function timeToViewPct(sec) {
  const win = getViewWindow();
  if (!win.viewDur || win.viewDur <= 0) return 0;
  return ((sec - win.start) / win.viewDur) * 100;
}

function clientXToTime(clientX) {
  if (!tlTrack) return 0;
  const rect = tlTrack.getBoundingClientRect();
  if (rect.width <= 0) return 0;
  const frac = Math.max(0, Math.min(1, (clientX - rect.left) / rect.width));
  const win = getViewWindow();
  return Math.max(0, Math.min(win.dur, win.start + frac * win.viewDur));
}

function getCutFitWindow() {
  const dur = getTimelineDuration();
  if (!dur || dur <= 0 || cutSegments.length === 0) return null;
  let minStart = dur;
  let maxEnd = 0;
  for (const seg of cutSegments) {
    if (seg.start < minStart) minStart = seg.start;
    if (seg.end > maxEnd) maxEnd = seg.end;
  }
  if (maxEnd <= minStart) return null;
  const span = Math.max(10, maxEnd - minStart);
  const pad = Math.max(30, span * 0.25);
  const start = Math.max(0, minStart - pad);
  const end = Math.min(dur, maxEnd + pad);
  const viewDur = end - start;
  if (viewDur >= dur * 0.99) return null;
  return { start, end, zoom: Math.min(getMaxTimelineZoom(dur), dur / viewDur) };
}

function fitTimelineToCuts() {
  const fit = getCutFitWindow();
  if (!fit) {
    timelineZoom = 1;
    viewStartSec = 0;
  } else {
    timelineZoom = fit.zoom;
    viewStartSec = fit.start;
  }
  autoFollowPaused = false;
  clampTimelineView();
  renderTimelineView();
}

function updateTimelineZoomUI() {
  const win = getViewWindow();
  const dur = win.dur;
  const maxZoom = getMaxTimelineZoom(dur);
  const isZoomed = timelineZoom > 1.001;

  if (tlZoomBadge) {
    tlZoomBadge.textContent = timelineZoom >= 10
      ? `${Math.round(timelineZoom)}x`
      : `${timelineZoom.toFixed(1)}x`;
  }
  if (btnTlZoomFit) btnTlZoomFit.hidden = !getCutFitWindow();
  if (btnTlZoomReset) btnTlZoomReset.hidden = !isZoomed;
  if (btnTlZoomOut) btnTlZoomOut.disabled = !isZoomed;
  if (btnTlZoomIn) btnTlZoomIn.disabled = dur <= 0 || timelineZoom >= maxZoom - 0.01;

  if (tlZoomSlider) {
    tlZoomSlider.disabled = maxZoom <= 1.01;
    if (maxZoom > 1.01) {
      const pct = Math.round((Math.log(timelineZoom) / Math.log(maxZoom)) * 100);
      tlZoomSlider.value = String(Math.max(0, Math.min(100, pct)));
    } else {
      tlZoomSlider.value = '0';
    }
  }

  const lbl = document.getElementById('tl-range-label');
  if (lbl && dur > 0) {
    lbl.textContent = isZoomed
      ? `${formatTickTime(win.start)} – ${formatTickTime(win.end)} / ${formatTimecode(dur)}`
      : formatTimecode(dur);
  }

  if (tlScrollbar && tlScrollbarThumb) {
    tlScrollbar.hidden = !isZoomed;
    if (isZoomed && dur > 0) {
      const maxStart = Math.max(0, dur - win.viewDur);
      const scrollPct = maxStart > 0 ? Math.round((win.start / maxStart) * 100) : 0;
      tlScrollbar.setAttribute('aria-valuenow', String(Math.max(0, Math.min(100, scrollPct))));
      const trackW = tlScrollbar.clientWidth;
      if (trackW > 0) {
        const thumbW = Math.max(24, (win.viewDur / dur) * trackW);
        const leftPx = maxStart > 0 ? (win.start / maxStart) * Math.max(0, trackW - thumbW) : 0;
        tlScrollbarThumb.style.width = `${thumbW}px`;
        tlScrollbarThumb.style.left = `${leftPx}px`;
      } else {
        tlScrollbarThumb.style.left = `${(win.start / dur) * 100}%`;
        tlScrollbarThumb.style.width = `${(win.viewDur / dur) * 100}%`;
      }
    } else {
      tlScrollbar.setAttribute('aria-valuenow', '0');
    }
  }
}

function renderTimelineView() {
  updateTimelineZoomUI();
  updateTimelineTicks();
  updateCutMarkersUI();
  updatePlayheadPosition();
  drawWaveform();
}

function setTimelineZoom(newZoom, anchorTime = null) {
  const dur = getTimelineDuration();
  if (!dur || dur <= 0) return;
  const prevWin = getViewWindow();
  const maxZoom = getMaxTimelineZoom(dur);
  const clampedZoom = Math.max(1, Math.min(maxZoom, newZoom));

  let anchor = anchorTime;
  let anchorFrac = 0.5;
  if (anchor !== null && Number.isFinite(anchor)) {
    anchor = Math.max(0, Math.min(dur, anchor));
    if (prevWin.viewDur > 0 && anchor >= prevWin.start && anchor <= prevWin.end) {
      anchorFrac = (anchor - prevWin.start) / prevWin.viewDur;
    }
  } else if (video && Number.isFinite(video.currentTime) && prevWin.viewDur > 0) {
    const t = video.currentTime;
    if (t >= prevWin.start && t <= prevWin.end) {
      anchor = t;
      anchorFrac = (t - prevWin.start) / prevWin.viewDur;
    } else {
      anchor = (prevWin.start + prevWin.end) / 2;
    }
  } else {
    anchor = (prevWin.start + prevWin.end) / 2;
  }

  const zoomingOut = clampedZoom <= timelineZoom;
  timelineZoom = (zoomingOut && clampedZoom <= 1.01) || clampedZoom <= 1.0005 ? 1 : clampedZoom;
  if (timelineZoom === 1) autoFollowPaused = false;
  const nextViewDur = dur / timelineZoom;
  viewStartSec = anchor - anchorFrac * nextViewDur;
  clampTimelineView();
  renderTimelineView();
}

function panTimelineBy(deltaSec) {
  if (timelineZoom <= 1.001) return;
  viewStartSec += deltaSec;
  clampTimelineView();
  if (video && Number.isFinite(video.currentTime)) {
    const win = getViewWindow();
    autoFollowPaused = video.currentTime < win.start || video.currentTime > win.end;
  }
  renderTimelineView();
}

function ensureTimeInView(sec) {
  autoFollowPaused = false;
  if (timelineZoom <= 1.001 || !Number.isFinite(sec)) return;
  const win = getViewWindow();
  if (sec < win.start || sec > win.end) {
    viewStartSec = sec - win.viewDur * 0.15;
    clampTimelineView();
    renderTimelineView();
  }
}

function updatePlayheadPosition() {
  if (!video || !tlPlayhead) return;
  const dur = getTimelineDuration();
  if (!dur || dur <= 0) return;
  const pct = timeToViewPct(video.currentTime || 0);
  if (pct < -0.5 || pct > 100.5) {
    tlPlayhead.classList.add('is-out-of-view');
  } else {
    tlPlayhead.classList.remove('is-out-of-view');
    tlPlayhead.style.left = `${pct}%`;
  }
}

function formatSelectedDuration(sec) {
  if (!sec || sec <= 0) return '0s';
  const t = Math.round(sec), h = Math.floor(t / 3600), m = Math.floor((t % 3600) / 60), s = t % 60;
  return h ? `${h}h ${m}m ${s}s` : m ? `${m}m ${s}s` : `${s}s`;
}

function updateTimecode() {
  if (!video) return;
  if (timecode) timecode.textContent = formatTimecode(video.currentTime);
  const dur = video.duration || 0;

  if (dur > 0 && isFinite(dur)) {
    if (!video.paused && timelineZoom > 1.001 && !isTimelineInteracting) {
      const win = getViewWindow();
      const inView = video.currentTime >= win.start && video.currentTime <= win.end;
      if (inView) {
        autoFollowPaused = false;
        updatePlayheadPosition();
      } else if (!autoFollowPaused) {
        viewStartSec = video.currentTime - win.viewDur * 0.15;
        clampTimelineView();
        renderTimelineView();
      } else {
        updatePlayheadPosition();
      }
    } else {
      updatePlayheadPosition();
    }

    if (isPlayingCut) {
      const curTime = video.currentTime;
      const currentSeg = cutSegments.find(s => curTime >= s.start && curTime < s.end);
      if (!currentSeg) {
        const nextSeg = cutSegments.find(s => s.start > curTime);
        if (nextSeg) {
          video.currentTime = nextSeg.start;
        } else {
          video.pause();
          isPlayingCut = false;
        }
      }
    }
  }
}

function formatTickTime(sec, showTenths = false) {
  const clamped = Math.max(0, sec || 0);
  const base = new Date(Math.floor(clamped) * 1000).toISOString().slice(11, 19);
  if (!showTenths) return base;
  const tenths = Math.floor((clamped % 1) * 10);
  return `${base}.${tenths}`;
}

function updateTimelineTicks() {
  const win = getViewWindow();
  if (!win.dur || win.dur <= 0) return;
  const ticks = document.getElementById('timeline-ticks');
  if (!ticks) return;
  const steps = 5;
  const showTenths = win.viewDur < 30;
  ticks.replaceChildren(
    ...Array.from({ length: steps }, (_, i) => {
      const t = win.start + (win.viewDur / (steps - 1)) * i;
      const span = document.createElement('span');
      span.className = 'tl-tick';
      span.textContent = formatTickTime(t, showTenths);
      return span;
    }),
  );
}

function selectActiveSegment(idx) {
  if (idx < 0 || idx >= cutSegments.length) return;
  activeSegmentIndex = idx;
  inPointSec = cutSegments[activeSegmentIndex].start;
  outPointSec = cutSegments[activeSegmentIndex].end;
  updateCutMarkersUI();
}

function updateCutMarkersUI() {
  const dur = video && video.duration ? video.duration : (outPointSec || 10);
  if (!dur || dur <= 0) return;

  if (cutSegments.length === 0) {
    cutSegments = [{ start: inPointSec, end: outPointSec || dur }];
    activeSegmentIndex = 0;
  }
  if (activeSegmentIndex >= cutSegments.length) {
    activeSegmentIndex = cutSegments.length - 1;
  }
  const curSeg = cutSegments[activeSegmentIndex];
  inPointSec = curSeg.start;
  outPointSec = curSeg.end;

  const inPct = timeToViewPct(inPointSec);
  const outPct = timeToViewPct(outPointSec || dur);

  if (tlStartMarker) {
    tlStartMarker.classList.toggle('is-out-of-view', inPct < -1 || inPct > 101);
    tlStartMarker.style.left = `${inPct}%`;
    tlStartMarker.title = window.t('Drag Start Point (Cut %(num)d) (or press I)', { num: activeSegmentIndex + 1 });
  }
  if (tlEndMarker) {
    tlEndMarker.classList.toggle('is-out-of-view', outPct < -1 || outPct > 101);
    tlEndMarker.style.left = `${outPct}%`;
    tlEndMarker.title = window.t('Drag End Point (Cut %(num)d) (or press O)', { num: activeSegmentIndex + 1 });
  }
  if (btnSetIn) btnSetIn.title = window.t('Set In-Point for Cut %(num)d (I)', { num: activeSegmentIndex + 1 });
  if (btnSetOut) btnSetOut.title = window.t('Set Out-Point for Cut %(num)d (O)', { num: activeSegmentIndex + 1 });

  const tlContent = document.getElementById('tl-content');
  if (tlContent) {
    const leftPct = Math.max(0, Math.min(100, inPct));
    const rightPct = Math.max(0, Math.min(100, outPct));
    tlContent.style.left = `${leftPct}%`;
    tlContent.style.width = `${Math.max(0, rightPct - leftPct)}%`;
  }

  const segmentsContainer = document.getElementById('tl-segments-container');
  if (segmentsContainer) {
    segmentsContainer.replaceChildren(
      ...cutSegments.map((seg, idx) => {
        const segDiv = document.createElement('div');
        const sPct = Math.max(0, Math.min(100, timeToViewPct(seg.start)));
        const ePct = Math.max(0, Math.min(100, timeToViewPct(seg.end)));
        segDiv.className = `tl-segment-block${idx === activeSegmentIndex ? ' is-active' : ''}`;
        segDiv.style.left = `${sPct}%`;
        segDiv.style.width = `${Math.max(0, ePct - sPct)}%`;
        segDiv.title = window.t(
          'Cut %(num)d: %(start)s - %(end)s (Drag to move cut, click to seek)',
          { num: idx + 1, start: formatTimecode(seg.start), end: formatTimecode(seg.end) }
        );
        segDiv.addEventListener('pointerdown', e => {
          if (e.button === 1 || e.shiftKey) return;
          if (isStudioViewOnly()) {
            selectActiveSegment(idx);
            return;
          }
          if (e.button !== 0) return;
          e.preventDefault();
          e.stopPropagation();

          if (idx !== activeSegmentIndex) {
            activeSegmentIndex = idx;
            inPointSec = seg.start;
            outPointSec = seg.end;
          }

          const pointerId = e.pointerId;
          const startX = e.clientX;
          let lastX = e.clientX;
          const origStart = seg.start;
          const origEnd = seg.end;
          const segDur = Math.max(0, origEnd - origStart);
          const curTime = video && Number.isFinite(video.currentTime) ? video.currentTime : origStart;
          const playheadOffset = curTime >= origStart && curTime <= origEnd ? curTime - origStart : 0;
          const minStart = idx > 0 ? cutSegments[idx - 1].end : 0;
          const maxEnd = idx < cutSegments.length - 1 ? cutSegments[idx + 1].start : dur;
          const maxStart = Math.max(minStart, maxEnd - segDur);
          let moved = false;

          let dragEnded = false;
          try {
            segmentsContainer.setPointerCapture(pointerId);
          } catch (_) {}
          beginTimelineInteraction();
          segDiv.classList.add('is-dragging');

          function onPointerMove(ev) {
            if (ev.pointerId !== pointerId || !tlTrack) return;
            if (!moved) {
              if (Math.abs(ev.clientX - startX) < 3) return;
              moved = true;
              lastX = startX;
            }

            const stepDx = ev.clientX - lastX;
            lastX = ev.clientX;
            const rect = tlTrack.getBoundingClientRect();
            if (rect.width <= 0) return;
            const win = getViewWindow();
            const deltaSec = (stepDx / rect.width) * win.viewDur;
            const newStart = Math.max(minStart, Math.min(maxStart, seg.start + deltaSec));
            const newEnd = newStart + segDur;

            seg.start = newStart;
            seg.end = newEnd;
            inPointSec = newStart;
            outPointSec = newEnd;
            boundsEdited = true;

            const nextSPct = Math.max(0, Math.min(100, timeToViewPct(newStart)));
            const nextEPct = Math.max(0, Math.min(100, timeToViewPct(newEnd)));
            const activeSegEl = segmentsContainer.children[idx] || segDiv;
            activeSegEl.style.left = `${nextSPct}%`;
            activeSegEl.style.width = `${Math.max(0, nextEPct - nextSPct)}%`;

            const mInPct = timeToViewPct(newStart);
            const mOutPct = timeToViewPct(newEnd);
            if (tlStartMarker) {
              tlStartMarker.classList.toggle('is-out-of-view', mInPct < -1 || mInPct > 101);
              tlStartMarker.style.left = `${mInPct}%`;
            }
            if (tlEndMarker) {
              tlEndMarker.classList.toggle('is-out-of-view', mOutPct < -1 || mOutPct > 101);
              tlEndMarker.style.left = `${mOutPct}%`;
            }
            if (tlContent) {
              tlContent.style.left = `${nextSPct}%`;
              tlContent.style.width = `${Math.max(0, nextEPct - nextSPct)}%`;
            }
            if (inputInPoint) inputInPoint.value = formatTimecode(newStart);
            if (inputOutPoint) inputOutPoint.value = formatTimecode(newEnd);
            if (video && video.duration && isFinite(video.duration)) {
              const targetTime = Math.max(0, Math.min(video.duration, newStart + playheadOffset));
              video.currentTime = targetTime;
              if (timecode) timecode.textContent = formatTimecode(targetTime);
              updatePlayheadPosition();
            }
          }

          function onPointerUp(ev) {
            if (ev.pointerId !== pointerId || dragEnded) return;
            dragEnded = true;
            try {
              segmentsContainer.releasePointerCapture(pointerId);
            } catch (_) {}
            endTimelineInteraction();
            segDiv.classList.remove('is-dragging');
            segmentsContainer.removeEventListener('pointermove', onPointerMove);
            segmentsContainer.removeEventListener('pointerup', onPointerUp);
            segmentsContainer.removeEventListener('pointercancel', onPointerUp);
            segmentsContainer.removeEventListener('lostpointercapture', onPointerUp);

            if (!moved && video && video.duration && isFinite(video.duration)) {
              video.currentTime = clientXToTime(ev.clientX);
            }
            updateCutMarkersUI();
          }

          segmentsContainer.addEventListener('pointermove', onPointerMove);
          segmentsContainer.addEventListener('pointerup', onPointerUp);
          segmentsContainer.addEventListener('pointercancel', onPointerUp);
          segmentsContainer.addEventListener('lostpointercapture', onPointerUp);
        });
        return segDiv;
      })
    );
  }

  if (inputInPoint) inputInPoint.value = formatTimecode(inPointSec);
  if (inputOutPoint) inputOutPoint.value = formatTimecode(outPointSec);

  const segmentsList = document.getElementById('segments-list');
  if (segmentsList) {
    segmentsList.replaceChildren(
      ...cutSegments.map((seg, idx) => {
        const tab = document.createElement('div');
        tab.className = `segment-tab${idx === activeSegmentIndex ? ' active' : ''}`;
        tab.setAttribute('role', 'tab');
        tab.setAttribute('aria-selected', idx === activeSegmentIndex ? 'true' : 'false');
        tab.tabIndex = 0;

        const titleSpan = document.createElement('span');
        const segDur = Math.max(0, seg.end - seg.start);
        titleSpan.textContent = window.t('Cut %(num)d (%(duration)s)', {
          num: idx + 1,
          duration: formatSelectedDuration(segDur),
        });
        tab.appendChild(titleSpan);

        const activateTab = () => {
          selectActiveSegment(idx);
          if (video && isFinite(video.duration)) {
            video.currentTime = seg.start;
            ensureTimeInView(seg.start);
          }
        };

        tab.addEventListener('click', (e) => {
          if (e.target.closest('.segment-tab-del')) return;
          activateTab();
        });

        tab.addEventListener('keydown', (e) => {
          if (e.target.closest('.segment-tab-del')) return;
          if (e.key === 'Enter' || e.key === ' ') {
            e.preventDefault();
            activateTab();
          }
        });

        if (cutSegments.length > 1) {
          const delBtn = document.createElement('button');
          delBtn.type = 'button';
          delBtn.className = 'segment-tab-del';
          delBtn.title = window.t('Delete Cut %(num)d', { num: idx + 1 });
          delBtn.setAttribute('aria-label', window.t('Delete Cut %(num)d', { num: idx + 1 }));
          delBtn.textContent = '×';
          delBtn.addEventListener('click', (e) => {
            e.stopPropagation();
            deleteSegment(idx);
          });
          tab.appendChild(delBtn);
        }
        return tab;
      })
    );
    if (cutSegments.length === 1) {
      const hint = document.createElement('span');
      hint.className = 'segment-hint';
      hint.textContent = window.t('Use "Add Cut" or press S to split cuts');
      segmentsList.appendChild(hint);
    }
  }

  const subList = document.getElementById('submission-timestamps-list');
  if (subList) {
    subList.replaceChildren(
      ...cutSegments.map((seg, idx) => {
        const pill = document.createElement('div');
        pill.className = 'timestamp-range-pill';
        const inSpan = document.createElement('span');
        inSpan.className = 'timestamp-val';
        inSpan.textContent = formatTimecode(seg.start);
        if (idx === 0) inSpan.id = 'review-in-point';

        const outSpan = document.createElement('span');
        outSpan.className = 'timestamp-val';
        outSpan.textContent = formatTimecode(seg.end);
        if (idx === cutSegments.length - 1) outSpan.id = 'review-out-point';

        const unitIn = document.createElement('div');
        unitIn.className = 'timestamp-unit';
        const labelIn = document.createElement('span');
        labelIn.className = 'timestamp-label';
        labelIn.textContent = window.t('Cut %(num)d In', { num: idx + 1 });
        unitIn.appendChild(labelIn);
        unitIn.appendChild(inSpan);

        const arrow = document.createElement('span');
        arrow.className = 'timestamp-arrow';
        arrow.textContent = '→';

        const unitOut = document.createElement('div');
        unitOut.className = 'timestamp-unit';
        const labelOut = document.createElement('span');
        labelOut.className = 'timestamp-label';
        labelOut.textContent = window.t('Cut %(num)d Out', { num: idx + 1 });
        unitOut.appendChild(labelOut);
        unitOut.appendChild(outSpan);

        pill.appendChild(unitIn);
        pill.appendChild(arrow);
        pill.appendChild(unitOut);
        return pill;
      })
    );
  }

  const reviewDur = document.getElementById('review-duration');
  const totalDuration = cutSegments.reduce((sum, s) => sum + Math.max(0, s.end - s.start), 0);
  if (reviewDur) reviewDur.textContent = formatTimecode(totalDuration);

  const reviewDurLabel = document.getElementById('review-duration-label');
  if (reviewDurLabel) {
    reviewDurLabel.textContent = cutSegments.length > 1
      ? window.t('Total Cut Duration (%(num)d cuts):', { num: cutSegments.length })
      : window.t('Cut Duration:');
  }

  const cutDurationBadge = document.getElementById('cut-duration-badge');
  if (cutDurationBadge) {
    if (cutSegments.length > 1) {
      cutDurationBadge.textContent = window.t('Total Cut (%(num)d cuts): %(duration)s', {
        num: cutSegments.length,
        duration: formatSelectedDuration(totalDuration),
      });
    } else {
      cutDurationBadge.textContent = window.t('Selected Cut: %(duration)s', {
        duration: formatSelectedDuration(totalDuration),
      });
    }
  }
  updateTimelineZoomUI();

  const btnAdd = document.getElementById('btn-add-segment');
  const btnSplit = document.getElementById('btn-split-segment');
  const atMaxSegments = cutSegments.length >= MAX_CUT_SEGMENTS;
  if (btnAdd && !isStudioViewOnly()) {
    btnAdd.disabled = atMaxSegments;
    btnAdd.title = atMaxSegments
      ? window.t('Maximum limit of %(num)d cut segments reached', { num: MAX_CUT_SEGMENTS })
      : window.t('Add another cut segment');
  }
  if (btnSplit && !isStudioViewOnly()) {
    btnSplit.disabled = atMaxSegments;
    btnSplit.title = atMaxSegments
      ? window.t('Maximum limit of %(num)d cut segments reached', { num: MAX_CUT_SEGMENTS })
      : window.t('Split current cut at playhead (S)');
  }
}

function setInPoint(timeSec) {
  if (isStudioViewOnly()) return;
  const dur = (video?.duration > 0) ? video.duration : Infinity;
  const cur = cutSegments[activeSegmentIndex];
  if (!cur) return;

  const prevEnd = activeSegmentIndex > 0 ? cutSegments[activeSegmentIndex - 1].end : 0;
  const maxIn = cur.end > 0 ? cur.end - 0.1 : dur;
  cur.start = Math.max(prevEnd, Math.min(timeSec, maxIn));
  inPointSec = cur.start;
  boundsEdited = true;
  updateCutMarkersUI();
}

function setOutPoint(timeSec) {
  if (isStudioViewOnly()) return;
  const dur = (video?.duration > 0) ? video.duration : Infinity;
  const cur = cutSegments[activeSegmentIndex];
  if (!cur) return;

  const minOut = cur.start + 0.1;
  const nextStart = activeSegmentIndex < cutSegments.length - 1 ? cutSegments[activeSegmentIndex + 1].start : dur;
  cur.end = Math.min(nextStart, Math.max(timeSec, minOut));
  outPointSec = cur.end;
  boundsEdited = true;
  updateCutMarkersUI();
}

function addSegment() {
  if (isStudioViewOnly()) return;
  if (cutSegments.length >= MAX_CUT_SEGMENTS) {
    if (window.Modal) {
      Modal.alert({
        title: window.t('Segment Limit Reached'),
        message: window.t(
          'A talk can have at most %(num)d cut segments. Please remove or merge segments before adding another.',
          { num: MAX_CUT_SEGMENTS }
        ),
        variant: 'warning',
      });
    }
    return;
  }
  const dur = (video?.duration > 0) ? video.duration : 10;
  cutSegments.sort((a, b) => a.start - b.start);

  const t = video && isFinite(video.currentTime) ? video.currentTime : 0;
  let newStart = -1;
  let newEnd = -1;

  const insideSeg = cutSegments.some(s => t >= s.start && t < s.end);
  if (!insideSeg && t < dur - 0.5) {
    const nextSeg = cutSegments.find(s => s.start > t);
    const maxE = nextSeg ? nextSeg.start : dur;
    if (maxE > t + 0.2) {
      newStart = t;
      newEnd = Math.min(maxE, t + Math.min(300, (maxE - t)));
    }
  }

  if (newStart === -1) {
    const lastSeg = cutSegments[cutSegments.length - 1];
    if (lastSeg && lastSeg.end < dur - 0.5) {
      newStart = lastSeg.end;
      newEnd = dur;
    }
  }

  if (newStart === -1) {
    for (let i = 0; i < cutSegments.length - 1; i++) {
      if (cutSegments[i + 1].start - cutSegments[i].end > 1.0) {
        newStart = cutSegments[i].end;
        newEnd = cutSegments[i + 1].start;
        break;
      }
    }
  }

  if (newStart === -1 || newEnd <= newStart) {
    if (window.Modal) {
      Modal.alert({
        title: window.t('No Available Space'),
        message: window.t('No gap remaining on timeline to add a new cut segment. Adjust or split existing cuts.'),
        variant: 'warning',
      });
    }
    return;
  }

  const newSeg = { start: newStart, end: newEnd };
  cutSegments.push(newSeg);
  cutSegments.sort((a, b) => a.start - b.start);
  activeSegmentIndex = cutSegments.indexOf(newSeg);
  boundsEdited = true;
  updateCutMarkersUI();
}

function splitCurrentSegment() {
  if (isStudioViewOnly()) return;
  if (cutSegments.length >= MAX_CUT_SEGMENTS) {
    if (window.Modal) {
      Modal.alert({
        title: window.t('Segment Limit Reached'),
        message: window.t(
          'A talk can have at most %(num)d cut segments. Please remove or merge segments before splitting.',
          { num: MAX_CUT_SEGMENTS }
        ),
        variant: 'warning',
      });
    }
    return;
  }
  const t = video ? video.currentTime : 0;
  const cur = cutSegments[activeSegmentIndex];
  if (!cur) return;
  if (t <= cur.start + 0.5 || t >= cur.end - 0.5) {
    if (window.Modal) {
      Modal.alert({
        title: window.t('Cannot Split Here'),
        message: window.t('Move the playhead inside the active cut segment (at least 0.5s from start/end) to split it.'),
        variant: 'warning',
      });
    }
    return;
  }

  const newSeg = { start: t, end: cur.end };
  cur.end = t;
  cutSegments.splice(activeSegmentIndex + 1, 0, newSeg);
  activeSegmentIndex++;
  boundsEdited = true;
  updateCutMarkersUI();
}

function deleteSegment(idx) {
  if (isStudioViewOnly()) return;
  if (cutSegments.length <= 1) return;
  cutSegments.splice(idx, 1);
  if (activeSegmentIndex > idx || activeSegmentIndex >= cutSegments.length) {
    activeSegmentIndex = Math.max(0, activeSegmentIndex - 1);
  }
  boundsEdited = true;
  updateCutMarkersUI();
}

// ── Interactive Timeline Dragging & Seeking ─────────────────────
if (tlTrack) {
  let activeTrackPointerId = null;
  let trackDragMode = null;
  let panLastClientX = 0;

  function seekTrackFromEvent(e) {
    if (video && video.duration && isFinite(video.duration)) {
      autoFollowPaused = false;
      video.currentTime = clientXToTime(e.clientX);
    }
  }

  tlTrack.addEventListener('pointerdown', e => {
    if (activeTrackPointerId !== null) return;
    if (e.button !== 0 && e.button !== 1) return;
    if (tlStartMarker && (e.target === tlStartMarker || tlStartMarker.contains(e.target))) return;
    if (tlEndMarker && (e.target === tlEndMarker || tlEndMarker.contains(e.target))) return;
    activeTrackPointerId = e.pointerId;
    beginTimelineInteraction();
    try {
      tlTrack.setPointerCapture(activeTrackPointerId);
    } catch (_) {}
    if ((e.button === 1 || e.shiftKey) && timelineZoom > 1.001) {
      e.preventDefault();
      trackDragMode = 'pan';
      panLastClientX = e.clientX;
      tlTrack.classList.add('is-panning');
    } else {
      trackDragMode = 'scrub';
      seekTrackFromEvent(e);
    }
  });

  tlTrack.addEventListener('pointermove', e => {
    if (activeTrackPointerId === null || e.pointerId !== activeTrackPointerId) return;
    if (trackDragMode === 'pan') {
      const rect = tlTrack.getBoundingClientRect();
      const dx = e.clientX - panLastClientX;
      panLastClientX = e.clientX;
      if (rect.width > 0) {
        const win = getViewWindow();
        panTimelineBy((-dx / rect.width) * win.viewDur);
      }
    } else {
      seekTrackFromEvent(e);
    }
  });

  function stopTrackScrub(e) {
    if (activeTrackPointerId === null || e.pointerId !== activeTrackPointerId) return;
    try {
      tlTrack.releasePointerCapture(activeTrackPointerId);
    } catch (_) {}
    activeTrackPointerId = null;
    trackDragMode = null;
    endTimelineInteraction();
    tlTrack.classList.remove('is-panning');
  }

  tlTrack.addEventListener('pointerup', stopTrackScrub);
  tlTrack.addEventListener('pointercancel', stopTrackScrub);

  tlTrack.addEventListener('wheel', e => {
    const dur = getTimelineDuration();
    if (!dur || dur <= 0) return;
    const rect = tlTrack.getBoundingClientRect();
    if (rect.width <= 0) return;

    const unitScale = e.deltaMode === 1 ? 20 : e.deltaMode === 2 ? 200 : 1;
    const dx = e.deltaX * unitScale;
    const dy = e.deltaY * unitScale;

    const isPan = !e.ctrlKey && (Math.abs(dx) > Math.abs(dy) || (e.shiftKey && dy !== 0));
    if (isPan) {
      if (timelineZoom <= 1.001) return;
      e.preventDefault();
      const deltaPx = Math.abs(dx) > Math.abs(dy) ? dx : dy;
      const win = getViewWindow();
      panTimelineBy((deltaPx / rect.width) * win.viewDur);
      return;
    }

    if (dy !== 0) {
      e.preventDefault();
      const clampedDelta = Math.max(-120, Math.min(120, dy));
      const factor = Math.exp(-clampedDelta * (e.ctrlKey ? 0.01 : 0.0035));
      const anchorTime = clientXToTime(e.clientX);
      setTimelineZoom(timelineZoom * factor, anchorTime);
    }
  }, { passive: false });
}

// ── Timeline Zoom Controls & Scrollbar ──────────────────────────
if (btnTlZoomIn) {
  btnTlZoomIn.addEventListener('click', () => setTimelineZoom(timelineZoom * 1.6));
}
if (btnTlZoomOut) {
  btnTlZoomOut.addEventListener('click', () => setTimelineZoom(timelineZoom / 1.6));
}
if (btnTlZoomFit) {
  btnTlZoomFit.addEventListener('click', fitTimelineToCuts);
}
if (btnTlZoomReset) {
  btnTlZoomReset.addEventListener('click', () => setTimelineZoom(1));
}
if (tlZoomSlider) {
  tlZoomSlider.addEventListener('input', () => {
    const dur = getTimelineDuration();
    const maxZoom = getMaxTimelineZoom(dur);
    const val = parseFloat(tlZoomSlider.value) || 0;
    const nextZoom = maxZoom > 1.01 ? Math.pow(maxZoom, val / 100) : 1;
    setTimelineZoom(nextZoom);
  });
}

if (tlScrollbar && tlScrollbarThumb) {
  let sbPointerId = null;
  let sbLastX = 0;

  tlScrollbar.addEventListener('pointerdown', e => {
    if (e.button !== 0 || sbPointerId !== null || timelineZoom <= 1.001) return;
    const dur = getTimelineDuration();
    if (!dur || dur <= 0) return;
    e.preventDefault();
    sbPointerId = e.pointerId;
    beginTimelineInteraction();
    try {
      tlScrollbar.setPointerCapture(sbPointerId);
    } catch (_) {}

    const rect = tlScrollbar.getBoundingClientRect();
    const win = getViewWindow();
    const maxStart = Math.max(0, dur - win.viewDur);
    if (e.target !== tlScrollbarThumb && rect.width > 0) {
      const thumbW = tlScrollbarThumb.offsetWidth || 24;
      const travel = Math.max(1, rect.width - thumbW);
      const clickFrac = Math.max(0, Math.min(1, (e.clientX - rect.left - thumbW / 2) / travel));
      viewStartSec = clickFrac * maxStart;
      clampTimelineView();
      if (video && Number.isFinite(video.currentTime)) {
        const nextWin = getViewWindow();
        autoFollowPaused = video.currentTime < nextWin.start || video.currentTime > nextWin.end;
      }
      renderTimelineView();
    }

    sbLastX = e.clientX;
    tlScrollbarThumb.classList.add('is-dragging');
  });

  tlScrollbar.addEventListener('pointermove', e => {
    if (sbPointerId === null || e.pointerId !== sbPointerId) return;
    const rect = tlScrollbar.getBoundingClientRect();
    const dur = getTimelineDuration();
    if (rect.width <= 0 || dur <= 0) return;
    const win = getViewWindow();
    const maxStart = Math.max(0, dur - win.viewDur);
    const travel = Math.max(1, rect.width - (tlScrollbarThumb.offsetWidth || 24));
    const dx = e.clientX - sbLastX;
    sbLastX = e.clientX;
    viewStartSec += (dx / travel) * maxStart;
    clampTimelineView();
    if (video && Number.isFinite(video.currentTime)) {
      const nextWin = getViewWindow();
      autoFollowPaused = video.currentTime < nextWin.start || video.currentTime > nextWin.end;
    }
    renderTimelineView();
  });

  function stopScrollbarDrag(e) {
    if (sbPointerId === null || e.pointerId !== sbPointerId) return;
    try {
      tlScrollbar.releasePointerCapture(sbPointerId);
    } catch (_) {}
    sbPointerId = null;
    endTimelineInteraction();
    tlScrollbarThumb.classList.remove('is-dragging');
  }

  tlScrollbar.addEventListener('pointerup', stopScrollbarDrag);
  tlScrollbar.addEventListener('pointercancel', stopScrollbarDrag);

  tlScrollbar.addEventListener('keydown', e => {
    if (timelineZoom <= 1.001) return;
    const win = getViewWindow();
    if (!win.dur || win.dur <= 0) return;
    let delta = null;
    if (e.key === 'ArrowLeft') delta = -win.viewDur * 0.1;
    else if (e.key === 'ArrowRight') delta = win.viewDur * 0.1;
    else if (e.key === 'PageUp') delta = -win.viewDur * 0.8;
    else if (e.key === 'PageDown') delta = win.viewDur * 0.8;
    else if (e.key === 'Home') delta = -win.start;
    else if (e.key === 'End') delta = win.dur;
    if (delta !== null) {
      e.preventDefault();
      e.stopPropagation();
      panTimelineBy(delta);
    }
  });
}

function setupMarkerDrag(markerEl, isStart) {
  if (!markerEl || !tlTrack) return;
  let activePointerId = null;

  markerEl.addEventListener('pointerdown', e => {
    if (e.button !== 0 || isStudioViewOnly()) return;
    if (activePointerId !== null) return;
    e.preventDefault();
    e.stopPropagation();
    activePointerId = e.pointerId;
    beginTimelineInteraction();
    try {
      markerEl.setPointerCapture(activePointerId);
    } catch (_) {}

    function onPointerMove(ev) {
      if (ev.pointerId !== activePointerId) return;
      const timeAtCursor = clientXToTime(ev.clientX);

      if (isStart) setInPoint(timeAtCursor);
      else setOutPoint(timeAtCursor);
      if (video && video.duration) {
        video.currentTime = isStart ? inPointSec : outPointSec;
      }
    }

    function onPointerUp(ev) {
      if (ev.pointerId !== activePointerId) return;
      try {
        markerEl.releasePointerCapture(activePointerId);
      } catch (_) {}
      activePointerId = null;
      endTimelineInteraction();
      markerEl.removeEventListener('pointermove', onPointerMove);
      markerEl.removeEventListener('pointerup', onPointerUp);
      markerEl.removeEventListener('pointercancel', onPointerUp);
      markerEl.removeEventListener('lostpointercapture', onPointerUp);
    }

    markerEl.addEventListener('pointermove', onPointerMove);
    markerEl.addEventListener('pointerup', onPointerUp);
    markerEl.addEventListener('pointercancel', onPointerUp);
    markerEl.addEventListener('lostpointercapture', onPointerUp);
  });
}

setupMarkerDrag(tlStartMarker, true);
setupMarkerDrag(tlEndMarker, false);

// ── In/Out Buttons & Inputs ─────────────────────────────────────
if (btnSetIn) {
  btnSetIn.addEventListener('click', () => {
    if (video) setInPoint(video.currentTime);
  });
}

if (btnSetOut) {
  btnSetOut.addEventListener('click', () => {
    if (video) setOutPoint(video.currentTime);
  });
}

if (inputInPoint) {
  inputInPoint.addEventListener('change', () => {
    setInPoint(parseTimecode(inputInPoint.value));
  });
}

if (inputOutPoint) {
  inputOutPoint.addEventListener('change', () => {
    setOutPoint(parseTimecode(inputOutPoint.value));
  });
}

if (btnAddSegment) {
  btnAddSegment.addEventListener('click', () => addSegment());
}

if (btnSplitSegment) {
  btnSplitSegment.addEventListener('click', () => splitCurrentSegment());
}

if (btnPlayCut) {
  btnPlayCut.addEventListener('click', () => {
    if (!video || !video.src) return;
    if (cutSegments.length === 0) return;
    const curTime = video.currentTime;
    const insideSeg = cutSegments.find(s => curTime >= s.start && curTime < s.end);
    if (!insideSeg) {
      const target = cutSegments[activeSegmentIndex]?.start || cutSegments[0].start;
      video.currentTime = target;
      ensureTimeInView(target);
    }
    isPlayingCut = true;
    video.play().catch(() => {});
  });
}

// ── Jump to Timecode Input ──────────────────────────────────────
if (jumpInput) {
  jumpInput.addEventListener('keydown', e => {
    if (e.key === 'Enter') {
      const targetSec = parseTimecode(jumpInput.value);
      if (video && isFinite(targetSec)) {
        const clamped = Math.max(0, Math.min(video.duration || 0, targetSec));
        video.currentTime = clamped;
        ensureTimeInView(clamped);
        jumpInput.blur();
      }
    }
  });
}

// ── Player Controls: Fine, Big & Mega Seeks ─────────────────────
function togglePlay() {
  if (!video || !video.src) return;
  if (video.paused) video.play().catch(() => {});
  else video.pause();
}

function seekBy(seconds) {
  if (!video || !video.src) return;
  const target = Math.max(0, Math.min(video.duration || 0, video.currentTime + seconds));
  video.currentTime = target;
  ensureTimeInView(target);
}

if (video) {
  video.addEventListener('timeupdate', updateTimecode);
  video.addEventListener('play', () => {
    if (iconPlay) iconPlay.style.display = 'none';
    if (iconPause) iconPause.style.display = 'block';
  });
  video.addEventListener('pause', () => {
    if (iconPlay) iconPlay.style.display = 'block';
    if (iconPause) iconPause.style.display = 'none';
    isPlayingCut = false;
  });
  function initializeVideoMetadata() {
    const duration = (video?.duration > 0) ? video.duration : 10;
    if (!boundsEdited) {
      const shell = getStudioShell() || shellInit;
      const isRaw = getActiveVideoCategory() === 'raw';
      let loadedSegments = null;
      if (isRaw && shell?.dataset?.cutSegments) {
        try {
          const parsed = JSON.parse(shell.dataset.cutSegments);
          if (Array.isArray(parsed) && parsed.length > 0) {
            loadedSegments = parsed
              .map(s => ({
                start: Math.max(0, Math.min(parseFloat(s.start) || 0, duration)),
                end: Math.max(0, Math.min(parseFloat(s.end) || 0, duration)),
              }))
              .filter(s => s.end > s.start);
          }
        } catch (_) {}
      }

      if (loadedSegments && loadedSegments.length > 0) {
        cutSegments = loadedSegments;
      } else {
        const rawStart = isRaw ? parseFloat(shell?.dataset?.cutStart) : NaN;
        const rawEnd = isRaw ? parseFloat(shell?.dataset?.cutEnd) : NaN;
        const s = (!isNaN(rawStart) && rawStart >= 0) ? Math.min(rawStart, duration - 0.1) : 0;
        const e = (!isNaN(rawEnd) && rawEnd > s) ? Math.min(duration, rawEnd) : duration;
        cutSegments = [{ start: s, end: e }];
      }
      activeSegmentIndex = 0;
      inPointSec = cutSegments[0].start;
      outPointSec = cutSegments[0].end;
    } else {
      for (const seg of cutSegments) {
        if (seg.end > duration) seg.end = duration;
      }
      inPointSec = cutSegments[activeSegmentIndex]?.start || 0;
      outPointSec = cutSegments[activeSegmentIndex]?.end || duration;
    }
    // Seek playhead to pre-seeded inPoint so the speaker sees their talk start, not 00:00.
    if (!boundsEdited && inPointSec > 0 && video.duration > inPointSec) {
      video.currentTime = inPointSec;
    }
    updateTimecode();
    if (!boundsEdited) {
      fitTimelineToCuts();
    } else {
      clampTimelineView();
      renderTimelineView();
    }
    if (durationDisplay) durationDisplay.textContent = `/ ${formatTimecode(video.duration)}`;
  }

  video.addEventListener('loadedmetadata', initializeVideoMetadata);

  if (video.readyState >= 1) {
    initializeVideoMetadata();
  }
  video.addEventListener('durationchange', renderTimelineView);
}

if (btnPlay) btnPlay.addEventListener('click', togglePlay);
if (btnSkipBack) btnSkipBack.addEventListener('click', () => seekBy(-5));
if (btnSkipFwd) btnSkipFwd.addEventListener('click', () => seekBy(5));
if (btnSeekBigBack) btnSeekBigBack.addEventListener('click', () => seekBy(-60));
if (btnSeekBigFwd) btnSeekBigFwd.addEventListener('click', () => seekBy(60));
if (btnSeekMegaBack) btnSeekMegaBack.addEventListener('click', () => seekBy(-300));
if (btnSeekMegaFwd) btnSeekMegaFwd.addEventListener('click', () => seekBy(300));

if (btnPrevFrame) {
  btnPrevFrame.addEventListener('click', () => {
    if (video && video.src) {
      video.pause();
      seekBy(-0.5);
    }
  });
}
if (btnNextFrame) {
  btnNextFrame.addEventListener('click', () => {
    if (video && video.src) {
      video.pause();
      seekBy(0.5);
    }
  });
}

function toggleMute() {
  if (!video) return;
  video.muted = !video.muted;
  updateMuteUI();
}

function updateMuteUI() {
  if (!btnMute || !video) return;
  btnMute.classList.toggle('is-muted', video.muted);
  btnMute.setAttribute('title', video.muted ? window.t('Unmute (M)') : window.t('Mute (M)'));
}

if (btnMute) btnMute.addEventListener('click', toggleMute);
if (video) video.addEventListener('volumechange', updateMuteUI);

if (speedSel) {
  speedSel.addEventListener('change', () => {
    if (video) video.playbackRate = parseFloat(speedSel.value);
  });
}

// Global hotkeys
document.addEventListener('keydown', e => {
  if (['INPUT', 'TEXTAREA', 'SELECT'].includes(e.target.tagName)) return;
  if (e.code === 'Space') {
    e.preventDefault();
    togglePlay();
  } else if (e.code === 'KeyM') {
    toggleMute();
  } else if (e.code === 'KeyI') {
    if (video && btnSetIn) setInPoint(video.currentTime);
  } else if (e.code === 'KeyO') {
    if (video && btnSetOut) setOutPoint(video.currentTime);
  } else if (e.code === 'KeyS' && !e.ctrlKey && !e.metaKey) {
    if (video && btnSplitSegment) splitCurrentSegment();
  } else if (e.code === 'ArrowLeft') {
    if (video && video.src) seekBy(e.shiftKey ? -60 : -5);
  } else if (e.code === 'ArrowRight') {
    if (video && video.src) seekBy(e.shiftKey ? 60 : 5);
  } else if ((e.key === '=' || e.key === '+') && !e.ctrlKey && !e.metaKey && !e.altKey) {
    setTimelineZoom(timelineZoom * 1.6);
  } else if (e.key === '-' && !e.ctrlKey && !e.metaKey && !e.altKey) {
    setTimelineZoom(timelineZoom / 1.6);
  } else if (e.key === '0' && !e.ctrlKey && !e.metaKey && !e.altKey) {
    fitTimelineToCuts();
  }
});

// ── Interactive Pipeline Actions ────────────────────────────────
function parseSpeakerEmails(raw) {
  return raw ? [...new Set(String(raw).split(',').map(e => e.trim().toLowerCase()).filter(Boolean))] : [];
}

async function promptExistingEdit(talkId, info, { reloadOnKeep = false } = {}) {
  if (!window.Modal) return;
  const status = info?.status || '';
  const who = info?.cut_by_email || window.t('Another speaker');
  const parsedTime = info?.cut_at ? new Date(info.cut_at) : null;
  const when = parsedTime && !isNaN(parsedTime.getTime())
    ? parsedTime.toLocaleString(document.documentElement.lang || undefined)
    : '';

  const lockNotice = ['cutting', 'generating_previews'].includes(status)
    ? {
        title: window.t('Edit Currently Processing'),
        message: when
          ? window.t('%(who)s just submitted an edit (%(when)s) and the preview is still rendering. Please check back shortly.', { who, when })
          : window.t('%(who)s just submitted an edit and the preview is still rendering. Please check back shortly.', { who }),
      }
    : ['assembling', 'transcoding', 'uploading', 'done'].includes(status)
      ? {
          title: window.t('Video Already Finalized'),
          message: window.t('This video has already been edited and approved by a co-speaker. Edits are locked — please contact an organizer if a change is still required.'),
        }
      : null;
  if (lockNotice) {
    await Modal.alert(lockNotice);
    if (reloadOnKeep) location.reload();
    return;
  }

  const change = await Modal.confirm({
    title: window.t('Edit Already Exists'),
    message: when
      ? window.t('%(who)s already edited this video on %(when)s.\n\nKeep and review the current edit, or change it (pre-loading the existing cut points)?', { who, when })
      : window.t('%(who)s already edited this video.\n\nKeep and review the current edit, or change it (pre-loading the existing cut points)?', { who }),
    confirmText: window.t('Change the edit'),
    cancelText: window.t('Keep / review current edit'),
    variant: 'warning',
  });
  if (change) {
    if (status === 'preview') {
      await postAPI(`/talks/${talkId}/review`, { decision: 'needs_work', note: 'Edit video' });
    }
    location.reload();
  } else if (reloadOnKeep) {
    location.reload();
  }
}

function maybeShowSpeakerEditModal() {
  const shell = getStudioShell();
  if (!shell || shell.dataset.speakerViewer !== 'true') return;
  const status = getTalkStatus();
  const isSpeakerOnly = shell.dataset.speakerLocked === 'true';
  const editedByOther = shell.dataset.otherSpeakerEdited === 'true';
  const speakers = parseSpeakerEmails(shell.dataset.speakerEmails || shell.dataset.speakerEmail);

  if (
    (status === 'preview' && (editedByOther || (speakers.length > 1 && !shell.dataset.cutByEmail))) ||
    (isSpeakerOnly && ['cutting', 'generating_previews'].includes(status) && editedByOther) ||
    (isSpeakerOnly && ['assembling', 'transcoding', 'uploading', 'done'].includes(status) && (speakers.length > 1 || editedByOther))
  ) {
    promptExistingEdit(getTalkId(), {
      status,
      cut_by_email: shell.dataset.cutByEmail || '',
      cut_at: shell.dataset.cutAt || '',
    }).catch((err) => {
      Modal.alert({
        title: window.t('Action Failed'),
        message: err?.message || window.t('Unable to update talk status.'),
        variant: 'danger',
      });
    });
  }
}

async function postAPI(path, body = {}, method = 'POST') {
  const res = await (window.authFetch || fetch)(path, {
    method,
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(body),
  });
  if (!res.ok) {
    const data = await res.json().catch(() => ({}));
    const detailMsg = typeof data.detail === 'string'
      ? data.detail
      : (Array.isArray(data.detail) && data.detail[0]?.msg
        ? data.detail[0].msg.replace(/^Value error,\s*/i, '')
        : '');
    const err = new Error(detailMsg || window.t('Server responded with %(status)s', { status: res.status }));
    err.status = res.status;
    err.data = data;
    throw err;
  }
  return res.json();
}

function setBtnBusy(btn, isBusy, busyText = window.t('Processing...')) {
  if (!btn) return;
  btn.disabled = isBusy;
  if (isBusy) {
    if (!btn.dataset.origText) btn.dataset.origText = btn.textContent.trim();
    btn.textContent = busyText;
  } else {
    btn.textContent = btn.dataset.origText || window.t('Submit');
  }
}

window.approveTalk = async function(id) {
  if (isStudioViewOnly()) return;
  if (!id || typeof id !== 'number') id = getTalkId();
  const notes = (document.getElementById('review-notes-input') || {}).value || '';
  const btn = document.getElementById('btn-approve');
  const talkStatus = getTalkStatus();

  if (['detecting', 'cutting', 'generating_previews', 'assembling', 'transcoding', 'uploading'].includes(talkStatus)) {
    await Modal.alert({
      title: window.t('Processing in Background'),
      message: window.t(
        'Talk is currently processing in background (%(status)s). Please wait for this stage to finish.',
        { status: STATUS_LABELS[talkStatus] || talkStatus }
      ),
    });
    return;
  }
  if (talkStatus === 'waiting_for_files') {
    await Modal.alert({
      title: window.t('Video Recording Required'),
      message: window.t('Please upload a video recording before approving.'),
    });
    return;
  }

  setBtnBusy(btn, true, window.t('Processing...'));

  const targetStage = talkStatus === 'preview'
    ? 'transcoding'
    : (talkStatus === 'pending_bounds' || talkStatus === 'needs_work'
      ? 'cutting'
      : (talkStatus === 'pending_intro_outro' ? 'assembling' : talkStatus));
  showStudioLoader(targetStage);

  const progressWrap = document.getElementById('pipeline-progress-wrap');
  const progressFill = document.getElementById('pipeline-progress-fill');
  const progressPct = document.getElementById('pipeline-progress-pct');
  const progressDesc = document.getElementById('pipeline-progress-desc');

  if (progressWrap) progressWrap.style.display = 'block';
  if (progressFill) {
    progressFill.style.width = '0%';
    progressFill.classList.add('animated');
  }
  if (progressPct) progressPct.textContent = window.t('Processing');
  if (progressDesc) progressDesc.textContent = window.t('Executing processing pipeline...');

  try {
    if (talkStatus === 'pending_approval') {
      await postAPI(`/talks/${id}/approve`, { decision: 'approve' });
    } else if (talkStatus === 'pending_bounds' || talkStatus === 'needs_work') {
      const isPreview = getActiveVideoCategory() === 'preview';
      if (isPreview && cutSegments && cutSegments.length > 1) {
        throw new Error(window.t('Multi-segment cuts cannot be edited or submitted from the preview source. Please switch to the Raw Recording source.'));
      }
      const dur = (video?.duration > 0) ? video.duration : (outPointSec || 10);
      const base = isPreview ? (parseFloat(getStudioShell()?.dataset?.cutStart) || 0) : 0;
      const formattedSegments = (cutSegments && cutSegments.length > 0 ? cutSegments : [{ start: inPointSec, end: outPointSec }]).map(s => {
        const clampedIn = Math.max(0, Math.min(s.start, dur - 0.1));
        const clampedOut = Math.min(dur, Math.max(s.end, clampedIn + 0.1));
        return {
          start: formatTimecode(clampedIn + base),
          end: formatTimecode(clampedOut + base),
        };
      });
      const cutPayload = {
        segments: formattedSegments,
        cut_start: formattedSegments[0].start,
        cut_end: formattedSegments[formattedSegments.length - 1].end,
        expected_cut_at: getStudioShell()?.dataset?.cutAt || null,
      };
      if (notes) cutPayload.note = notes;
      await postAPI(`/talks/${id}/cut`, cutPayload);
    } else if (talkStatus === 'preview') {
      await postAPI(`/talks/${id}/review`, { decision: 'approve', note: notes || 'Approved in review studio' });
    } else if (talkStatus === 'pending_intro_outro') {
      const includeIntro = document.getElementById('check-include-intro')
        ? document.getElementById('check-include-intro').checked
        : false;
      const includeOutro = document.getElementById('check-include-outro')
        ? document.getElementById('check-include-outro').checked
        : false;
      const introSource = document.querySelector('input[name="intro_source"]:checked')?.value || 'generated';
      const outroSource = document.querySelector('input[name="outro_source"]:checked')?.value || 'generated';
      let customIntroPath = document.getElementById('custom-intro-path')?.value?.trim() || null;
      let customOutroPath = document.getElementById('custom-outro-path')?.value?.trim() || null;

      async function uploadCustomBumper(type, pathVal) {
        const fileInput = document.getElementById(`custom-${type}-file`);
        if (!fileInput?.files?.[0] || (pathVal && pathVal.startsWith('/'))) return pathVal;
        const fd = new FormData();
        fd.append('file', fileInput.files[0]);
        fd.append('kind', type);
        const res = await (window.authFetch || fetch)(`/talks/${id}/bumpers/upload`, {
          method: 'POST',
          body: fd,
        });
        if (!res.ok) {
          const err = await res.json().catch(() => ({}));
          throw new Error(
            err.detail || (type === 'intro'
              ? window.t('Failed to upload custom intro bumper')
              : window.t('Failed to upload custom outro bumper'))
          );
        }
        return (await res.json()).path;
      }

      if (includeIntro && introSource === 'custom') {
        customIntroPath = await uploadCustomBumper('intro', customIntroPath);
      }
      if (includeOutro && outroSource === 'custom') {
        customOutroPath = await uploadCustomBumper('outro', customOutroPath);
      }

      const speakerEmailInput = document.getElementById('handoff-speaker-email');
      const handoffPayload = {
        include_intro: includeIntro,
        include_outro: includeOutro,
        intro_source: introSource,
        outro_source: outroSource,
        custom_intro_path: (includeIntro && introSource === 'custom') ? customIntroPath : null,
        custom_outro_path: (includeOutro && outroSource === 'custom') ? customOutroPath : null,
      };
      if (speakerEmailInput) {
        const emails = parseSpeakerEmails(speakerEmailInput.value);
        if (emails.length > 0) handoffPayload.speaker_emails = emails;
      }
      await postAPI(`/talks/${id}/handoff`, handoffPayload);
    } else {
      await postAPI(`/talks/${id}/approve`, { decision: 'approve' });
    }
    if (progressFill) progressFill.style.width = '100%';
    if (progressPct) progressPct.textContent = '100%';
    if (progressDesc) progressDesc.textContent = window.t('Pipeline complete! Reloading studio...');
    setTimeout(() => location.reload(), 400);
  } catch (err) {
    if (progressWrap) progressWrap.style.display = 'none';
    setBtnBusy(btn, false);
    pendingApprovalStage = null;
    updateStudioLoader(talkStatus);
    if (err.status === 409 && err.data?.conflict) {
      if (studioPollInterval) {
        clearInterval(studioPollInterval);
        studioPollInterval = null;
      }
      try {
        await promptExistingEdit(id, err.data.conflict, { reloadOnKeep: true });
        return;
      } catch (followErr) {
        startStudioPolling();
        err = followErr;
      }
    }
    await Modal.alert({
      title: window.t('Pipeline Action Failed'),
      message: window.t('Pipeline action failed: %(error)s', { error: err.message }),
      variant: 'danger',
    });
  }
};

function initHandoffCooldown() {
  const btn = document.getElementById('btn-resend-handoff');
  if (!btn || !btn.dataset.handedOffAt) return;
  const handedOffMs = Date.parse(btn.dataset.handedOffAt);
  if (isNaN(handedOffMs)) return;

  function update() {
    const elapsedSec = Math.floor((Date.now() - handedOffMs) / 1000);
    const remaining = 60 - elapsedSec;
    if (remaining > 0) {
      btn.disabled = true;
      btn.textContent = window.t('Resend Handoff Email (%(num)ds)', { num: remaining });
      setTimeout(update, 1000);
    } else {
      btn.disabled = false;
      btn.textContent = window.t('Resend Handoff Email');
    }
  }
  update();
}

window.resendHandoffEmail = async function(id) {
  if (isStudioViewOnly()) return;
  const btn = document.getElementById('btn-resend-handoff');
  if (btn && btn.disabled) return;
  setBtnBusy(btn, true, window.t('Sending...'));
  try {
    await postAPI(`/talks/${id}/handoff`, {
      include_intro: false,
      include_outro: false,
    });
    location.reload();
  } catch (err) {
    await Modal.alert({
      title: window.t('Resend Failed'),
      message: window.t('Resend failed: %(error)s', { error: err.message }),
      variant: 'danger',
    });
    setBtnBusy(btn, false);
  }
};

window.abortTalk = function(id) {
  if (isStudioViewOnly()) return;
  if (!id || typeof id !== 'number') id = getTalkId();
  const modal = document.getElementById('modal-abort');
  if (modal) {
    modal.dataset.talkId = id;
    Modal.open(modal);
  }
};

window.closeAbortModal = function() {
  Modal.close('modal-abort');
};

window.confirmAbortTalk = async function() {
  if (isStudioViewOnly()) return;
  const modal = document.getElementById('modal-abort');
  if (!modal) return;
  const id = modal.dataset.talkId;
  const btn = document.getElementById('btn-confirm-abort');
  setBtnBusy(btn, true, window.t('Aborting...'));
  try {
    await postAPI(`/talks/${id}/abort`);
    location.reload();
  } catch (err) {
    await Modal.alert({
      title: window.t('Abort Failed'),
      message: window.t('Abort failed: %(error)s', { error: err.message }),
      variant: 'danger',
    });
    setBtnBusy(btn, false);
    Modal.close(modal);
  }
};

window.openResetRawModal = function(id) {
  if (isStudioViewOnly()) return;
  if (!id || typeof id !== 'number') id = getTalkId();
  const modal = document.getElementById('modal-reset-raw');
  if (modal) {
    modal.dataset.talkId = id;
    Modal.open(modal);
  }
};

window.closeResetRawModal = function() {
  Modal.close('modal-reset-raw');
};

window.confirmResetRawTalk = async function() {
  if (isStudioViewOnly()) return;
  const modal = document.getElementById('modal-reset-raw');
  if (!modal) return;
  const id = modal.dataset.talkId || getTalkId();
  const btn = document.getElementById('btn-confirm-reset-raw');
  setBtnBusy(btn, true, window.t('Resetting...'));
  const notes = (document.getElementById('review-notes-input') || {}).value || '';
  try {
    await postAPI(`/talks/${id}/review`, {
      decision: 'reject',
      note: notes || 'Reset video',
    });
    location.reload();
  } catch (err) {
    await Modal.alert({
      title: window.t('Reset Failed'),
      message: window.t('Reset failed: %(error)s', { error: err.message }),
      variant: 'danger',
    });
    setBtnBusy(btn, false);
    Modal.close(modal);
  }
};

window.rejectTalk = async function(id) {
  if (isStudioViewOnly()) return;
  if (!id || typeof id !== 'number') id = getTalkId();
  const talkStatus = getTalkStatus();
  if (talkStatus === 'preview') {
    window.openResetRawModal(id);
    return;
  }
  const notes = (document.getElementById('review-notes-input') || {}).value || '';
  const confirmed = await Modal.confirm({
    title: window.t('Reject Talk'),
    message: window.t('Reject this talk?'),
    confirmText: window.t('Reject'),
    variant: 'danger',
  });
  if (!confirmed) return;
  const btn = document.getElementById('btn-reject');
  setBtnBusy(btn, true, window.t('Rejecting...'));
  try {
    if (talkStatus === 'pending_approval') {
      await postAPI(`/talks/${id}/approve`, { decision: 'reject' });
    } else {
      await postAPI(`/talks/${id}/abort`);
    }
    location.reload();
  } catch (err) {
    await Modal.alert({
      title: window.t('Reject Failed'),
      message: window.t('Reject failed: %(error)s', { error: err.message }),
      variant: 'danger',
    });
    setBtnBusy(btn, false);
  }
};

window.requestChangesTalk = async function(id) {
  if (isStudioViewOnly()) return;
  if (!id || typeof id !== 'number') id = getTalkId();
  const notes = (document.getElementById('review-notes-input') || {}).value || '';
  const btn = document.getElementById('btn-needs-work');
  setBtnBusy(btn, true, window.t('Opening editor...'));
  try {
    await postAPI(`/talks/${id}/review`, { decision: 'needs_work', note: notes || 'Edit video' });
    location.reload();
  } catch (err) {
    await Modal.alert({
      title: window.t('Edit Video Failed'),
      message: window.t('Edit video failed: %(error)s', { error: err.message }),
      variant: 'danger',
    });
    setBtnBusy(btn, false);
  }
};

window.retryTalk = async function(id) {
  if (isStudioViewOnly()) return;
  if (!id || typeof id !== 'number') id = getTalkId();
  const btn = document.getElementById('btn-retry');
  setBtnBusy(btn, true, window.t('Resetting...'));
  try {
    await postAPI(`/talks/${id}/abort`);
    location.reload();
  } catch (err) {
    await Modal.alert({
      title: window.t('Reset Failed'),
      message: window.t('Reset failed: %(error)s', { error: err.message }),
      variant: 'danger',
    });
    setBtnBusy(btn, false);
  }
};
window.handleVideoFileUpload = async function(e, talkId) {
  if (isStudioViewOnly()) return;
  if (!talkId || typeof talkId !== 'number') talkId = getTalkId();
  const file = e.target.files ? e.target.files[0] : (e.dataTransfer ? e.dataTransfer.files[0] : null);
  if (!file) return;

  // Pre-flight check: validate video duration against talk schedule ceiling before starting multi-GB upload
  const shell = document.querySelector('.studio-shell');
  const talkStartStr = shell?.dataset?.talkStart;
  const talkEndStr = shell?.dataset?.talkEnd;
  if (talkStartStr && talkEndStr) {
    const talkStart = new Date(talkStartStr);
    const talkEnd = new Date(talkEndStr);
    const scheduledDuration = (talkEnd - talkStart) / 1000;
    if (scheduledDuration > 0) {
      const maxAllowed = Math.max(2.0 * scheduledDuration, scheduledDuration + 1800, 2700);
      try {
        const measuredDuration = await new Promise((resolve) => {
          const video = document.createElement('video');
          video.preload = 'metadata';
          const objUrl = URL.createObjectURL(file);
          video.src = objUrl;
          video.onloadedmetadata = () => {
            URL.revokeObjectURL(objUrl);
            resolve(video.duration);
          };
          video.onerror = () => {
            URL.revokeObjectURL(objUrl);
            resolve(null);
          };
        });
        if (Number.isFinite(measuredDuration) && measuredDuration > maxAllowed) {
          const fmt = (s) => {
            const h = Math.floor(s / 3600);
            const m = Math.floor((s % 3600) / 60);
            const sec = Math.floor(s % 60);
            return h > 0 ? `${h}h ${m}m ${sec}s` : `${m}m ${sec}s`;
          };
          await Modal.alert({
            title: window.t('Video Exceeds Allowed Duration'),
            message: window.t(
              'The selected video duration (%(measured)s) significantly exceeds the scheduled session length (%(scheduled)s, maximum allowed: %(maxAllowed)s).\n\nIf this is a continuous multi-talk room recording, please attach it via "Attach Room Recording" instead of uploading directly to a single talk.',
              {
                measured: fmt(measuredDuration),
                scheduled: fmt(scheduledDuration),
                maxAllowed: fmt(maxAllowed),
              }
            ),
            variant: 'warning',
          });
          return;
        }
      } catch (_) {}
    }
  }

  const progressWrap = document.getElementById('upload-progress-wrap');
  const progressText = document.getElementById('upload-progress-text');
  const browseBtn = document.getElementById('btn-browse-file');
  if (progressWrap) progressWrap.style.display = 'block';
  if (progressText) progressText.textContent = window.t('Uploading "%(name)s"...', { name: file.name });
  if (browseBtn) browseBtn.disabled = true;

  try {
    const fd = new FormData();
    fd.append('file', file);

    const res = await (window.authFetch || fetch)(`/talks/${talkId}/upload`, {
      method: 'POST',
      body: fd,
    });

    if (!res.ok) {
      const err = await res.json().catch(() => ({}));
      throw new Error(err.detail || window.t('Upload failed with status %(status)s', { status: res.status }));
    }

    if (progressText) progressText.textContent = window.t('Uploaded! Ingesting & validating video streams...');

    const pollIngest = setInterval(async () => {
      try {
        const checkRes = await (window.authFetch || fetch)(`/talks/${talkId}`, { _isPolling: true });
        if (checkRes.ok) {
          const talkData = await checkRes.json();
          if (talkData.status && talkData.status !== 'waiting_for_files') {
            clearInterval(pollIngest);
            location.reload();
          }
        }
      } catch (_) {}
    }, 1000);
  } catch (err) {
    await Modal.alert({
      title: window.t('Upload Failed'),
      message: window.t('Video upload failed: %(error)s', { error: err.message }),
      variant: 'danger',
    });
    if (progressWrap) progressWrap.style.display = 'none';
    if (browseBtn) browseBtn.disabled = false;
  }
};

// ── Admin View-Only Mode Handling ───────────────────────────────
function initAdminViewOnlyMode() {
  const shell = getStudioShell();
  if (!shell || shell.dataset.isOtherOrganizer !== 'true') return;

  const sessionKey = 'studio_edit_unlocked_' + getTalkId();
  const banner = document.getElementById('admin-view-only-banner');
  const badge = document.getElementById('banner-mode-badge');
  const desc = document.getElementById('banner-mode-text');
  const toggleBtn = document.getElementById('btn-toggle-edit-mode');
  const modal = document.getElementById('admin-confirm-edit-modal');
  const toggleModal = show => {
    if (modal) {
      if (show) Modal.open(modal);
      else Modal.close(modal);
    }
  };

  function applyLockState(unlocked) {
    shell.classList.toggle('is-view-only', !unlocked);
    if (banner) banner.classList.toggle('is-edit-active', unlocked);
    if (badge) {
      badge.className = unlocked ? 'badge badge-success' : 'badge badge-warning';
      badge.textContent = unlocked ? window.t('Edit Mode Active') : window.t('View Only');
    }
    if (desc) {
      if (unlocked) {
        desc.textContent = window.t(
          'Edit mode enabled. You can now modify cut bounds, upload recordings, and execute pipeline actions.'
        );
      } else if (desc.dataset.defaultText) {
        const eventName = desc.dataset.eventName;
        if (eventName) {
          const template = window.t(
            "Viewing another organizer's talk (%(event)s). Editing and pipeline actions are locked."
          );
          const parts = template.split('%(event)s');
          desc.textContent = '';
          parts.forEach((part, idx) => {
            if (part) desc.appendChild(document.createTextNode(part));
            if (idx < parts.length - 1) {
              const strong = document.createElement('strong');
              strong.textContent = eventName;
              desc.appendChild(strong);
            }
          });
        } else {
          desc.textContent = desc.dataset.defaultText;
        }
      }
    }
    if (toggleBtn) {
      toggleBtn.className = unlocked ? 'btn btn-ghost btn-sm' : 'btn btn-warning btn-sm';
      const labelSpan = document.createElement('span');
      labelSpan.textContent = unlocked ? window.t('Lock (View Only)') : window.t('Enable Edit Mode');
      toggleBtn.innerHTML = unlocked
        ? '<svg width="13" height="13" fill="none" stroke="currentColor" stroke-width="2" viewBox="0 0 24 24"><rect x="3" y="11" width="18" height="11" rx="2" ry="2"/><path d="M7 11V7a5 5 0 0 1 10 0v4"/></svg> '
        : '<svg width="13" height="13" fill="none" stroke="currentColor" stroke-width="2" viewBox="0 0 24 24"><path d="M12 20h9"/><path d="M16.5 3.5a2.121 2.121 0 0 1 3 3L7 19l-4 1 1-4L16.5 3.5z"/></svg> ';
      toggleBtn.appendChild(labelSpan);
    }
    const editControlsSelector =
      '[data-edit-control], .upload-pending-container input, .upload-pending-container button, .timeline-inputs-bar input, .timeline-inputs-bar button, .review-box input, .review-box button, .review-box textarea, .studio-panel-body input, .studio-panel-body button, .studio-panel-body textarea';
    shell.querySelectorAll(editControlsSelector).forEach(el => {
      if (
        el.closest('#admin-view-only-banner')
        || el.closest('#admin-confirm-edit-modal')
        || el.closest('.studio-panel-header')
        || el.id === 'btn-toggle-right-panel'
        || el.id === 'btn-expand-right-panel'
      ) {
        return;
      }
      if (unlocked) {
        if (el.dataset.viewLocked === 'true') {
          el.disabled = el.dataset.operationalDisabled === 'true';
          if (el.tagName === 'TEXTAREA' || el.type === 'text') {
            el.readOnly = el.dataset.operationalReadOnly === 'true';
            delete el.dataset.operationalReadOnly;
          }
          delete el.dataset.operationalDisabled;
          delete el.dataset.viewLocked;
        }
      } else {
        if (el.dataset.viewLocked !== 'true') {
          el.dataset.viewLocked = 'true';
          el.dataset.operationalDisabled = el.disabled ? 'true' : 'false';
          if (el.tagName === 'TEXTAREA' || el.type === 'text') {
            el.dataset.operationalReadOnly = el.readOnly ? 'true' : 'false';
          }
        }
        el.disabled = true;
        if (el.tagName === 'TEXTAREA' || el.type === 'text') {
          el.readOnly = true;
        }
      }
    });
  }

  applyLockState(sessionStorage.getItem(sessionKey) === 'true');

  if (toggleBtn) {
    toggleBtn.addEventListener('click', () => {
      if (sessionStorage.getItem(sessionKey) === 'true') {
        sessionStorage.removeItem(sessionKey);
        applyLockState(false);
      } else {
        toggleModal(true);
      }
    });
  }

  const cancelBtn = document.getElementById('btn-modal-cancel');
  const closeXBtn = document.getElementById('btn-modal-close-x');
  const confirmBtn = document.getElementById('btn-modal-confirm');

  if (cancelBtn) cancelBtn.addEventListener('click', () => toggleModal(false));
  if (closeXBtn) closeXBtn.addEventListener('click', () => toggleModal(false));
  if (modal) {
    modal.addEventListener('click', e => {
      if (e.target === modal) toggleModal(false);
    });
  }
  document.addEventListener('keydown', e => {
    if (e.key === 'Escape' && modal && !modal.hidden) toggleModal(false);
  });

  if (confirmBtn) {
    confirmBtn.addEventListener('click', () => {
      sessionStorage.setItem(sessionKey, 'true');
      toggleModal(false);
      applyLockState(true);
    });
  }
}

// ── Real-time Recent Jobs Polling & Dynamic Rendering ─────────────
function renderRecentJobs(jobs) {
  const container = document.getElementById('jobs-container');
  const empty = document.getElementById('jobs-empty');
  if (!container && !empty) return;
  if (!jobs || jobs.length === 0) {
    if (container) {
      container.textContent = '';
      container.style.display = 'none';
    }
    if (empty) empty.style.display = 'block';
    return;
  }

  if (empty) empty.style.display = 'none';
  if (!container) return;

  container.textContent = '';
  container.style.display = 'flex';

  jobs.forEach(job => {
    const isRunning = job.status === 'running';
    const isDone = job.status === 'done' || job.status === 'success';
    const isFailed = job.status === 'failed';
    const badgeClass = isDone
      ? 'badge-done'
      : (isRunning ? 'badge-processing' : (isFailed ? 'badge-danger' : 'badge-waiting'));

    const card = document.createElement('div');
    card.className = 'job-card';
    if (job.id) card.dataset.jobId = String(job.id);

    const header = document.createElement('div');
    header.style.cssText = 'display:flex;align-items:center;justify-content:space-between;';

    const kindSpan = document.createElement('span');
    kindSpan.style.cssText = 'font-family:var(--v-font-mono);font-weight:600;';
    kindSpan.textContent = (job.kind && JOB_KIND_TITLES[job.kind]) || job.kind || '';

    const badgeGroup = document.createElement('div');
    badgeGroup.style.cssText = 'display:flex;align-items:center;gap:5px;';

    if (job.progress_pct !== null && job.progress_pct !== undefined && isRunning) {
      const progressBadge = document.createElement('span');
      progressBadge.className = 'badge badge-info';
      progressBadge.style.cssText = 'font-size:0.65rem;padding:1px 5px;';
      progressBadge.textContent = `${Math.round(job.progress_pct)}%`;
      badgeGroup.appendChild(progressBadge);
    }

    const statusBadge = document.createElement('span');
    statusBadge.className = `badge ${badgeClass}`;
    statusBadge.style.cssText = 'font-size:0.65rem;padding:1px 5px;';
    if (isRunning) {
      const spinner = document.createElement('span');
      spinner.className = 'spinner spinner-sm';
      statusBadge.appendChild(spinner);
    }
    statusBadge.appendChild(
      document.createTextNode((job.status && JOB_STATUS_LABELS[job.status]) || job.status || '')
    );
    badgeGroup.appendChild(statusBadge);

    header.appendChild(kindSpan);
    header.appendChild(badgeGroup);
    card.appendChild(header);

    if (isRunning && job.progress_pct !== null && job.progress_pct !== undefined) {
      const track = document.createElement('div');
      track.className = 'job-progress-track';
      const fill = document.createElement('div');
      fill.className = 'job-progress-fill animated';
      fill.style.width = `${Math.min(100, Math.max(0, job.progress_pct))}%`;
      track.appendChild(fill);
      card.appendChild(track);
    }

    if (job.started_at) {
      const d = new Date(job.started_at);
      const timeStr = !isNaN(d.getTime()) ? `${d.toISOString().slice(11, 19)} UTC` : '';
      const meta = document.createElement('div');
      meta.className = 'job-timing-meta';

      const startedSpan = document.createElement('span');
      startedSpan.textContent = window.t('Started %(time)s', { time: timeStr });
      meta.appendChild(startedSpan);

      if (isRunning && job.estimated_remaining !== null && job.estimated_remaining !== undefined) {
        const remSpan = document.createElement('span');
        remSpan.textContent = window.t('~%(num)ds remaining', { num: Math.round(job.estimated_remaining) });
        meta.appendChild(remSpan);
      } else if (job.elapsed_time !== null && job.elapsed_time !== undefined) {
        const elSpan = document.createElement('span');
        elSpan.textContent = window.t('%(num)ds elapsed', { num: Math.round(job.elapsed_time) });
        meta.appendChild(elSpan);
      }
      card.appendChild(meta);
    }

    container.appendChild(card);
  });
}

// ── Collapsible Right Sidebar ────────────────────────────────────
function initRightPanelCollapse() {
  const shell = getStudioShell();
  const btnToggle = document.getElementById('btn-toggle-right-panel');
  const btnExpand = document.getElementById('btn-expand-right-panel');

  function setCollapsed(collapsed, shiftFocus = false) {
    if (!shell) return;
    shell.classList.toggle('right-panel-collapsed', collapsed);
    if (btnToggle) btnToggle.setAttribute('aria-expanded', String(!collapsed));
    if (btnExpand) btnExpand.setAttribute('aria-expanded', String(!collapsed));
    if (shiftFocus) (collapsed ? btnExpand : btnToggle)?.focus();
    try {
      localStorage.setItem('veditor_right_panel_collapsed', String(collapsed));
    } catch (_) {}
  }

  try {
    const isCollapsed = localStorage.getItem('veditor_right_panel_collapsed') === 'true';
    if (isCollapsed) setCollapsed(true, false);
  } catch (_) {}

  if (btnToggle) {
    btnToggle.addEventListener('click', () => setCollapsed(true, true));
  }
  if (btnExpand) {
    btnExpand.addEventListener('click', () => setCollapsed(false, true));
  }
}

// ── Bumper Studio Controls ───────────────────────────────────────
function initBumperStudio() {
  const talkId = getTalkId();
  if (talkId && typeof window.initBumperControls === 'function') {
    window.initBumperControls(`/talks/${talkId}/bumpers/upload`);
  }
}

let studioPollInterval = null;
async function pollStudioJobs() {
  const talkId = getTalkId();
  if (!talkId || isNaN(talkId)) return;

  try {
    const res = await (window.authFetch || fetch)(`/talks/${talkId}/jobs`, { _isPolling: true });
    if (!res.ok) return;
    const data = await res.json();
    const jobs = Array.isArray(data) ? data : (data.jobs || []);
    renderRecentJobs(jobs);

    const currentStatus = getTalkStatus();
    if (data.status && data.status !== currentStatus) {
      pendingApprovalStage = null;
      location.reload();
      return;
    }

    if (pendingApprovalStage) {
      if (ACTIVE_PROCESSING_STATES.includes(data.status)) {
        pendingApprovalStage = null;
      } else {
        return;
      }
    }

    const activeJob = jobs.find(j => j.status === 'running');
    const talkStatus = data.status || currentStatus;

    updateStudioLoader(talkStatus, activeJob);

    const hasRunningJob = Boolean(activeJob);
    const isTerminal = ['done', 'failed', 'rejected', 'broken'].includes(talkStatus);
    if (!hasRunningJob && isTerminal && studioPollInterval) {
      clearInterval(studioPollInterval);
      studioPollInterval = null;
    }
  } catch { /* skip */ }
}

function startStudioPolling() {
  if (studioPollInterval) clearInterval(studioPollInterval);
  studioPollInterval = setInterval(pollStudioJobs, 2500);
}

// ── Initial Setup & Event Listeners ─────────────────────────────
document.addEventListener('DOMContentLoaded', () => {
  initAdminViewOnlyMode();

  // Sync progress bars width from data-progress attribute
  document.querySelectorAll('.job-progress-fill[data-progress]').forEach(el => {
    const p = parseFloat(el.getAttribute('data-progress'));
    if (!isNaN(p)) el.style.width = `${Math.min(100, Math.max(0, p))}%`;
  });

  initInitialVideo();
  initWaveformListeners();
  updateCutMarkersUI();
  initRightPanelCollapse();
  initBumperStudio();
  pollStudioJobs();
  startStudioPolling();

  const sourceSelect = document.getElementById('media-source-select');
  const downloadBtn = document.getElementById('media-download-btn');
  if (sourceSelect) {
    if (downloadBtn && sourceSelect.value) {
      downloadBtn.href = sourceSelect.value;
    }
    sourceSelect.addEventListener('change', () => {
      const url = sourceSelect.value;
      if (url) {
        window.loadVideoSrc(url);
      }
    });
  }

  const videoInput = document.getElementById('video-file-input');
  if (videoInput) {
    videoInput.addEventListener('change', (e) => {
      window.handleVideoFileUpload(e, getTalkId());
    });
  }

  const dropzone = document.getElementById('no-preview-msg');
  if (dropzone) {
    dropzone.addEventListener('click', (e) => {
      if (e.target.closest('#btn-browse-file') || e.target === videoInput) return;
      if (videoInput) videoInput.click();
    });

    ['dragenter', 'dragover'].forEach(name => {
      dropzone.addEventListener(name, (e) => {
        e.preventDefault();
        e.stopPropagation();
        dropzone.classList.add('drag-over');
      });
    });

    ['dragleave', 'drop'].forEach(name => {
      dropzone.addEventListener(name, (e) => {
        e.preventDefault();
        e.stopPropagation();
        dropzone.classList.remove('drag-over');
      });
    });

    dropzone.addEventListener('drop', (e) => {
      const talkId = getTalkId();
      if (talkId) {
        window.handleVideoFileUpload(e, talkId);
      }
    });
  }

  const btnBrowse = document.getElementById('btn-browse-file');
  if (btnBrowse && videoInput) {
    btnBrowse.addEventListener('click', (e) => {
      e.stopPropagation();
      videoInput.click();
    });
  }

  initHandoffCooldown();
  maybeShowSpeakerEditModal();

  const actionBtns = document.getElementById('action-btns');
  if (actionBtns) {
    actionBtns.addEventListener('click', (e) => {
      const proceedBtn = e.target.closest('#btn-proceed-handoff');
      const backBtn = e.target.closest('#btn-back-bumpers');
      if (proceedBtn || backBtn) {
        document.getElementById('card-bumper-options')?.classList.toggle('is-hidden', !!proceedBtn);
        document.getElementById('card-speaker-handoff')?.classList.toggle('is-hidden', !proceedBtn);
        return;
      }
      const approveBtn = e.target.closest('#btn-approve');
      if (approveBtn) {
        window.approveTalk(getTalkId());
        return;
      }
      const resendBtn = e.target.closest('#btn-resend-handoff');
      if (resendBtn) {
        window.resendHandoffEmail(getTalkId());
        return;
      }
      const rejectBtn = e.target.closest('#btn-reject');
      if (rejectBtn) {
        window.rejectTalk(getTalkId());
        return;
      }
      const needsWorkBtn = e.target.closest('#btn-needs-work');
      if (needsWorkBtn) {
        window.requestChangesTalk(getTalkId());
        return;
      }
      const abortBtn = e.target.closest('#btn-abort');
      if (abortBtn) {
        window.abortTalk(getTalkId());
        return;
      }
    });
  }

  const btnHelp = document.getElementById('btn-preview-help');
  const popover = document.getElementById('preview-help-popover');
  if (btnHelp && popover) {
    btnHelp.addEventListener('click', (e) => {
      e.stopPropagation();
      const isOpen = popover.classList.toggle('is-open');
      btnHelp.classList.toggle('is-active', isOpen);
      btnHelp.setAttribute('aria-expanded', String(isOpen));
    });
    document.addEventListener('click', (e) => {
      if (!popover.contains(e.target) && !btnHelp.contains(e.target)) {
        popover.classList.remove('is-open');
        btnHelp.classList.remove('is-active');
        btnHelp.setAttribute('aria-expanded', 'false');
      }
    });
    document.addEventListener('keydown', (e) => {
      if (e.key === 'Escape' && popover.classList.contains('is-open')) {
        popover.classList.remove('is-open');
        btnHelp.classList.remove('is-active');
        btnHelp.setAttribute('aria-expanded', 'false');
      }
    });
  }

  document.addEventListener('click', (e) => {
    const closeBtn = e.target.closest('.btn-close-modal, [id^="btn-close-"], [id^="btn-cancel-"]');
    if (closeBtn) {
      const targetModal = closeBtn.closest('dialog');
      if (targetModal) {
        Modal.close(targetModal);
      }
      return;
    }
    if (e.target.closest('#btn-confirm-abort')) return window.confirmAbortTalk();
    if (e.target.closest('#btn-confirm-reset-raw')) return window.confirmResetRawTalk();
    const btn = e.target.closest('.btn-play-asset');
    if (!btn) return;
    const url = btn.getAttribute('data-asset-url') || btn.closest('.media-asset-row')?.getAttribute('data-asset-url');
    if (url) window.loadVideoSrc(url);
  });

  // Auto-poll status when in background processing states
  const activeProcessingStates = [
    'detecting',
    'cutting',
    'generating_previews',
    'assembling',
    'transcoding',
    'uploading',
  ];
  const currentTalkStatus = getTalkStatus();
  const currentTalkId = getTalkId();

  const editBtn = document.getElementById('btn-edit-talk-studio');
  const editModal = document.getElementById('modal-edit-talk-studio');
  if (editBtn && editModal) {
    editBtn.addEventListener('click', async () => {
      const shell = getStudioShell();
      if (!shell) return;
      document.getElementById('edit-talk-title').value = shell.dataset.talkTitle || '';
      const roomSelect = document.getElementById('edit-talk-room');
      const currentRoom = shell.dataset.talkRoom || '';
      roomSelect.replaceChildren(new Option(window.t('No room'), ''));
      if (shell.dataset.eventId) {
        try {
          const response = await (window.authFetch || fetch)(`/events/${shell.dataset.eventId}/rooms`);
          if (!response.ok) throw new Error(window.t('Unable to load rooms'));
          const rooms = await response.json();
          rooms.forEach(room => roomSelect.add(new Option(room.name, room.name)));
        } catch (_) {
          // Preserve the current assignment if room loading fails.
        }
      }
      if (currentRoom && !Array.from(roomSelect.options).some(option => option.value === currentRoom)) {
        roomSelect.add(new Option(currentRoom, currentRoom));
      }
      roomSelect.value = currentRoom;
      const toLocalInputFormat = (isoString) => {
        if (!isoString) return '';
        const d = new Date(isoString);
        if (isNaN(d.getTime())) return '';
        return new Date(d.getTime() - d.getTimezoneOffset() * 60000).toISOString().slice(0, 16);
      };

      document.getElementById('edit-talk-start').value = toLocalInputFormat(shell.dataset.talkStart);
      document.getElementById('edit-talk-end').value = toLocalInputFormat(shell.dataset.talkEnd);
      const editSpeakersInput = document.getElementById('edit-talk-speaker-emails');
      if (editSpeakersInput) {
        editSpeakersInput.value = shell.dataset.speakerEmails || shell.dataset.speakerEmail || '';
      }
      Modal.open(editModal);
    });

    editModal.querySelectorAll('.btn-close-edit-talk, .dashboard-modal-close').forEach(b => {
      b.addEventListener('click', () => {
        Modal.close(editModal);
      });
    });

    const submitBtn = document.getElementById('btn-submit-edit-talk-studio');
    if (submitBtn) {
      submitBtn.addEventListener('click', async () => {
        const title = document.getElementById('edit-talk-title').value.trim();
        const rawRoom = (document.getElementById('edit-talk-room') || {}).value || '';
        const room = rawRoom.trim() || null;
        const startVal = document.getElementById('edit-talk-start').value;
        const endVal = document.getElementById('edit-talk-end').value;

        const shell = getStudioShell();
        const origStart = shell ? shell.dataset.talkStart : '';
        const origEnd = shell ? shell.dataset.talkEnd : '';

        if (!title) {
          await Modal.alert({ title: window.t('Validation Error'), message: window.t('Talk title is required.') });
          return;
        }
        if ((origStart && !startVal) || (origEnd && !endVal)) {
          await Modal.alert({ title: window.t('Validation Error'), message: window.t('Cannot clear scheduled talk times.') });
          return;
        }
        if (startVal && endVal && new Date(endVal) <= new Date(startVal)) {
          await Modal.alert({ title: window.t('Validation Error'), message: window.t('End time must be after start time.') });
          return;
        }

        const origText = submitBtn.textContent;
        submitBtn.disabled = true;
        submitBtn.textContent = '';
        const sp = document.createElement('span');
        sp.className = 'spinner spinner-sm';
        submitBtn.appendChild(sp);
        submitBtn.appendChild(document.createTextNode(' ' + window.t('Saving...')));

        try {
          const payload = { title, room };
          const editSpeakersInput = document.getElementById('edit-talk-speaker-emails');
          if (editSpeakersInput) {
            const initialSpeakers = parseSpeakerEmails(
              shell?.dataset.speakerEmails || shell?.dataset.speakerEmail || ''
            );
            const updatedSpeakers = parseSpeakerEmails(editSpeakersInput.value);
            if (
              updatedSpeakers.length !== initialSpeakers.length ||
              updatedSpeakers.some((email, idx) => email !== initialSpeakers[idx])
            ) {
              payload.speaker_emails = updatedSpeakers;
            }
          }
          if (startVal) payload.start = new Date(startVal).toISOString();
          if (endVal) payload.end = new Date(endVal).toISOString();

          const res = await (window.authFetch || fetch)(`/talks/${currentTalkId}`, {
            method: 'PATCH',
            headers: { 'Content-Type': 'application/json' },
            credentials: 'same-origin',
            body: JSON.stringify(payload),
          });

          if (!res.ok) {
            const err = await res.json().catch(() => ({}));
            throw new Error(err.detail || window.t('Server returned %(status)s', { status: res.status }));
          }
          window.location.reload();
        } catch (err) {
          await Modal.alert({
            title: window.t('Update Failed'),
            message: window.t('Failed to update talk: %(error)s', { error: err.message }),
            variant: 'danger',
          });
          submitBtn.disabled = false;
          submitBtn.textContent = origText;
        }
      });
    }
  }

  if (activeProcessingStates.includes(currentTalkStatus) && currentTalkId) {
    const pollInterval = setInterval(async () => {
      try {
        const res = await (window.authFetch || fetch)(`/talks/${currentTalkId}`, { _isPolling: true });
        if (res.ok) {
          const data = await res.json();
          if (data.status && data.status !== currentTalkStatus) {
            clearInterval(pollInterval);
            location.reload();
          }
        }
      } catch (_) {
        // Ignore network polling glitches
      }
    }, 3000);
  }
});

// ---------------------------------------------------------------------------
// Organizer Role Request Flow
// ---------------------------------------------------------------------------
function initOrganizerRequest() {
  const btnRequest = document.getElementById('btn-request-organizer');
  const modal = document.getElementById('modal-request-organizer');
  const btnClose = document.getElementById('btn-close-request-organizer');
  const btnCancel = document.getElementById('btn-cancel-request-organizer');
  const btnSubmit = document.getElementById('btn-submit-request-organizer');
  const noteInput = document.getElementById('organizer-request-note');
  const noteChars = document.getElementById('organizer-request-note-chars');
  const errorEl = document.getElementById('organizer-request-error');
  const banner = document.getElementById('role-request-banner');

  if (!btnRequest || !modal) return;

  function getCodePoints(str) {
    return Array.from(str || '');
  }

  let lastVal = '';

  function openModal() {
    if (noteInput) {
      noteInput.value = '';
      lastVal = '';
    }
    if (noteChars) noteChars.textContent = '0 / 500';
    if (errorEl) {
      errorEl.textContent = '';
      errorEl.classList.add('hidden');
    }
    Modal.open(modal);
    if (noteInput) noteInput.focus();
  }

  function closeModal() {
    Modal.close(modal);
  }

  btnRequest.addEventListener('click', openModal);
  if (btnClose) btnClose.addEventListener('click', closeModal);
  if (btnCancel) btnCancel.addEventListener('click', closeModal);

  if (noteInput && noteChars) {
    noteInput.addEventListener('input', () => {
      const currentCP = getCodePoints(noteInput.value);
      if (currentCP.length > 500) {
        const lastCP = getCodePoints(lastVal);
        let prefixLen = 0;
        while (prefixLen < lastCP.length && prefixLen < currentCP.length && lastCP[prefixLen] === currentCP[prefixLen]) {
          prefixLen++;
        }
        let suffixLen = 0;
        while (
          suffixLen < (lastCP.length - prefixLen) &&
          suffixLen < (currentCP.length - prefixLen) &&
          lastCP[lastCP.length - 1 - suffixLen] === currentCP[currentCP.length - 1 - suffixLen]
        ) {
          suffixLen++;
        }
        const prefix = lastCP.slice(0, prefixLen);
        const suffix = suffixLen > 0 ? lastCP.slice(lastCP.length - suffixLen) : [];
        const inserted = currentCP.slice(prefixLen, currentCP.length - suffixLen);
        const allowed = Math.max(0, 500 - (prefix.length + suffix.length));
        const accepted = inserted.slice(0, allowed);
        noteInput.value = [...prefix, ...accepted, ...suffix].join('');
        const newCaret = [...prefix, ...accepted].join('').length;
        if (typeof noteInput.setSelectionRange === 'function') {
          noteInput.setSelectionRange(newCaret, newCaret);
        }
      }
      lastVal = noteInput.value;
      const untrimmedCount = getCodePoints(noteInput.value).length;
      noteChars.textContent = `${untrimmedCount} / 500`;
      if (errorEl && !errorEl.classList.contains('hidden')) {
        const trimmedCount = getCodePoints(noteInput.value.trim()).length;
        if (trimmedCount === 0 || trimmedCount >= 20) {
          errorEl.textContent = '';
          errorEl.classList.add('hidden');
        }
      }
    });
  }

  if (btnSubmit) {
    btnSubmit.addEventListener('click', async () => {
      if (errorEl) {
        errorEl.textContent = '';
        errorEl.classList.add('hidden');
      }
      const trimmedNote = noteInput ? noteInput.value.trim() : '';
      const trimmedCount = getCodePoints(trimmedNote).length;
      if (trimmedCount > 0 && trimmedCount < 20) {
        if (errorEl) {
          errorEl.textContent = window.t('Note must be at least 20 characters.');
          errorEl.classList.remove('hidden');
        }
        return;
      }
      const rawCount = getCodePoints(noteInput ? noteInput.value : '').length;
      if (rawCount > 500) {
        if (errorEl) {
          errorEl.textContent = window.t('Note must be at most 500 characters.');
          errorEl.classList.remove('hidden');
        }
        return;
      }
      btnSubmit.disabled = true;
      btnSubmit.textContent = window.t('Submitting…');
      try {
        const fetchFn = window.authFetch || fetch;
        const resp = await fetchFn('/users/request-organizer', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ note: trimmedNote }),
        });
        let data = {};
        try {
          data = await resp.json();
        } catch (_) {
          data = {};
        }
        if (resp.ok) {
          closeModal();
          if (banner) {
            banner.classList.add('role-request-pending');
            banner.innerHTML = '';
            const iconWrap = document.createElement('div');
            iconWrap.className = 'role-request-icon-wrap';
            iconWrap.setAttribute('aria-hidden', 'true');
            iconWrap.innerHTML = `
              <svg class="role-request-hero-icon" width="24" height="24" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round">
                <circle cx="12" cy="12" r="10"></circle>
                <polyline points="12 6 12 12 16 14"></polyline>
              </svg>
            `;
            const bodyEl = document.createElement('div');
            bodyEl.className = 'role-request-body';
            const titleRow = document.createElement('div');
            titleRow.className = 'role-request-title-row';
            const h3 = document.createElement('h3');
            h3.className = 'role-request-title';
            h3.textContent = window.t('Organizer Request Pending Review');
            const badgeEl = document.createElement('span');
            badgeEl.className = 'role-request-badge';
            badgeEl.textContent = window.t('Pending');
            titleRow.appendChild(h3);
            titleRow.appendChild(badgeEl);
            const descEl = document.createElement('p');
            descEl.className = 'role-request-description';
            descEl.textContent = window.t('Your request for organizer access has been submitted and is pending administrator review.');
            bodyEl.appendChild(titleRow);
            bodyEl.appendChild(descEl);
            banner.appendChild(iconWrap);
            banner.appendChild(bodyEl);
          }
        } else {
          let msg = window.t('Failed to submit request. Please try again.');
          if (typeof data.detail === 'string' && data.detail.trim()) {
            msg = data.detail;
          } else if (Array.isArray(data.detail) && data.detail[0]?.msg) {
            const rawMsg = data.detail[0].msg.replace(/^Value error,\s*/i, '');
            if (/at most 500 characters/i.test(rawMsg)) {
              msg = window.t('Note must be at most 500 characters.');
            } else if (/at least 20 characters/i.test(rawMsg)) {
              msg = window.t('Note must be at least 20 characters.');
            } else {
              msg = rawMsg;
            }
          }
          if (errorEl) {
            errorEl.textContent = msg;
            errorEl.classList.remove('hidden');
          }
          btnSubmit.disabled = false;
          btnSubmit.textContent = window.t('Submit Request');
        }
      } catch (_err) {
        if (errorEl) {
          errorEl.textContent = window.t('Network error. Please try again.');
          errorEl.classList.remove('hidden');
        }
        btnSubmit.disabled = false;
        btnSubmit.textContent = window.t('Submit Request');
      }
    });
  }
}

if (document.readyState === 'loading') {
  document.addEventListener('DOMContentLoaded', initOrganizerRequest);
} else {
  initOrganizerRequest();
}
