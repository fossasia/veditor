/**
 * VEditor Dashboard — Live Status Polling + Instant Filter Logic
 */

const _interpolateFallback = (text, vars) => (
  vars
    ? text.replace(/%\(([^)]+)\)[sd]/g, (m, k) => (Object.prototype.hasOwnProperty.call(vars, k) ? String(vars[k]) : m))
    : text
);
const t = (key, vars) => (typeof window.t === 'function' ? window.t(key, vars) : _interpolateFallback(key, vars));
const nt = (singular, plural, count, vars) => (
  typeof window.nt === 'function'
    ? window.nt(singular, plural, count, vars)
    : _interpolateFallback(count === 1 ? singular : plural, Object.assign({ num: count }, vars || {}))
);

const ACTIVE_STATUSES = new Set([
  'detecting',
  'cutting',
  'generating_previews',
  'normalizing',
  'assembling',
  'rendering',
  'transcoding',
  'uploading',
  'publishing',
]);

function getStatusBadgeHtml(status) {
  switch (status) {
    case 'waiting_for_files':
      return `<span class="badge badge-waiting"><span class="badge-dot"></span>${t('Waiting for files')}</span>`;
    case 'detecting':
      return `<span class="badge badge-processing"><span class="spinner spinner-sm"></span>${t('Detecting')}</span>`;
    case 'approval_pending':
    case 'pending_approval':
      return `<span class="badge badge-pending"><span class="badge-dot"></span>${t('Pending Review')}</span>`;
    case 'pending_intro_outro':
      return `<span class="badge badge-pending"><span class="badge-dot"></span>${t('Pending Bumpers')}</span>`;
    case 'pending_bounds':
      return `<span class="badge badge-pending"><span class="badge-dot"></span>${t('Pending Bounds')}</span>`;
    case 'needs_work':
      return `<span class="badge badge-pending"><span class="badge-dot"></span>${t('Needs Work')}</span>`;
    case 'cutting':
      return `<span class="badge badge-processing"><span class="spinner spinner-sm"></span>${t('Cutting')}</span>`;
    case 'generating_previews':
      return `<span class="badge badge-processing"><span class="spinner spinner-sm"></span>${t('Generating Previews')}</span>`;
    case 'normalizing':
      return `<span class="badge badge-processing"><span class="spinner spinner-sm"></span>${t('Normalizing')}</span>`;
    case 'assembling':
      return `<span class="badge badge-processing"><span class="spinner spinner-sm"></span>${t('Assembling')}</span>`;
    case 'rendering':
      return `<span class="badge badge-processing"><span class="spinner spinner-sm"></span>${t('Rendering')}</span>`;
    case 'transcoding':
      return `<span class="badge badge-processing"><span class="spinner spinner-sm"></span>${t('Transcoding')}</span>`;
    case 'uploading':
      return `<span class="badge badge-processing"><span class="spinner spinner-sm"></span>${t('Uploading')}</span>`;
    case 'preview':
      return `<span class="badge badge-preview"><span class="badge-dot"></span>${t('Preview Ready')}</span>`;
    case 'publishing':
      return `<span class="badge badge-processing"><span class="spinner spinner-sm"></span>${t('Publishing')}</span>`;
    case 'done':
      return `<span class="badge badge-done"><span class="badge-dot"></span>${t('Finished')}</span>`;
    case 'rejected':
      return `<span class="badge badge-danger"><span class="badge-dot"></span>${t('Rejected')}</span>`;
    case 'failed':
      return `<span class="badge badge-danger"><span class="badge-dot"></span>${t('Failed')}</span>`;
    case 'broken':
      return `<span class="badge badge-danger"><span class="badge-dot"></span>${t('Broken')}</span>`;
    default:
      return null;
  }
}

function getActiveTalkIds() {
  return [...document.querySelectorAll('tr[data-talk-id]')]
    .filter(row => ACTIVE_STATUSES.has(row.dataset.status))
    .map(row => parseInt(row.dataset.talkId, 10));
}

async function pollTalk(talkId) {
  try {
    const isSessionLoggedIn = Boolean(
      document.querySelector('.user-email')
        || document.getElementById('logout-btn'),
    );
    const key = (window.getApiKey && window.getApiKey()) || '';
    if (!key && !isSessionLoggedIn) return;
    const cell = document.querySelector(`.status-cell[data-talk-id="${talkId}"]`);
    const row = document.querySelector(`tr[data-talk-id="${talkId}"]`);
    if (!cell) return;

    const previousStatus = row ? row.dataset.status : '';
    let talkStatus = previousStatus;

    const headers = key ? { 'X-API-Key': key } : {};
    const r = await (window.authFetch || fetch)(`/talks/${talkId}/jobs`, { headers, _isPolling: true });
    if (!r.ok) return;
    const data = await r.json();
    talkStatus = data.status || talkStatus;

    if (talkStatus) {
      const newBadge = getStatusBadgeHtml(talkStatus)
        ?? `<span class="badge badge-waiting"><span class="badge-dot"></span>${talkStatus}</span>`;
      cell.innerHTML = newBadge;
    }

    if (row && talkStatus) row.dataset.status = talkStatus;
    if (
      row && talkStatus && talkStatus !== previousStatus
      && sortBySelect && sortBySelect.value === 'status'
    ) {
      sortRows();
    }
  } catch { /* skip */ }
}

function startPolling() {
  const isSessionLoggedIn = Boolean(
    document.querySelector('.user-email')
      || document.getElementById('logout-btn'),
  );
  const key = (window.getApiKey && window.getApiKey()) || '';
  if (!key && !isSessionLoggedIn) return;
  const ids = getActiveTalkIds();
  if (ids.length === 0) return;
  ids.forEach(id => pollTalk(id));
  setInterval(() => {
    getActiveTalkIds().forEach(id => pollTalk(id));
  }, 3000);
}

// ── Instant Live Filter on Typing ───────────────────────────────
const searchInput = document.getElementById('search-input');
const statusSelect = document.getElementById('status-select');
const sortBySelect = document.getElementById('sort-by-select');
const sortDirSelect = document.getElementById('sort-dir-select');
const rows = document.querySelectorAll('tbody tr[data-talk-id]');

function sortRows() {
  if (!sortBySelect || !sortDirSelect) return;
  const sortBy = sortBySelect.value;
  const direction = sortDirSelect.value === 'asc' ? 1 : -1;
  const tbody = document.querySelector('tbody');
  const noMatchesRow = document.getElementById('no-client-matches-row');
  if (!tbody) return;

  const sortedRows = [...rows].sort((left, right) => {
    const leftValue = left.dataset[sortBy] || '';
    const rightValue = right.dataset[sortBy] || '';
    const comparison = leftValue.localeCompare(rightValue, undefined, {
      numeric: sortBy === 'start',
      sensitivity: 'base',
    });
    if (comparison !== 0) return comparison * direction;
    return (Number(right.dataset.talkId) || 0) - (Number(left.dataset.talkId) || 0);
  });

  const activeElement = document.activeElement;
  sortedRows.forEach(row => tbody.insertBefore(row, noMatchesRow));
  if (activeElement && activeElement !== document.body && tbody.contains(activeElement)) {
    activeElement.focus({ preventScroll: true });
  }
}

