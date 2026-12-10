---
name: Lookout Design System
version: 1.0.0
target: Google Stitch / Antigravity Zero-Build Dashboard
architecture: zero-build-css-layers
cascade_layers: [tokens, themes, base, legacy, controls, layout, components, views, utilities]
default_mode: auto
default_dark_theme: graphite
default_light_theme: porcelain
themes:
  dark: [graphite, midnight, nord, tokyo-night, catppuccin-mocha]
  light: [porcelain, warm-paper, daylight, sky-mist, catppuccin-latte]
accents: [theme, indigo, teal, blue, emerald, amber, rose, coral]
densities: [compact, comfortable, spacious]
fonts: [pretendard, system, mono]
font_sizes: [sm, md, lg]
tokens:
  graphite:
    bg_canvas: "#0e1015"
    bg_sidebar: "#13161d"
    bg_surface: "#161a22"
    bg_surface_2: "#1c212c"
    bg_surface_hover: "#242b38"
    bg_surface_active: "#2b3343"
    bg_input: "#11151d"
    border_subtle: "rgba(255, 255, 255, 0.068)"
    border_default: "rgba(255, 255, 255, 0.11)"
    border_strong: "rgba(255, 255, 255, 0.20)"
    text_primary: "#eef2f8"
    text_secondary: "#9aa5b8"
    text_tertiary: "#6a768b"
    accent: "#7c86ff"
    accent_fg: "#0b0d17"
    accent_text: "#9da6ff"
    tone_info: "#60a5fa"
    tone_success: "#4ade80"
    tone_warning: "#fbbf24"
    tone_danger: "#fb7185"
    tone_purple: "#a78bfa"
    tone_neutral: "#8492a6"
  porcelain:
    bg_canvas: "#f6f7f9"
    bg_sidebar: "#eef0f4"
    bg_surface: "#f9fafb"
    bg_surface_2: "#ffffff"
    bg_surface_hover: "#ebedf3"
    bg_surface_active: "#e2e6ef"
    bg_input: "#ffffff"
    border_subtle: "rgba(15, 23, 42, 0.068)"
    border_default: "rgba(15, 23, 42, 0.115)"
    border_strong: "rgba(15, 23, 42, 0.20)"
    text_primary: "#141923"
    text_secondary: "#4e5b70"
    text_tertiary: "#758297"
    accent: "#5558e3"
    accent_fg: "#ffffff"
    accent_text: "#4648c9"
    tone_info: "#2563eb"
    tone_success: "#16a34a"
    tone_warning: "#c27803"
    tone_danger: "#dc2626"
    tone_purple: "#7c3aed"
    tone_neutral: "#64748b"
  typography:
    ui: '"Pretendard Variable", "Pretendard", -apple-system, BlinkMacSystemFont, "Apple SD Gothic Neo", "Noto Sans KR", "Segoe UI", Roboto, sans-serif'
    mono: '"JetBrains Mono", ui-monospace, "SF Mono", SFMono-Regular, Menlo, Monaco, Consolas, monospace'
    scale_px: { 2xs: 10.5, xs: 11.5, sm: 12.5, base: 13.5, md: 15, lg: 17, xl: 20 }
  spacing_px: [4, 8, 12, 16, 20, 24]
  radii_px: { xs: 4, sm: 6, md: 8, lg: 11, xl: 14, pill: 9999 }
  layout_px:
    sidebar_w: 224
    sidebar_w_collapsed: 58
    topbar_h: 52
    col_min_w: 282
    col_max_w: 312
---

# Lookout Design System (`DESIGN.md`)

> Single source of truth for designing new Lookout screens in **Google Stitch** and translating them cleanly into Lookout's zero-build modular UI (`src/ui/` + `src/web/guidelines.css`).

---

## 1. Visual Theme & Atmosphere

