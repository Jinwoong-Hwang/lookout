// ── Lookout Design System: 10-Theme Appearance Manager, Search & Keyboard Shortcuts ──
function _uiDefaults() {
  return {
    mode: 'auto',
    dark_theme: 'graphite',
    light_theme: 'porcelain',
    accent: 'theme',
    density: 'comfortable',
    font: 'pretendard',
    font_size: 'md',
    sidebar_collapsed: false,
    updated_at: 0,
  };
}
var UI_KEY = 'lookout_ui_settings';
var UI_DEFAULTS = _uiDefaults();

var DARK_THEMES = [
  { id: 'graphite',         name: 'Graphite',         sub: 'Linear 기본',  bg: '#0e1015', side: '#13161d', card: '#1c212c', accent: '#7c86ff', ink: '#eef2f8' },
  { id: 'midnight',         name: 'Midnight',         sub: '딥 OLED',      bg: '#07090e', side: '#0b0e16', card: '#151b29', accent: '#38bdf8', ink: '#f1f5f9' },
  { id: 'nord',             name: 'Nord',             sub: '아틱 슬레이트', bg: '#242933', side: '#292f3b', card: '#363e4d', accent: '#88c0d0', ink: '#eceff4' },
  { id: 'tokyo-night',      name: 'Tokyo Night',      sub: '네이비 톤',    bg: '#16161e', side: '#1a1b26', card: '#24283b', accent: '#7aa2f7', ink: '#d5dcf8' },
  { id: 'catppuccin-mocha', name: 'Catppuccin Mocha', sub: '파스텔 다크',  bg: '#181825', side: '#1e1e2e', card: '#2a2a3e', accent: '#cba6f7', ink: '#cdd6f4' },
];
var LIGHT_THEMES = [
  { id: 'porcelain',        name: 'Porcelain',        sub: '스튜디오 기본', bg: '#f6f7f9', side: '#eef0f4', card: '#ffffff', accent: '#5558e3', ink: '#141923' },
  { id: 'warm-paper',       name: 'Warm Paper',       sub: '따뜻한 스톤',  bg: '#f5f2ec', side: '#ede8df', card: '#fdfcf9', accent: '#bf5a36', ink: '#1f1b16' },
  { id: 'daylight',         name: 'Daylight',         sub: '선명한 화이트', bg: '#f8fafc', side: '#f1f5f9', card: '#ffffff', accent: '#0284c7', ink: '#0f172a' },
  { id: 'sky-mist',         name: 'Sky Mist',         sub: '연한 스카이블루', bg: '#eef5fc', side: '#e3eef9', card: '#ffffff', accent: '#2563eb', ink: '#102033' },
  { id: 'catppuccin-latte', name: 'Catppuccin Latte', sub: '라벤더 라이트', bg: '#eff1f5', side: '#e6e9ef', card: '#fafbfd', accent: '#8839ef', ink: '#3b3e54' },
];
var ALL_THEMES = [...DARK_THEMES, ...LIGHT_THEMES];
var ACCENT_OPTS = [
  { id: 'theme',   name: '테마 기본', dot: '' },
  { id: 'indigo',  name: 'Indigo',    dot: '#6366f1' },
  { id: 'teal',    name: 'Teal',      dot: '#14b8a6' },
  { id: 'blue',    name: 'Blue',      dot: '#3b82f6' },
  { id: 'emerald', name: 'Emerald',   dot: '#10b981' },
  { id: 'amber',   name: 'Amber',     dot: '#f59e0b' },
  { id: 'rose',    name: 'Rose',      dot: '#f43f5e' },
  { id: 'coral',   name: 'Coral',     dot: '#ea580c' },
];

var VIEW_TITLE_MAP = {
  lane:     { title: '리뷰 보드',   placeholder: 'PR · 레포 · 작성자 검색…' },
  author:   { title: '작성자',      placeholder: 'PR · 작성자 검색…' },
  feedback: { title: '피드백 이력', placeholder: '피드백 · PR · 레포 검색…' },
  deferred: { title: '추후 반영',   placeholder: '추후 반영 · PR · 레포 · 이슈 검색…' },
  epic:     { title: '에픽 현황',   placeholder: '에픽 · 이슈 · 담당자 검색…' },
  due:      { title: '마감 일정',   placeholder: '이슈 · 에픽 · 담당자 검색…' },
  recap:    { title: '세션 요약',   placeholder: '세션 요약 검색…' },
};