function applyFilters() {
  const q = (searchInput ? searchInput.value : '').toLowerCase().trim();
  const selectedStatus = statusSelect ? statusSelect.value : '';

  let visibleCount = 0;
  rows.forEach(row => {
    const titleText = (row.querySelector('.td-title') ? row.querySelector('.td-title').textContent : '').toLowerCase();
    const rowStatus = row.dataset.status || '';

    const matchesQuery = !q || titleText.includes(q);
    const matchesStatus = !selectedStatus || rowStatus === selectedStatus;

    if (matchesQuery && matchesStatus) {
      row.style.display = '';
      visibleCount++;
    } else {
      row.style.display = 'none';
    }
  });

  const countEl = document.querySelector('.table-count');
  if (countEl) {
    countEl.textContent = nt('%(num)d result', '%(num)d results', visibleCount);
  }

  const noMatchesRow = document.getElementById('no-client-matches-row');
  if (noMatchesRow) {
    noMatchesRow.style.display = visibleCount === 0 ? '' : 'none';
  }
}

if (searchInput) {
  searchInput.addEventListener('input', applyFilters);
}

if (statusSelect) {
  statusSelect.addEventListener('change', applyFilters);
}

// Keyboard accessibility
rows.forEach(row => {
  row.setAttribute('tabindex', '0');
  row.addEventListener('keydown', e => {
    if (e.key === 'Enter' || e.key === ' ') {
      window.location = `/studio/talks/${row.dataset.talkId}`;
    }
  });
});

document.addEventListener('DOMContentLoaded', startPolling);

// ── Schedule Import & Quick Talk & Room Attach Modals ──────────
window.openImportModal = function() {
  const m = document.getElementById('modal-import');
  if (m) Modal.open(m);
};

window.closeImportModal = function() {
  const m = document.getElementById('modal-import');
  if (m) Modal.close(m);
};

function _setAttachSourceMode(mode) {
  const btnUrl = document.getElementById('btn-source-url');
  const btnFile = document.getElementById('btn-source-file');
  const panelUrl = document.getElementById('attach-source-url-panel');
  const panelFile = document.getElementById('attach-source-file-panel');

  if (mode === 'file') {
    if (btnUrl) btnUrl.classList.remove('attach-source-active');
    if (btnFile) btnFile.classList.add('attach-source-active');
    if (panelUrl) panelUrl.classList.add('attach-source-hidden');
    if (panelFile) panelFile.classList.remove('attach-source-hidden');
  } else {
    if (btnFile) btnFile.classList.remove('attach-source-active');
    if (btnUrl) btnUrl.classList.add('attach-source-active');
    if (panelFile) panelFile.classList.add('attach-source-hidden');
    if (panelUrl) panelUrl.classList.remove('attach-source-hidden');
  }
}

function _setDropzoneFileName(file) {
  const dropLabel = document.getElementById('attach-dropzone-label');
  if (!dropLabel || !file) return;
  const sizeMB = (file.size / (1024 * 1024)).toFixed(1);
  dropLabel.textContent = '';
  const strong = document.createElement('strong');
  strong.textContent = file.name;
  dropLabel.appendChild(strong);
  dropLabel.appendChild(document.createTextNode(t(' (%(size)s MB)', { size: sizeMB })));
}

let _loadRoomDaysSeq = 0;
let _activeRoomDaysReq = null;
let _loadAttachRoomsSeq = 0;

function _getResolvedEventId() {
  const attachEventSel = document.getElementById('attach-event-select');
  if (attachEventSel) {
    const opt = attachEventSel.options?.[attachEventSel.selectedIndex];
    const rawId = opt?.dataset?.eventId || attachEventSel.value;
    if (rawId) {
      const parsed = parseInt(rawId, 10);
      if (!isNaN(parsed)) return parsed;
    }
  }
  const modal = document.getElementById('modal-attach-room');
  if (modal && modal.dataset && modal.dataset.eventId) {
    const parsed = parseInt(modal.dataset.eventId, 10);
    if (!isNaN(parsed)) return parsed;
  }
  const hiddenInput = document.querySelector('input[name="event_id"]');
  if (hiddenInput && hiddenInput.value) {
    const parsed = parseInt(hiddenInput.value, 10);
    if (!isNaN(parsed)) return parsed;
  }
  return null;
}

async function _loadAttachRooms(eventId, selectedRoom = '') {
  const currentSeq = ++_loadAttachRoomsSeq;
  const roomSel = document.getElementById('attach-room-select');
  if (!roomSel) return;

  if (!eventId) {
    roomSel.replaceChildren(new Option(t('No rooms found'), ''));
    roomSel.disabled = true;
    _loadRoomDays('');
    return;
  }

  try {
    const res = await (window.authFetch || fetch)(`/events/${eventId}/rooms`);
    if (currentSeq !== _loadAttachRoomsSeq) return;
    if (!res.ok) throw new Error('Unable to load rooms');
    const rooms = await res.json();
    if (currentSeq !== _loadAttachRoomsSeq) return;

    roomSel.replaceChildren();
    if (!Array.isArray(rooms) || rooms.length === 0) {
      roomSel.replaceChildren(new Option(t('No rooms found'), ''));
      roomSel.disabled = true;
      _loadRoomDays('');
    } else {
      rooms.forEach(r => {
        const opt = new Option(r.name, r.name);
        roomSel.add(opt);
      });
      if (selectedRoom && [...roomSel.options].some(o => o.value === selectedRoom)) {
        roomSel.value = selectedRoom;
      } else {
        roomSel.selectedIndex = 0;
      }
      roomSel.disabled = false;
      _loadRoomDays(roomSel.value);
    }
  } catch (_) {
    if (currentSeq !== _loadAttachRoomsSeq) return;
    if (roomSel.options.length === 0) {
      roomSel.replaceChildren(new Option(t('No rooms found'), ''));
      roomSel.disabled = true;
      _loadRoomDays('');
    } else if (roomSel.value) {
      _loadRoomDays(roomSel.value);
    }
  }
}

function _hasMultipleDays(dateSel) {
  if (!dateSel) return false;
  if (dateSel.dataset && dateSel.dataset.hasMultipleDays === 'true') return true;
  if (dateSel.dataset && dateSel.dataset.hasMultipleDays === 'false') return false;
  const validDayOptions = Array.from(dateSel.options || []).filter(opt => opt.value && opt.value.trim() !== '');
  return validDayOptions.length > 1;
}

