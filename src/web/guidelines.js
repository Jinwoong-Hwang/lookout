/* Lookout — Model Catalog & Guidelines Playground UI (Slice 4)
 * All untrusted values are escaped via _glEsc / _glEscA before HTML interpolation.
 */
(function () {
  'use strict';

  function _glEsc(v) {
    return String(v == null ? '' : v)
      .replace(/&/g, '&amp;')
      .replace(/</g, '&lt;')
      .replace(/>/g, '&gt;')
      .replace(/"/g, '&quot;')
      .replace(/'/g, '&#39;');
  }

  function _glEscA(v) {
    return _glEsc(v).replace(/`/g, '&#96;');
  }

  function _glToast(msg, ok) {
    if (typeof window.showToast === 'function') {
      window.showToast(msg, !!ok);
    }
  }

  async function _glPost(url, payload) {
    const r = await fetch(url, {
      method: 'POST',
      headers: {
        'Content-Type': 'application/json',
        'X-Lookout-Action': '1',
      },
      body: JSON.stringify(payload || {}),
    });
    let data = {};
    try {
      data = await r.json();
    } catch (_) {
      data = { ok: false, error: 'invalid_json_response' };
    }
    return { status: r.status, data: data };
  }

  async function _glGet(url) {
    const r = await fetch(url);
    let data = {};
    try {
      data = await r.json();
    } catch (_) {
      data = { ok: false, error: 'invalid_json_response' };
    }
    return { status: r.status, data: data };
  }

  /* ------------------------------------------------------------------
   * 1. Config warning banners (rendered inside ⚙ modal)
   * ------------------------------------------------------------------ */
  function renderConfigWarningsHtml(rd) {
    if (!rd) return '';
    const msgs = [];
    if (rd.catalog_warning) {
      msgs.push('<div><b>모델 카탈로그 경고:</b> ' + _glEsc(rd.catalog_warning) + '</div>');
    }
    if (rd.guidelines_warning) {
      msgs.push('<div><b>지침 오버라이드 경고:</b> ' + _glEsc(rd.guidelines_warning) + '</div>');
    }
    if (!msgs.length) return '';
    return '<div class="gl-warn-banner" role="alert">' + msgs.join('') + '</div>';
  }

  /* ------------------------------------------------------------------
   * 2. Collapsible Model Catalog panel inside ⚙ modal
   * ------------------------------------------------------------------ */
  let _mcOpen = false;
  let _mcState = null;

  function renderModelCatalogMount() {
    return (
      '<div id="mcPanel" class="mc-panel' + (_mcOpen ? ' open' : '') + '">' +
        '<button type="button" class="mc-head" onclick="toggleModelCatalogPanel()">' +
          '<span class="mc-head-l"><span>📦 모델 카탈로그 고급 설정 (custom/models.json)</span>' +
          '<span id="mcSrcBadge" class="gl-badge">로딩…</span></span>' +
          '<span id="mcChevron">' + (_mcOpen ? '▾' : '▸') + '</span>' +
        '</button>' +
        '<div id="mcBody" class="mc-body">' +
          '<div class="mc-hint">기본 카탈로그(<code>src/models.json</code>)에 얹히는 오버라이드입니다. ' +
          '<code>extra_models</code> 추가나 기존 <code>effort_contracts</code> · <code>agy_family_contracts</code> <b>축소(narrowing)</b>만 허용되며, ' +
          '안전 하한을 넓히거나 알 수 없는 키를 넣으면 저장 시 거부됩니다.</div>' +
          '<div id="mcWarnWrap"></div>' +
          '<textarea id="mcEditor" class="mc-ta" spellcheck="false" placeholder="{\n  &quot;version&quot;: 1,\n  &quot;extra_models&quot;: {},\n  &quot;effort_contracts&quot;: {}\n}"></textarea>' +
          '<div class="mc-actions">' +
            '<span id="mcMsg" class="mc-msg"></span>' +
            '<span class="gl-ed-btns">' +
              '<button type="button" class="gl-btn danger" onclick="resetModelCatalog()">기본값 복원</button>' +
              '<button type="button" class="gl-btn primary" onclick="saveModelCatalog()">카탈로그 저장</button>' +
            '</span>' +
          '</div>' +
        '</div>' +
      '</div>'
    );
  }

  async function initModelCatalogPanel() {
    const badge = document.getElementById('mcSrcBadge');
    const ta = document.getElementById('mcEditor');
    const warnWrap = document.getElementById('mcWarnWrap');
    if (!badge || !ta) return;
    try {
      const res = await _glGet('/api/model-catalog');
      if (!res.data || !res.data.ok) {
        badge.textContent = '오류';
        badge.className = 'gl-badge bad';
        return;
      }
      _mcState = res.data;
      const src = String(res.data.source || 'builtin');
      badge.textContent = src;
      badge.className = 'gl-badge ' + (src === 'custom' ? 'override' : '');
      if (warnWrap) {
        warnWrap.innerHTML = res.data.warning
          ? '<div class="gl-warn-banner">' + _glEsc(res.data.warning) + '</div>'
          : '';
      }
      const initial = res.data.custom != null ? res.data.custom : { version: 1, extra_models: {}, effort_contracts: {} };
      // defaultValue 도 맞춘다 — 페이지의 lookoutBusy 가 '불러온 뒤 고쳤나'를 이 값과 비교한다
      ta.value = ta.defaultValue = JSON.stringify(initial, null, 2);
    } catch (err) {
      badge.textContent = '로드 실패';
      badge.className = 'gl-badge bad';
    }
  }

  function toggleModelCatalogPanel() {
    _mcOpen = !_mcOpen;
    const panel = document.getElementById('mcPanel');
    const chev = document.getElementById('mcChevron');
    if (panel) panel.classList.toggle('open', _mcOpen);
    if (chev) chev.textContent = _mcOpen ? '▾' : '▸';
    if (_mcOpen && !_mcState) initModelCatalogPanel();
  }

  async function saveModelCatalog() {
    const ta = document.getElementById('mcEditor');
    const msg = document.getElementById('mcMsg');
    if (!ta) return;
    let parsed;
    try {
      parsed = JSON.parse(ta.value || '{}');
    } catch (e) {
      if (msg) {
        msg.className = 'mc-msg err';
        msg.textContent = 'JSON 파싱 오류: ' + e.message;
      }
      return;
    }
    if (msg) {
      msg.className = 'mc-msg';
      msg.textContent = '검증 및 저장 중…';
    }
    const res = await _glPost('/api/model-catalog', { action: 'save', data: parsed });
    if (!res.data.ok) {
      if (msg) {
        msg.className = 'mc-msg err';
        msg.textContent = '저장 거부: ' + (res.data.error || ('HTTP ' + res.status));
      }
      return;
    }
    _mcState = res.data;
    if (msg) {
      msg.className = 'mc-msg ok';
      msg.textContent = '저장 완료 (custom/models.json 적용됨)';
    }
    _glToast('모델 카탈로그를 저장했습니다', true);
    await initModelCatalogPanel();
    if (typeof window.load === 'function') await window.load();
  }

  async function resetModelCatalog() {
    const msg = document.getElementById('mcMsg');
    if (msg) {
      msg.className = 'mc-msg';
      msg.textContent = '기본값 복원 중…';
    }
    const res = await _glPost('/api/model-catalog', { action: 'reset' });
    if (!res.data.ok) {
      if (msg) {
        msg.className = 'mc-msg err';
        msg.textContent = '복원 실패: ' + (res.data.error || ('HTTP ' + res.status));
      }
      return;
    }
    _mcState = res.data;
    if (msg) {
      msg.className = 'mc-msg ok';
      msg.textContent = '기본 카탈로그로 복원되었습니다';
    }
    _glToast('모델 카탈로그를 기본값으로 복원했습니다', true);
    await initModelCatalogPanel();
    if (typeof window.load === 'function') await window.load();
  }

  /* ------------------------------------------------------------------
   * 3. Guidelines & Test Playground Modal
   * ------------------------------------------------------------------ */
  const GL_PERSP_LABELS = {
    security_auth: '보안 · 인증 · 환경설정',
    logic_state_async: '기능 · 상태 · 비동기 핵심 결함',
    domain_spec: '도메인 정책 · 스펙 대조',
    skill_instruction_docs: '스킬 · 지침 문서',
    ui_a11y_compat: 'UI · 플랫폼 핵심 사용성 결함',
    structure_refactor: '아키텍처 · 계약 경계 · 복잡도',
    test_only: '테스트 보강 · 단언 검증',
    text_only: '단순 텍스트 · 번역 · 문서',
    large_pr: '대형 PR 핵심 경로 우선 검토',
  };

  const GL_FILE_LABELS = {
    '00-core/scope-and-blocking.md': '1. 스코프 · 입증 책임 · 차단 등급',
    '00-core/dedupe-and-ledger.md': '2. 원장(Ledger) · 중복 방지 · 증분 리뷰',
    '00-core/output-schema.md': '3-1. 출력 JSON 스키마 (표준)',
    '00-core/output-schema-converge.md': '3-2. 출력 JSON 스키마 (심층 수렴)',
    '00-core/verification-and-closure.md': '4. 검증 · 3갈래 판정 · 회신 처리 원칙',
    '00-core/author-response-protocol.md': '5. 작성자 PR 리뷰 대응 프로토콜',
    '20-engines/claude.md': 'Claude 도구 사용법',
    '20-engines/codex.md': 'Codex 도구 사용법',
    '20-engines/agy.md': 'AGY 도구 사용법',
    '30-stages/review-lens.md': '사전 리뷰 렌즈 브리프 (Macro-First)',
    '30-stages/handler-merge.md': '다중 슬롯 후보 병합 판정',
    '30-stages/verify.md': '반증 검증기 (Verifier)',
    '30-stages/closure.md': '기존 지적 해소 판정 (Closure)',
    'policy.override.json': '정책 오버라이드 (트리거 · 예산 · 관점 설정)',
  };

  const GL_CORE_ORDER = [
    '00-core/scope-and-blocking.md',
    '00-core/dedupe-and-ledger.md',
    '00-core/output-schema.md',
    '00-core/output-schema-converge.md',
    '00-core/verification-and-closure.md',
    '00-core/author-response-protocol.md',
  ];

  function _glBoardCards() {
    if (typeof DATA !== 'undefined' && Array.isArray(DATA)) return DATA;
    if (typeof window !== 'undefined' && Array.isArray(window.DATA)) return window.DATA;
    return [];
  }

  function _glPerspLabel(p) {
    if (!p) return '';
    if (GL_PERSP_LABELS[p.id]) return GL_PERSP_LABELS[p.id];
    if (p.heading) return p.heading;
    if (p.trigger_summary) return p.trigger_summary;
    return String(p.id || '');
  }

  function _glFileLabel(relPath, heading) {
    const p = String(relPath || '');
    if (GL_FILE_LABELS[p]) return GL_FILE_LABELS[p];
    const ov = GL.overview || {};
    const persps = Array.isArray(ov.perspectives) ? ov.perspectives : [];
    const hit = persps.find(function (item) {
      return (item.guideline || ('10-domains/' + item.id + '.md')) === p;
    });
    if (hit) return _glPerspLabel(hit);
    if (heading) return heading;
    const files = Array.isArray(ov.files) ? ov.files : [];
    const fhit = files.find(function (f) { return f.path === p; });
    if (fhit && fhit.heading) return fhit.heading;
    return p.replace(/^[^/]+\//, '');
  }

  const GL = {
    open: false,
    overview: null,
    activePath: '00-core/scope-and-blocking.md',
    fileData: null,
    drafts: {},        // relPath -> unsaved string
    viewMode: 'view',  // 'view' | 'edit' | 'diff'
    showNewForm: false,
    targetMode: 'pr',  // 'pr' | 'diff'
    selectedCardId: '',
    inlineTitle: '',
    inlineDiff: '',
    includeDrafts: true,
    engine: '',
    previewRes: null,
    previewBusy: false,
    testRun: null,
    testStarting: false, // 시작 요청이 응답하기 전 — 이때는 testRun·run_id 가 아직 없다
    pollTimer: null,
    sideScrollTop: 0,
    pgScrollTop: 0,
  };

  function _captureModalScroll() {
    const modal = document.getElementById('modal');
    if (!modal || typeof modal.querySelector !== 'function') return;
    const side = modal.querySelector('.gl-side');
    if (side) GL.sideScrollTop = side.scrollTop;
    const pg = modal.querySelector('.gl-pg');
    if (pg) GL.pgScrollTop = pg.scrollTop;
  }

  function _clearTestPoll() {
    if (GL.pollTimer) {
      clearInterval(GL.pollTimer);
      GL.pollTimer = null;
    }
  }

  function closeGuidelinesModal() {
    _clearTestPoll();
    GL.open = false;
  }

  async function openGuidelinesModal() {
    if (typeof window.closeDiag === 'function') window.closeDiag();
    _clearTestPoll();
    GL.open = true;
    GL.sideScrollTop = 0;
    GL.pgScrollTop = 0;
    const ov = document.getElementById('ov');
    const modal = document.getElementById('modal');
    if (!ov || !modal) return;
    modal.className = 'modal mflex glmodal';
    ov.classList.add('show');
    modal.innerHTML =
      '<div class="mhead"><div class="mhead-simple">' +
        '<h3>📝 리뷰 지침 · 관점 편집 &amp; 플레이그라운드</h3>' +
        '<button type="button" class="mclose" title="닫기 (ESC)" onclick="closeM()">✕</button>' +
      '</div></div>' +
      '<div class="mbody" style="padding:20px;color:var(--muted)">지침 목록을 불러오는 중…</div>';

    const res = await _glGet('/api/guidelines');
    if (!res.data || !res.data.ok) {
      modal.innerHTML =
        '<div class="mhead"><div class="mhead-simple">' +
          '<h3>📝 리뷰 지침</h3><button type="button" class="mclose" onclick="closeM()">✕</button>' +
        '</div></div>' +
        '<div class="mbody" style="padding:20px;color:var(--bad)">불러오기 실패: ' +
          _glEsc(res.data && res.data.error ? res.data.error : ('HTTP ' + res.status)) +
        '</div>';
      return;
    }
    GL.overview = res.data;
    const cards = _glBoardCards();
    const hasSelected = GL.selectedCardId && cards.some(function (c) {
      return String(c.id) === String(GL.selectedCardId);
    });
    if (!hasSelected) {
      GL.selectedCardId = cards.length ? String(cards[0].id) : '';
    }
    await _loadGuidelineFile(GL.activePath);
    _renderGuidelinesModal();
  }

  async function _loadGuidelineFile(relPath) {
    GL.activePath = relPath;
    GL.viewMode = 'view';
    const res = await _glGet('/api/guidelines/file?path=' + encodeURIComponent(relPath));
    if (res.data && res.data.ok) {
      GL.fileData = res.data;
    } else {
      GL.fileData = {
        ok: false,
        path: relPath,
        source: 'builtin',
        content: '',
        builtin_content: '',
        stage_tokens: null,
        error: (res.data && res.data.error) || ('HTTP ' + res.status),
      };
    }
  }

  function _currentEditorText() {
    if (Object.prototype.hasOwnProperty.call(GL.drafts, GL.activePath)) {
      return GL.drafts[GL.activePath];
    }
    return GL.fileData ? String(GL.fileData.content || '') : '';
  }

  function _lineDiffHtml(baseText, curText) {
    const a = String(baseText || '').split('\n');
    const b = String(curText || '').split('\n');
    if (baseText === curText) {
      return '<span class="gl-diff-eq">(기본값과 동일합니다)</span>';
    }
    // Simple LCS / line diff (capped to avoid slow render on huge files)
    const maxLen = Math.max(a.length, b.length);
    const lines = [];
    if (a.length * b.length <= 160000) {
      const m = a.length, n = b.length;
      const dp = Array.from({ length: m + 1 }, () => new Uint16Array(n + 1));
      for (let i = m - 1; i >= 0; i--) {
        for (let j = n - 1; j >= 0; j--) {
          dp[i][j] = a[i] === b[j] ? dp[i + 1][j + 1] + 1 : Math.max(dp[i + 1][j], dp[i][j + 1]);
        }
      }
      let i = 0, j = 0;
      while (i < m && j < n) {
        if (a[i] === b[j]) {
          lines.push('<span class="gl-diff-eq">  ' + _glEsc(a[i]) + '</span>');
          i++; j++;
        } else if (dp[i + 1][j] >= dp[i][j + 1]) {
          lines.push('<span class="gl-diff-del">- ' + _glEsc(a[i]) + '</span>');
          i++;
        } else {
          lines.push('<span class="gl-diff-add">+ ' + _glEsc(b[j]) + '</span>');
          j++;
        }
      }
      while (i < m) { lines.push('<span class="gl-diff-del">- ' + _glEsc(a[i++]) + '</span>'); }
      while (j < n) { lines.push('<span class="gl-diff-add">+ ' + _glEsc(b[j++]) + '</span>'); }
    } else {
      for (let k = 0; k < maxLen; k++) {
        if (k < a.length && k < b.length && a[k] === b[k]) {
          lines.push('<span class="gl-diff-eq">  ' + _glEsc(a[k]) + '</span>');
        } else {
          if (k < a.length) lines.push('<span class="gl-diff-del">- ' + _glEsc(a[k]) + '</span>');
          if (k < b.length) lines.push('<span class="gl-diff-add">+ ' + _glEsc(b[k]) + '</span>');
        }
      }
    }
    return lines.join('');
  }

  function _renderSidebarHtml() {
    const ov = GL.overview || {};
    const perspectives = Array.isArray(ov.perspectives) ? ov.perspectives : [];
    const files = Array.isArray(ov.files) ? ov.files : [];

    const byPrefix = function (prefix) {
      return files.filter(function (f) { return String(f.path || '').indexOf(prefix) === 0; });
    };
    const coreFiles = byPrefix('00-core/').sort(function (a, b) {
      const ia = GL_CORE_ORDER.indexOf(a.path);
      const ib = GL_CORE_ORDER.indexOf(b.path);
      if (ia !== -1 && ib !== -1) return ia - ib;
      if (ia !== -1) return -1;
      if (ib !== -1) return 1;
      return String(a.path || '').localeCompare(String(b.path || ''));
    });
    const engineFiles = byPrefix('20-engines/');
    const stageFiles = byPrefix('30-stages/');
    const policyFiles = files.filter(function (f) { return f.path === 'policy.override.json'; });
    if (!policyFiles.length) {
      policyFiles.push({ path: 'policy.override.json', source: 'builtin' });
    }

    const fileBtn = function (f, shortName) {
      const p = f.path;
      const active = GL.activePath === p ? ' active' : '';
      const dirty = Object.prototype.hasOwnProperty.call(GL.drafts, p);
      const src = f.source || 'builtin';
      const title = _glFileLabel(p, f.heading);
      const sub = shortName || p;
      let badge = '';
      if (dirty) badge += '<span class="gl-badge warn">수정됨</span>';
      else if (src === 'override') badge += '<span class="gl-badge override">override</span>';
      else if (src === 'custom') badge += '<span class="gl-badge custom">custom</span>';
      return (
        '<button type="button" class="gl-item' + active + '" title="' + _glEscA(title + ' (' + p + ')') + '" onclick="glSelectFile(\'' + _glEscA(p) + '\')">' +
          '<span class="gl-item-meta">' +
            '<span class="gl-item-title">' + _glEsc(title) + '</span>' +
            '<span class="gl-item-sub">' + _glEsc(sub) + '</span>' +
          '</span>' +
          '<span class="gl-item-r">' + badge + '</span>' +
        '</button>'
      );
    };

    let perspHtml = '';
    perspectives.forEach(function (p) {
      const rel = p.guideline || ('10-domains/' + p.id + '.md');
      const active = GL.activePath === rel ? ' active' : '';
      const disabled = p.enabled === false ? ' disabled' : '';
      const dirty = Object.prototype.hasOwnProperty.call(GL.drafts, rel);
      const label = _glPerspLabel(p);
      const tip = label + ' (' + rel + ')' + (p.trigger_summary ? ' — ' + p.trigger_summary : '');
      let badge = '';
      if (dirty) badge = '<span class="gl-badge warn">수정됨</span>';
      else if (p.source === 'override') badge = '<span class="gl-badge override">ov</span>';
      else if (p.source === 'custom' || !p.is_builtin) badge = '<span class="gl-badge custom">custom</span>';
      perspHtml +=
        '<div class="gl-item' + active + disabled + '" title="' + _glEscA(tip) + '" onclick="glSelectFile(\'' + _glEscA(rel) + '\')">' +
          '<span class="gl-item-meta">' +
            '<span class="gl-item-title">' + _glEsc(label) + '</span>' +
            '<span class="gl-item-sub">' + _glEsc(p.id) + '</span>' +
          '</span>' +
          '<span class="gl-item-r">' + badge +
            '<button type="button" class="gl-toggle' + (p.enabled !== false ? ' on' : '') + '" ' +
              'title="' + (p.enabled !== false ? '관점 끄기' : '관점 켜기') + '" ' +
              'onclick="event.stopPropagation();glTogglePerspective(\'' + _glEscA(p.id) + '\',' + (p.enabled === false ? 'true' : 'false') + ')"></button>' +
          '</span>' +
        '</div>';
    });

    const newFormHtml = GL.showNewForm
      ? '<div class="gl-new-form">' +
          '<input id="glNewId" type="text" placeholder="관점 ID (예: payment_security)">' +
          '<input id="glNewGlobs" type="text" placeholder="path_globs (쉼표 구분, 예: **/pay/**)">' +
          '<input id="glNewPrefixes" type="text" placeholder="title_prefix (쉼표 구분, 선택)">' +
          '<input id="glNewSummary" type="text" placeholder="트리거 요약 (선택)">' +
          '<textarea id="glNewBody" rows="3" placeholder="## 관점 체크리스트\n- 핵심 검증 항목"></textarea>' +
          '<div class="gl-ed-btns">' +
            '<button type="button" class="gl-btn primary" onclick="glCreatePerspective()">생성</button>' +
            '<button type="button" class="gl-btn" onclick="glToggleNewForm(false)">취소</button>' +
          '</div>' +
        '</div>'
      : '';

    return (
      '<div class="gl-side">' +
        '<div>' +
          '<div class="gl-sec-h"><span>리뷰 관점 (' + perspectives.length + ')</span>' +
            '<button type="button" class="gl-btn" style="height:22px;padding:0 7px;font-size:11px" onclick="glToggleNewForm()">+ 새 관점</button>' +
          '</div>' +
          newFormHtml +
          '<div class="gl-list">' + perspHtml + '</div>' +
        '</div>' +
        '<div><div class="gl-sec-h"><span>핵심 계약</span></div><div class="gl-list">' +
          coreFiles.map(function (f) { return fileBtn(f, f.path.replace(/^00-core\//, '')); }).join('') +
        '</div></div>' +
        '<div><div class="gl-sec-h"><span>엔진별 도구 사용법</span></div>' +
          '<div class="gl-note">도구 사용법만 작성하세요. 리뷰 판정 기준은 핵심 계약에서 관리합니다.</div><div class="gl-list">' +
          engineFiles.map(function (f) { return fileBtn(f, f.path.replace(/^20-engines\//, '')); }).join('') +
        '</div></div>' +
        '<div><div class="gl-sec-h"><span>단계 지침</span></div><div class="gl-list">' +
          stageFiles.map(function (f) { return fileBtn(f, f.path.replace(/^30-stages\//, '')); }).join('') +
        '</div></div>' +
        '<div><div class="gl-sec-h"><span>정책 오버라이드</span></div><div class="gl-list">' +
          policyFiles.map(function (f) { return fileBtn(f, 'policy.override.json'); }).join('') +
        '</div></div>' +
      '</div>'
    );
  }

  function _glMdInline(escapedLine, allowLinks) {
    const canLink = allowLinks !== false;
    return String(escapedLine || '').replace(
      /`([^`]+)`|\[([^\]]+)\]\((https?:\/\/[^\s)]+)\)|\*\*((?:`[^`]+`|[^*`])+)\*\*|(^|[\s(])\*([^\s*][^*]*?[^\s*]|[^\s*])\*(?=[\s.,;:!?)]|$)/g,
      function (token, code, label, url, strong, emPrefix, em) {
        if (code !== undefined) return '<code>' + code + '</code>';
        if (strong !== undefined) return '<strong>' + _glMdInline(strong, canLink) + '</strong>';
        if (em !== undefined) return emPrefix + '<em>' + _glMdInline(em, canLink) + '</em>';
        if (!canLink) return token;
        return '<a href="' + url + '" target="_blank" rel="noopener noreferrer">' + _glMdInline(label, false) + '</a>';
      }
    );
  }

  function _glRenderDocumentHtml(raw, relPath) {
    const text = String(raw || '');
    if (String(relPath || '').endsWith('.json')) {
      return '<pre class="gl-md-code gl-json-view"><code>' + _glEsc(text) + '</code></pre>';
    }
    const lines = _glEsc(text).split('\n');
    const out = [];
    let i = 0;
    let inUl = false;
    let inOl = false;

    const closeLists = function () {
      if (inUl) { out.push('</ul>'); inUl = false; }
      if (inOl) { out.push('</ol>'); inOl = false; }
    };

    while (i < lines.length) {
      const rawLine = lines[i];
      const trimmed = rawLine.trim();

      if (!trimmed) {
        closeLists();
        i++;
        continue;
      }

      // Fenced code block
      if (/^```/.test(trimmed)) {
        closeLists();
        const codeLines = [];
        i++;
        while (i < lines.length && !/^```/.test(lines[i].trim())) {
          codeLines.push(lines[i]);
          i++;
        }
        if (i < lines.length) i++;
        out.push('<pre class="gl-md-code"><code>' + codeLines.join('\n') + '</code></pre>');
        continue;
      }

      // Heading (# .. ####)
      const hm = trimmed.match(/^(#{1,4})\s+(.+)$/);
      if (hm) {
        closeLists();
        const lvl = hm[1].length;
        out.push('<h' + lvl + '>' + _glMdInline(hm[2]) + '</h' + lvl + '>');
        i++;
        continue;
      }

      // Horizontal rule
      if (/^(?:---+|\*\*\*+|___+)$/.test(trimmed)) {
        closeLists();
        out.push('<hr>');
        i++;
        continue;
      }

      // Blockquote
      if (/^&gt;(?:\s|$)/.test(trimmed)) {
        closeLists();
        const qLines = [];
        while (i < lines.length && /^&gt;(?:\s|$)/.test(lines[i].trim())) {
          qLines.push(_glMdInline(lines[i].trim().replace(/^&gt;\s?/, '')));
          i++;
        }
        out.push('<blockquote>' + qLines.join('<br>') + '</blockquote>');
        continue;
      }

      // GFM pipe table
      if (trimmed.indexOf('|') === 0 && trimmed.lastIndexOf('|') === trimmed.length - 1 &&
          i + 1 < lines.length && /^\|[\s:-]+(?:\|[\s:-]+)*\|?$/.test(lines[i + 1].trim())) {
        closeLists();
        const splitRow = function (ln) {
          return ln.trim().replace(/^\||\|$/g, '').split('|').map(function (c) { return _glMdInline(c.trim()); });
        };
        const headCells = splitRow(lines[i]);
        i += 2;
        const bodyRows = [];
        while (i < lines.length && lines[i].trim().indexOf('|') === 0) {
          bodyRows.push(splitRow(lines[i]));
          i++;
        }
        out.push(
          '<table class="gl-md-table"><thead><tr>' +
          headCells.map(function (c) { return '<th>' + c + '</th>'; }).join('') +
          '</tr></thead><tbody>' +
          bodyRows.map(function (r) {
            return '<tr>' + r.map(function (c) { return '<td>' + c + '</td>'; }).join('') + '</tr>';
          }).join('') +
          '</tbody></table>'
        );
        continue;
      }

      // Unordered list
      const ulm = trimmed.match(/^[-*+]\s+(.+)$/);
      if (ulm) {
        if (inOl) { out.push('</ol>'); inOl = false; }
        if (!inUl) { out.push('<ul>'); inUl = true; }
        out.push('<li>' + _glMdInline(ulm[1]) + '</li>');
        i++;
        continue;
      }

      // Ordered list
      const olm = trimmed.match(/^\d+\.\s+(.+)$/);
      if (olm) {
        if (inUl) { out.push('</ul>'); inUl = false; }
        if (!inOl) { out.push('<ol>'); inOl = true; }
        out.push('<li>' + _glMdInline(olm[1]) + '</li>');
        i++;
        continue;
      }

      // Paragraph (join consecutive plain lines)
      closeLists();
      const pLines = [];
      while (i < lines.length) {
        const t = lines[i].trim();
        if (!t || /^```/.test(t) || /^#{1,4}\s+/.test(t) || /^(?:---+|\*\*\*+|___+)$/.test(t) ||
            /^&gt;(?:\s|$)/.test(t) || /^[-*+]\s+/.test(t) || /^\d+\.\s+/.test(t) ||
            (t.indexOf('|') === 0 && t.lastIndexOf('|') === t.length - 1)) {
          break;
        }
        pLines.push(_glMdInline(t));
        i++;
      }
      out.push('<p>' + pLines.join('<br>') + '</p>');
    }

    closeLists();
    return out.join('\n') || '<p class="gl-note">(내용이 비어 있습니다)</p>';
  }

  function _renderEditorHtml() {
    const fd = GL.fileData || { path: GL.activePath, source: 'builtin', content: '', builtin_content: '' };
    const curText = _currentEditorText();
    const isDirty = Object.prototype.hasOwnProperty.call(GL.drafts, GL.activePath) && curText !== String(fd.content || '');
    const src = fd.source || 'builtin';
    const srcClass = src === 'override' ? 'override' : (src === 'custom' ? 'custom' : '');
    const curPath = fd.path || GL.activePath;
    const edTitle = _glFileLabel(curPath);

    let tokensHtml = '';
    if (fd.stage_tokens) {
      const req = (fd.stage_tokens.required || []).map(function (t) {
        return '<span class="gl-tok req" title="필수 토큰">{' + _glEsc(t) + '}</span>';
      }).join('');
      const opt = (fd.stage_tokens.allowed || []).filter(function (t) {
        return (fd.stage_tokens.required || []).indexOf(t) === -1;
      }).map(function (t) {
        return '<span class="gl-tok" title="허용 토큰">{' + _glEsc(t) + '}</span>';
      }).join('');
      tokensHtml = '<div class="gl-tokens"><span>필수/허용 토큰:</span>' + req + opt + '</div>';
    }

    let bodyHtml;
    if (GL.viewMode === 'diff') {
      bodyHtml = '<div class="gl-diff">' + _lineDiffHtml(fd.builtin_content || '', curText) + '</div>';
    } else if (GL.viewMode === 'edit') {
      bodyHtml =
        '<textarea id="glTextarea" class="gl-textarea" spellcheck="false" oninput="glOnEdit(this.value)">' +
          _glEsc(curText) +
        '</textarea>';
    } else {
      bodyHtml = '<div class="gl-md-view">' + _glRenderDocumentHtml(curText, curPath) + '</div>';
    }

    return (
      '<div class="gl-ed-head">' +
        '<div style="display:flex;align-items:center;gap:7px;min-width:0;flex-wrap:wrap">' +
          '<span class="gl-ed-title">' + _glEsc(edTitle) + '</span>' +
          '<span class="gl-ed-path">' + _glEsc(curPath) + '</span>' +
          '<span class="gl-badge ' + srcClass + '">' + _glEsc(src) + '</span>' +
          (isDirty ? '<span class="gl-badge warn">미저장</span>' : '') +
        '</div>' +
        '<div class="gl-ed-btns">' +
          '<span class="gl-seg">' +
            '<button type="button" class="gl-btn' + (GL.viewMode === 'view' ? ' primary' : '') + '" onclick="glSetViewMode(\'view\')">👁 보기</button>' +
            '<button type="button" class="gl-btn' + (GL.viewMode === 'edit' ? ' primary' : '') + '" onclick="glSetViewMode(\'edit\')">✏️ 편집</button>' +
            '<button type="button" class="gl-btn' + (GL.viewMode === 'diff' ? ' primary' : '') + '" title="기본값과 비교" onclick="glSetViewMode(\'diff\')">비교</button>' +
          '</span>' +
          (src !== 'builtin'
            ? '<button type="button" class="gl-btn danger" onclick="glResetFile()">기본값 복원</button>'
            : '') +
          '<button type="button" class="gl-btn' + (GL.viewMode === 'edit' || isDirty ? ' primary' : '') + '" onclick="glSaveFile()">저장</button>' +
        '</div>' +
      '</div>' +
      tokensHtml +
      '<div id="glValBar" class="gl-valbar"></div>' +
      '<div class="gl-ed-wrap">' + bodyHtml + '</div>'
    );
  }

  function _glShortHash(h) {
    const s = String(h || '').trim();
    return s ? s.slice(0, 12) : '-';
  }

  function _glDomainLabel(raw) {
    const s = String(raw || '').trim();
    if (!s) return '';
    if (GL_PERSP_LABELS[s]) return GL_PERSP_LABELS[s];
    const ov = GL.overview || {};
    const persps = Array.isArray(ov.perspectives) ? ov.perspectives : [];
    const hit = persps.find(function (item) {
      return item.id === s || (item.guideline || ('10-domains/' + item.id + '.md')) === s;
    });
    if (hit) return _glPerspLabel(hit);
    const fl = _glFileLabel(s);
    if (fl && fl !== s) return fl;
    return s.replace(/^10-domains\//, '').replace(/\.md$/, '');
  }

  function _renderPreviewResultHtml() {
    const p = GL.previewRes;
    if (!p) {
      return '<div class="gl-note">0-LLM 프리뷰는 LLM 호출 없이 티어 분류·매칭 관점·슬롯·프롬프트 예산을 즉시 확인합니다.</div>';
    }
    if (!p.ok) {
      const errs = Array.isArray(p.validation) && p.validation.length
        ? p.validation.map(function (v) { return '[' + (v.severity || 'error') + '] ' + (v.message || v.code || ''); }).join('\n')
        : (p.error || '프리뷰 실패');
      return '<div class="gl-valbar show err">' + _glEsc(errs) + '</div>';
    }
    const cls = p.classification || {};
    const dom = p.domains || {};
    const firstPrompt = Array.isArray(p.prompts) && p.prompts.length ? p.prompts[0] : {};
    const chars = Number(firstPrompt.chars || 0);
    const budget = Number(firstPrompt.budget || 12000) || 12000;
    const pct = Math.min(100, Math.round((chars / budget) * 100));
    const fillCls = pct >= 95 ? 'bad' : (pct >= 80 ? 'warn' : '');

    const incList = Array.isArray(dom.included) ? dom.included : [];
    const disList = Array.isArray(dom.disabled) ? dom.disabled : [];
    const omitList = [].concat(dom.omitted_by_cap || [], dom.omitted_by_budget || []);

    const domainsInc = incList.map(function (d) {
      return '<span class="gl-chip good" title="' + _glEscA(d) + '">' + _glEsc(_glDomainLabel(d)) + '</span>';
    }).join('');
    const domainsDis = disList.map(function (d) {
      return '<span class="gl-chip warn" title="' + _glEscA(d) + '">' + _glEsc(_glDomainLabel(d)) +
        '<span class="gl-chip-tag">off</span></span>';
    }).join('');
    const domainsOmit = omitList.map(function (d) {
      return '<span class="gl-chip bad" title="' + _glEscA(d) + '">' + _glEsc(_glDomainLabel(d)) +
        '<span class="gl-chip-tag">생략</span></span>';
    }).join('');
    const domCountBits = [];
    if (incList.length) domCountBits.push('포함 ' + incList.length);
    if (disList.length) domCountBits.push('꺼짐 ' + disList.length);
    if (omitList.length) domCountBits.push('생략 ' + omitList.length);

    const diffSum = p.builtin_diff_summary || {};
    const diffBits = [];
    if (diffSum.tier_changed) diffBits.push('티어 변경');
    if (diffSum.domains_added && diffSum.domains_added.length) diffBits.push('관점 +' + diffSum.domains_added.join(','));
    if (diffSum.domains_removed && diffSum.domains_removed.length) diffBits.push('관점 -' + diffSum.domains_removed.join(','));
    if (diffSum.prompt_chars_delta) {
      const d = diffSum.prompt_chars_delta;
      diffBits.push('프롬프트 ' + (d > 0 ? '+' : '') + d + '자');
    }

    const slotsHtml = (p.resolved_slots || []).map(function (s) {
      const engRaw = String(s.engine || '').toLowerCase();
      const engCls = (engRaw === 'claude' || engRaw === 'codex' || engRaw === 'agy') ? (' gl-eng-' + engRaw) : '';
      return (
        '<span class="gl-slot-chip">' +
          '<span class="gl-slot-eng' + engCls + '">' + _glEsc(s.engine || '-') + '</span>' +
          '<span class="gl-slot-model">' + _glEsc(s.model || s.slot || '') + '</span>' +
          (s.effort ? '<span class="gl-slot-eff">' + _glEsc(s.effort) + '</span>' : '') +
        '</span>'
      );
    }).join('');

    const valHtml = (p.validation || []).map(function (v) {
      return '<div class="gl-pv-val-item ' + (v.severity === 'error' ? 'err' : 'warn') + '">' +
        '[' + _glEsc(v.severity) + '] ' + _glEsc(v.message || v.code || '') + '</div>';
    }).join('');

    const fullHash = String(p.guidelines_hash || '');
    const shortHash = _glShortHash(fullHash);
    const tierTip = cls.tier_reason ? ('티어 사유: ' + cls.tier_reason) : '';

    return (
      '<div class="gl-pg-card gl-pv-card">' +
        '<div class="gl-pv-head">' +
          '<span class="gl-badge override" title="' + _glEscA(tierTip) + '">티어 · ' + _glEsc(cls.tier || '-') + '</span>' +
          '<span class="gl-pv-hash" title="' + _glEscA(fullHash ? ('전체 해시: ' + fullHash) : '') + '">#' + _glEsc(shortHash) + '</span>' +
        '</div>' +
        (diffBits.length
          ? '<div class="gl-pv-diff">vs 기본값 · ' + _glEsc(diffBits.join(' · ')) + '</div>'
          : '') +
        '<div class="gl-pv-sec">' +
          '<div class="gl-pv-lbl"><span>포함 관점</span>' +
            (domCountBits.length ? '<span class="gl-pv-sub">' + _glEsc(domCountBits.join(' · ')) + '</span>' : '') +
          '</div>' +
          '<div class="gl-pv-chips">' +
            (domainsInc || domainsDis || domainsOmit ? (domainsInc + domainsDis + domainsOmit) : '<span class="gl-note">매칭된 도메인 관점 없음</span>') +
          '</div>' +
        '</div>' +
        '<div class="gl-pv-sec">' +
          '<div class="gl-pv-lbl"><span>배정 슬롯</span></div>' +
          '<div class="gl-pv-chips">' + (slotsHtml || '<span class="gl-note">배정된 슬롯 없음</span>') + '</div>' +
        '</div>' +
        '<div class="gl-pv-sec">' +
          '<div class="gl-pv-meter-head">' +
            '<span class="gl-pv-lbl" style="margin:0">프롬프트 크기</span>' +
            '<span class="gl-pv-meter-val">' +
              chars.toLocaleString() + ' / ' + budget.toLocaleString() + '자 ' +
              '<span class="gl-pv-pct ' + (fillCls || 'good') + '">(' + pct + '%)</span>' +
            '</span>' +
          '</div>' +
          '<div class="gl-meter"><div class="gl-meter-fill ' + fillCls + '" style="width:' + pct + '%"></div></div>' +
        '</div>' +
        (valHtml ? '<div class="gl-pv-val">' + valHtml + '</div>' : '') +
        '<details class="gl-pv-details"><summary>렌더링된 지침 프롬프트 보기</summary>' +
          '<pre class="gl-pre">' + _glEsc(firstPrompt.prompt || '') + '</pre>' +
        '</details>' +
      '</div>'
    );
  }

  function _renderTestResultHtml() {
    const run = GL.testRun;
    if (!run) return '';
    const status = String(run.status || 'starting');
    const isRunning = status === 'running' || status === 'starting';
    const cost = run.cost_estimate || {};

    const singleArm = run.arm || run.arm_b;
    let findingsHtml = '';
    if (run.comparison) {
      const cmp = run.comparison;
      const sum = cmp.summary || {};
      const lvlCount = Number(sum.level_changed != null ? sum.level_changed : (sum.changed || 0));
      findingsHtml +=
        '<div class="gl-pg-row">' +
          '<span class="gl-badge good">+' + Number(sum.added || 0) + ' 추가</span>' +
          '<span class="gl-badge bad">-' + Number(sum.removed || 0) + ' 제거</span>' +
          '<span class="gl-badge warn">~' + lvlCount + ' 등급 변경</span>' +
          '<span class="gl-badge">=' + Number(sum.unchanged || 0) + ' 동일</span>' +
        '</div>';
      const renderList = function (arr, cls, prefix) {
        return (arr || []).map(function (f) {
          const item = f.after || f;
          const loc = (item.file || '') + (item.line ? ':' + item.line : '');
          const sev = (f.from_level && f.to_level)
            ? (f.from_level + ' → ' + f.to_level)
            : (f.before && f.after ? ((f.before.severity || '') + ' → ' + (f.after.severity || '')) : (item.severity || ''));
          return (
            '<div class="gl-finding-row ' + cls + '">' +
              '<div><b>' + _glEsc(prefix + ' [' + sev + '] ' + loc) + '</b></div>' +
              '<div style="color:var(--muted)">' + _glEsc(item.title || item.message || '') + '</div>' +
            '</div>'
          );
        }).join('');
      };
      findingsHtml +=
        renderList(cmp.added, 'added', '+') +
        renderList(cmp.removed, 'removed', '-') +
        renderList(cmp.level_changed || cmp.changed, 'changed', '~') +
        renderList(cmp.unchanged, 'unchanged', '=');
    } else if (singleArm && Array.isArray(singleArm.findings)) {
      findingsHtml += '<div style="font-size:12px;font-weight:650">발견된 지적 (' + singleArm.findings.length + '건)</div>';
      findingsHtml += singleArm.findings.map(function (f) {
        const loc = (f.file || '') + (f.line ? ':' + f.line : '');
        return (
          '<div class="gl-finding-row unchanged">' +
            '<div><b>[' + _glEsc(f.severity || '') + '] ' + _glEsc(loc) + '</b></div>' +
            '<div style="color:var(--muted)">' + _glEsc(f.title || f.message || '') + '</div>' +
          '</div>'
        );
      }).join('');
    }

    const estCalls = cost.estimated_llm_calls;
    const costLine = estCalls
      ? ('예상 LLM 호출: ' + _glEsc(estCalls.min + '~' + estCalls.max + '회') +
          (cost.needs_clone ? ' · 초기 clone 필요' : ''))
      : '';
    const phaseText = run.phase || run.progress || '';

    return (
      '<div class="gl-pg-card">' +
        '<div class="gl-pg-row" style="justify-content:space-between">' +
          '<span><b>샌드박스 실행</b> <span class="gl-badge ' +
            (status === 'done' ? 'good' : (status === 'failed' || status === 'cancelled' ? 'bad' : 'warn')) +
            '">' + _glEsc(status) + '</span></span>' +
          (isRunning
            ? '<button type="button" class="gl-btn danger" onclick="glCancelTest()">취소</button>'
            : '') +
        '</div>' +
        (costLine ? '<div class="gl-note">' + costLine + '</div>' : '') +
        (phaseText ? '<div class="gl-note">단계: ' + _glEsc(phaseText) + '</div>' : '') +
        (run.error ? '<div class="gl-valbar show err">' + _glEsc(run.error) + '</div>' : '') +
        findingsHtml +
        '<div class="gl-note">※ ' + _glEsc(cost.non_determinism_note || 'LLM 출력은 비결정적일 수 있어 1회 비교 결과는 참고용입니다. 샌드박스는 GitHub·운영 DB에 쓰지 않습니다.') + '</div>' +
      '</div>'
    );
  }

  function _glCardLabel(c, maxTitleLen) {
    if (!c) return '';
    const prNo = c.pr != null ? c.pr : c.pr_number;
    const repoFull = String(c.repo || '');
    const repoDisplay = maxTitleLen ? (repoFull.split('/').pop() || repoFull) : repoFull;
    const head = repoDisplay + (prNo !== '' && prNo != null ? ' #' + prNo : '');
    const rawTitle = String(c.title || '').trim();
    const titlePart = (maxTitleLen && rawTitle.length > maxTitleLen)
      ? rawTitle.slice(0, maxTitleLen - 1) + '…'
      : rawTitle;
    return [head, titlePart].filter(Boolean).join(' — ');
  }

  function _renderPlaygroundHtml() {
    const cards = _glBoardCards();
    const selectedCard = cards.find(function (c) { return String(c.id) === String(GL.selectedCardId); }) || cards[0] || null;
    const prOptions = cards.length
      ? cards.map(function (c) {
          const sel = String(c.id) === String(GL.selectedCardId) ? ' selected' : '';
          const shortLbl = _glCardLabel(c, 36);
          const fullLbl = _glCardLabel(c, 0);
          return '<option value="' + _glEscA(c.id) + '" title="' + _glEscA(fullLbl) + '"' + sel + '>' + _glEsc(shortLbl) + '</option>';
        }).join('')
      : '<option value="">보드에 PR이 없습니다</option>';

    const selectTitle = selectedCard ? _glCardLabel(selectedCard, 0) : '';
    const targetInputs = GL.targetMode === 'pr'
      ? '<div class="gl-pg-row"><select id="glPrSelect" title="' + _glEscA(selectTitle) + '" onchange="glSetCard(this.value)">' + prOptions + '</select></div>'
      : '<div class="gl-pg-row"><input id="glInlineTitle" type="text" placeholder="PR 제목 (예: feat: payment webhook)" value="' +
          _glEscA(GL.inlineTitle) + '" oninput="glSetInline(\'title\', this.value)"></div>' +
        '<textarea id="glInlineDiff" class="gl-pg-ta" placeholder="diff --git a/src/app.py b/src/app.py\n+ ..." ' +
          'oninput="glSetInline(\'diff\', this.value)">' + _glEsc(GL.inlineDiff) + '</textarea>';

    const draftCount = Object.keys(GL.drafts).length;

    return (
      '<div class="gl-pg">' +
        '<div class="gl-pg-card">' +
          '<div class="gl-pg-row" style="justify-content:space-between">' +
            '<b style="font-size:13px">🧪 테스트 플레이그라운드</b>' +
            '<div class="gl-ed-btns">' +
              '<button type="button" class="gl-btn' + (GL.targetMode === 'pr' ? ' primary' : '') + '" onclick="glSetTargetMode(\'pr\')">보드 PR</button>' +
              '<button type="button" class="gl-btn' + (GL.targetMode === 'diff' ? ' primary' : '') + '" onclick="glSetTargetMode(\'diff\')">직접 Diff</button>' +
            '</div>' +
          '</div>' +
          targetInputs +
          '<div class="gl-pg-row">' +
            '<label class="gl-pg-check"><input type="checkbox"' + (GL.includeDrafts ? ' checked' : '') +
              ' onchange="glSetIncludeDrafts(this.checked)"> 미저장 편집 내용(Draft' + (draftCount ? ' ' + draftCount + '건' : '') + ') 포함</label>' +
            '<select style="flex:0 0 110px" onchange="glSetEngine(this.value)">' +
              '<option value=""' + (GL.engine === '' ? ' selected' : '') + '>기본 엔진</option>' +
              '<option value="claude"' + (GL.engine === 'claude' ? ' selected' : '') + '>Claude</option>' +
              '<option value="codex"' + (GL.engine === 'codex' ? ' selected' : '') + '>Codex</option>' +
              '<option value="agy"' + (GL.engine === 'agy' ? ' selected' : '') + '>AGY</option>' +
            '</select>' +
          '</div>' +
          '<div class="gl-ed-btns">' +
            '<button type="button" class="gl-btn primary"' + (GL.previewBusy ? ' disabled' : '') + ' onclick="glRunPreview()">🔍 0-LLM 프리뷰</button>' +
            '<button type="button" class="gl-btn"' + (GL.targetMode !== 'pr' || !GL.selectedCardId ? ' disabled title="보드 PR 선택 시 사용 가능"' : '') + ' onclick="glStartTest(false)">🧪 드라이런</button>' +
            '<button type="button" class="gl-btn purple"' + (GL.targetMode !== 'pr' || !GL.selectedCardId ? ' disabled title="보드 PR 선택 시 사용 가능"' : '') + ' onclick="glStartTest(true)">⚖️ A/B 비교</button>' +
          '</div>' +
        '</div>' +
        _renderPreviewResultHtml() +
        _renderTestResultHtml() +
      '</div>'
    );
  }

  function _renderGuidelinesModal() {
    if (!GL.open) return;
    const modal = document.getElementById('modal');
    if (!modal) return;
    _captureModalScroll();
    const ov = GL.overview || {};
    const warnBanner = ov.warning
      ? '<div class="gl-warn-banner" style="margin:8px 14px 0">' + _glEsc(ov.warning) + '</div>'
      : '';

    modal.innerHTML =
      '<div class="mhead"><div class="mhead-simple">' +
        '<div style="display:flex;align-items:center;gap:10px;flex-wrap:wrap">' +
          '<h3>📝 리뷰 지침 · 관점 편집 &amp; 플레이그라운드</h3>' +
          '<div class="gl-topmeta">' +
            '<span class="gl-badge ' + (ov.source === 'custom' ? 'override' : '') + '">source: ' + _glEsc(ov.source || 'builtin') + '</span>' +
            '<span class="gl-badge" title="' + _glEscA(ov.guidelines_hash ? ('전체 해시: ' + ov.guidelines_hash) : '') + '">hash: ' + _glEsc(_glShortHash(ov.guidelines_hash)) + '</span>' +
            '<span class="gl-badge">overrides: ' + Number(ov.override_count || 0) + '</span>' +
          '</div>' +
        '</div>' +
        '<button type="button" class="mclose" title="닫기 (ESC)" onclick="closeM()">✕</button>' +
      '</div></div>' +
      warnBanner +
      '<div class="gl-shell">' +
        '<div class="gl-col">' + _renderSidebarHtml() + '</div>' +
        '<div class="gl-col">' + _renderEditorHtml() + '</div>' +
        '<div class="gl-col">' + _renderPlaygroundHtml() + '</div>' +
      '</div>';

    if (typeof modal.querySelector === 'function') {
      const nextSide = modal.querySelector('.gl-side');
      if (nextSide) nextSide.scrollTop = GL.sideScrollTop || 0;
      const nextPg = modal.querySelector('.gl-pg');
      if (nextPg) nextPg.scrollTop = GL.pgScrollTop || 0;
    }
  }

  function _showValBar(kind, lines) {
    const bar = document.getElementById('glValBar');
    if (!bar) return;
    if (!lines || !lines.length) {
      bar.className = 'gl-valbar';
      bar.innerHTML = '';
      return;
    }
    bar.className = 'gl-valbar show ' + kind;
    bar.innerHTML = lines.map(function (l) { return '<div>' + _glEsc(l) + '</div>'; }).join('');
  }

  async function glSelectFile(relPath) {
    _captureModalScroll();
    await _loadGuidelineFile(relPath);
    _renderGuidelinesModal();
  }

  function glOnEdit(val) {
    GL.drafts[GL.activePath] = val;
  }

  function glSetViewMode(mode) {
    GL.viewMode = (mode === 'edit' || mode === 'diff') ? mode : 'view';
    _renderGuidelinesModal();
    if (GL.viewMode === 'edit') {
      const ta = document.getElementById('glTextarea');
      if (ta && typeof ta.focus === 'function') ta.focus();
    }
  }

  function glToggleDiff() {
    glSetViewMode(GL.viewMode === 'diff' ? 'view' : 'diff');
  }

  function glToggleNewForm(force) {
    GL.showNewForm = typeof force === 'boolean' ? force : !GL.showNewForm;
    _renderGuidelinesModal();
  }

  async function glSaveFile() {
    const content = _currentEditorText();
    const res = await _glPost('/api/guidelines/file', {
      action: 'save',
      path: GL.activePath,
      content: content,
    });
    if (!res.data.ok) {
      const issues = Array.isArray(res.data.validation)
        ? res.data.validation.map(function (i) { return '[' + (i.severity || 'error') + '] ' + (i.message || i.code || ''); })
        : [res.data.error || ('HTTP ' + res.status)];
      _showValBar('err', issues);
      return;
    }
    delete GL.drafts[GL.activePath];
    if (res.data.overview) {
      GL.overview = res.data.overview;
      const files = Array.isArray(GL.overview.files) ? GL.overview.files : [];
      if (!files.some(function (f) { return f.path === GL.activePath; })) {
        GL.activePath = '00-core/scope-and-blocking.md';
      }
    }
    await _loadGuidelineFile(GL.activePath);
    _renderGuidelinesModal();
    const warns = (res.data.validation || []).map(function (i) { return '[warning] ' + (i.message || i.code || ''); });
    _showValBar(warns.length ? 'warn' : 'ok', warns.length ? warns : ['저장 완료: ' + GL.activePath]);
    _glToast('지침을 저장했습니다: ' + GL.activePath, true);
  }

  async function glResetFile() {
    const res = await _glPost('/api/guidelines/file', {
      action: 'reset',
      path: GL.activePath,
    });
    if (!res.data.ok) {
      _showValBar('err', [res.data.error || ('HTTP ' + res.status)]);
      return;
    }
    delete GL.drafts[GL.activePath];
    if (res.data.overview) {
      GL.overview = res.data.overview;
      const files = Array.isArray(GL.overview.files) ? GL.overview.files : [];
      if (!files.some(function (f) { return f.path === GL.activePath; })) {
        GL.activePath = '00-core/scope-and-blocking.md';
      }
    }
    await _loadGuidelineFile(GL.activePath);
    _renderGuidelinesModal();
    _showValBar('ok', ['기본값으로 복원했습니다: ' + GL.activePath]);
    _glToast('기본값으로 복원했습니다', true);
  }

  async function glTogglePerspective(pid, enabled) {
    const res = await _glPost('/api/guidelines/file', {
      action: 'perspective',
      id: pid,
      enabled: !!enabled,
    });
    if (!res.data.ok) {
      _glToast('관점 토글 실패: ' + (res.data.error || ('HTTP ' + res.status)), false);
      return;
    }
    if (res.data.overview) GL.overview = res.data.overview;
    _renderGuidelinesModal();
    _glToast('관점 "' + pid + '" ' + (enabled ? '활성화됨' : '비활성화됨'), true);
  }

  async function glCreatePerspective() {
    const idEl = document.getElementById('glNewId');
    const globsEl = document.getElementById('glNewGlobs');
    const prefEl = document.getElementById('glNewPrefixes');
    const sumEl = document.getElementById('glNewSummary');
    const bodyEl = document.getElementById('glNewBody');
    const pid = idEl ? idEl.value.trim() : '';
    const splitCsv = function (el) {
      return el ? el.value.split(',').map(function (s) { return s.trim(); }).filter(Boolean) : [];
    };
    const payload = {
      action: 'perspective',
      id: pid,
      enabled: true,
      path_globs: splitCsv(globsEl),
      title_prefix: splitCsv(prefEl),
      trigger_summary: sumEl ? sumEl.value.trim() : '',
      content: (bodyEl && bodyEl.value.trim()) ? bodyEl.value : ('# ' + pid + '\n\n- 핵심 리뷰 체크포인트\n'),
    };
    const res = await _glPost('/api/guidelines/file', payload);
    if (!res.data.ok) {
      _showValBar('err', [res.data.error || '관점 생성 실패']);
      return;
    }
    GL.showNewForm = false;
    if (res.data.overview) GL.overview = res.data.overview;
    await _loadGuidelineFile('10-domains/' + pid + '.md');
    GL.viewMode = 'edit';
    _renderGuidelinesModal();
    _glToast('새 관점 "' + pid + '"을 생성했습니다', true);
  }

  function glSetTargetMode(mode) {
    GL.targetMode = mode === 'diff' ? 'diff' : 'pr';
    _renderGuidelinesModal();
  }
  function glSetCard(id) { GL.selectedCardId = id; }
  function glSetInline(k, v) {
    if (k === 'title') GL.inlineTitle = v;
    else GL.inlineDiff = v;
  }
  function glSetIncludeDrafts(checked) { GL.includeDrafts = !!checked; }
  function glSetEngine(v) { GL.engine = v; }

  async function glRunPreview() {
    GL.previewBusy = true;
    _renderGuidelinesModal();
    const payload = {
      engine: GL.engine || null,
      draft_files: GL.includeDrafts && Object.keys(GL.drafts).length ? GL.drafts : null,
    };
    if (GL.targetMode === 'pr' && GL.selectedCardId) {
      payload.card_id = Number(GL.selectedCardId);
    } else {
      payload.title = GL.inlineTitle || 'Preview PR';
      payload.diff_text = GL.inlineDiff || '';
    }
    const res = await _glPost('/api/guidelines/preview', payload);
    GL.previewBusy = false;
    GL.previewRes = res.data;
    _renderGuidelinesModal();
  }

  async function glStartTest(compare) {
    if (GL.targetMode !== 'pr' || !GL.selectedCardId) {
      _glToast('샌드박스 테스트는 보드 PR을 선택해야 실행할 수 있습니다', false);
      return;
    }
    _clearTestPoll();
    const payload = {
      card_id: Number(GL.selectedCardId),
      compare: !!compare,
      engine: GL.engine || null,
      draft_files: GL.includeDrafts && Object.keys(GL.drafts).length ? GL.drafts : null,
    };
    let res;
    GL.testStarting = true;
    try { res = await _glPost('/api/guidelines/test/start', payload); } finally { GL.testStarting = false; }
    if (!res.data.ok) {
      _glToast('테스트 시작 실패: ' + (res.data.error || ('HTTP ' + res.status)), false);
      GL.testRun = { status: 'failed', error: res.data.error || ('HTTP ' + res.status) };
      _renderGuidelinesModal();
      return;
    }
    GL.testRun = res.data;
    _renderGuidelinesModal();
    const runId = res.data.run_id;
    if (runId) {
      GL.pollTimer = setInterval(async function () {
        if (!GL.open) { _clearTestPoll(); return; }
        const st = await _glGet('/api/guidelines/test?run_id=' + encodeURIComponent(runId));
        if (st.data && st.data.ok) {
          GL.testRun = st.data;
          if (st.data.status !== 'running' && st.data.status !== 'starting') {
            _clearTestPoll();
          }
          _renderGuidelinesModal();
        }
      }, 2000);
    }
  }

  async function glCancelTest() {
    if (!GL.testRun || !GL.testRun.run_id) return;
    await _glPost('/api/guidelines/test/cancel', { run_id: GL.testRun.run_id });
    _clearTestPoll();
    const st = await _glGet('/api/guidelines/test?run_id=' + encodeURIComponent(GL.testRun.run_id));
    if (st.data && st.data.ok) GL.testRun = st.data;
    _renderGuidelinesModal();
  }

  // Export globals used by dashboard.py inline handlers and onclick attributes
  window.renderConfigWarningsHtml = renderConfigWarningsHtml;
  window.renderModelCatalogMount = renderModelCatalogMount;
  window.initModelCatalogPanel = initModelCatalogPanel;
  window.toggleModelCatalogPanel = toggleModelCatalogPanel;
  window.saveModelCatalog = saveModelCatalog;
  window.resetModelCatalog = resetModelCatalog;
  window.openGuidelinesModal = openGuidelinesModal;
  window.closeGuidelinesModal = closeGuidelinesModal;
  window.glSelectFile = glSelectFile;
  window.glOnEdit = glOnEdit;
  window.glSetViewMode = glSetViewMode;
  window.glToggleDiff = glToggleDiff;
  window.glToggleNewForm = glToggleNewForm;
  window.glSaveFile = glSaveFile;
  window.glResetFile = glResetFile;
  // 페이지의 lookoutBusy 가 묻는다 — 초안·직접 Diff 는 창을 닫거나 모드를 바꿔 입력칸이 사라져도 이 페이지에만 남는다
  window.glBusy = function () {
    // 창을 닫으면 상태 조회가 멈춰 status 가 'running' 에 굳는다 — 아직 조회 중인 실행만 센다
    const s = GL.pollTimer && GL.testRun && GL.testRun.status;
    return Object.keys(GL.drafts).length > 0 || !!(GL.inlineTitle.trim() || GL.inlineDiff.trim()) ||
      GL.testStarting || s === 'running' || s === 'starting';
  };
  window.glTogglePerspective = glTogglePerspective;
  window.glCreatePerspective = glCreatePerspective;
  window.glSetTargetMode = glSetTargetMode;
  window.glSetCard = glSetCard;
  window.glSetInline = glSetInline;
  window.glSetIncludeDrafts = glSetIncludeDrafts;
  window.glSetEngine = glSetEngine;
  window.glRunPreview = glRunPreview;
  window.glStartTest = glStartTest;
  window.glCancelTest = glCancelTest;
})();