function _loadInitialUi() {
  const def = _uiDefaults();
  const srv = (window.__LOOKOUT_SERVER_UI__ && typeof window.__LOOKOUT_SERVER_UI__ === 'object')
    ? window.__LOOKOUT_SERVER_UI__ : {};
  let loc = null;
  try { loc = JSON.parse(localStorage.getItem('lookout_ui_settings') || 'null'); } catch (e) {}
  if (!loc && !(srv.updated_at > 0)) {
    try {
      const legacy = localStorage.getItem('lookout_theme');
      if (legacy === 'light' || legacy === 'dark' || legacy === 'auto') loc = { mode: legacy, updated_at: 1 };
    } catch (e) {}
  }
  return (loc && (loc.updated_at || 0) > (srv.updated_at || 0))
    ? { ...def, ...srv, ...loc }
    : { ...def, ...(loc || {}), ...srv };
}

var UI = _loadInitialUi();
function _ui() { return UI || (UI = _loadInitialUi()); }
var AP_MODAL_OPEN = false;
var UI_SAVE_TIMER = null;
var SEARCH_QUERY = '';

function resolvedScheme(u) {
  const m = (u || _ui()).mode || 'auto';
  return m === 'auto' ? (matchMedia('(prefers-color-scheme: dark)').matches ? 'dark' : 'light') : m;
}
function resolvedThemeId(u) {
  const s = u || _ui();
  return resolvedScheme(s) === 'dark' ? (s.dark_theme || 'graphite') : (s.light_theme || 'porcelain');
}
function _themeMeta(id) {
  const list = ALL_THEMES || [];
  return list.find(t => t.id === id) || { id: id || 'graphite', name: id || 'Graphite', accent: '#7c86ff' };
}

// Override dev-app legacy theme helpers so ALL dev components work across all 9 themes
function themePref() { return _ui().mode || 'auto'; }
function resolveTheme() { return resolvedScheme(_ui()); }
function isLight() { return resolvedScheme(_ui()) === 'light'; }

function renderThemeBtn() {
  const s = _ui();
  const v = document.getElementById('themeVal');
  const m = _themeMeta(resolvedThemeId(s));
  if (v) v.textContent = m.name + (s.mode === 'auto' ? ' · 자동' : '');
  const b = document.getElementById('themeBtn');
  if (b) b.title = `테마 · 외관: ${m.name} (${s.mode === 'auto' ? '시스템 자동' : s.mode === 'light' ? '라이트' : '다크'})`;
}

function applyTheme() {
  const s = _ui();
  const scheme = resolvedScheme(s);
  const themeId = resolvedThemeId(s);
  const root = document.documentElement;
  root.setAttribute('data-color-scheme', scheme);
  root.setAttribute('data-theme', themeId);
  root.setAttribute('data-accent', s.accent || 'theme');
  root.setAttribute('data-density', s.density || 'comfortable');
  root.setAttribute('data-font', s.font || 'pretendard');
  root.setAttribute('data-font-size', s.font_size || 'md');
  root.setAttribute('data-sidebar', s.sidebar_collapsed ? 'collapsed' : 'expanded');
  renderThemeBtn();
}

function saveUiPatch(patch) {
  UI = { ...UI, ...patch, updated_at: Date.now() };
  applyTheme();
  try { localStorage.setItem(UI_KEY, JSON.stringify(UI)); } catch (e) {}
  try { localStorage.setItem(THEME_KEY, UI.mode); } catch (e) {}
  repaintBoard();
  if (AP_MODAL_OPEN) renderAppearance();
  clearTimeout(UI_SAVE_TIMER);
  UI_SAVE_TIMER = setTimeout(() => {
    fetch('/api/ui-settings', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json', 'X-Lookout-Action': '1' },
      body: JSON.stringify(UI),
    }).catch(() => {});
  }, 180);
}

function cycleTheme() { openAppearance(); }
function toggleSidebar() { saveUiPatch({ sidebar_collapsed: !UI.sidebar_collapsed }); }

matchMedia('(prefers-color-scheme: dark)').addEventListener('change', () => {
  if (UI.mode === 'auto') {
    applyTheme();
    repaintBoard();
    if (AP_MODAL_OPEN) renderAppearance();
  }
});

