/**
 * Recording Studio — Centralised Video Review & Bulk Handoff
 */
document.addEventListener('DOMContentLoaded', function () {
  'use strict';

  var form = document.getElementById('form-bulk-approve');
  var btnApprove = document.getElementById('btn-bulk-approve');
  var btnReject = document.getElementById('btn-reject-recording');
  var statusBanner = document.getElementById('rec-status-banner');

  if (!form || !btnApprove) {
    return;
  }

  var recordingId = form.dataset.recordingId;
  var recordingStatus = form.dataset.recordingStatus || '';
  var videoPlayer = document.getElementById('rec-video-player');
  var btnRefresh = document.getElementById('btn-refresh-recording');
  var isUploadingBumper = false;

  if (btnRefresh) {
    btnRefresh.addEventListener('click', function () {
      window.location.reload();
    });
  }

  if (recordingStatus === 'pending_analysis') {
    var pollTimer = window.setInterval(async function () {
      try {
        var fetchFn = window.authFetch || fetch;
        var res = await fetchFn('/studio/recordings/' + recordingId + '/status');
        if (!res.ok) return;
        var st = await res.json().catch(function () { return {}; });
        if (st.status && st.status !== 'pending_analysis') {
          window.clearInterval(pollTimer);
          window.location.reload();
        }
      } catch (_) {}
    }, 3000);
  }

  function seekVideoToPointer(seconds) {
    if (!videoPlayer || isNaN(seconds)) return;
    try {
      videoPlayer.currentTime = seconds;
    } catch (e) {
      // If metadata not ready yet, wait for loadedmetadata
      videoPlayer.addEventListener('loadedmetadata', function () {
        videoPlayer.currentTime = seconds;
      }, { once: true });
    }
  }

  // Seek video player to initial talk start pointer if available
  if (videoPlayer) {
    var initialCard = document.querySelector('.rec-talk-card.is-recommended') || document.querySelector('.rec-talk-card');
    if (initialCard && initialCard.dataset.pointerSeconds) {
      var initialPtr = parseFloat(initialCard.dataset.pointerSeconds);
      if (initialPtr > 0) {
        seekVideoToPointer(initialPtr);
      }
    }
  }

  // Handle clicking talk cards and seek buttons to jump video pointer
  document.querySelectorAll('.rec-talk-card').forEach(function (card) {
    card.addEventListener('click', function (e) {
      if (e.target && e.target.type === 'checkbox') {
        return; // Checkbox click handled natively
      }
      var ptr = parseFloat(card.dataset.pointerSeconds || '0');
      seekVideoToPointer(ptr);
    });
  });

  document.querySelectorAll('.btn-seek-pointer').forEach(function (btn) {
    btn.addEventListener('click', function (e) {
      e.preventDefault();
      e.stopPropagation();
      var ptr = parseFloat(btn.dataset.seek || '0');
      seekVideoToPointer(ptr);
    });
  });

  if (typeof window.initBumperControls === 'function') {
    window.initBumperControls('/studio/recordings/' + recordingId + '/bumpers/upload', {
      onUploadStateChange: function (uploading) {
        isUploadingBumper = uploading;
        btnApprove.disabled = uploading || recordingStatus !== 'ready';
      },
    });
  }

  // Handoff Card & Action Button Text Synchronization
  var chkHandoff = document.getElementById('chk-handoff');
  var handoffCard = document.getElementById('rec-handoff-card');

  function updateHandoffState() {
    var isHandoff = chkHandoff ? chkHandoff.checked : true;
    if (handoffCard) {
      handoffCard.classList.toggle('is-active', isHandoff);
    }
    if (btnApprove) {
      btnApprove.textContent = isHandoff
        ? window.t('Approve & Handoff Selected Talks')
        : window.t('Approve & Attach Selected Talks');
    }
  }

  if (chkHandoff) {
    chkHandoff.addEventListener('change', updateHandoffState);
  }
  updateHandoffState();

  function setStatus(message, isError) {
    if (!statusBanner) return;
    statusBanner.textContent = message;
    statusBanner.className = 'rec-status-banner ' + (isError ? 'is-error' : 'is-success');
    statusBanner.scrollIntoView({ behavior: 'smooth', block: 'nearest' });
  }

  function clearStatus() {
    if (!statusBanner) return;
    statusBanner.textContent = '';
    statusBanner.className = 'rec-status-banner';
  }

  form.addEventListener('submit', async function (e) {
    e.preventDefault();
    clearStatus();

    var checkedBoxes = form.querySelectorAll('input[name="talk_ids"]:checked');
    var talkIds = [];
    checkedBoxes.forEach(function (cb) {
      talkIds.push(parseInt(cb.value, 10));
    });

    if (talkIds.length === 0) {
      setStatus(window.t('Please select at least one talk to approve.'), true);
      return;
    }

    var includeIntro = !!document.getElementById('check-include-intro')?.checked;
    var includeOutro = !!document.getElementById('check-include-outro')?.checked;
    var introSource = document.querySelector('input[name="intro_source"]:checked')?.value || 'generated';
    var outroSource = document.querySelector('input[name="outro_source"]:checked')?.value || 'generated';
    var customIntroPath = document.getElementById('custom-intro-path')?.value || null;
    var customOutroPath = document.getElementById('custom-outro-path')?.value || null;
    var handoff = !!document.getElementById('chk-handoff')?.checked;

    if (isUploadingBumper) {
      setStatus(window.t('Please wait for custom bumper uploads to finish.'), true);
      return;
    }
    if (includeIntro && introSource === 'custom' && !customIntroPath) {
      setStatus(window.t('Please upload a custom intro before approving.'), true);
      return;
    }
    if (includeOutro && outroSource === 'custom' && !customOutroPath) {
      setStatus(window.t('Please upload a custom outro before approving.'), true);
      return;
    }

    var payload = {
      talk_ids: talkIds,
      include_intro: includeIntro,
      include_outro: includeOutro,
      intro_source: introSource,
      outro_source: outroSource,
      custom_intro_path: (includeIntro && introSource === 'custom') ? customIntroPath : null,
      custom_outro_path: (includeOutro && outroSource === 'custom') ? customOutroPath : null,
      handoff: handoff
    };

    btnApprove.disabled = true;
    btnApprove.textContent = window.t('Processing...');

    try {
      var fetchFn = window.authFetch || fetch;
      var response = await fetchFn('/studio/recordings/' + recordingId + '/bulk-approve', {
        method: 'POST',
        headers: {
          'Content-Type': 'application/json'
        },
        body: JSON.stringify(payload)
      });

      var data = await response.json().catch(function () { return {}; });

      if (!response.ok) {
        var detailMsg = typeof data.detail === 'string'
          ? data.detail
          : (Array.isArray(data.detail) && data.detail[0]?.msg
            ? data.detail[0].msg.replace(/^Value error,\s*/i, '')
            : '');
        throw new Error(
          detailMsg || window.t('Server returned HTTP %(status)s', { status: response.status })
        );
      }

      var msg = window.nt(
        'Successfully approved and attached video to %(num)d talk!',
        'Successfully approved and attached video to %(num)d talks!',
        data.approved_count
      );
      if (handoff) {
        msg += ' ' + window.t('Speaker handoff review emails dispatched.');
      }

      setStatus(msg, false);
      btnApprove.textContent = window.t('Approved!');

      setTimeout(function () {
        window.location.href = '/studio';
      }, 1800);
    } catch (err) {
      setStatus(window.t('Failed to approve talks: %(error)s', { error: err.message }), true);
      btnApprove.disabled = false;
      updateHandoffState();
    }
  });

  if (btnReject) {
    btnReject.addEventListener('click', async function () {
      var confirmed = await Modal.confirm({
        title: window.t('Reject Recording'),
        message: window.t('Are you sure you want to reject this recording?'),
        confirmText: window.t('Reject'),
        variant: 'danger'
      });
      if (!confirmed) {
        return;
      }
      clearStatus();
      btnReject.disabled = true;
      btnReject.textContent = window.t('Rejecting...');

      try {
        var fetchFn = window.authFetch || fetch;
        var response = await fetchFn('/studio/recordings/' + recordingId + '/reject', {
          method: 'POST',
          headers: {
            'Content-Type': 'application/json'
          }
        });

        if (!response.ok) {
          var data = await response.json().catch(function () { return {}; });
          var detailMsg = typeof data.detail === 'string'
            ? data.detail
            : (Array.isArray(data.detail) && data.detail[0]?.msg
              ? data.detail[0].msg.replace(/^Value error,\s*/i, '')
              : '');
          throw new Error(
            detailMsg || window.t('Server returned HTTP %(status)s', { status: response.status })
          );
        }

        setStatus(window.t('Recording marked as rejected.'), false);
        setTimeout(function () {
          window.location.href = '/studio';
        }, 1200);
      } catch (err) {
        setStatus(window.t('Failed to reject recording: %(error)s', { error: err.message }), true);
        btnReject.disabled = false;
        btnReject.textContent = window.t('Reject Recording');
      }
    });
  }
});