- **Design Philosophy**: Linear-inspired refined engineering cockpit for automated GitHub PR review triage, blocking-finding verification, deferred follow-up tracking, and review guideline authoring.
- **Mood & Tone**: Calm, high-density, low-glare operational clarity. Prioritize **crisp 1px translucent hairline borders** and **subtle tonal elevation** over heavy gradients, drop shadows, or decorative chrome.
- **Language & Script**: Primary UI language is **Korean (`lang="ko"`)** mixed with technical English identifiers (PR numbers, repo slugs, git SHAs, file paths). Use `word-break: keep-all; overflow-wrap: break-word` on headings/summaries and `font-variant-numeric: tabular-nums` on all counters and timestamps.
- **Adaptive Theming**: Ships with **10 calibrated themes** (5 Dark + 5 Light), **8 independent accent overrides**, **3 density presets**, **3 font families**, and **3 font scales**, controlled via `data-*` attributes on `<html>`:
  - `data-color-scheme="dark" | "light"`
  - `data-theme="graphite" | "midnight" | "nord" | "tokyo-night" | "catppuccin-mocha" | "porcelain" | "warm-paper" | "daylight" | "sky-mist" | "catppuccin-latte"`
  - `data-accent="theme" | "indigo" | "teal" | "blue" | "emerald" | "amber" | "rose" | "coral"`
  - `data-density="compact" | "comfortable" | "spacious"`
  - `data-font="pretendard" | "system" | "mono"`
  - `data-font-size="sm" | "md" | "lg"`
  - `data-sidebar="expanded" | "collapsed"`

---

## 2. Color Palette & Semantic Roles

Never hardcode raw hex colors in components. Always consume semantic CSS custom properties from `src/ui/themes.css`.

### 2.1 Surface Elevation Hierarchy
| Token | Role | Graphite (Default Dark) | Porcelain (Default Light) |
| :--- | :--- | :--- | :--- |
| `--bg-canvas` | App background / board canvas | `#0e1015` | `#f6f7f9` |
| `--bg-sidebar` | Left navigation rail & insight bar | `#13161d` | `#eef0f4` |
| `--bg-surface` | Kanban columns, modal containers, section headers | `#161a22` | `#f9fafb` |
| `--bg-surface-2` | PR cards, elevated controls, pills, secondary buttons | `#1c212c` | `#ffffff` |
| `--bg-surface-hover` | Interactive hover surface | `#242b38` | `#ebedf3` |
| `--bg-surface-active` | Pressed / selected surface | `#2b3343` | `#e2e6ef` |
| `--bg-input` | Search inputs, selects, textareas | `#11151d` | `#ffffff` |
| `--bg-topbar` | Sticky translucent topbar (`backdrop-filter: blur(10px)`) | `rgba(14,16,21,0.86)` | `rgba(246,247,249,0.90)` |
| `--bg-overlay` | Modal backdrop (`backdrop-filter: blur(4px)`) | `rgba(5,7,11,0.68)` | `rgba(15,23,42,0.38)` |

### 2.2 Borders, Text & Derived Accent Tokens
- **Borders**: `--border-subtle` (dividers/rails), `--border-default` (cards/controls), `--border-strong` (hover/emphasis).
- **Text**: `--text-primary` (headings, primary content), `--text-secondary` (metadata, descriptions), `--text-tertiary` (group labels, kbd hints, muted timestamps).
- **Accent**: `--accent` (solid primary CTA fill), `--accent-fg` (text on `--accent`), `--accent-text` (readable accent ink on tinted/neutral surfaces).
- **Derived (computed via `color-mix(in srgb, ...)`):**
  - `--accent-soft`: 14% dark / 11% light tint for active nav items, active repo chips, brand mark.
  - `--accent-border`: 34% dark / 28% light accent border.
  - `--focus-ring`: `0 0 0 2px color-mix(in srgb, var(--accent) 42%, transparent)`.