// Live search layered cleanly on top of dev viewData() & viewFeedbackData()
const _origViewData = viewData;
viewData = function () {
  const list = _origViewData();
  const q = (SEARCH_QUERY || '').trim().toLowerCase();
  if (!q) return list;
  return list.filter(c => {
    if (isIssueView()) {
      const p = c.parent ? `${c.parent.display || ''} ${c.parent.title || ''}` : '';
      return `${c.display || ''} #${c.pr} ${c.repo || ''} ${c.title || ''} ${(c.assignees || []).join(' ')} ${c.ticket_status || ''} ${p}`.toLowerCase().includes(q);
    }
    return `#${c.pr} ${c.repo || ''} ${c.title || ''} ${c.author || ''} ${c.head || ''} ${c.engine || ''} ${c.status || ''}`.toLowerCase().includes(q);
  });
};

const _origViewFeedbackData = viewFeedbackData;
viewFeedbackData = function () {
  const list = _origViewFeedbackData();
  const q = (SEARCH_QUERY || '').trim().toLowerCase();
  if (!q) return list;
  return list.filter(f => `#${f.pr} ${f.repo || ''} ${f.title || ''} ${f.profile || ''} ${f.status || ''}`.toLowerCase().includes(q));
};

if (typeof viewDeferredItems === 'function') {
  const _origViewDeferredItems = viewDeferredItems;
  viewDeferredItems = function () {
    const list = _origViewDeferredItems();
    const q = (SEARCH_QUERY || '').trim().toLowerCase();
    if (!q) return list;
    return list.filter(x => `#${x.pr || x.pr_number || ''} ${x.repo || ''} ${x.title || ''} ${x.author || ''} ${x.file || ''} ${x.issue_ref || ''} ${x.decision_follow_up || ''} ${x.decision_evidence || ''} ${x.status || ''}`.toLowerCase().includes(q));
  };
}

function onSearchInput(val) {
  SEARCH_QUERY = val || '';
  const box = document.getElementById('searchBox');
  if (box) box.classList.toggle('has-value', !!SEARCH_QUERY);
  render_();
}
function clearSearch() {
  const inp = document.getElementById('searchInput');
  if (inp) { inp.value = ''; inp.focus(); }
  onSearchInput('');
}

const _origSetView = setView;
setView = function (v) {
  _origSetView(v);
  const meta = VIEW_TITLE_MAP[v] || VIEW_TITLE_MAP.lane;
  const vt = document.getElementById('viewTitle');
  if (vt) vt.textContent = meta.title;
  const inp = document.getElementById('searchInput');
  if (inp) inp.placeholder = meta.placeholder;
  const sep = document.getElementById('topbarSep');
  if (sep) sep.style.display = v === 'recap' ? 'none' : '';
};

const _origCloseM = closeM;
closeM = function () {
  AP_MODAL_OPEN = false;
  _origCloseM();
};

// ── Appearance Modal (Real-time Preview) ──
function openAppearance() {
  if (typeof closeDiag === 'function') closeDiag();
  if (typeof closeSplitMenu === 'function') closeSplitMenu();
  AP_MODAL_OPEN = true;
  renderAppearance();
  document.getElementById('ov').classList.add('show');
}
function pickUiMode(m) { saveUiPatch({ mode: m }); }
function pickUiTheme(kind, id) {
  if (kind === 'dark') {
    const next = { dark_theme: id };
    if (UI.mode === 'light') next.mode = 'dark';
    saveUiPatch(next);
  } else {
    const next = { light_theme: id };
    if (UI.mode === 'dark') next.mode = 'light';
    saveUiPatch(next);
  }
}
function resetUiDefaults() {
  saveUiPatch({ ...UI_DEFAULTS, sidebar_collapsed: UI.sidebar_collapsed });
  showToast('외관 설정을 기본값으로 되돌렸습니다', false);
}