async function _loadRoomDays(room, preserveDate = null, eventId = null) {
  const dateSel = document.getElementById('attach-room-date');
  if (!dateSel) return null;
  const initialOpt = document.createElement('option');
  initialOpt.value = '';
  initialOpt.textContent = t('All Days / Select Day');

  const trimmedRoom = (room || '').trim();
  if (!trimmedRoom) {
    dateSel.textContent = '';
    dateSel.appendChild(initialOpt);
    dateSel.dataset.roomDaysStatus = 'loaded';
    dateSel.dataset.hasMultipleDays = 'false';
    delete dateSel.dataset.loadedRoom;
    _updateAttachSubmitLabel();
    const res = Object.assign([], { ok: true, days: [], targetRemoved: false });
    return res;
  }

  const currentSeq = ++_loadRoomDaysSeq;
  const resolvedEventId = (eventId !== null && eventId !== undefined) ? eventId : _getResolvedEventId();

  if (preserveDate === null) {
    dateSel.textContent = '';
    delete dateSel.dataset.hasMultipleDays;
    delete dateSel.dataset.targetRemoved;
    dateSel.appendChild(initialOpt);
  }
  dateSel.dataset.roomDaysStatus = 'loading';
  dateSel.dataset.loadedRoom = trimmedRoom;

  let url = `/talks/room/days?room=${encodeURIComponent(trimmedRoom)}`;
  if (resolvedEventId) {
    url += `&event_id=${encodeURIComponent(resolvedEventId)}`;
  }

  try {
    let promise;
    if (_activeRoomDaysReq && _activeRoomDaysReq.room === trimmedRoom && _activeRoomDaysReq.eventId === resolvedEventId) {
      promise = _activeRoomDaysReq.promise;
    } else {
      const fetchPromise = (async () => {
        const res = await (window.authFetch || fetch)(url);
        if (!res.ok) throw new Error('Failed to load room days');
        return await res.json();
      })();
      _activeRoomDaysReq = { room: trimmedRoom, eventId: resolvedEventId, promise: fetchPromise };
      promise = fetchPromise;
    }

    const days = await promise;
    if (currentSeq !== _loadRoomDaysSeq) return null;

    // Room must match trimmedRoom (an empty room selector must not bypass this validation)
    const roomSel = document.getElementById('attach-room-select') || document.getElementById('attach-room-input');
    const currentSelectedRoom = (roomSel && roomSel.value) ? roomSel.value.trim() : '';
    if (currentSelectedRoom !== trimmedRoom) return null;

    // Event must match resolvedEventId if event ID was specified
    const currentEventId = _getResolvedEventId();
    if (resolvedEventId !== null && resolvedEventId !== undefined && currentEventId !== resolvedEventId) {
      return null;
    }

    const liveSelectedDate = (dateSel.value || '').trim();
    const hasPreviousTarget = Boolean(preserveDate && preserveDate.trim());
    const trimmedTarget = hasPreviousTarget ? preserveDate.trim() : '';

    // Detect if selection changed while the schedule request was pending
    const selectionChanged = hasPreviousTarget && liveSelectedDate !== trimmedTarget;
    const targetToPreserve = selectionChanged ? liveSelectedDate : trimmedTarget;
    const hasTargetToPreserve = Boolean(targetToPreserve);

    dateSel.textContent = '';
    let targetRemoved = false;

    if (Array.isArray(days) && days.length > 0) {
      if (days.length > 1) {
        dateSel.dataset.hasMultipleDays = 'true';
        const defaultOpt = document.createElement('option');
        defaultOpt.value = '';
        defaultOpt.textContent = nt('Select Day (%(num)d day found)', 'Select Day (%(num)d days found)', days.length);
        dateSel.appendChild(defaultOpt);
        let preservedIndex = -1;
        days.forEach((d, idx) => {
          const opt = document.createElement('option');
          opt.value = d.date;
          opt.textContent = d.label;
          dateSel.appendChild(opt);
          if (hasTargetToPreserve && d.date === targetToPreserve) {
            preservedIndex = idx + 1;
          }
        });
        if (preservedIndex > 0) {
          dateSel.selectedIndex = preservedIndex;
          delete dateSel.dataset.targetRemoved;
        } else {
          dateSel.selectedIndex = 0;
          dateSel.value = '';
          if (hasTargetToPreserve || dateSel.dataset.targetRemoved === 'true') {
            targetRemoved = true;
            dateSel.dataset.targetRemoved = 'true';
          }
        }
      } else {
        dateSel.dataset.hasMultipleDays = 'false';
        const hasRemovedTarget = dateSel.dataset.targetRemoved === 'true';
        if ((hasTargetToPreserve && days[0].date !== targetToPreserve) || (hasRemovedTarget && !hasTargetToPreserve)) {
          // The previous target date was removed from schedule! Do not auto-select the remaining date.
          targetRemoved = true;
          dateSel.dataset.targetRemoved = 'true';
          const defaultOpt = document.createElement('option');
          defaultOpt.value = '';
          defaultOpt.textContent = t('Select Day');
          dateSel.appendChild(defaultOpt);
          const opt = document.createElement('option');
          opt.value = days[0].date;
          opt.textContent = days[0].label;
          dateSel.appendChild(opt);
          dateSel.selectedIndex = 0;
          dateSel.value = '';
        } else {
          delete dateSel.dataset.targetRemoved;
          const opt = document.createElement('option');
          opt.value = days[0].date;
          opt.textContent = days[0].label;
          dateSel.appendChild(opt);
          dateSel.selectedIndex = 0;
          dateSel.value = days[0].date;
        }
      }
    } else {
      dateSel.dataset.hasMultipleDays = 'false';
      dateSel.appendChild(initialOpt);
      dateSel.selectedIndex = 0;
      dateSel.value = '';
      if (hasTargetToPreserve || dateSel.dataset.targetRemoved === 'true') {
        targetRemoved = true;
        dateSel.dataset.targetRemoved = 'true';
      }
    }
    dateSel.dataset.roomDaysStatus = 'loaded';
    dateSel.dataset.loadedRoom = trimmedRoom;
    const result = Object.assign(days, { ok: true, days, targetRemoved, selectionChanged });
    return result;
  } catch (e) {
    if (currentSeq === _loadRoomDaysSeq) {
      console.warn('Failed to load room days:', e);
      dateSel.dataset.roomDaysStatus = 'error';
      dateSel.dataset.hasMultipleDays = 'false';
    }
    return null;
  } finally {
    if (_activeRoomDaysReq && _activeRoomDaysReq.room === trimmedRoom && _activeRoomDaysReq.eventId === resolvedEventId) {
      _activeRoomDaysReq = null;
    }
    if (currentSeq === _loadRoomDaysSeq) {
      _updateAttachSubmitLabel();
    }
  }
}

