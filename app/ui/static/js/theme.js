/**
 * VEditor Theme & Customization Configuration
 * Supports Light Mode (Default) and Dark Mode with persistence.
 */

window.VEditorConfig = window.VEditorConfig || {
  appName: 'VEditor',
  logoText: 'VEditor',
  seekSmall: 5, // 5 seconds
  seekMedium: 30, // 30 seconds
  seekBig: 60, // 1 minute (for long talks)
  seekMega: 300, // 5 minutes (for multi-hour recordings)
  frameRate: 25,
  pollingIntervalMs: 5000,
};

// ── Theme Manager ───────────────────────────────────────────────
(function() {
  function getPreferredTheme() {
    const saved = localStorage.getItem('veditor_theme');
    if (saved === 'dark' || saved === 'light') return saved;
    // Default is light mode
    return 'light';
  }

  function applyTheme(theme) {
    document.documentElement.setAttribute('data-theme', theme);
    localStorage.setItem('veditor_theme', theme);
    const btn = document.getElementById('theme-toggle-btn');
    if (btn) {
      btn.title = theme === 'dark'
        ? (btn.dataset.titleLight || 'Switch to Light Mode')
        : (btn.dataset.titleDark || 'Switch to Dark Mode');
      const sunIcon = document.getElementById('theme-icon-sun');
      const moonIcon = document.getElementById('theme-icon-moon');
      if (sunIcon && moonIcon) {
        sunIcon.style.display = theme === 'dark' ? 'block' : 'none';
        moonIcon.style.display = theme === 'dark' ? 'none' : 'block';
      }
    }
    const label = document.getElementById('theme-toggle-label');
    if (label) {
      label.textContent = theme === 'dark'
        ? (btn?.dataset.labelLight || 'Light Mode')
        : (btn?.dataset.labelDark || 'Dark Mode');
    }
  }

  window.toggleTheme = function() {
    const current = document.documentElement.getAttribute('data-theme') || 'light';
    const next = current === 'dark' ? 'light' : 'dark';
    applyTheme(next);
  };

  // Immediate init before DOM paints to prevent flash
  const initial = getPreferredTheme();
  document.documentElement.setAttribute('data-theme', initial);

  document.addEventListener('DOMContentLoaded', () => {
    applyTheme(initial);
    const role = window.getUserRole();
    document.documentElement.setAttribute('data-user-role', role);
    const sel = document.getElementById('user-role-select');
    if (sel) sel.value = role;

    const themeBtn = document.getElementById('theme-toggle-btn');
    if (themeBtn) {
      themeBtn.addEventListener('click', window.toggleTheme);
    }

    const localeSelect = document.getElementById('locale-select');
    if (localeSelect) {
      localeSelect.addEventListener('change', async () => {
        const nextLocale = localeSelect.value;
        const localeUrl = localeSelect.dataset.localeUrl || '/i18n/locale';
        localeSelect.disabled = true;
        try {
          const resp = await fetch(localeUrl, {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            credentials: 'same-origin',
            body: JSON.stringify({ locale: nextLocale }),
          });
          if (resp.ok) {
            window.location.reload();
            return;
          }
        } catch (_) {
          // Restore active document language below if request fails
        }
        localeSelect.value = document.documentElement.lang || 'en';
        localeSelect.disabled = false;
      });
    }

    // ── User Dropdown Menu (native <details> dismiss & a11y sync) ────
    const userMenu = document.getElementById('user-menu-wrapper');
    const userMenuBtn = document.getElementById('user-menu-btn');
    if (userMenu) {
      const closeUserMenu = () => {
        if (userMenu.open) {
          userMenu.removeAttribute('open');
        }
      };

      if (userMenuBtn) {
        userMenu.addEventListener('toggle', () => {
          userMenuBtn.setAttribute('aria-expanded', String(userMenu.open));
        });
      }

      document.addEventListener('click', (event) => {
        if (userMenu.open && event.target instanceof Node && !userMenu.contains(event.target)) {
          closeUserMenu();
        }
      });

      document.addEventListener('keydown', (event) => {
        if (event.key === 'Escape' && userMenu.open) {
          closeUserMenu();
          event.stopPropagation();
        }
      });
    }
  });
})();