function _themeCardHtml(t, kind, selected, activeNow) {
  return `<button type="button" class="theme-card${selected ? ' on' : ''}" onclick="pickUiTheme('${kind}','${t.id}')">
    <div class="theme-preview" style="background:${t.bg}">
      <div class="tp-side" style="background:${t.side}"></div>
      <div class="tp-body">
        <div class="tp-card" style="background:${t.card}">
          <span class="tp-dot" style="background:${t.accent}"></span>
          <span class="tp-bar" style="background:${t.ink}"></span>
        </div>
        <div class="tp-card" style="background:${t.card};opacity:.72">
          <span class="tp-bar" style="background:${t.ink};opacity:.45"></span>
        </div>
      </div>
    </div>
    <div class="theme-meta">
      <span class="theme-name">${esc(t.name)}</span>
      <span class="theme-badge">${activeNow ? '사용 중' : selected ? '선택됨' : esc(t.sub)}</span>
    </div>
  </button>`;
}

function renderAppearance() {
  const m = document.getElementById('modal');
  m.className = 'modal apmodal';
  const curScheme = resolvedScheme(UI);
  const curTheme = resolvedThemeId(UI);
  const modes = [
    ['auto', '시스템', THEME_ICON.auto],
    ['light', '라이트', THEME_ICON.light],
    ['dark', '다크', THEME_ICON.dark],
  ];
  const densities = [['compact', '컴팩트'], ['comfortable', '기본'], ['spacious', '여유']];
  const fonts = [['pretendard', 'Pretendard'], ['system', '시스템 기본'], ['mono', '모노']];
  const sizes = [['sm', '작게'], ['md', '기본'], ['lg', '크게']];

  const darkHint = UI.mode === 'auto'
    ? (curScheme === 'dark' ? '시스템 다크 시 적용 · 현재 활성' : '시스템 다크 시 적용')
    : (curScheme === 'dark' ? '현재 활성' : '선택 시 다크 모드로 전환');
  const lightHint = UI.mode === 'auto'
    ? (curScheme === 'light' ? '시스템 라이트 시 적용 · 현재 활성' : '시스템 라이트 시 적용')
    : (curScheme === 'light' ? '현재 활성' : '선택 시 라이트 모드로 전환');

  m.innerHTML = `
    <div class="ap-head">
      <h3>
        <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><circle cx="13.5" cy="6.5" r=".5" fill="currentColor"/><circle cx="17.5" cy="10.5" r=".5" fill="currentColor"/><circle cx="8.5" cy="7.5" r=".5" fill="currentColor"/><circle cx="6.5" cy="12.5" r=".5" fill="currentColor"/><path d="M12 2C6.5 2 2 6.5 2 12s4.5 10 10 10c.926 0 1.648-.746 1.648-1.688 0-.437-.18-.835-.437-1.125-.29-.289-.438-.652-.438-1.125a1.64 1.64 0 0 1 1.668-1.668h1.996c3.051 0 5.555-2.503 5.555-5.554C21.965 6.012 17.461 2 12 2z"/></svg>
        테마 · 외관 설정
      </h3>
      <button type="button" class="mclose" title="닫기 (ESC)" onclick="closeM()">✕</button>
    </div>
    <div class="rdlead">변경 즉시 대시보드와 지침·진단 화면에 반영되며, Lookout.app과 브라우저에 함께 저장됩니다.</div>

    <div class="ap-sec">
      <div class="ap-label"><span>컬러 모드</span><span class="ap-sub">시스템 자동은 OS 설정에 맞춰 아래 라이트·다크 프리셋을 전환합니다</span></div>
      <div class="seg-group">
        ${modes.map(([id, lbl, svg]) => `<button type="button" class="seg-btn${UI.mode === id ? ' on' : ''}" onclick="pickUiMode('${id}')">${svg}<span>${lbl}</span></button>`).join('')}
      </div>
    </div>

    <div class="ap-sec">
      <div class="ap-label"><span>다크 테마 (5종)</span><span class="ap-sub">${darkHint}</span></div>
      <div class="theme-grid">
        ${DARK_THEMES.map(t => _themeCardHtml(t, 'dark', UI.dark_theme === t.id, curTheme === t.id)).join('')}
      </div>
    </div>

    <div class="ap-sec">
      <div class="ap-label"><span>라이트 테마 (5종)</span><span class="ap-sub">${lightHint}</span></div>
      <div class="theme-grid">
        ${LIGHT_THEMES.map(t => _themeCardHtml(t, 'light', UI.light_theme === t.id, curTheme === t.id)).join('')}
      </div>
    </div>

    <div class="ap-sec">
      <div class="ap-label"><span>액센트 컬러</span><span class="ap-sub">테마와 독립적으로 강조색을 바꿉니다</span></div>
      <div class="accent-row">
        ${ACCENT_OPTS.map(a => `<button type="button" class="swatch-btn${UI.accent === a.id ? ' on' : ''}" onclick="saveUiPatch({accent:'${a.id}'})">
          <span class="swatch-dot" style="background:${a.dot || _themeMeta(curTheme).accent}"></span>${esc(a.name)}</button>`).join('')}
      </div>
    </div>

    <div class="ap-sec">
      <div class="ap-label"><span>정보 밀도</span></div>
      <div class="seg-group">
        ${densities.map(([id, lbl]) => `<button type="button" class="seg-btn${UI.density === id ? ' on' : ''}" onclick="saveUiPatch({density:'${id}'})">${lbl}</button>`).join('')}
      </div>
    </div>

    <div class="ap-sec ap-two">
      <div>
        <div class="ap-label"><span>폰트</span></div>
        <div class="seg-group">
          ${fonts.map(([id, lbl]) => `<button type="button" class="seg-btn${UI.font === id ? ' on' : ''}" onclick="saveUiPatch({font:'${id}'})">${lbl}</button>`).join('')}
        </div>
      </div>
      <div>
        <div class="ap-label"><span>글자 크기</span></div>
        <div class="seg-group">
          ${sizes.map(([id, lbl]) => `<button type="button" class="seg-btn${UI.font_size === id ? ' on' : ''}" onclick="saveUiPatch({font_size:'${id}'})">${lbl}</button>`).join('')}
        </div>
      </div>
    </div>

    <div class="rdfoot">
      <button type="button" class="btn-ghost" onclick="resetUiDefaults()">기본값 복원</button>
      <span class="rdbtns"><button type="button" class="go" onclick="closeM()">완료</button></span>
    </div>`;
}