function _updateAttachSubmitLabel() {
  const roomSel = document.getElementById('attach-room-select') || document.getElementById('attach-room-input');
  const dateSel = document.getElementById('attach-room-date');
  const btn = document.getElementById('btn-submit-attach-room');
  if (!btn) return;

  const room = (roomSel && roomSel.value) ? roomSel.value.trim() : '';
  const selectedDateOpt = dateSel && dateSel.selectedOptions && dateSel.selectedOptions[0];
  const selectedDate = (dateSel && dateSel.value) ? dateSel.value : '';

  if (room && selectedDate && selectedDateOpt) {
    if (dateSel && dateSel.dataset) {
      delete dateSel.dataset.targetRemoved;
    }
    const text = selectedDateOpt.textContent;
    const dayMatch = text.match(/^(Day \d+)/);
    const dayPrefix = dayMatch ? dayMatch[1] : selectedDate;
    btn.textContent = t('Attach to %(day)s Sessions (%(room)s)', { day: dayPrefix, room });
  } else if (room && (_hasMultipleDays(dateSel) || (dateSel && dateSel.dataset && dateSel.dataset.targetRemoved === 'true'))) {
    btn.textContent = t('Select Day to Attach Recording');
  } else if (room) {
    btn.textContent = t('Attach to All Sessions in %(room)s', { room });
  } else {
    btn.textContent = t('Attach Recording');
  }
}

window._hasMultipleDays = _hasMultipleDays;
window._loadRoomDays = _loadRoomDays;
window._updateAttachSubmitLabel = _updateAttachSubmitLabel;

function _initAttachRoomModal() {
  const dateSel = document.getElementById('attach-room-date');
  if (dateSel && dateSel.dataset) {
    delete dateSel.dataset.targetRemoved;
  }
  const eventId = _getResolvedEventId();
  const roomSel = document.getElementById('attach-room-select') || document.getElementById('attach-room-input');
  const currentRoom = (roomSel && roomSel.value) ? roomSel.value : '';
  if (eventId) {
    _loadAttachRooms(eventId, currentRoom);
  } else if (currentRoom) {
    _loadRoomDays(currentRoom);
  }
  _setAttachSourceMode('url');
  _updateAttachSubmitLabel();
}

window.openAttachRoomModal = function() {
  const m = document.getElementById('modal-attach-room');
  if (m) {
    Modal.open(m);
    _initAttachRoomModal();
  }
};

window.closeAttachRoomModal = function() {
  const m = document.getElementById('modal-attach-room');
  if (m) Modal.close(m);
};

window.submitAttachRoomRecording = async function() {
  const roomSelect = document.getElementById('attach-room-select') || document.getElementById('attach-room-input');
  const roomInput = roomSelect ? roomSelect.value : '';
  const dateSelect = document.getElementById('attach-room-date');
  const urlInput = (document.getElementById('attach-room-url') || {}).value || '';
  const fileInput = document.getElementById('attach-room-file');
  const btn = document.getElementById('btn-submit-attach-room');

  if (btn && btn.disabled) return;

  const capturedRoom = roomInput.trim();
  if (!capturedRoom) {
    await Modal.alert({ title: t('Validation Error'), message: t('Please enter or select a room name.') });
    return;
  }
  const capturedEventId = _getResolvedEventId();

  if (dateSelect) {
    const status = dateSelect.dataset ? dateSelect.dataset.roomDaysStatus : '';
    const loadedRoom = dateSelect.dataset ? dateSelect.dataset.loadedRoom : '';
    if (status === 'loading' || (loadedRoom && loadedRoom !== capturedRoom)) {
      await Modal.alert({
        title: t('Validation Error'),
        message: t('Loading schedule for this room. Please wait a moment.'),
      });
      return;
    }
    if (status === 'error') {
      await Modal.alert({
        title: t('Validation Error'),
        message: t('Failed to load schedule for this room. Please re-select the room.'),
      });
      return;
    }

    // Inspect already-loaded room-day metadata before issuing any network requests
    const currentSelectedDate = (dateSelect.value || '').trim();

    // If a previously selected target date was removed from schedule and user hasn't selected a day yet
    if (dateSelect.dataset && dateSelect.dataset.targetRemoved === 'true' && !currentSelectedDate) {
      await Modal.alert({
        title: t('Validation Error'),
        message: t('The previously selected target date was removed from the schedule. Please select and confirm a new target date.'),
      });
      return;
    }

    if (status === 'loaded' && _hasMultipleDays(dateSelect) && !currentSelectedDate) {
      await Modal.alert({
        title: t('Validation Error'),
        message: t('Please select a target day for this multi-day room recording.'),
      });
      return;
    }

    // Refresh and reconcile room-day schedule with server before validating to avoid stale cached state
    const reconciliation = await _loadRoomDays(capturedRoom, currentSelectedDate, capturedEventId);

    // Verify event identity and room selection consistency immediately after the await
    const latestEventId = _getResolvedEventId();
    const latestRoom = (roomSelect && roomSelect.value ? roomSelect.value : '').trim();
    if (latestEventId !== capturedEventId || latestRoom !== capturedRoom) {
      await Modal.alert({
        title: t('Validation Error'),
        message: t('The selected event or room was changed during validation. Please review your selection and submit again.'),
      });
      return;
    }

    if (reconciliation === null || dateSelect.dataset.roomDaysStatus === 'error') {
      await Modal.alert({
        title: t('Validation Error'),
        message: t('Failed to load schedule for this room. Please re-select the room.'),
      });
      return;
    }

    // If the previously selected target date was removed from schedule, abort and require user confirmation
    if (reconciliation.targetRemoved) {
      await Modal.alert({
        title: t('Validation Error'),
        message: t('The previously selected target date was removed from the schedule. Please select and confirm a new target date.'),
      });
      return;
    }

    // Verify target date selection was not changed while schedule refresh was pending
    if (reconciliation.selectionChanged) {
      await Modal.alert({
        title: t('Validation Error'),
        message: t('The target date was changed during validation. Please review your selection and submit again.'),
      });
      return;
    }
  }

  const targetDate = dateSelect ? dateSelect.value : '';

  if (_hasMultipleDays(dateSelect) && !targetDate) {
    await Modal.alert({
      title: t('Validation Error'),
      message: t('Please select a target day for this multi-day room recording.'),
    });
    return;
  }

  const btnFile = document.getElementById('btn-source-file');
  const isFileMode = btnFile && btnFile.classList.contains('attach-source-active');
  const hasFile = fileInput && fileInput.files && fileInput.files[0];
  const hasUrl = urlInput.trim().length > 0;

  if (isFileMode && !hasFile) {
    await Modal.alert({ title: t('Validation Error'), message: t('Please choose or drop a video file to upload.') });
    return;
  }
  if (!isFileMode && !hasUrl) {
    await Modal.alert({ title: t('Validation Error'), message: t('Please provide a valid video recording URL.') });
    return;
  }

  setBtnBusy(btn, true, t('Attaching Recording...'));

  try {
    const fd = new FormData();
    fd.append('room', capturedRoom);
    if (targetDate) {
      fd.append('target_date', targetDate);
    }
    if (isFileMode) {
      fd.append('file', fileInput.files[0]);
    } else {
      fd.append('video_url', urlInput.trim());
    }

    if (capturedEventId) {
      fd.append('event_id', capturedEventId);
    }

    const res = await (window.authFetch || fetch)('/talks/room/attach-recording', {
      method: 'POST',
      body: fd,
    });

    if (!res.ok) {
      const err = await res.json().catch(() => ({}));
      throw new Error(err.detail || t('Server returned %(status)s', { status: res.status }));
    }

    const data = await res.json();
    await Modal.alert({
      title: t('Attachment Successful'),
      message: nt(
        'Successfully attached video to %(num)d session in "%(room)s"!',
        'Successfully attached video to %(num)d sessions in "%(room)s"!',
        data.attached_count,
        { room: data.room },
      ),
    });
    location.reload();
  } catch (err) {
    await Modal.alert({
      title: t('Attachment Failed'),
      message: t('Attachment failed: %(error)s', { error: err.message }),
      variant: 'danger',
    });
  } finally {
    setBtnBusy(btn, false);
  }
};