### 2.3 Semantic Status & Engine / Repo Tokens
| Role | Token | Graphite | Porcelain | Usage |
| :--- | :--- | :--- | :--- | :--- |
| Info | `--tone-info` | `#60a5fa` | `#2563eb` | Informational notices, author reply boxes, deferred markers |
| Success | `--tone-success` | `#4ade80` | `#16a34a` | LGTM, resolved findings, passing checks |
| Warning | `--tone-warning` | `#fbbf24` | `#c27803` | Relax requests, pending confirmation, missing follow-up issue |
| Danger | `--tone-danger` | `#fb7185` | `#dc2626` | Blocking findings, overdue items, destructive actions |
| Purple | `--tone-purple` | `#a78bfa` | `#7c3aed` | Codex engine accents, multi-agent / secondary emphasis |
| Neutral | `--tone-neutral` | `#8492a6` | `#64748b` | Inactive/ignored cards, non-blocking neutral tags |
| Engines | `--eng-claude` / `--eng-codex` / `--eng-agy` | `#2dd4bf` / `#a78bfa` / `#60a5fa` | `#0d9488` / `#7c3aed` / `#2563eb` | Engine badges & action buttons |

### 2.4 Theme Presets Reference (10 Themes)
- **Dark (5)**:
  - `graphite` (Linear default): canvas `#0e1015`, surface-2 `#1c212c`, accent `#7c86ff`
  - `midnight` (Deep OLED): canvas `#07090e`, surface-2 `#151b29`, accent `#38bdf8`
  - `nord` (Arctic Slate): canvas `#242933`, surface-2 `#363e4d`, accent `#88c0d0`
  - `tokyo-night` (Navy): canvas `#16161e`, surface-2 `#24283b`, accent `#7aa2f7`
  - `catppuccin-mocha` (Pastel Dark): canvas `#181825`, surface-2 `#2a2a3e`, accent `#cba6f7`
- **Light (5)**:
  - `porcelain` (Studio default): canvas `#f6f7f9`, surface-2 `#ffffff`, accent `#5558e3`
  - `warm-paper` (Warm Stone): canvas `#f5f2ec`, surface-2 `#fdfcf9`, accent `#bf5a36`
  - `daylight` (Crisp White): canvas `#f8fafc`, surface-2 `#ffffff`, accent `#0284c7`
  - `sky-mist` (Soft Pastel Blue): canvas `#eef5fc`, sidebar `#e3eef9`, surface-2 `#ffffff`, accent `#2563eb`
  - `catppuccin-latte` (Lavender Light): canvas `#eff1f5`, surface-2 `#fafbfd`, accent `#8839ef`

---

## 3. Typography Rules

- **UI Font (`--font-ui`)**: `Pretendard Variable` (Korean + Latin harmonized) with system fallback; switchable to `system` or `mono`.
- **Code / Numeric Font (`--font-code`)**: `JetBrains Mono` — always used for PR numbers (`.pr .num`), issue keys (`.inum`, `.enum`, `.rkey`), nav counters (`.side .cnt`), column counts (`.col .n`), timestamps, repo slugs, and `<code>`.
- **OpenType Features**: `font-feature-settings: "cv02", "cv03", "cv04", "cv11"` on `body` for clean numerals and punctuation.
- **Type Scale (`--font-scale`: `sm=0.92`, `md=1`, `lg=1.08`)**:
  - `--text-2xs`: `10.5px` — sidebar section headers (uppercase, `0.06em` tracking), count badges, kbd badges
  - `--text-xs`: `11.5px` — buttons, filter chips, metadata, card footers, labels
  - `--text-sm`: `12.5px` — sidebar nav items, PR card titles (`--leading-snug: 1.42`, `-0.008em` tracking)
  - `--text-base`: `13.5px` — body copy (`--leading-normal: 1.55`)
  - `--text-md`: `15px` — brand wordmark (`-0.02em`), topbar view title (`-0.015em`)
  - `--text-lg`: `17px` — modal titles
  - `--text-xl`: `20px` — KPI stat values

