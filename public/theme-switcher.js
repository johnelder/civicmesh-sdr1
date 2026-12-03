(() => {
    'use strict';

    const STORAGE_KEY = 'civicmesh_active_theme';

    const THEMES = [
        {
            id: 'default',
            label: 'Base Ops',
            vars: {
                '--bg': '#05070c',
                '--surface': '#090f1a',
                '--surface-alt': '#182338',
                '--border': '#25344f',
                '--text': '#e6edf7',
                '--muted': '#8fa3c0',
                '--accent': '#38bdf8',
                '--accent-hover': '#0ea5e9',
                '--green': '#22c55e',
                '--amber': '#f59e0b',
                '--red': '#ef4444',
                '--radius': '10px',
            },
        },
        {
            id: 'military-red',
            label: 'Mil Red',
            vars: {
                '--bg': '#070202',
                '--surface': '#120505',
                '--surface-alt': '#240a0a',
                '--border': '#4a1414',
                '--text': '#ff6b6b',
                '--muted': '#b84a4a',
                '--accent': '#ef4444',
                '--accent-hover': '#dc2626',
                '--green': '#d97706',
                '--amber': '#f59e0b',
                '--red': '#ff2a2a',
                '--radius': '10px',
            },
        },
        {
            id: 'tactical-amber',
            label: 'Amber',
            vars: {
                '--bg': '#080602',
                '--surface': '#140f05',
                '--surface-alt': '#261d0a',
                '--border': '#4d3a14',
                '--text': '#fde68a',
                '--muted': '#b89b52',
                '--accent': '#f59e0b',
                '--accent-hover': '#d97706',
                '--green': '#84cc16',
                '--amber': '#fbbf24',
                '--red': '#ef4444',
                '--radius': '10px',
            },
        },
        {
            id: 'phosphor-green',
            label: 'Phosphor',
            vars: {
                '--bg': '#030804',
                '--surface': '#07140a',
                '--surface-alt': '#0f2915',
                '--border': '#1e4d28',
                '--text': '#bbf7d0',
                '--muted': '#5ca872',
                '--accent': '#22c55e',
                '--accent-hover': '#16a34a',
                '--green': '#4ade80',
                '--amber': '#eab308',
                '--red': '#f87171',
                '--radius': '10px',
            },
        },
        {
            id: 'daylight',
            label: 'Daylight',
            vars: {
                '--bg': '#f1f5f9',
                '--surface': '#ffffff',
                '--surface-alt': '#e2e8f0',
                '--border': '#cbd5e1',
                '--text': '#0f172a',
                '--muted': '#475569',
                '--accent': '#0284c7',
                '--accent-hover': '#0369a1',
                '--green': '#16a34a',
                '--amber': '#d97706',
                '--red': '#dc2626',
                '--radius': '10px',
            },
        },
    ];

    function applyTheme(index) {
        const theme = THEMES[index] || THEMES[0];
        const root = document.documentElement;

        Object.entries(theme.vars).forEach(([prop, value]) => {
            root.style.setProperty(prop, value);
        });

        root.dataset.theme = theme.id;

        try {
            localStorage.setItem(STORAGE_KEY, theme.id);
        } catch (_) {
            // Ignore storage errors in restricted contexts
        }

        const labelEl = document.querySelector('.cm-theme-label');
        if (labelEl) {
            labelEl.textContent = theme.label;
        }
    }

    function getSavedIndex() {
        try {
            const savedId = localStorage.getItem(STORAGE_KEY);
            const found = THEMES.findIndex((t) => t.id === savedId);
            return found >= 0 ? found : 0;
        } catch (_) {
            return 0;
        }
    }

    function injectStyles() {
        if (document.getElementById('cm-theme-switcher-styles')) return;

        const style = document.createElement('style');
        style.id = 'cm-theme-switcher-styles';
        style.textContent = `
      .cm-header-anchored {
        position: relative;
      }

      .cm-theme-control {
        display: inline-flex;
        align-items: center;
        gap: 0.45rem;
        margin-left: auto;
        padding: 0.35rem 0.7rem;
        background: var(--surface-alt);
        color: var(--text);
        border: 1px solid var(--border);
        border-radius: var(--radius);
        font-family: inherit;
        font-size: 0.78rem;
        font-weight: 600;
        letter-spacing: 0.03em;
        cursor: pointer;
        user-select: none;
        transition: border-color 140ms ease, background-color 140ms ease, color 140ms ease;
        z-index: 50;
      }

      .cm-theme-control:hover {
        border-color: var(--accent);
      }

      .cm-theme-control:focus-visible {
        outline: 2px solid var(--accent);
        outline-offset: 2px;
      }

      .cm-theme-control.is-floating {
        position: absolute;
        top: 0.75rem;
        right: 1rem;
        margin-left: 0;
      }

      .cm-theme-swatch {
        width: 0.55rem;
        height: 0.55rem;
        border-radius: 999px;
        background: var(--accent);
        box-shadow: 0 0 6px var(--accent);
        flex-shrink: 0;
      }
    `;
        document.head.appendChild(style);
    }

    function mountControl() {
        if (document.querySelector('.cm-theme-control')) return;

        const header =
            document.querySelector('header') ||
            document.querySelector('.header') ||
            document.querySelector('[role="banner"]');

        if (!header) return;

        injectStyles();

        let currentIndex = getSavedIndex();
        applyTheme(currentIndex);

        const btn = document.createElement('button');
        btn.type = 'button';
        btn.className = 'cm-theme-control';
        btn.title = 'Cycle UI color theme';
        btn.setAttribute('aria-label', 'Cycle UI color theme');

        const swatch = document.createElement('span');
        swatch.className = 'cm-theme-swatch';
        swatch.setAttribute('aria-hidden', 'true');

        const label = document.createElement('span');
        label.className = 'cm-theme-label';
        label.textContent = THEMES[currentIndex].label;

        btn.append(swatch, label);

        btn.addEventListener('click', () => {
            currentIndex = (currentIndex + 1) % THEMES.length;
            applyTheme(currentIndex);
        });

        // If header isn't flex/grid, anchor it in the upper-right corner cleanly
        const computedDisplay = window.getComputedStyle(header).display;
        if (computedDisplay !== 'flex' && computedDisplay !== 'inline-flex' && computedDisplay !== 'grid') {
            header.classList.add('cm-header-anchored');
            btn.classList.add('is-floating');
        }

        header.appendChild(btn);
    }

    // Apply saved theme immediately before paint to prevent flash of default colors
    applyTheme(getSavedIndex());

    if (document.readyState === 'loading') {
        document.addEventListener('DOMContentLoaded', mountControl);
    } else {
        mountControl();
    }
})();