window.openQuickTalkModal = function() {
  const m = document.getElementById('modal-quick-talk');
  if (m) {
    m.dataset.editId = '';
    m.dataset.eventId = getSelectedEventId() || '';
    m.dataset.roomsRequestId = '';
    m.dataset.origStart = '';
    m.dataset.origEnd = '';
    const title = m.querySelector('.v-modal-title, .dashboard-modal-title');
    const btn = document.getElementById('btn-submit-quick-talk');
    const eventSel = document.getElementById('quick-event-name');
    if (title) title.textContent = t('Register New Talk');
    if (btn) {
      btn.textContent = t('Create Talk');
      btn.dataset.origText = t('Create Talk');
    }
    if (eventSel) eventSel.parentElement.style.display = '';
    ['title', 'room', 'start', 'end', 'speaker-email'].forEach(k => {
      const el = document.getElementById(`quick-talk-${k}`);
      if (el) el.value = '';
    });
    loadQuickRooms(getSelectedEventId());
    Modal.open(m);
  }
};

window.closeQuickTalkModal = function() {
  const m = document.getElementById('modal-quick-talk');
  if (m) Modal.close(m);
};

window.openEditTalkModal = function(row) {
  const m = document.getElementById('modal-quick-talk');
  if (!m) return;
  m.dataset.editId = row.dataset.talkId;
  m.dataset.eventId = row.dataset.eventId || getSelectedEventId() || '';
  m.dataset.origStart = row.dataset.start || '';
  m.dataset.origEnd = row.dataset.end || '';
  const title = m.querySelector('.v-modal-title, .dashboard-modal-title');
  const btn = document.getElementById('btn-submit-quick-talk');
  const eventSel = document.getElementById('quick-event-name');
  if (title) title.textContent = t('Edit Talk');
  if (btn) {
    btn.textContent = t('Save Changes');
    btn.dataset.origText = t('Save Changes');
  }
  if (eventSel) eventSel.parentElement.style.display = 'none';

  const titleInput = document.getElementById('quick-talk-title');
  if (titleInput) titleInput.value = row.dataset.title || '';
  const r = document.getElementById('quick-talk-room');
  loadQuickRooms(m.dataset.eventId, row.dataset.room || '');
  const sem = document.getElementById('quick-talk-speaker-email');
  if (sem) sem.value = row.dataset.speakerEmail || '';
  const toLocalInputFormat = (isoString) => {
    if (!isoString) return '';
    const d = new Date(isoString);
    if (isNaN(d.getTime())) return '';
    return new Date(d.getTime() - d.getTimezoneOffset() * 60000).toISOString().slice(0, 16);
  };

  const s = document.getElementById('quick-talk-start');
  if (s) s.value = toLocalInputFormat(row.dataset.start);
  const e = document.getElementById('quick-talk-end');
  if (e) e.value = toLocalInputFormat(row.dataset.end);

  Modal.open(m);
};

function getSelectedEventId() {
  const eventSel = document.getElementById('quick-event-name');
  const option = eventSel?.options[eventSel.selectedIndex];
  return option?.dataset.eventId || new URLSearchParams(window.location.search).get('event_id');
}

async function loadQuickRooms(eventId, selectedRoom = '') {
  const modal = document.getElementById('modal-quick-talk');
  const select = document.getElementById('quick-talk-room');
  const addButton = document.getElementById('btn-quick-add-room');
  const requestId = `${++loadQuickRooms.requestGeneration}:${eventId || ''}`;
  if (modal) modal.dataset.roomsRequestId = requestId;
  if (!select || !eventId) {
    if (select) {
      select.replaceChildren(new Option(t('No room'), ''));
      select.disabled = true;
    }
    if (addButton) addButton.disabled = true;
    return;
  }
  if (addButton) addButton.disabled = false;
  select.replaceChildren(new Option(t('Loading rooms...'), ''));
  select.disabled = true;
  try {
    const response = await (window.authFetch || fetch)(`/events/${eventId}/rooms`);
    if (!response.ok) throw new Error('Unable to load rooms');
    const rooms = await response.json();
    if (modal?.dataset.roomsRequestId !== requestId) return;
    select.replaceChildren(new Option(t('No room'), ''));
    rooms.forEach(room => select.add(new Option(room.name, room.name)));
    if (selectedRoom && ![...select.options].some(option => option.value === selectedRoom)) {
      select.add(new Option(selectedRoom, selectedRoom));
    }
    select.value = selectedRoom || '';
    select.disabled = false;
  } catch (error) {
    if (modal?.dataset.roomsRequestId !== requestId) return;
    select.replaceChildren(new Option(t('No room'), ''));
    if (selectedRoom) select.add(new Option(selectedRoom, selectedRoom));
    select.value = selectedRoom || '';
    select.disabled = false;
  }
}

loadQuickRooms.requestGeneration = 0;

async function createQuickRoom(event) {
  event.preventDefault();
  const modal = document.getElementById('modal-quick-talk');
  const eventId = modal?.dataset.eventId || getSelectedEventId();
  if (!eventId) {
    return Modal.alert({ title: t('Add Room'), message: t('Select an event before adding a room.'), variant: 'danger' });
  }
  const nameInput = document.getElementById('quick-create-room-name');
  const descriptionInput = document.getElementById('quick-create-room-description');
  try {
    const response = await (window.authFetch || fetch)(`/events/${eventId}/rooms`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ name: nameInput.value, description: descriptionInput.value || null }),
    });
    if (!response.ok) {
      let body = {};
      try {
        body = await response.json();
      } catch (_) { /* empty response */ }
      const detail = Array.isArray(body.detail) ? body.detail.map(item => item.msg || item).join(', ') : body.detail;
      return Modal.alert({ title: t('Add Room'), message: detail || t('Unable to add room.'), variant: 'danger' });
    }
    const room = await response.json();
    await loadQuickRooms(eventId, room.name);
    document.getElementById('quick-create-room-form').reset();
    Modal.close(document.getElementById('modal-quick-create-room'));
  } catch (_) {
    Modal.alert({ title: t('Add Room'), message: t('Unable to add room.'), variant: 'danger' });
  }
}

