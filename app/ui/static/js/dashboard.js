/**
 * VEditor Dashboard — Live Status Polling + Instant Filter Logic
 */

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

const STATUS_BADGE_MAP = {
  waiting_for_files: { cls: 'badge-waiting', label: 'Waiting for files' },
  detecting: { cls: 'badge-processing', spin: true, label: 'Detecting' },
  approval_pending: { cls: 'badge-pending', label: 'Pending Review' },
  pending_approval: { cls: 'badge-pending', label: 'Pending Review' },
  pending_intro_outro: { cls: 'badge-pending', label: 'Pending Bumpers' },
  pending_bounds: { cls: 'badge-pending', label: 'Pending Review' },
  needs_work: { cls: 'badge-pending', label: 'Needs Work' },
  cutting: { cls: 'badge-processing', spin: true, label: 'Cutting' },
  generating_previews: { cls: 'badge-processing', spin: true, label: 'Generating Previews' },
  normalizing: { cls: 'badge-processing', spin: true, label: 'Normalizing' },
  assembling: { cls: 'badge-processing', spin: true, label: 'Assembling' },
  rendering: { cls: 'badge-processing', spin: true, label: 'Rendering' },
  transcoding: { cls: 'badge-processing', spin: true, label: 'Transcoding' },
  uploading: { cls: 'badge-processing', spin: true, label: 'Uploading' },
  preview: { cls: 'badge-preview', label: 'Preview Ready' },
  publishing: { cls: 'badge-processing', spin: true, label: 'Publishing' },
  done: { cls: 'badge-done', label: 'Finished' },
  rejected: { cls: 'badge-danger', label: 'Rejected' },
  failed: { cls: 'badge-danger', label: 'Failed' },
  broken: { cls: 'badge-danger', label: 'Broken' },
};

function renderStatusBadgeEl(status) {
  const cfg = STATUS_BADGE_MAP[status];
  const badge = document.createElement('span');
  badge.className = `badge ${cfg ? cfg.cls : 'badge-waiting'}`;
  const icon = document.createElement('span');
  icon.className = cfg && cfg.spin ? 'spinner spinner-sm' : 'badge-dot';
  badge.appendChild(icon);
  badge.appendChild(
    document.createTextNode(
      cfg ? (typeof window.t === 'function' ? window.t(cfg.label) : cfg.label) : status,
    ),
  );
  return badge;
}