---

## 4. Component Stylings

### 4.1 App Shell (`.shell`)
- **Left Sidebar (`.side`)**: Full-height rail (`224px` expanded / `58px` collapsed via `[`), `--bg-sidebar`, `1px solid var(--border-subtle)` right border.
  - Brand header (`.side-brand`, height `--topbar-h`): 24x24 tinted eye mark + `Lookout` + collapse toggle.
  - Navigation groups (`.side-nav`):
    - **PR 리뷰**: 리뷰 보드 (`lane`), 작성자 (`author`), 피드백 이력 (`feedback`), 후속 이관 (`deferred`)
    - **이슈**: 에픽 현황 (`epic`), 마감 일정 (`due`)
    - **기록**: 세션 요약 (`recap`)
  - Active nav button: `--accent-soft` fill, `1px solid var(--accent-border)`, `--accent-text` ink, monospace count pill.
  - Footer utilities (`.side-foot`): 리뷰 지침 · 카탈로그, 자동 리뷰 기본값, 테마 · 외관 (with live `--accent` swatch dot), 설정.
- **Unified Sticky Topbar (`header.topbar`)**: Height `--topbar-h`, frosted `--bg-topbar`, view title + vertical divider + inline repo filter chips (`.filterbar`) + expanding live search box (`.searchbox`, `/` shortcut, `204px` -> `248px` on focus) + PR sync button with circular progress ring (`#pollRing`).

### 4.2 Kanban Board & PR Cards
- **Columns (`.col`)**: `--bg-surface`, `1px solid var(--border-subtle)`, `--radius-xl` (`14px`), width constrained by `--col-min-w`..`--col-max-w`, internal scrollable `.cards` list.
- **PR Cards (`.card`)**: `--bg-surface-2`, `1px solid var(--border-default)`, **3px semantic left accent border** indicating status/lane, `--radius-lg` (`11px`), `--pad-card`, `--shadow-sm`. On hover: accent-blended border + `--shadow-md` + `-1px` lift.
  - Row 1: PR number (mono bold) + repo pill + status pill.
  - Row 2: 2-line clamped PR title (`keep-all`).
  - Row 3: Author · engine/tier metadata.
  - Row 4: Signal tags (`.stag`) & bottom divider stats row (`.cstats` with closure dots and elapsed time).

### 4.3 Buttons, Chips & Controls
- **Default Button**: `--bg-surface-2`, `1px solid var(--border-default)`, `--radius-md` (`8px`), `--text-xs`, `--weight-medium`. Hover switches to `--bg-surface-hover` + `--border-strong` (no CSS `filter` hacks).
- **Primary Action (`button.go`, `.splitbtn`)**: Solid `--accent` fill, `--accent-fg` ink, `--weight-semibold`; hover mixes 88% `--accent` with `--text-primary`.
- **Ghost Button (`button.btn-ghost`)**: Transparent fill/border, `--text-secondary` ink, hover `--bg-surface-hover`.
- **Filter Chips (`.chip`)**: Height `27px`, `--radius-pill`, monospace count; active state uses `--accent-soft` + `--accent-border` + `--accent-text`.

### 4.4 Modals & Specialized Panels
- **Modal Shell (`.ov` + `.modal`)**: Blurred `--bg-overlay`, `--bg-surface` body, `1px solid var(--border-default)`, `--radius-xl`, `--shadow-lg`.
- **PR Detail Modal (`.modal-detail`)**: Card-separated vertical stack (`.msec`) on `--bg-canvas` body with 3px accent bar in section headers, unified findings & cumulative history ledger (`#relaxHistGroup`), collapsible PR brief (`.tbrief-fold`), and collapsible all-reviewer digest panel (`#digestPanelHost` / `.cd-collapsed`).
- **Deferred Tracking View (`deferred`)**: KPI 4-column stat strip (`.mgrid` / `.mstat`), filter pills (전체 / 차단만 / 이슈 미지정 / 이슈 연결됨 / 확인 대기 / 기한 초과), top-author chips, and deferred finding list.
- **Appearance Modal (`.modal.apmodal`, `650px`)**: Segmented controls (`.seg-group`) for mode/density/font/size, 3-column mini-preview theme grid (`.theme-grid`), pill accent swatches (`.accent-row`), instant live preview persisted to `localStorage` + `POST /api/ui-settings`.