function setBtnBusy(btn, isBusy, busyText) {
  if (!btn) return;
  btn.disabled = isBusy;
  if (isBusy) {
    if (!btn.dataset.origText) btn.dataset.origText = btn.textContent.trim();
    btn.textContent = '';
    const sp = document.createElement('span');
    sp.className = 'spinner spinner-sm';
    btn.appendChild(sp);
    btn.appendChild(document.createTextNode(' ' + busyText));
  } else {
    btn.textContent = btn.dataset.origText || t('Submit');
  }
}

window.submitScheduleImport = async function() {
  const fileInput = document.getElementById('import-file-input');
  const jsonText = (document.getElementById('import-json-textarea') || {}).value || '';
  const btn = document.getElementById('btn-submit-import');

  setBtnBusy(btn, true, t('Importing...'));

  try {
    let res;
    if (fileInput && fileInput.files && fileInput.files[0]) {
      const fd = new FormData();
      fd.append('file', fileInput.files[0]);
      res = await (window.authFetch || fetch)('/talks/schedule/import', { method: 'POST', body: fd });
    } else if (jsonText.trim()) {
      let parsed;
      try {
        parsed = JSON.parse(jsonText);
      } catch {
        throw new Error(t('Invalid JSON format'));
      }
      res = await (window.authFetch || fetch)('/talks/schedule/import', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(parsed),
      });
    } else {
      throw new Error(t('Please select a JSON file or paste JSON content'));
    }

    if (!res.ok) {
      const err = await res.json().catch(() => ({}));
      throw new Error(err.detail || t('Server returned %(status)s', { status: res.status }));
    }

    const data = await res.json();
    await Modal.alert({
      title: t('Import Successful'),
      message: nt(
        'Successfully imported %(num)d session into "%(event)s"!',
        'Successfully imported %(num)d sessions into "%(event)s"!',
        data.imported_count,
        { event: data.event_name },
      ),
    });
    if (data && data.event_id) {
      window.location.href = `/studio?event_id=${data.event_id}`;
    } else {
      location.reload();
    }
  } catch (err) {
    await Modal.alert({
      title: t('Import Failed'),
      message: t('Import failed: %(error)s', { error: err.message }),
      variant: 'danger',
    });
  } finally {
    setBtnBusy(btn, false);
  }
};

window.submitQuickTalk = async function() {
  const m = document.getElementById('modal-quick-talk');
  const editId = m ? m.dataset.editId : '';
  const eventElem = document.getElementById('quick-event-name');
  let eventName = 'General Conference';
  let eventId = null;
  if (eventElem) {
    eventName = eventElem.value || 'General Conference';
    if (eventElem.tagName === 'SELECT') {
      const opt = eventElem.options[eventElem.selectedIndex];
      if (opt && opt.dataset && opt.dataset.eventId) {
        eventId = parseInt(opt.dataset.eventId, 10);
      }
    }
  }
  const titleInput = document.getElementById('quick-talk-title');
  const title = (titleInput ? titleInput.value : '').trim();
  const rawRoom = (document.getElementById('quick-talk-room') || {}).value || '';
  const room = rawRoom.trim() || null;
  const startVal = (document.getElementById('quick-talk-start') || {}).value || '';
  const endVal = (document.getElementById('quick-talk-end') || {}).value || '';
  const speakerEmail = ((document.getElementById('quick-talk-speaker-email') || {}).value || '').trim();
  const btn = document.getElementById('btn-submit-quick-talk');

  if (!title) {
    if (titleInput) {
      titleInput.focus();
    }
    await Modal.alert({ title: t('Validation Error'), message: t('Please enter a talk title.') });
    return;
  }

  if (editId) {
    const origStart = m ? m.dataset.origStart : '';
    const origEnd = m ? m.dataset.origEnd : '';
    if ((origStart && !startVal) || (origEnd && !endVal)) {
      await Modal.alert({ title: t('Validation Error'), message: t('Cannot clear scheduled talk times.') });
      return;
    }
  }

  if (startVal && endVal && new Date(endVal) <= new Date(startVal)) {
    await Modal.alert({ title: t('Validation Error'), message: t('End time must be after start time.') });
    return;
  }

  setBtnBusy(btn, true, editId ? t('Saving...') : t('Creating...'));

  try {
    const payload = editId ? { title, room } : { event_name: eventName, title, room };
    if (speakerEmail) {
      payload.speaker_email = speakerEmail;
    } else if (editId) {
      payload.speaker_email = null;
    }

    if (!editId && eventId) {
      payload.event_id = eventId;
    }

    if (startVal) payload.start = new Date(startVal).toISOString();
    if (endVal) payload.end = new Date(endVal).toISOString();

    const url = editId ? `/talks/${editId}` : '/talks/schedule/import';
    const method = editId ? 'PATCH' : 'POST';

    const res = await (window.authFetch || fetch)(url, {
      method,
      headers: { 'Content-Type': 'application/json' },
      credentials: 'same-origin',
      body: JSON.stringify(payload),
    });

    if (!res.ok) {
      const errData = await res.json().catch(() => ({}));
      let msg = errData.detail || t('Server returned %(status)s', { status: res.status });
      if (Array.isArray(msg)) {
        msg = msg.map((e) => (e && e.msg ? e.msg : JSON.stringify(e))).join(', ');
      } else if (typeof msg === 'object' && msg !== null) {
        msg = JSON.stringify(msg);
      }
      throw new Error(msg);
    }

    if (editId) {
      window.location.reload();
      return;
    }

    const data = await res.json().catch(() => ({}));
    const targetEventId = (data && data.event_id) ? data.event_id : eventId;
    const targetUrl = targetEventId ? `/studio?event_id=${targetEventId}` : '/studio';

    if (window.location.pathname + window.location.search === targetUrl) {
      window.location.reload();
    } else {
      window.location.href = targetUrl;
    }
  } catch (err) {
    await Modal.alert({
      title: t('Operation Failed'),
      message: editId
        ? t('Failed to edit talk: %(error)s', { error: err.message })
        : t('Failed to create talk: %(error)s', { error: err.message }),
      variant: 'danger',
    });
    setBtnBusy(btn, false);
  }
};

// ── Single & Bulk Delete Operations ─────────────────────────────
window.deleteSingleTalkFromButton = function(btn) {
  if (!btn) return;
  const id = btn.getAttribute('data-talk-id');
  const title = btn.getAttribute('data-talk-title') || t('Talk #%(id)s', { id });
  window.deleteSingleTalk(id, title);
};