// ── Keyboard shortcuts (/ search · [ sidebar · 1~7 views · Esc blur search) ──
document.addEventListener('keydown', e => {
  const ov = document.getElementById('ov');
  const modalOpen = ov && ov.classList.contains('show');
  if (e.key === 'Escape' && !modalOpen) {
    const inp = document.getElementById('searchInput');
    if (inp && document.activeElement === inp) {
      if (SEARCH_QUERY) clearSearch();
      inp.blur();
    }
    return;
  }
  if (modalOpen || e.metaKey || e.ctrlKey || e.altKey) return;
  const a = document.activeElement;
  if (a && /^(INPUT|TEXTAREA|SELECT)$/.test(a.tagName)) return;
  if (e.key === '/') {
    e.preventDefault();
    const inp = document.getElementById('searchInput');
    if (inp) { inp.focus(); inp.select(); }
    return;
  }
  if (e.key === '[') {
    e.preventDefault();
    toggleSidebar();
    return;
  }
  const idx = Number(e.key);
  if (idx >= 1 && idx <= VIEW_TABS.length) {
    e.preventDefault();
    setView(VIEW_TABS[idx - 1][1]);
  }
});

// Apply design tokens immediately on boot
applyTheme();

// Exact boot delimiter preserved for DOM smoke test harness
openFromHash();addEventListener('hashchange',openFromHash);
// 앱(macapp)이 화면 프로세스를 갈아 끼울 때 넘겨준 보기 상태(VIEW/REPO/검색어)를 되살린다.
// JS 의 location.reload() 는 같은 WebContent 프로세스를 다시 써서 쌓인 그래픽 메모리가 안 풀렸다(2026-11-25 측정).
try{const s=JSON.parse(sessionStorage.getItem('lookout_restore')||'null');
  sessionStorage.removeItem('lookout_restore');
  // REPO 는 데이터가 온 뒤에 되돌린다 — 지금 setView 하면 빈 목록 기준 normalizeRepo 가 'all' 로 덮는다
  if(s){RESTORE_REPO=s.REPO||null;setView(s.VIEW||'lane');
    const inp=document.getElementById('searchInput');if(s.Q&&inp){inp.value=s.Q;onSearchInput(s.Q);}}}catch(e){}
restartLoadTimer(CURRENT_UI_SEC);
load();setInterval(tickProgressUI,1000);