---

## 5. Layout Principles & Density System

- **Spacing Scale**: Strict 4px multiples (`--space-1: 4px` through `--space-6: 24px`).
- **Density Modes**:
  | Token | Compact | Comfortable (Default) | Spacious |
  | :--- | :--- | :--- | :--- |
  | `--topbar-h` | `46px` | `52px` | `58px` |
  | `--col-min-w` / `--col-max-w` | `262px` / `288px` | `282px` / `312px` | `304px` / `338px` |
  | `--pad-board` / `--gap-board` | `12px` / `9px` | `16px` / `12px` | `20px` / `16px` |
  | `--pad-card` / `--gap-card` | `9px 11px` / `7px` | `12px 13px` / `9px` | `15px 16px` / `12px` |
  | `--nav-h` | `30px` | `34px` | `38px` |
- **Z-Index Hierarchy**: `--z-sticky: 15`, `--z-topbar: 20`, `--z-toast: 140`, `--z-modal: 1000`, `--z-menu: 1100`.
- **Motion**: `--ease-out: cubic-bezier(0.16, 1, 0.3, 1)`, `--dur-fast: 110ms`, `--dur-base: 170ms`. Respect `@media (prefers-reduced-motion: reduce)`.
- **Responsive (`<= 860px`)**: `.shell` switches from row to column; sidebar collapses into a horizontal wrapped top bar with nav buttons and footer utilities inline.

---

## 6. Stitch → Lookout Implementation Contract

When translating Google Stitch outputs back into Lookout, follow these strict rules:

1. **Zero-Build Asset Mapping** (assembled by `src/ui/__init__.py` -> `dashboard.HTML`):
   - Primitive scale, radii, density, motion → `src/ui/tokens.css` (`@layer tokens`)
   - 9 theme palettes, 8 accents, legacy variable bridge → `src/ui/themes.css` (`@layer themes`)
   - Resets, typography defaults, focus ring, scrollbars → `src/ui/base.css` (`@layer base`)
   - Core dashboard legacy styles → `src/ui/legacy-dev.css` (`@layer legacy`)
   - Shell, topbar, controls, component & view refinements → `src/ui/shell.css` (`@layer layout, controls, components, views`)
   - Appearance modal styles → `src/ui/appearance.css` (`@layer components`)
   - HTML shell & SSR theme bootstrapper → `src/ui/template.html`
   - Dashboard logic → `src/ui/dev-app.js`, Appearance/Search/Shortcuts → `src/ui/appearance.js`
   - Guidelines modal styles → `src/web/guidelines.css` (must use `:root[data-color-scheme="light"]`, never `:root[data-theme="light"]`)
2. **No Tailwind or Inline Hexes**: Convert any Stitch-generated Tailwind utility classes or fixed colors into semantic CSS custom properties inside the appropriate `@layer`.
3. **Preserve Contract Selectors & IDs**: Keep all sidebar IDs (`tLane`, `tAuthor`, `tFeedback`, `tDeferred`, `tEpic`, `tDue`, `tRecap`, `c*`), modal/digest selectors (`.modal-detail .mbody > .tbrief-fold`, `.modal-detail #digestPanelHost.cd-collapsed`, `#relaxHistGroup`), and placeholders (`__UI_SETTINGS__`, `__UI_VERSION__`, `__LANES__`, `__FEEDBACK_PROMPT__`) intact so `tests/test_dashboard_ui_settings.py` and `tests/test_dashboard_ui_version.py` remain green.