window.deleteSingleTalk = async function(id, title) {
  const confirmed = await Modal.confirm({
    title: t('Delete Talk'),
    message: t(
      'Are you sure you want to delete talk #%(id)s: "%(title)s"?\nThis will permanently delete all associated recording and media files.',
      { id, title },
    ),
    confirmText: t('Delete'),
    variant: 'danger',
  });
  if (!confirmed) {
    return;
  }

  try {
    const res = await (window.authFetch || fetch)(`/talks/${id}`, { method: 'DELETE' });
    if (!res.ok) {
      const err = await res.json().catch(() => ({}));
      throw new Error(err.detail || t('Server returned %(status)s', { status: res.status }));
    }
    location.reload();
  } catch (err) {
    await Modal.alert({
      title: t('Delete Failed'),
      message: t('Delete failed: %(error)s', { error: err.message }),
      variant: 'danger',
    });
  }
};

window.toggleSelectAllTalks = function(headerCheckbox) {
  const checkboxes = document.querySelectorAll('.talk-checkbox');
  checkboxes.forEach(cb => {
    const row = cb.closest('tr');
    if (row && row.style.display !== 'none') {
      cb.checked = headerCheckbox.checked;
    }
  });
  window.updateBulkSelectionUI();
};

window.updateBulkSelectionUI = function() {
  const selected = [...document.querySelectorAll('.talk-checkbox:checked')];
  const count = selected.length;
  const bar = document.getElementById('bulk-actions-bar');
  const countText = document.getElementById('selected-count-text');
  const deleteCount = document.getElementById('bulk-delete-count');
  const selectAll = document.getElementById('select-all-talks');

  if (bar) bar.style.display = count > 0 ? 'flex' : 'none';
  if (countText) countText.textContent = nt('%(num)d talk selected', '%(num)d talks selected', count);
  if (deleteCount) deleteCount.textContent = count;

  const totalVisible = [...document.querySelectorAll('.talk-checkbox')].filter(cb => {
    const r = cb.closest('tr');
    return r && r.style.display !== 'none';
  }).length;

  if (selectAll) {
    selectAll.checked = count > 0 && count === totalVisible;
    selectAll.indeterminate = count > 0 && count < totalVisible;
  }
};

window.clearBulkSelection = function() {
  document.querySelectorAll('.talk-checkbox').forEach(cb => {
    cb.checked = false;
  });
  const selectAll = document.getElementById('select-all-talks');
  if (selectAll) {
    selectAll.checked = false;
    selectAll.indeterminate = false;
  }
  window.updateBulkSelectionUI();
};

window.submitBulkDelete = async function() {
  const selected = [...document.querySelectorAll('.talk-checkbox:checked')].map(cb => parseInt(cb.value, 10));
  if (selected.length === 0) return;

  const confirmed = await Modal.confirm({
    title: t('Delete Talks'),
    message: nt(
      'Are you sure you want to delete %(num)d selected talk?\nThis will permanently delete all associated video and audio artifacts.',
      'Are you sure you want to delete %(num)d selected talks?\nThis will permanently delete all associated video and audio artifacts.',
      selected.length,
    ),
    confirmText: t('Delete All'),
    variant: 'danger',
  });
  if (!confirmed) {
    return;
  }

  const btn = document.getElementById('btn-bulk-delete');
  setBtnBusy(btn, true, t('Deleting...'));

  try {
    const res = await (window.authFetch || fetch)(`/talks/bulk-delete`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ talk_ids: selected }),
    });

    if (!res.ok) {
      const err = await res.json().catch(() => ({}));
      throw new Error(err.detail || t('Server returned %(status)s', { status: res.status }));
    }

    const data = await res.json();
    await Modal.alert({
      title: t('Delete Successful'),
      message: nt(
        'Successfully deleted %(num)d talk.',
        'Successfully deleted %(num)d talks.',
        data.deleted_count,
      ),
    });
    window.location.reload();
  } catch (err) {
    await Modal.alert({
      title: t('Bulk Delete Failed'),
      message: t('Bulk delete failed: %(error)s', { error: err.message }),
      variant: 'danger',
    });
    setBtnBusy(btn, false);
  }
};

document.addEventListener('click', (e) => {
  const btnDel = e.target.closest('.btn-delete-talk');
  if (btnDel) {
    e.stopPropagation();
    const tid = Number(btnDel.dataset.talkId);
    const title = btnDel.dataset.talkTitle || '';
    if (tid) window.deleteSingleTalk(tid, title);
    return;
  }
  const btnEdit = e.target.closest('.btn-edit-talk');
  if (btnEdit) {
    e.stopPropagation();
    const row = btnEdit.closest('tr');
    if (row) window.openEditTalkModal(row);
    return;
  }
});