// Keep static gettext extraction for table-driven status labels above.
const _TRANSLATED_STATUS_LABELS = typeof window.t === 'function'
  ? [
      window.t('Waiting for files'),
      window.t('Detecting'),
      window.t('Pending Review'),
      window.t('Pending Bumpers'),
      window.t('Needs Work'),
      window.t('Cutting'),
      window.t('Generating Previews'),
      window.t('Normalizing'),
      window.t('Assembling'),
      window.t('Rendering'),
      window.t('Transcoding'),
      window.t('Uploading'),
      window.t('Preview Ready'),
      window.t('Publishing'),
      window.t('Finished'),
      window.t('Rejected'),
      window.t('Failed'),
      window.t('Broken'),
    ]
  : [];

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
      cell.replaceChildren(renderStatusBadgeEl(talkStatus));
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
    countEl.textContent = window.nt('%(num)d result', '%(num)d results', visibleCount);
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
  dropLabel.appendChild(document.createTextNode(` (${sizeMB} MB)`));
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
    roomSel.replaceChildren(new Option(window.t('No rooms found'), ''));
    roomSel.disabled = true;
    _loadRoomDays('');
    return;
  }

  try {
    const res = await (window.authFetch || fetch)(`/events/${eventId}/rooms`);
    if (currentSeq !== _loadAttachRoomsSeq) return;
    if (!res.ok) throw new Error(window.t('Unable to load rooms'));
    const rooms = await res.json();
    if (currentSeq !== _loadAttachRoomsSeq) return;

    roomSel.replaceChildren();
    if (!Array.isArray(rooms) || rooms.length === 0) {
      roomSel.replaceChildren(new Option(window.t('No rooms found'), ''));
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
      roomSel.replaceChildren(new Option(window.t('No rooms found'), ''));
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
  initialOpt.textContent = window.t('All Days / Select Day');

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
        if (!res.ok) throw new Error(window.t('Failed to load room days'));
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

    const uiLocale = document.documentElement?.lang || undefined;
    const formatDayOption = (d) => {
      const opt = document.createElement('option');
      opt.value = d.date;
      if (d.session_count != null) {
        const sessText = window.nt('%(num)d session', '%(num)d sessions', d.session_count);
        let dateLabel = d.formatted_date || d.date;
        const isoMatch = typeof d.date === 'string' && d.date.match(/^(\d{4})-(\d{2})-(\d{2})$/);
        if (isoMatch) {
          dateLabel = new Date(
            Number(isoMatch[1]),
            Number(isoMatch[2]) - 1,
            Number(isoMatch[3]),
          ).toLocaleDateString(uiLocale, { year: 'numeric', month: 'short', day: 'numeric' });
        }
        if (d.day_number != null) {
          if (opt.dataset) opt.dataset.dayNumber = String(d.day_number);
          opt.textContent = window.t('Day %(day)d: %(date)s (%(sessions)s)', {
            day: d.day_number,
            date: dateLabel,
            sessions: sessText,
          });
        } else {
          opt.textContent = window.t('%(date)s (%(sessions)s)', {
            date: dateLabel,
            sessions: sessText,
          });
        }
      } else {
        opt.textContent = d.label;
      }
      return opt;
    };

    if (Array.isArray(days) && days.length > 0) {
      if (days.length > 1) {
        dateSel.dataset.hasMultipleDays = 'true';
        const defaultOpt = document.createElement('option');
        defaultOpt.value = '';
        defaultOpt.textContent = window.nt(
          'Select Day (%(num)d day found)',
          'Select Day (%(num)d days found)',
          days.length,
        );
        dateSel.appendChild(defaultOpt);
        let preservedIndex = -1;
        days.forEach((d, idx) => {
          dateSel.appendChild(formatDayOption(d));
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
          defaultOpt.textContent = window.t('Select Day');
          dateSel.appendChild(defaultOpt);
          dateSel.appendChild(formatDayOption(days[0]));
          dateSel.selectedIndex = 0;
          dateSel.value = '';
        } else {
          delete dateSel.dataset.targetRemoved;
          dateSel.appendChild(formatDayOption(days[0]));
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
    const dayNum = selectedDateOpt.dataset && selectedDateOpt.dataset.dayNumber;
    let dayPrefix;
    if (dayNum) {
      dayPrefix = window.t('Day %(day)d', { day: dayNum });
    } else {
      const dayMatch = selectedDateOpt.textContent.match(/^(Day \d+)/);
      dayPrefix = dayMatch ? dayMatch[1] : selectedDate;
    }
    btn.textContent = window.t('Attach to %(day)s Sessions (%(room)s)', {
      day: dayPrefix,
      room,
    });
  } else if (room && (_hasMultipleDays(dateSel) || (dateSel && dateSel.dataset && dateSel.dataset.targetRemoved === 'true'))) {
    btn.textContent = window.t('Select Day to Attach Recording');
  } else if (room) {
    btn.textContent = window.t('Attach to All Sessions in %(room)s', { room });
  } else {
    btn.textContent = window.t('Attach Recording');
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
  const startTimeInput = document.getElementById('attach-room-start-time');
  if (startTimeInput) startTimeInput.value = '';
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
    await Modal.alert({
      title: window.t('Validation Error'),
      message: window.t('Please enter or select a room name.'),
    });
    return;
  }
  const capturedEventId = _getResolvedEventId();

  if (dateSelect) {
    const status = dateSelect.dataset ? dateSelect.dataset.roomDaysStatus : '';
    const loadedRoom = dateSelect.dataset ? dateSelect.dataset.loadedRoom : '';
    if (status === 'loading' || (loadedRoom && loadedRoom !== capturedRoom)) {
      await Modal.alert({
        title: window.t('Validation Error'),
        message: window.t('Loading schedule for this room. Please wait a moment.'),
      });
      return;
    }
    if (status === 'error') {
      await Modal.alert({
        title: window.t('Validation Error'),
        message: window.t('Failed to load schedule for this room. Please re-select the room.'),
      });
      return;
    }

    // Inspect already-loaded room-day metadata before issuing any network requests
    const currentSelectedDate = (dateSelect.value || '').trim();

    // If a previously selected target date was removed from schedule and user hasn't selected a day yet
    if (dateSelect.dataset && dateSelect.dataset.targetRemoved === 'true' && !currentSelectedDate) {
      await Modal.alert({
        title: window.t('Validation Error'),
        message: window.t('The previously selected target date was removed from the schedule. Please select and confirm a new target date.'),
      });
      return;
    }

    if (status === 'loaded' && _hasMultipleDays(dateSelect) && !currentSelectedDate) {
      await Modal.alert({
        title: window.t('Validation Error'),
        message: window.t('Please select a target day for this multi-day room recording.'),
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
        title: window.t('Validation Error'),
        message: window.t('The selected event or room was changed during validation. Please review your selection and submit again.'),
      });
      return;
    }

    if (reconciliation === null || dateSelect.dataset.roomDaysStatus === 'error') {
      await Modal.alert({
        title: window.t('Validation Error'),
        message: window.t('Failed to load schedule for this room. Please re-select the room.'),
      });
      return;
    }

    // If the previously selected target date was removed from schedule, abort and require user confirmation
    if (reconciliation.targetRemoved) {
      await Modal.alert({
        title: window.t('Validation Error'),
        message: window.t('The previously selected target date was removed from the schedule. Please select and confirm a new target date.'),
      });
      return;
    }

    // Verify target date selection was not changed while schedule refresh was pending
    if (reconciliation.selectionChanged) {
      await Modal.alert({
        title: window.t('Validation Error'),
        message: window.t('The target date was changed during validation. Please review your selection and submit again.'),
      });
      return;
    }
  }

  const targetDate = dateSelect ? dateSelect.value : '';

  if (_hasMultipleDays(dateSelect) && !targetDate) {
    await Modal.alert({
      title: window.t('Validation Error'),
      message: window.t('Please select a target day for this multi-day room recording.'),
    });
    return;
  }

  const btnFile = document.getElementById('btn-source-file');
  const isFileMode = btnFile && btnFile.classList.contains('attach-source-active');
  const hasFile = fileInput && fileInput.files && fileInput.files[0];
  const hasUrl = urlInput.trim().length > 0;

  if (isFileMode && !hasFile) {
    await Modal.alert({
      title: window.t('Validation Error'),
      message: window.t('Please choose or drop a video file to upload.'),
    });
    return;
  }
  if (!isFileMode && !hasUrl) {
    await Modal.alert({
      title: window.t('Validation Error'),
      message: window.t('Please provide a valid video recording URL.'),
    });
    return;
  }

  const startTimeInput = document.getElementById('attach-room-start-time');
  const startTimeVal = startTimeInput && startTimeInput.value ? startTimeInput.value.trim() : '';
  if (startTimeVal && !targetDate) {
    await Modal.alert({
      title: window.t('Validation Error'),
      message: window.t('Select a recording date before setting a start time.'),
    });
    return;
  }

  setBtnBusy(btn, true, window.t('Attaching Recording...'));

  try {
    const fd = new FormData();
    fd.append('room', capturedRoom);
    fd.append('stage_only', 'true');
    if (targetDate) {
      fd.append('target_date', targetDate);
    }
    if (startTimeVal) {
      const normalizedTime = startTimeVal.split(':').length === 2 ? `${startTimeVal}:00` : startTimeVal;
      fd.append('recording_start', `${targetDate}T${normalizedTime}`);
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
      throw new Error(err.detail || window.t('Server returned %(status)s', { status: res.status }));
    }

    const data = await res.json();
    if (data.recording_id) {
      window.location.href = `/studio/recordings/${data.recording_id}`;
    } else {
      await Modal.alert({
        title: window.t('Attachment Successful'),
        message: window.nt(
          'Successfully attached video to %(num)d session in "%(room)s"!',
          'Successfully attached video to %(num)d sessions in "%(room)s"!',
          data.attached_count,
          { room: data.room },
        ),
      });
      location.reload();
    }
  } catch (err) {
    await Modal.alert({
      title: window.t('Attachment Failed'),
      message: window.t('Attachment failed: %(error)s', { error: err.message }),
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
    if (title) title.textContent = window.t('Register New Talk');
    if (btn) {
      btn.textContent = window.t('Create Talk');
      btn.dataset.origText = window.t('Create Talk');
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
  if (title) title.textContent = window.t('Edit Talk');
  if (btn) {
    btn.textContent = window.t('Save Changes');
    btn.dataset.origText = window.t('Save Changes');
  }
  if (eventSel) eventSel.parentElement.style.display = 'none';

  const t = document.getElementById('quick-talk-title');
  if (t) t.value = row.dataset.title || '';
  const r = document.getElementById('quick-talk-room');
  loadQuickRooms(m.dataset.eventId, row.dataset.room || '');
  const sem = document.getElementById('quick-talk-speaker-email');
  if (sem) sem.value = row.dataset.speakerEmails || row.dataset.speakerEmail || '';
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
      select.replaceChildren(new Option(window.t('No room'), ''));
      select.disabled = true;
    }
    if (addButton) addButton.disabled = true;
    return;
  }
  if (addButton) addButton.disabled = false;
  select.replaceChildren(new Option(window.t('Loading rooms...'), ''));
  select.disabled = true;
  try {
    const response = await (window.authFetch || fetch)(`/events/${eventId}/rooms`);
    if (!response.ok) throw new Error(window.t('Unable to load rooms'));
    const rooms = await response.json();
    if (modal?.dataset.roomsRequestId !== requestId) return;
    select.replaceChildren(new Option(window.t('No room'), ''));
    rooms.forEach(room => select.add(new Option(room.name, room.name)));
    if (selectedRoom && ![...select.options].some(option => option.value === selectedRoom)) {
      select.add(new Option(selectedRoom, selectedRoom));
    }
    select.value = selectedRoom || '';
    select.disabled = false;
  } catch (error) {
    if (modal?.dataset.roomsRequestId !== requestId) return;
    select.replaceChildren(new Option(window.t('No room'), ''));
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
    return Modal.alert({
      title: window.t('Add Room'),
      message: window.t('Select an event before adding a room.'),
      variant: 'danger',
    });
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
      return Modal.alert({
        title: window.t('Add Room'),
        message: detail || window.t('Unable to add room.'),
        variant: 'danger',
      });
    }
    const room = await response.json();
    await loadQuickRooms(eventId, room.name);
    document.getElementById('quick-create-room-form').reset();
    Modal.close(document.getElementById('modal-quick-create-room'));
  } catch (_) {
    Modal.alert({
      title: window.t('Add Room'),
      message: window.t('Unable to add room.'),
      variant: 'danger',
    });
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
    btn.textContent = btn.dataset.origText || window.t('Submit');
  }
}

window.submitScheduleImport = async function() {
  const fileInput = document.getElementById('import-file-input');
  const jsonText = (document.getElementById('import-json-textarea') || {}).value || '';
  const btn = document.getElementById('btn-submit-import');

  setBtnBusy(btn, true, window.t('Importing...'));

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
        throw new Error(window.t('Invalid JSON format'));
      }
      res = await (window.authFetch || fetch)('/talks/schedule/import', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(parsed),
      });
    } else {
      throw new Error(window.t('Please select a JSON file or paste JSON content'));
    }

    if (!res.ok) {
      const err = await res.json().catch(() => ({}));
      throw new Error(err.detail || window.t('Server returned %(status)s', { status: res.status }));
    }

    const data = await res.json();
    await Modal.alert({
      title: window.t('Import Successful'),
      message: window.nt(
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
      title: window.t('Import Failed'),
      message: window.t('Import failed: %(error)s', { error: err.message }),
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
    await Modal.alert({
      title: window.t('Validation Error'),
      message: window.t('Please enter a talk title.'),
    });
    return;
  }

  if (editId) {
    const origStart = m ? m.dataset.origStart : '';
    const origEnd = m ? m.dataset.origEnd : '';
    if ((origStart && !startVal) || (origEnd && !endVal)) {
      await Modal.alert({
        title: window.t('Validation Error'),
        message: window.t('Cannot clear scheduled talk times.'),
      });
      return;
    }
  }

  if (startVal && endVal && new Date(endVal) <= new Date(startVal)) {
    await Modal.alert({
      title: window.t('Validation Error'),
      message: window.t('End time must be after start time.'),
    });
    return;
  }

  setBtnBusy(btn, true, editId ? window.t('Saving...') : window.t('Creating...'));

  try {
    const payload = editId ? { title, room } : { event_name: eventName, title, room };
    const parsedEmails = [...new Set(speakerEmail.split(',').map(e => e.trim().toLowerCase()).filter(Boolean))];
    if (parsedEmails.length > 0) {
      payload.speaker_emails = parsedEmails;
    } else if (editId) {
      payload.speaker_emails = [];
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
      let msg = errData.detail || window.t('Server returned %(status)s', { status: res.status });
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
      title: window.t('Operation Failed'),
      message: editId
        ? window.t('Failed to edit talk: %(error)s', { error: err.message })
        : window.t('Failed to create talk: %(error)s', { error: err.message }),
      variant: 'danger',
    });
    setBtnBusy(btn, false);
  }
};

// ── Single & Bulk Delete Operations ─────────────────────────────
window.deleteSingleTalkFromButton = function(btn) {
  if (!btn) return;
  const id = btn.getAttribute('data-talk-id');
  const title = btn.getAttribute('data-talk-title') || window.t('Talk #%(id)s', { id });
  window.deleteSingleTalk(id, title);
};

window.deleteSingleTalk = async function(id, title) {
  const confirmed = await Modal.confirm({
    title: window.t('Delete Talk'),
    message: window.t(
      'Are you sure you want to delete talk #%(id)s: "%(title)s"?\nThis will permanently delete all associated recording and media files.',
      { id, title },
    ),
    confirmText: window.t('Delete'),
    cancelText: window.t('Cancel'),
    variant: 'danger',
  });
  if (!confirmed) {
    return;
  }

  try {
    const res = await (window.authFetch || fetch)(`/talks/${id}`, { method: 'DELETE' });
    if (!res.ok) {
      const err = await res.json().catch(() => ({}));
      throw new Error(err.detail || window.t('Server returned %(status)s', { status: res.status }));
    }
    location.reload();
  } catch (err) {
    await Modal.alert({
      title: window.t('Delete Failed'),
      message: window.t('Delete failed: %(error)s', { error: err.message }),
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
  if (countText) countText.textContent = window.nt('%(num)d talk selected', '%(num)d talks selected', count);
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
    title: window.t('Delete Talks'),
    message: window.nt(
      'Are you sure you want to delete %(num)d selected talk?\nThis will permanently delete all associated video and audio artifacts.',
      'Are you sure you want to delete %(num)d selected talks?\nThis will permanently delete all associated video and audio artifacts.',
      selected.length,
    ),
    confirmText: window.t('Delete All'),
    cancelText: window.t('Cancel'),
    variant: 'danger',
  });
  if (!confirmed) {
    return;
  }

  const btn = document.getElementById('btn-bulk-delete');
  setBtnBusy(btn, true, window.t('Deleting...'));

  try {
    const res = await (window.authFetch || fetch)(`/talks/bulk-delete`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ talk_ids: selected }),
    });

    if (!res.ok) {
      const err = await res.json().catch(() => ({}));
      throw new Error(err.detail || window.t('Server returned %(status)s', { status: res.status }));
    }

    const data = await res.json();
    await Modal.alert({
      title: window.t('Delete Successful'),
      message: window.nt(
        'Successfully deleted %(num)d talk.',
        'Successfully deleted %(num)d talks.',
        data.deleted_count,
      ),
    });
    window.location.reload();
  } catch (err) {
    await Modal.alert({
      title: window.t('Bulk Delete Failed'),
      message: window.t('Bulk delete failed: %(error)s', { error: err.message }),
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
        roomSel.replaceChildren(new Option(window.t('Loading rooms...'), ''));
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
            const svgNS = 'http://www.w3.org/2000/svg';
            const iconWrap = document.createElement('div');
            iconWrap.className = 'role-request-icon-wrap';
            iconWrap.setAttribute('aria-hidden', 'true');
            const svg = document.createElementNS(svgNS, 'svg');
            svg.setAttribute('class', 'role-request-hero-icon');
            svg.setAttribute('width', '24');
            svg.setAttribute('height', '24');
            svg.setAttribute('viewBox', '0 0 24 24');
            svg.setAttribute('fill', 'none');
            svg.setAttribute('stroke', 'currentColor');
            svg.setAttribute('stroke-width', '2');
            svg.setAttribute('stroke-linecap', 'round');
            svg.setAttribute('stroke-linejoin', 'round');
            const circle = document.createElementNS(svgNS, 'circle');
            circle.setAttribute('cx', '12');
            circle.setAttribute('cy', '12');
            circle.setAttribute('r', '10');
            const polyline = document.createElementNS(svgNS, 'polyline');
            polyline.setAttribute('points', '12 6 12 12 16 14');
            svg.append(circle, polyline);
            iconWrap.appendChild(svg);

            const body = document.createElement('div');
            body.className = 'role-request-body';
            const titleRow = document.createElement('div');
            titleRow.className = 'role-request-title-row';
            const heading = document.createElement('h3');
            heading.className = 'role-request-title';
            heading.textContent = window.t('Organizer Request Pending Review');
            const badge = document.createElement('span');
            badge.className = 'role-request-badge';
            badge.textContent = window.t('Pending');
            titleRow.append(heading, badge);
            const desc = document.createElement('p');
            desc.className = 'role-request-description';
            desc.textContent = window.t('Your request for organizer access has been submitted and is pending administrator review.');
            body.append(titleRow, desc);
            banner.replaceChildren(iconWrap, body);
          }
        } else {
          let msg = window.t('Failed to submit request. Please try again.');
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
})();
