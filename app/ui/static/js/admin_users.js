// ── Admin User Management (admin_users.html.jinja) ────────────────

function _interpolateFallback(str, vars) {
  if (!vars) return str;
  return str.replace(/%\(([a-zA-Z0-9_]+)\)[sd]/g, (match, key) =>
    key in vars ? String(vars[key]) : match
  );
}

const t = (str, vars) =>
  typeof window.t === 'function' ? window.t(str, vars) : _interpolateFallback(str, vars);

function getRoleLabel(role) {
  const labels = {
    admin: t('Admin'),
    organizer: t('Organizer'),
    speaker: t('Speaker'),
    user: t('User'),
  };
  return labels[role] || (role ? role.charAt(0).toUpperCase() + role.slice(1) : '');
}

document.addEventListener('DOMContentLoaded', () => {
  const banner = document.getElementById('admin-feedback-banner');
  const bannerText = document.getElementById('admin-feedback-text');
  const bannerClose = document.getElementById('admin-feedback-close');
  let bannerTimer = null;

  function showBanner(message, type) {
    if (!banner || !bannerText) return;
    if (bannerTimer) clearTimeout(bannerTimer);

    bannerText.textContent = message;
    banner.classList.remove('hidden', 'banner-success', 'banner-error');
    banner.classList.add(type === 'error' ? 'banner-error' : 'banner-success');

    bannerTimer = setTimeout(() => {
      banner.classList.add('hidden');
    }, 4500);
  }

  if (bannerClose && banner) {
    bannerClose.addEventListener('click', () => {
      banner.classList.add('hidden');
    });
  }

  // ── Role Promotion / Demotion ──────────────────────────────────
  document.querySelectorAll('.user-role-select').forEach(select => {
    select.addEventListener('change', async () => {
      const userId = select.getAttribute('data-user-id');
      const prevRole = select.getAttribute('data-current-role');
      const newRole = select.value;

      select.disabled = true;

      try {
        const resp = await fetch(`/admin/users/${userId}/promote`, {
          method: 'POST',
          headers: {
            'Content-Type': 'application/json',
            'Accept': 'application/json',
          },
          body: JSON.stringify({ role: newRole }),
        });

        if (!resp.ok) {
          const errData = await resp.json().catch(() => ({}));
          const errMsg = errData.detail || t('Failed to update role (%(status)s)', { status: resp.status });
          showBanner(errMsg, 'error');
          select.value = prevRole;
          return;
        }

        const updated = await resp.json();
        select.setAttribute('data-current-role', updated.role);

        const badge = document.getElementById(`badge-role-${userId}`);
        if (badge) {
          badge.className = `badge badge-role badge-role-${updated.role}`;
          badge.textContent = getRoleLabel(updated.role);
        }

        // Remove pending badge, note, container, and approve button if promoted away from user
        if (updated.role !== 'user') {
          const pendingBadge = document.getElementById(`pending-badge-${userId}`);
          if (pendingBadge) pendingBadge.remove();
          const pendingNote = document.getElementById(`pending-note-${userId}`);
          if (pendingNote) pendingNote.remove();
          const pendingContainer = document.getElementById(`pending-container-${userId}`);
          if (pendingContainer) pendingContainer.remove();
          const approveBtn = document.getElementById(`approve-organizer-btn-${userId}`);
          if (approveBtn) approveBtn.remove();
        }

        showBanner(t('User #%(id)s role updated to %(role)s', { id: userId, role: getRoleLabel(updated.role) }), 'success');
      } catch (err) {
        showBanner(t('Network error: %(message)s', { message: err.message }), 'error');
        select.value = prevRole;
      } finally {
        select.disabled = false;
      }
    });
  });

  // ── Account Activation / Deactivation ─────────────────────────
  document.querySelectorAll('.btn-toggle-active').forEach(btn => {
    btn.addEventListener('click', async () => {
      const userId = btn.getAttribute('data-user-id');
      const action = btn.getAttribute('data-action');

      if (action === 'deactivate') {
        const confirmed = await Modal.confirm({
          title: t('Deactivate Account'),
          message: t('Are you sure you want to deactivate this account? The user will be immediately logged out and prevented from signing in.'),
          confirmText: t('Deactivate'),
          variant: 'danger',
        });
        if (!confirmed) return;
      }

      btn.disabled = true;

      try {
        const resp = await fetch(`/admin/users/${userId}/${action}`, {
          method: 'POST',
          headers: {
            'Content-Type': 'application/json',
            'Accept': 'application/json',
          },
        });

        if (!resp.ok) {
          const errData = await resp.json().catch(() => ({}));
          const errMsg = errData.detail || t('Action failed (%(status)s)', { status: resp.status });
          showBanner(errMsg, 'error');
          return;
        }

        const updated = await resp.json();
        const row = document.getElementById(`user-row-${userId}`);
        const statusBadge = document.getElementById(`badge-status-${userId}`);

        if (updated.is_active) {
          btn.textContent = t('Deactivate');
          btn.className = 'btn btn-ghost btn-xs btn-toggle-active btn-deactivate';
          btn.setAttribute('data-action', 'deactivate');

          if (statusBadge) {
            statusBadge.className = 'badge badge-status badge-status-active';
            statusBadge.replaceChildren();
            const dot = document.createElement('span');
            dot.className = 'badge-dot dot-active';
            statusBadge.appendChild(dot);
            statusBadge.appendChild(document.createTextNode(t('Active')));
          }

          if (row) row.classList.remove('row-inactive');
          showBanner(t('User #%(id)s account activated', { id: userId }), 'success');
        } else {
          btn.textContent = t('Activate');
          btn.className = 'btn btn-ghost btn-xs btn-toggle-active btn-activate';
          btn.setAttribute('data-action', 'activate');

          if (statusBadge) {
            statusBadge.className = 'badge badge-status badge-status-inactive';
            statusBadge.replaceChildren();
            const dot = document.createElement('span');
            dot.className = 'badge-dot dot-inactive';
            statusBadge.appendChild(dot);
            statusBadge.appendChild(document.createTextNode(t('Inactive')));
          }

          if (row) row.classList.add('row-inactive');
          showBanner(t('User #%(id)s account deactivated', { id: userId }), 'success');
        }
      } catch (err) {
        showBanner(t('Network error: %(message)s', { message: err.message }), 'error');
      } finally {
        btn.disabled = false;
      }
    });
  });

  // ── Approve Organizer Request Confirmation Modal ───────────────
  const approveModal = document.getElementById('approve-organizer-modal');
  const approveModalUserEmail = document.getElementById('approve-modal-user-email');
  const btnConfirmApprove = document.getElementById('btn-confirm-approve-modal');
  let pendingApproveUserId = null;
  let pendingApproveBtn = null;

  function closeApproveModal() {
    if (approveModal) {
      Modal.close(approveModal);
    }
    pendingApproveUserId = null;
    pendingApproveBtn = null;
    if (btnConfirmApprove) {
      btnConfirmApprove.disabled = false;
      btnConfirmApprove.textContent = t('Approve');
    }
  }

  if (approveModal) {
    approveModal.addEventListener('cancel', () => {
      pendingApproveUserId = null;
      pendingApproveBtn = null;
    });
  }

  async function executeApprove(userId, btn) {
    btn.disabled = true;
    btn.textContent = t('Approving…');

    try {
      const resp = await fetch(`/admin/users/${userId}/promote`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json', 'Accept': 'application/json' },
        body: JSON.stringify({ role: 'organizer' }),
      });

      if (!resp.ok) {
        const errData = await resp.json().catch(() => ({}));
        showBanner(errData.detail || t('Failed to approve (%(status)s)', { status: resp.status }), 'error');
        btn.disabled = false;
        btn.textContent = t('Approve');
        return;
      }

      const updated = await resp.json();

      // Update role badge
      const roleBadge = document.getElementById(`badge-role-${userId}`);
      if (roleBadge) {
        roleBadge.className = `badge badge-role badge-role-${updated.role}`;
        roleBadge.textContent = getRoleLabel(updated.role);
      }

      // Update role select
      const roleSelect = document.getElementById(`role-select-${userId}`);
      if (roleSelect) {
        roleSelect.value = 'organizer';
        roleSelect.setAttribute('data-current-role', 'organizer');
      }

      // Remove pending badge, note, container, and approve button
      const pendingBadge = document.getElementById(`pending-badge-${userId}`);
      if (pendingBadge) pendingBadge.remove();
      const pendingNote = document.getElementById(`pending-note-${userId}`);
      if (pendingNote) pendingNote.remove();
      const pendingContainer = document.getElementById(`pending-container-${userId}`);
      if (pendingContainer) pendingContainer.remove();
      btn.remove();

      showBanner(t('User #%(id)s promoted to organizer', { id: userId }), 'success');

      const urlParams = new URLSearchParams(window.location.search);
      if (urlParams.get('pending') === 'true' || urlParams.get('pending') === '1') {
        setTimeout(() => {
          const remainingPending = document.querySelectorAll(
            '.badge-pending-request, .btn-approve-organizer',
          );
          const currentPage = parseInt(urlParams.get('page') || '1', 10);
          if (remainingPending.length === 0 && currentPage > 1) {
            urlParams.set('page', String(currentPage - 1));
            window.location.href = `${window.location.pathname}?${urlParams.toString()}`;
          } else {
            window.location.reload();
          }
        }, 600);
      }
    } catch (err) {
      showBanner(t('Network error: %(message)s', { message: err.message }), 'error');
      btn.disabled = false;
      btn.textContent = t('Approve');
    }
  }

  document.querySelectorAll('.btn-approve-organizer').forEach(btn => {
    btn.addEventListener('click', () => {
      const userId = btn.getAttribute('data-user-id');
      const userEmail = btn.getAttribute('data-user-email') || t('User #%(id)s', { id: userId });
      pendingApproveUserId = userId;
      pendingApproveBtn = btn;

      if (approveModalUserEmail) {
        approveModalUserEmail.textContent = userEmail;
      }

      if (approveModal) {
        Modal.open(approveModal);
      }
    });
  });

  if (btnConfirmApprove) {
    btnConfirmApprove.addEventListener('click', async () => {
      if (!pendingApproveUserId || !pendingApproveBtn) return;
      const userId = pendingApproveUserId;
      const btn = pendingApproveBtn;
      btnConfirmApprove.disabled = true;
      btnConfirmApprove.textContent = t('Approving…');
      await executeApprove(userId, btn);
      closeApproveModal();
    });
  }
});