document.addEventListener('DOMContentLoaded', () => {
  const btnOpenImport = document.getElementById('btn-open-import');
  if (btnOpenImport) btnOpenImport.addEventListener('click', window.openImportModal);

  const btnOpenRoomAttach = document.getElementById('btn-open-room-attach');
  if (btnOpenRoomAttach) btnOpenRoomAttach.addEventListener('click', window.openAttachRoomModal);

  const btnOpenQuickTalk = document.getElementById('btn-open-quick-talk');
  if (btnOpenQuickTalk) btnOpenQuickTalk.addEventListener('click', window.openQuickTalkModal);

  document.querySelectorAll('.btn-close-import').forEach((b) => {
    b.addEventListener('click', window.closeImportModal);
  });
  document.querySelectorAll('.btn-close-attach-room').forEach((b) => {
    b.addEventListener('click', window.closeAttachRoomModal);
  });
  document.querySelectorAll('.btn-close-quick-talk').forEach((b) => {
    b.addEventListener('click', window.closeQuickTalkModal);
  });

  const btnSubmitImport = document.getElementById('btn-submit-import');
  if (btnSubmitImport) btnSubmitImport.addEventListener('click', window.submitScheduleImport);

  const btnSubmitAttach = document.getElementById('btn-submit-attach-room');
  if (btnSubmitAttach) btnSubmitAttach.addEventListener('click', window.submitAttachRoomRecording);

  // Attach Room Recording UI listeners
  const attachEventSelect = document.getElementById('attach-event-select');
  if (attachEventSelect) {
    attachEventSelect.addEventListener('change', () => {
      const eventId = _getResolvedEventId();
      const modal = document.getElementById('modal-attach-room');
      if (modal) {
        if (eventId) {
          modal.dataset.eventId = String(eventId);
        } else {
          delete modal.dataset.eventId;
        }
      }
      const roomSel = document.getElementById('attach-room-select');
      if (roomSel) {
        roomSel.replaceChildren(new Option(t('Loading rooms...'), ''));
        roomSel.disabled = true;
      }
      _loadAttachRooms(eventId);
    });
  }

  const roomSelect = document.getElementById('attach-room-select');
  if (roomSelect) {
    roomSelect.addEventListener('change', () => {
      const dateSel = document.getElementById('attach-room-date');
      if (dateSel && dateSel.dataset) {
        delete dateSel.dataset.targetRemoved;
      }
      _loadRoomDays(roomSelect.value);
    });
  }

  const dateSelect = document.getElementById('attach-room-date');
  if (dateSelect) {
    dateSelect.addEventListener('change', () => {
      if (dateSelect.value && dateSelect.value.trim()) {
        delete dateSelect.dataset.targetRemoved;
      }
      _updateAttachSubmitLabel();
    });
  }

  const btnSourceUrl = document.getElementById('btn-source-url');
  if (btnSourceUrl) {
    btnSourceUrl.addEventListener('click', () => _setAttachSourceMode('url'));
  }
  const btnSourceFile = document.getElementById('btn-source-file');
  if (btnSourceFile) {
    btnSourceFile.addEventListener('click', () => _setAttachSourceMode('file'));
  }

  const dropzone = document.getElementById('attach-dropzone');
  const attachFileInput = document.getElementById('attach-room-file');
  if (dropzone && attachFileInput) {
    attachFileInput.addEventListener('click', (e) => e.stopPropagation());
    dropzone.addEventListener('click', (e) => {
      if (e.target === attachFileInput) return;
      attachFileInput.click();
    });
    dropzone.addEventListener('keydown', (e) => {
      if (e.key === 'Enter' || e.key === ' ') {
        e.preventDefault();
        attachFileInput.click();
      }
    });

    ['dragenter', 'dragover'].forEach(eventName => {
      dropzone.addEventListener(eventName, (e) => {
        e.preventDefault();
        e.stopPropagation();
        dropzone.classList.add('drag-over');
      });
    });

    ['dragleave', 'drop'].forEach(eventName => {
      dropzone.addEventListener(eventName, (e) => {
        e.preventDefault();
        e.stopPropagation();
        dropzone.classList.remove('drag-over');
      });
    });

    dropzone.addEventListener('drop', (e) => {
      const dt = e.dataTransfer;
      if (dt && dt.files && dt.files.length) {
        attachFileInput.files = dt.files;
        _setDropzoneFileName(attachFileInput.files[0]);
      }
    });

    attachFileInput.addEventListener('change', () => {
      if (attachFileInput.files && attachFileInput.files.length) {
        _setDropzoneFileName(attachFileInput.files[0]);
      }
    });
  }

  const btnSubmitQuickTalk = document.getElementById('btn-submit-quick-talk');
  if (btnSubmitQuickTalk) btnSubmitQuickTalk.addEventListener('click', window.submitQuickTalk);
  document.getElementById('quick-event-name')?.addEventListener('change', () => {
    const modal = document.getElementById('modal-quick-talk');
    const eventId = getSelectedEventId() || '';
    if (modal && !modal.dataset.editId) modal.dataset.eventId = eventId;
    loadQuickRooms(eventId);
  });
  document.getElementById('btn-quick-add-room')?.addEventListener(
    'click',
    () => Modal.open(document.getElementById('modal-quick-create-room')),
  );
  document.getElementById('quick-create-room-form')?.addEventListener('submit', createQuickRoom);

  ['quick-talk-title', 'quick-talk-room'].forEach((id) => {
    const input = document.getElementById(id);
    if (input) {
      input.addEventListener('keydown', (e) => {
        if (e.key === 'Enter') {
          e.preventDefault();
          window.submitQuickTalk();
        }
      });
    }
  });

  const selectAll = document.getElementById('select-all-talks');
  if (selectAll) selectAll.addEventListener('change', () => window.toggleSelectAllTalks(selectAll));

  const btnBulkDelete = document.getElementById('btn-bulk-delete');
  if (btnBulkDelete) btnBulkDelete.addEventListener('click', window.submitBulkDelete);

  const btnClearSelection = document.getElementById('btn-clear-selection');
  if (btnClearSelection) btnClearSelection.addEventListener('click', window.clearBulkSelection);

  document.addEventListener('change', (e) => {
    if (e.target && e.target.classList && e.target.classList.contains('talk-checkbox')) {
      window.updateBulkSelectionUI();
    }
  });

  document.addEventListener('click', (e) => {
    const row = e.target.closest('tr[data-talk-id]');
    if (!row) return;
    if (
      e.target.closest('.col-checkbox')
      || e.target.closest('.col-actions')
      || e.target.closest('button')
      || e.target.closest('a')
      || e.target.closest('input')
    ) {
      return;
    }
    const talkId = row.dataset.talkId;
    if (talkId) {
      window.location = `/studio/talks/${talkId}`;
    }
  });

  // Initialize initial server-rendered job progress bars
  document.querySelectorAll('.job-progress-fill[data-progress]').forEach((el) => {
    const val = parseFloat(el.dataset.progress);
    if (!isNaN(val)) {
      el.style.width = `${Math.min(100, Math.max(0, val))}%`;
    }
  });
});

// ---------------------------------------------------------------------------
// Organizer Role Request Flow
// ---------------------------------------------------------------------------
(function initOrganizerRequest() {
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
          errorEl.textContent = t('Note must be at least 20 characters.');
          errorEl.classList.remove('hidden');
        }
        return;
      }
      const rawCount = getCodePoints(noteInput ? noteInput.value : '').length;
      if (rawCount > 500) {
        if (errorEl) {
          errorEl.textContent = t('Note must be at most 500 characters.');
          errorEl.classList.remove('hidden');
        }
        return;
      }
      btnSubmit.disabled = true;
      btnSubmit.textContent = t('Submitting…');
      try {
        const resp = await fetch('/users/request-organizer', {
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
            banner.innerHTML = `
              <div class="role-request-icon-wrap" aria-hidden="true">
                <svg class="role-request-hero-icon" width="24" height="24" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round">
                  <circle cx="12" cy="12" r="10"></circle>
                  <polyline points="12 6 12 12 16 14"></polyline>
                </svg>
              </div>
              <div class="role-request-body">
                <div class="role-request-title-row">
                  <h3 class="role-request-title">${t('Organizer Request Pending Review')}</h3>
                  <span class="role-request-badge">${t('Pending')}</span>
                </div>
                <p class="role-request-description">${t('Your request for organizer access has been submitted and is pending administrator review.')}</p>
              </div>
            `;
          }
        } else {
          let msg = t('Failed to submit request. Please try again.');
          if (typeof data.detail === 'string' && data.detail.trim()) {
            msg = data.detail;
          } else if (Array.isArray(data.detail) && data.detail[0]?.msg) {
            msg = data.detail[0].msg.replace(/^Value error,\s*/i, '');
          }
          if (errorEl) {
            errorEl.textContent = msg;
            errorEl.classList.remove('hidden');
          }
          btnSubmit.disabled = false;
          btnSubmit.textContent = t('Submit Request');
        }
      } catch (_err) {
        if (errorEl) {
          errorEl.textContent = t('Network error. Please try again.');
          errorEl.classList.remove('hidden');
        }
        btnSubmit.disabled = false;
        btnSubmit.textContent = t('Submit Request');
      }
    });
  }
})();