// ── Sidebar Manager ─────────────────────────────────────────────
(function() {
  function isStudioPath(path = window.location.pathname) {
    return path === '/studio' || path.startsWith('/studio/');
  }

  function getInitialSidebarCollapsed() {
    const saved = localStorage.getItem('veditor_sidebar_state');
    if (saved === 'collapsed') return true;
    if (saved === 'expanded') return false;
    // Default to collapsed in Studio mode or on mobile screens
    return isStudioPath() || window.innerWidth < 850;
  }

  function setSidebarCollapsed(collapsed, persist = true) {
    const state = collapsed ? 'collapsed' : 'expanded';
    document.documentElement.setAttribute('data-sidebar', state);
    if (persist) {
      localStorage.setItem('veditor_sidebar_state', state);
    }

    const isExpanded = String(!collapsed);
    const toggleBtn = document.getElementById('sidebar-toggle-btn');
    if (toggleBtn) {
      toggleBtn.setAttribute('aria-expanded', isExpanded);
    }
    const collapseBtn = document.getElementById('sidebar-collapse-btn');
    if (collapseBtn) {
      collapseBtn.setAttribute('aria-expanded', isExpanded);
    }

    window.dispatchEvent(new Event('resize'));
    window.dispatchEvent(new CustomEvent('veditor:sidebar-toggle', { detail: { collapsed } }));
  }

  window.toggleSidebar = function() {
    const isCollapsed = document.documentElement.getAttribute('data-sidebar') === 'collapsed';
    setSidebarCollapsed(!isCollapsed, true);
  };

  window.setSidebarCollapsed = setSidebarCollapsed;

  // Immediate init before DOM paints to prevent flash
  const initialCollapse = getInitialSidebarCollapsed();
  document.documentElement.setAttribute('data-sidebar', initialCollapse ? 'collapsed' : 'expanded');

  document.addEventListener('DOMContentLoaded', () => {
    const shouldCollapse = getInitialSidebarCollapsed();
    setSidebarCollapsed(shouldCollapse, false);

    const toggleBtn = document.getElementById('sidebar-toggle-btn');
    if (toggleBtn) {
      toggleBtn.addEventListener('click', window.toggleSidebar);
    }

    const collapseBtn = document.getElementById('sidebar-collapse-btn');
    if (collapseBtn) {
      collapseBtn.addEventListener('click', () => setSidebarCollapsed(true));
    }
  });
})();

// ── Auth & Role Manager ─────────────────────────────────────────
window.getApiKey = function() {
  return localStorage.getItem('veditor_api_key') || '';
};

window.setApiKey = function(key) {
  localStorage.setItem('veditor_api_key', key);
};

window.getUserRole = function() {
  return localStorage.getItem('veditor_role') || 'admin';
};

window.setUserRole = function(role) {
  localStorage.setItem('veditor_role', role);
  document.documentElement.setAttribute('data-user-role', role);
  window.dispatchEvent(new CustomEvent('veditor:role-changed', { detail: { role } }));
};

window.authFetch = function(url, options = {}) {
  options.headers = options.headers || {};
  const isSessionLoggedIn = Boolean(
    document.querySelector('.user-email'),
  );
  if (!isSessionLoggedIn) {
    const key = window.getApiKey();
    if (key) {
      if (options.headers instanceof Headers) {
        if (!options.headers.has('X-API-Key')) options.headers.set('X-API-Key', key);
      } else if (!options.headers['X-API-Key']) {
        options.headers['X-API-Key'] = key;
      }
    }
  }
  options.credentials = options.credentials || 'same-origin';
  return fetch(url, options);
};
