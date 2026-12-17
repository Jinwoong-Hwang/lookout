const LANES=__LANES__;
const UI_VERSION='__UI_VERSION__';
const AGENT_FEEDBACK_PROMPT=__FEEDBACK_PROMPT__;
// Slack 미연동 — 멘션 섹션 숨김. Slack 연결 시 true 로 바꾸면 부활.
const SHOW_MENTIONS=false;
// ── 테마 (시스템/라이트/다크) — 클릭 순환, localStorage 저장 ──
const THEME_KEY='lookout_theme';
const THEME_ORDER=['auto','light','dark'];
const THEME_LABEL={auto:'시스템',light:'라이트',dark:'다크'};
const THEME_ICON={
  auto:'<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><rect x="2" y="3" width="20" height="14" rx="2"/><line x1="8" y1="21" x2="16" y2="21"/><line x1="12" y1="17" x2="12" y2="21"/></svg>',
  light:'<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><circle cx="12" cy="12" r="4"/><path d="M12 2v2m0 16v2M4.93 4.93l1.41 1.41m11.32 11.32 1.41 1.41M2 12h2m16 0h2M6.34 17.66l-1.41 1.41M19.07 4.93l-1.41 1.41"/></svg>',
  dark:'<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M21 12.79A9 9 0 1 1 11.21 3 7 7 0 0 0 21 12.79z"/></svg>',
};
function themePref(){return localStorage.getItem(THEME_KEY)||'auto';}
function resolveTheme(p){return p==='auto'?(matchMedia('(prefers-color-scheme: dark)').matches?'dark':'light'):p;}
function isLight(){return resolveTheme(themePref())==='light';}
function renderThemeBtn(){const b=document.getElementById('themeBtn');if(!b)return;
  const p=themePref();b.innerHTML=THEME_ICON[p]||THEME_ICON.auto;
  b.title=`테마: ${THEME_LABEL[p]||p} (클릭하여 전환)`;}
// ── 일반 설정 (PR 갱신 주기 1~30분 · 브라우저 화면 새로고침 5/10/20/30초) ──
const UI_REFRESH_KEY='lookout_ui_refresh_sec';
const UI_REFRESH_OPTS=[5,10,20,30];
let SETTINGS={poller_interval_minutes:5,ui_refresh_seconds:5,last_poll:0,server_ts:0};
let SETTINGS_SYNC_AT=0;
let SETTINGS_DRAFT=null;
let LOAD_TIMER=null;
function initialUiRefreshSec(){
  const v=parseInt(localStorage.getItem(UI_REFRESH_KEY)||'5',10);
  return UI_REFRESH_OPTS.includes(v)?v:5;
}
let CURRENT_UI_SEC=initialUiRefreshSec();
function restartLoadTimer(sec){
  const s=UI_REFRESH_OPTS.includes(Number(sec))?Number(sec):5;
  CURRENT_UI_SEC=s;
  try{localStorage.setItem(UI_REFRESH_KEY,String(s));}catch(e){}
  if(LOAD_TIMER)clearInterval(LOAD_TIMER);
  LOAD_TIMER=setInterval(load,s*1000);
}
function pollRemainingSec(){
  const iv=Math.max(1,Math.min(30,Number(SETTINGS.poller_interval_minutes)||5))*60;
  const lp=Number(SETTINGS.last_poll)||0;
  if(!lp||!SETTINGS_SYNC_AT)return iv;
  const nowServer=(Number(SETTINGS.server_ts)||0)+(Date.now()/1000-SETTINGS_SYNC_AT);
  return Math.max(0,Math.ceil(iv-(nowServer-lp)));
}
function fmtPollCountdown(remSec){
  if(SETTINGS.polling||remSec<=0)return '갱신 중';
  if(remSec<=60)return remSec+'초';
  return Math.ceil(remSec/60)+'분';
}
const POLL_RING_C=2*Math.PI*10;
let POLL_LAST_PCT=-1;
function updatePollCountdownUI(){
  const iv=Math.max(1,Math.min(30,Number(SETTINGS.poller_interval_minutes)||5))*60;
  const rem=pollRemainingSec();
  const active=!!SETTINGS.polling||rem<=0;
  const pct=active?1:Math.min(1,Math.max(0,1-(rem/iv)));
  const ring=document.getElementById('pollRing');
  if(ring){
    if(POLL_LAST_PCT>0.5&&pct<0.15){
      ring.style.transition='none';
      ring.style.strokeDashoffset=String((POLL_RING_C*(1-pct)).toFixed(2));
      ring.getBoundingClientRect();
      ring.style.transition='';
    }else{
      ring.style.strokeDashoffset=String((POLL_RING_C*(1-pct)).toFixed(2));
    }
    POLL_LAST_PCT=pct;
  }
  const btn=document.getElementById('refreshBtn');
  if(btn&&!btn.disabled){
    btn.classList.toggle('busy',active);
    const ivMin=Number(SETTINGS.poller_interval_minutes)||5;
    const pctInt=Math.round(pct*100);
    btn.title=`지금 즉시 GitHub PR 동기화 · 자동 갱신 주기 ${ivMin}분 (${active?'갱신 중':`${pctInt}% · 남은 시간 ${fmtPollCountdown(rem)}`})`;
  }
  const mcd=document.getElementById('setPollNext');
  if(mcd)mcd.textContent=fmtPollCountdown(rem);
}
const RISK_SETTING_META=[
  {k:'min_file_churn',l:'파일 재수정 (회귀)',min:1,max:50,u:'회'},
  {k:'min_churn_turns',l:'재수정 턴 (회귀)',min:1,max:50,u:'턴'},
  {k:'min_review_turns',l:'리뷰 턴 (폭주)',min:1,max:50,u:'턴'},
  {k:'min_distinct_reviewers',l:'리뷰어 수 (폭주)',min:1,max:20,u:'명'},
  {k:'min_large_files',l:'변경 파일 (범위)',min:1,max:500,u:'개'},
  {k:'min_commits',l:'커밋 수 (범위)',min:1,max:200,u:'개'},
];
function settingsSaved(){
  const ov=SETTINGS.overrides||{};
  const def=SETTINGS.defaults||{};
  return {
    poller_interval_minutes:Number(SETTINGS.poller_interval_minutes)||5,
    ui_refresh_seconds:Number(SETTINGS.ui_refresh_seconds)||5,
    overrides:{
      ui_post_pause:Boolean(ov.ui_post_pause??def.ui_post_pause??false),
      max_concurrent_diagnostics:Number(ov.max_concurrent_diagnostics??def.max_concurrent_diagnostics??3),
      max_concurrent_digests:Number(ov.max_concurrent_digests??def.max_concurrent_digests??3),
      notify_enabled:ov.notify_enabled!==undefined?Boolean(ov.notify_enabled):(def.notify_enabled!==false),
      diagnostic_default_engine:String(ov.diagnostic_default_engine??def.diagnostic_default_engine??''),
      diagnostic_use_advanced_default:ov.diagnostic_use_advanced_default!==undefined?Boolean(ov.diagnostic_use_advanced_default):(def.diagnostic_use_advanced_default!==false),
      min_review_turns:Number(ov.min_review_turns??def.min_review_turns??5),
      min_commits:Number(ov.min_commits??def.min_commits??15),
      min_distinct_reviewers:Number(ov.min_distinct_reviewers??def.min_distinct_reviewers??3),
      min_file_churn:Number(ov.min_file_churn??def.min_file_churn??4),
      min_churn_turns:Number(ov.min_churn_turns??def.min_churn_turns??3),
      min_large_files:Number(ov.min_large_files??def.min_large_files??25),
      stale_pr_days:Number(ov.stale_pr_days??def.stale_pr_days??14),
      dormant_pr_days:Number(ov.dormant_pr_days??def.dormant_pr_days??30),
      hold_auto_review_stale_conflict:ov.hold_auto_review_stale_conflict!==undefined?Boolean(ov.hold_auto_review_stale_conflict):(def.hold_auto_review_stale_conflict!==false),
    },
  };
}
function settingsDirty(){return !!SETTINGS_DRAFT&&JSON.stringify(SETTINGS_DRAFT)!==JSON.stringify(settingsSaved());}
function openSettings(){
  closeDiag();
  SETTINGS_DRAFT=JSON.parse(JSON.stringify(settingsSaved()));
  renderSettingsModal();
  document.getElementById('ov').classList.add('show');
}
function setDraftVal(key,val){
  if(!SETTINGS_DRAFT)return;
  SETTINGS_DRAFT[key]=Number(val);
  renderSettingsModal();
}
function setDraftOv(key,val){
  if(!SETTINGS_DRAFT)return;
  SETTINGS_DRAFT.overrides[key]=val;
  renderSettingsModal();
}
function resetDraftOv(keys){
  if(!SETTINGS_DRAFT)return;
  const def=SETTINGS.defaults||{};
  for(const k of keys){
    if(Object.hasOwn(def,k))SETTINGS_DRAFT.overrides[k]=def[k];
  }
  renderSettingsModal();
}
function resetRiskOv(){resetDraftOv(RISK_SETTING_META.map(x=>x.k));}
function renderSettingsModal(){
  closeDiag();
  const m=document.getElementById('modal');
  m.className='modal mflex rdmodal';
  const d=SETTINGS_DRAFT||settingsSaved();
  const ov=d.overrides;
  const def=SETTINGS.defaults||{};
  const src=SETTINGS.sources||{};
  const saf=SETTINGS.safety||{};
  const isOv=k=>Object.hasOwn(def,k)?(ov[k]!==def[k]):(src[k]==='override');
  const srcBadge=k=>isOv(k)?'<span class="set-src ov">덮어씀</span>':'<span class="set-src">config</span>';
  const pollOpts=Array.from({length:30},(_,i)=>i+1)
    .map(v=>`<option value="${v}"${d.poller_interval_minutes===v?' selected':''}>${v}분${v===5?' (기본)':''}</option>`).join('');
  const pollPresets=[1,3,5,10,15,30].map(v=>`<button type="button" class="set-pill${d.poller_interval_minutes===v?' on':''}" onclick="setDraftVal('poller_interval_minutes',${v})">${v}분</button>`).join('');
  const uiBtns=UI_REFRESH_OPTS.map(v=>`<button type="button" class="set-pill${d.ui_refresh_seconds===v?' on':''}" onclick="setDraftVal('ui_refresh_seconds',${v})">${v}초${v===5?' (기본)':''}</button>`).join('');
  const diagConcBtns=[1,2,3].map(v=>`<button type="button" class="set-pill${ov.max_concurrent_diagnostics===v?' on':''}" onclick="setDraftOv('max_concurrent_diagnostics',${v})">${v}개${v===(def.max_concurrent_diagnostics??3)?' (기본)':''}</button>`).join('');
  const digConcBtns=[1,2,3,4,5].map(v=>`<button type="button" class="set-pill${ov.max_concurrent_digests===v?' on':''}" onclick="setDraftOv('max_concurrent_digests',${v})">${v}개${v===(def.max_concurrent_digests??3)?' (기본)':''}</button>`).join('');
  const diagEngOpts=[['','기본값'],['claude','Claude'],['codex','Codex'],['agy','Antigravity']]
    .map(([v,l])=>`<option value="${v}"${ov.diagnostic_default_engine===v?' selected':''}>${l}</option>`).join('');
  const effCmt=Boolean(saf.global_dry_run_comments)||ov.ui_post_pause;
  const effApp=Boolean(saf.global_dry_run_approve)||ov.ui_post_pause;
  const cmtLbl=ov.ui_post_pause?'⏸ 일시중지':(saf.global_dry_run_comments?'Dry-run (config)':'실전송 (config)');
  const appLbl=ov.ui_post_pause?'⏸ 일시중지':(saf.global_dry_run_approve?'Dry-run (config)':'실전송 (config)');
  const repos=(saf.repo_exceptions||[]);
  const repoRows=repos.length?`<div class="set-repos">${repos.map(r=>{
    const polLbl=r.comment_policy==='dry_run'?'comment_policy: dry_run':(r.comment_policy==='silent'?'silent':r.comment_policy);
    const appTxt=r.approval_allowed?'승인 허용':'승인 비허용';
    return `<div class="set-repo-row"><span class="set-repo-name">${esc(r.repo)}</span><span>${esc(r.profile_type)} · ${esc(polLbl)} · ${appTxt}</span></div>`;
  }).join('')}</div>`:'<div class="rdnow">저장소별 별도 dry-run 예외 없음 (모든 저장소가 전역 설정을 따름)</div>';
  const riskChanged=RISK_SETTING_META.some(x=>isOv(x.k));
  const riskInputs=RISK_SETTING_META.map(x=>`<label class="set-num"><span>${x.l} (${x.u})</span><input type="number" min="${x.min}" max="${x.max}" value="${ov[x.k]}" onchange="setDraftOv('${x.k}',Math.max(${x.min},Math.min(${x.max},parseInt(this.value,10)||${ov[x.k]})))"></label>`).join('');
  const lastTxt=SETTINGS.last_poll?new Date(SETTINGS.last_poll*1000).toLocaleTimeString('ko-KR',{hour12:false}):'기록 없음';
  const rdSummary=(RD&&RD.resolved)?rdLabel(RD.engine,RD.resolved[RD.engine]):'불러오는 중…';
  m.innerHTML=`<div class="mhead"><div class="mhead-simple"><h3>⚙️ 설정</h3><button type="button" class="mclose" title="닫기 (ESC)" onclick="closeM()">✕</button></div></div>
    <div class="mbody">
    <div class="rdlead">저장하면 프로세스 재시작 없이 대시보드·데몬·리뷰 흐름 진단에 즉시 반영됩니다.</div>
    <div class="rdeng on">
      <div class="rdhead" style="cursor:default"><span class="rdname">🛡️ 안전 · 외부 게시 상태</span>${srcBadge('ui_post_pause')}</div>
      <div class="set-badges">
        <span class="set-badge ${ov.ui_post_pause?'bad':(effCmt?'warn':'good')}">전역 댓글: ${cmtLbl}</span>
        <span class="set-badge ${ov.ui_post_pause?'bad':(effApp?'warn':'good')}">전역 승인: ${appLbl}</span>
      </div>
      ${repoRows}
      <div class="set-row">
        <button type="button" class="rcsw${ov.ui_post_pause?' on':''}" onclick="setDraftOv('ui_post_pause',${!ov.ui_post_pause})"><span class="track"><span class="knob"></span></span><span>외부 게시 일시중지 (긴급 정지)</span></button>
        ${isOv('ui_post_pause')?`<button type="button" class="set-reset" onclick="resetDraftOv(['ui_post_pause'])">기본값으로</button>`:''}
      </div>
      <div class="rdnow">일시중지를 켜면 모든 자동 댓글·승인이 즉시 DRYRUN으로 전환됩니다. 해제 시 config.json 설정으로 복귀하며, 실전송 전환은 config.json에서만 변경합니다.</div>
    </div>
    <div class="rdeng on">
      <div class="rdhead" style="cursor:default"><span class="rdname">🔎 리뷰 흐름 진단 · 동시 실행 및 기본값</span><span class="rdtag">최대 ${ov.max_concurrent_diagnostics}개 동시</span></div>
      <div class="set-row">
        <div class="set-pills">${diagConcBtns}</div>
        ${isOv('max_concurrent_diagnostics')?`<button type="button" class="set-reset" onclick="resetDraftOv(['max_concurrent_diagnostics'])">기본값으로</button>`:''}
      </div>
      <div class="set-row">
        <select onchange="setDraftOv('diagnostic_default_engine',this.value)">${diagEngOpts}</select>
        <button type="button" class="rcsw${ov.diagnostic_use_advanced_default?' on':''}" onclick="setDraftOv('diagnostic_use_advanced_default',${!ov.diagnostic_use_advanced_default})"><span class="track"><span class="knob"></span></span><span>고급 모델 우선 기본값</span></button>
      </div>
      <div class="rdnow">리뷰 흐름 진단 모달을 열 때 초기 선택값으로 적용됩니다. 동시 실행을 낮춰도 이미 실행 중인 진단은 끝까지 진행됩니다.</div>
    </div>
    <div class="rdeng on">
      <div class="rdhead" style="cursor:default"><span class="rdname">✨ 요약 · 통과 간극 대조 동시 실행</span><span class="rdtag">최대 ${ov.max_concurrent_digests}개 동시</span></div>
      <div class="set-row">
        <div class="set-pills">${digConcBtns}</div>
        ${isOv('max_concurrent_digests')?`<button type="button" class="set-reset" onclick="resetDraftOv(['max_concurrent_digests'])">기본값으로</button>`:''}
      </div>
      <div class="rdnow">여러 PR의 차단 지적 요약 및 통과 간극 대조를 동시에 실행할 최대 개수입니다 (각 PR은 독립 읽기 전용 환경으로 실행됩니다).</div>
    </div>
    <div class="rdeng on">
      <div class="rdhead" style="cursor:default"><span class="rdname">⚠️ 위험 신호 필터 임계값</span>${riskChanged?'<span class="set-src ov">덮어씀</span>':'<span class="set-src">config</span>'}</div>
      <div class="set-grid">${riskInputs}</div>
      <div class="rdnow">저장 즉시 다음 보드 갱신에서 4종 위험 필터를 재평가합니다 (GitHub 재조회 불필요). ${riskChanged?`<button type="button" class="set-reset" onclick="resetRiskOv()">임계값 기본값으로</button>`:''}</div>
    </div>
    <div class="rdeng on">
      <div class="rdhead" style="cursor:default"><span class="rdname">⏸ 방치 · 충돌 PR 보류 정책</span>${(isOv('stale_pr_days')||isOv('dormant_pr_days')||isOv('hold_auto_review_stale_conflict'))?'<span class="set-src ov">덮어씀</span>':'<span class="set-src">config</span>'}</div>
      <div class="set-grid">
        <label class="set-field"><span>방치 기준 (마지막 커밋, 일)</span><input type="number" min="1" max="180" value="${Number(ov.stale_pr_days)}" onchange="setDraftOv('stale_pr_days',Math.max(1,Math.min(180,parseInt(this.value,10)||14)))"></label>
        <label class="set-field"><span>장기 방치 (마지막 커밋, 일)</span><input type="number" min="7" max="365" value="${Number(ov.dormant_pr_days)}" onchange="setDraftOv('dormant_pr_days',Math.max(7,Math.min(365,parseInt(this.value,10)||30)))"></label>
      </div>
      <div class="set-row" style="margin-top:8px">
        <button type="button" class="rcsw${ov.hold_auto_review_stale_conflict?' on':''}" onclick="setDraftOv('hold_auto_review_stale_conflict',${!ov.hold_auto_review_stale_conflict})"><span class="track"><span class="knob"></span></span><span>충돌·방치 PR 자동 리뷰 보류 (triage 대기)</span></button>
        ${(isOv('stale_pr_days')||isOv('dormant_pr_days')||isOv('hold_auto_review_stale_conflict'))?`<button type="button" class="set-reset" onclick="resetDraftOv(['stale_pr_days','dormant_pr_days','hold_auto_review_stale_conflict'])">기본값으로</button>`:''}
      </div>
      <div class="rdnow">충돌(CONFLICTING/DIRTY) 또는 방치 일수를 넘긴 PR을 리뷰 대상 하단 보류 영역으로 분리하고 자동 리뷰 진입을 보류합니다.</div>
    </div>
    <div class="rdeng on">
      <div class="rdhead" style="cursor:default"><span class="rdname">🔔 데스크톱 알림</span>${srcBadge('notify_enabled')}</div>
      <div class="set-row">
        <button type="button" class="rcsw${ov.notify_enabled?' on':''}" onclick="setDraftOv('notify_enabled',${!ov.notify_enabled})"><span class="track"><span class="knob"></span></span><span>macOS 알림 사용</span></button>
        ${isOv('notify_enabled')?`<button type="button" class="set-reset" onclick="resetDraftOv(['notify_enabled'])">기본값으로</button>`:''}
      </div>
      <div class="rdnow">엔진 쿼터 소진·리뷰 중단 등 macOS 데스크톱 알림을 즉시 켜거나 끕니다.</div>
    </div>
    <div class="rdeng on">
      <div class="rdhead" style="cursor:default"><span class="rdname">🔄 PR 갱신 주기 (GitHub 폴링)</span><span class="rdtag">${d.poller_interval_minutes}분마다</span></div>
      <div class="set-row">
        <select onchange="setDraftVal('poller_interval_minutes',this.value)">${pollOpts}</select>
        <div class="set-pills">${pollPresets}</div>
      </div>
      <div class="rdnow">1분 단위 · 최대 30분 설정 가능 · 다음 자동 수집까지 <b id="setPollNext">${fmtPollCountdown(pollRemainingSec())}</b> (마지막 수집: ${esc(lastTxt)})</div>
    </div>
    <div class="rdeng on">
      <div class="rdhead" style="cursor:default"><span class="rdname">🖥 브라우저 화면 새로고침</span><span class="rdtag">${d.ui_refresh_seconds}초마다</span></div>
      <div class="set-row"><div class="set-pills">${uiBtns}</div></div>
      <div class="rdnow">로컬 DB 보드 상태를 주기적으로 다시 읽습니다 (GitHub API 미호출 · 기존 PR 상태 동기화는 백그라운드 30초 유지).</div>
    </div>
    <div class="rdeng">
      <div class="set-link">
        <div>
          <div class="rdname" style="font-size:13.5px">🤖 자동 리뷰 · 에이전트 설정</div>
          <div class="rdnow" style="margin:4px 0 0">현재 설정: <b>${esc(rdSummary)}</b></div>
        </div>
        <button type="button" onclick="openReviewDefaults()">에이전트 설정 열기 →</button>
      </div>
    </div>
    </div>
    <div class="mfoot rdfoot">
      <span class="rdhint">저장하면 프로세스 재시작 없이 즉시 반영됩니다.</span>
      <span class="rdbtns"><button onclick="closeM()">취소</button><button class="go" id="setSave"${settingsDirty()?'':' disabled'} onclick="saveSettings(event)">저장</button></span>
    </div>`;
}
async function saveSettings(e){e.stopPropagation();
  let j={};
  try{
    const r=await fetch('/api/settings',{method:'POST',headers:{'Content-Type':'application/json','X-Lookout-Action':'1'},body:JSON.stringify(SETTINGS_DRAFT)});
    j=await r.json();
  }catch(err){}
  if(!j.ok){showToast('설정을 저장하지 못했습니다',false);return;}
  try{
    const rs=await fetch('/api/settings');
    SETTINGS=await rs.json();
    SETTINGS_SYNC_AT=Date.now()/1000;
  }catch(err){}
  restartLoadTimer(SETTINGS.ui_refresh_seconds);
  updatePollCountdownUI();
  closeM();
  load();
  const paused=Boolean(SETTINGS.overrides&&SETTINGS.overrides.ui_post_pause);
  showToast(paused?'저장됨 — 외부 게시 일시중지 적용 중 ⏸':`저장됨 — PR 갱신 ${SETTINGS.poller_interval_minutes}분 · 화면 ${SETTINGS.ui_refresh_seconds}초`,false);
}
function applyTheme(){document.documentElement.setAttribute('data-theme',resolveTheme(themePref()));renderThemeBtn();}
function repaintBoard(){try{render();}catch(e){}}
function cycleTheme(){const o=THEME_ORDER;localStorage.setItem(THEME_KEY,o[(o.indexOf(themePref())+1)%o.length]);applyTheme();repaintBoard();}
matchMedia('(prefers-color-scheme: dark)').addEventListener('change',()=>{if(themePref()==='auto'){applyTheme();repaintBoard();}});
// 색 hex를 비율만큼 어둡게 (라이트모드에서 연한 pill 글자색을 진하게)
function darken(hex,f){const h=hex.replace('#','');const n=parseInt(h.length===3?h.split('').map(x=>x+x).join(''):h,16);
  return '#'+[(n>>16)&255,(n>>8)&255,n&255].map(x=>Math.round(x*f).toString(16).padStart(2,'0')).join('');}
// 상태/심각도/repo 색 pill 인라인 스타일 — 라이트모드는 글자색을 어둡게
function pill(c){return isLight()
  ? `background:${c}22;color:${darken(c,.5)};border:1px solid ${c}66`
  : `background:${c}22;color:${c};border:1px solid ${c}55`;}
function stripe(c){return isLight()?darken(c,.72):c;}  // 카드/finding 좌측 컬러 스트라이프
applyTheme();
let DATA=[];let FEEDBACK=[];let DEFERRED={summary:{},items:[]};let ISSUES=[];let AUTHORS=[];let VIEW='lane';let REPO='all';
let RESTORE_REPO=null; // 앱이 화면 프로세스를 갈아 끼울 때 넘긴 저장소 필터 — 데이터가 온 뒤 load() 가 되돌린다
let DEF_FILTER='all';
let LANE_SCROLL={};
// 엔진 가용성 — 초기엔 낙관적(true)으로 두고 /api/engines 응답으로 갱신
let ENGINES={claude:{installed:true,logged_in:true,ready:true},codex:{installed:true,logged_in:true,ready:true},agy:{installed:true,logged_in:true,ready:true}};
function engRegistered(e){
  if(e==='auto')return true;
  if(!RD||!RD.pool||!RD.pool[e])return e==='claude';
  return !!RD.pool[e].enabled;}
function engReady(e){
  if(e==='auto')return ['claude','codex','agy'].some(x=>engRegistered(x)&&ENGINES&&ENGINES[x]&&ENGINES[x].ready);
  return !!(ENGINES&&ENGINES[e]&&ENGINES[e].ready);}
let RD=null;       // /api/review-defaults — 자동 리뷰 기본값
let RD_DRAFT=null; // ⚙ 창을 연 동안 고치는 값 — 5초 새로고침이 덮지 않는다
let RD_CUSTOM={};  // 엔진별 모델 직접 입력 칸 — prompt() 는 Lookout.app(WKWebView)에서 안 뜬다
function engReason(e){
  if(e==='auto')return engReady('auto')?'':'사용 가능한 리뷰 엔진 없음';
  const s=ENGINES&&ENGINES[e];
  if(!s)return '상태 확인 중';
  if(!s.installed)return e+' CLI 미설치';
  if(!s.logged_in)return e+' 로그인 필요';
  return '';}
const STATUS_META={
  triage:{c:'#2dd4bf',ko:'리뷰 대상'}, intake:{c:'#60a5fa',ko:'대기열'},
  reviewing:{c:'#fbbf24',ko:'리뷰 중'}, verifying:{c:'#fbbf24',ko:'검증 중'},
  commenting:{c:'#fbbf24',ko:'마무리 중'}, commented:{c:'#4ade80',ko:'피드백 완료'},
  lgtm:{c:'#4ade80',ko:'승인 준비 중'}, approve_blocked:{c:'#a78bfa',ko:'승인 대기'},
  review_posting:{c:'#fbbf24',ko:'코멘트 게시 확인 중'}, approving:{c:'#a78bfa',ko:'승인 중'}, done:{c:'#6b7688',ko:'머지 대기'},
  failed:{c:'#fb7185',ko:'실패'}};
function smeta(s){return STATUS_META[s]||{c:'#6b7688',ko:s};}
function esc(s){return String(s??"").replace(/[&<>"']/g,c=>({"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;","'":"&#39;"}[c]))}
function repoShort(r){return (r||'').split('/')[1]||r;}
const REPO_COLORS=['#2dd4bf','#a78bfa','#fbbf24','#60a5fa','#4ade80','#fb7185'];
function repoColor(r){let h=0;for(const ch of (r||''))h=(h*31+ch.charCodeAt(0))>>>0;return REPO_COLORS[h%REPO_COLORS.length];}
const PR_CAT_ORDER=['hotfix','fix','feat','refactor','docs','chore','other'];
const PR_CAT_META={
  hotfix:{ic:'🚨',s:'핫픽스',l:'핫픽스 · 역머지',c:'#fb7185'},
  fix:{ic:'🐛',s:'수정',l:'버그 수정',c:'#fb923c'},
  feat:{ic:'✨',s:'기능',l:'기능 추가',c:'#38bdf8'},
  refactor:{ic:'🧹',s:'개선',l:'개선 · 리팩터링',c:'#a78bfa'},
  docs:{ic:'📄',s:'문서',l:'문서 · 기획',c:'#2dd4bf'},
  chore:{ic:'🔧',s:'설정',l:'설정 · 인프라',c:'#9fabbe'},
  other:{ic:'🔖',s:'기타',l:'기타',c:'#9fabbe'},
};
const PR_RISK_ORDER=['security','large','quick'];
const PR_RISK_META={
  security:{ic:'🛡️',s:'보안 민감',l:'보안 · 인증 민감',c:'#fb7185'},
  large:{ic:'📦',s:'대형 변경',l:'대형 변경',c:'#fbbf24'},
  quick:{ic:'⚡',s:'빠른 확인',l:'소규모 · 빠른 확인',c:'#4ade80'},
};
const PR_HEALTH_LABEL={
  regression_suspect:'회귀 의심', repeat_feedback:'반복 재지적',
  multi_reviewer_churn:'다중 리뷰어 폭주', scope_bloat:'범위 과대 미수렴',
};
let PR_CAT='all', PR_RISK='all', PR_TICKET='';
const PR_HEALTH=new Set();
function setPrHealth(risk){
  if(risk==='any'){
    if(PR_HEALTH.has('any'))PR_HEALTH.clear();
    else{PR_HEALTH.clear();PR_HEALTH.add('any');}
  }else{
    PR_HEALTH.delete('any');
    if(PR_HEALTH.has(risk))PR_HEALTH.delete(risk);else PR_HEALTH.add(risk);
  }
  renderInsightBar();render();
}
function prCatMeta(k){return PR_CAT_META[k]||PR_CAT_META.other;}
function prRiskMeta(k){return PR_RISK_META[k]||null;}
function isReviewBoardView(){return VIEW==='lane'||VIEW==='author';}
function setRepo(r){REPO=r;renderFilter();render();}
function setPrCat(cat){PR_CAT=(PR_CAT===cat?'all':cat);renderInsightBar();render();}
function setPrRisk(risk){PR_RISK=(PR_RISK===risk?'all':risk);renderInsightBar();render();}
function setPrTicket(e,tkt){
  if(e)e.stopPropagation();
  PR_TICKET=(PR_TICKET===tkt?'':tkt);
  if(document.getElementById('ov').classList.contains('show'))closeM();
  renderInsightBar();render();
}
function clearPrFilters(){PR_CAT='all';PR_RISK='all';PR_TICKET='';PR_HEALTH.clear();renderInsightBar();render();}
function isIssueView(){return VIEW==='epic'||VIEW==='due';}
function repoScopedPrs(){return REPO==='all'?DATA:DATA.filter(c=>c.repo===REPO);}
function viewData(){
  if(isIssueView())return REPO==='all'?ISSUES:ISSUES.filter(c=>c.repo===REPO);
  let list=repoScopedPrs();
  if(PR_CAT!=='all')list=list.filter(c=>((c.insights&&c.insights.category)||'other')===PR_CAT);
  if(PR_RISK!=='all')list=list.filter(c=>((c.insights&&c.insights.risk)||'normal')===PR_RISK);
  if(PR_HEALTH.size)list=list.filter(c=>(c.health_risks||[]).some(risk=>PR_HEALTH.has('any')||PR_HEALTH.has(risk)));
  if(PR_TICKET)list=list.filter(c=>Array.isArray(c.insights&&c.insights.tickets)&&c.insights.tickets.includes(PR_TICKET));
  return list;
}
function renderInsightBar(){
  const bar=document.getElementById('insightbar');
  if(!bar)return;
  if(!isReviewBoardView()||!DATA.length){bar.style.display='none';return;}
  const base=repoScopedPrs();
  if(!base.length){bar.style.display='none';return;}
  bar.style.display='';
  const catCounts={};
  const riskCounts={};
  base.forEach(c=>{
    const ins=c.insights||{};
    const ck=ins.category||'other';
    catCounts[ck]=(catCounts[ck]||0)+1;
    const rk=ins.risk||'normal';
    if(PR_RISK_META[rk])riskCounts[rk]=(riskCounts[rk]||0)+1;
  });
  if(PR_CAT!=='all'&&!catCounts[PR_CAT])PR_CAT='all';
  if(PR_RISK!=='all'&&!riskCounts[PR_RISK])PR_RISK='all';
  if(PR_TICKET&&!base.some(c=>Array.isArray(c.insights&&c.insights.tickets)&&c.insights.tickets.includes(PR_TICKET)))PR_TICKET='';

  let h='';
  PR_CAT_ORDER.forEach(k=>{
    const n=catCounts[k]||0;
    if(!n)return;
    const m=PR_CAT_META[k];
    const on=PR_CAT===k;
    h+=`<button type="button" class="ichip${on?' on':''}" onclick="setPrCat('${k}')" title="${escA(m.l)}만 보기">${m.ic} ${m.s} <b>${n}</b></button>`;
  });
  const availRisks=PR_RISK_ORDER.filter(k=>riskCounts[k]>0);
  if(availRisks.length){
    h+=`<span class="idiv"></span>`;
    availRisks.forEach(k=>{
      const m=PR_RISK_META[k];
      const on=PR_RISK===k;
      h+=`<button type="button" class="ichip${on?' on':''}" onclick="setPrRisk('${k}')" title="${escA(m.l)} 필터">${m.ic} ${m.s} <b>${riskCounts[k]}</b></button>`;
    });
  }
  const riskCards=base.filter(c=>(c.health_risks||[]).length).length;
  const healthChip=(k,label)=>`<button type="button" class="ichip${PR_HEALTH.has(k)?' on':''}" aria-pressed="${PR_HEALTH.has(k)}" onclick="setPrHealth('${k}')">${label}</button>`;
  h+='<span class="idiv"></span>'+healthChip('any','⚠️ 위험 신호 ('+riskCards+')');
  for(const [key,label] of Object.entries(PR_HEALTH_LABEL))h+=healthChip(key,label);
  if(PR_TICKET){
    h+=`<span class="idiv"></span><button type="button" class="ichip tkt" onclick="setPrTicket(event,'${escA(PR_TICKET)}')" title="티켓 필터 해제">🎫 ${esc(PR_TICKET)} ✕</button>`;
  }
  const hasFilter=(PR_CAT!=='all'||PR_RISK!=='all'||Boolean(PR_TICKET)||PR_HEALTH.size>0);
  if(hasFilter){
    h+=`<button type="button" class="ichip clr" onclick="clearPrFilters()" title="필터 초기화" aria-label="필터 초기화"><svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.1" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M13.013 3H2l8 9.46V19l4 2v-8.54l.9-1.055"/><path d="m22 3-5 5"/><path d="m17 3 5 5"/></svg></button>`;
  }
  bar.innerHTML=h;
}
function viewFeedbackData(){return REPO==='all'?FEEDBACK:FEEDBACK.filter(f=>f.repo===REPO);}
function viewDeferredItems(){const items=Array.isArray(DEFERRED.items)?DEFERRED.items:[];return REPO==='all'?items:items.filter(x=>x.repo===REPO);}
function filterSource(){return VIEW==='feedback'?FEEDBACK:VIEW==='deferred'?(Array.isArray(DEFERRED.items)?DEFERRED.items:[]):isIssueView()?ISSUES:DATA;}
function normalizeRepo(){const src=filterSource();if(REPO!=='all'&&!src.some(x=>x.repo===REPO))REPO='all';}
function renderFilter(){
  normalizeRepo();
  const src=filterSource();
  const repos=[...new Set(src.map(c=>c.repo))].sort();
  const bar=document.getElementById('filterbar');
  let h=`<button class="chip ${REPO==='all'?'on':''}" onclick="setRepo('all')">전체 <b>${src.length}</b></button>`;
  repos.forEach(r=>{const n=src.filter(c=>c.repo===r).length;const col=repoColor(r);
    const on=REPO===r;
    const onStyle=on?(isLight()?`background:${col}2e;color:${darken(col,.5)};border-color:${col}66`:`background:${col};color:#06101f;border-color:${col}`):'';
    h+=`<button class="chip ${on?'on':''}" style="${onStyle}" onclick="setRepo('${r}')"><span class="rdot" style="background:${col}"></span>${esc(repoShort(r))} <b>${n}</b></button>`;});
  bar.innerHTML=h;
  renderInsightBar();
}
const VIEW_TABS=[['tLane','lane'],['tAuthor','author'],['tFeedback','feedback'],['tDeferred','deferred'],['tEpic','epic'],['tDue','due'],['tRecap','recap']];
function setView(v){if(DIAG)closeM();VIEW=v;
  for(const [id,name] of VIEW_TABS)
    document.getElementById(id).classList.toggle('active',v===name);
  const rl=document.getElementById('refreshLbl');if(rl)rl.textContent=isIssueView()?'이슈 동기화':'PR 동기화';
  document.getElementById('filterbar').style.display=v==='recap'?'none':'';
  renderFilter();render();}
function renderSideCounts(){
  document.getElementById('cLane').textContent=DATA.length;
  document.getElementById('cAuthor').textContent=new Set(DATA.map(c=>c.author||'(unknown)')).size;
  document.getElementById('cFeedback').textContent=FEEDBACK.filter(f=>f.unread).length;
  const cDefEl=document.getElementById('cDeferred');
  if(cDefEl)cDefEl.textContent=Array.isArray(DEFERRED.items)?DEFERRED.items.length:0;
  document.getElementById('cEpic').textContent=ISSUES.length;
  document.getElementById('cDue').textContent=ISSUES.filter(c=>dueOf(c).date).length;
  document.getElementById('cRecap').textContent=
    ((RECAP.days||[]).find(d=>d.day===ymd(new Date()))||{}).count||0;
}
function forceRender(){render_();}
async function load(){
  const [rb,re,rf,rd,ri,ra,rs,rr,rst]=await Promise.all([fetch('/api/board'),fetch('/api/engines'),fetch('/api/feedback'),fetch('/api/deferred'),fetch('/api/issues'),fetch('/api/authors'),fetch('/api/recap'),fetch('/api/review-defaults'),fetch('/api/settings')]);
  // 서버가 새 화면 코드로 바뀌었으면(업데이트) 다시 불러온다 — 설정 창을 열어 둔 동안은 기다린다
  const uiv=rb.headers.get('X-Lookout-UI');
  if(uiv&&uiv!==UI_VERSION&&!document.getElementById('ov').classList.contains('show')){location.reload();return;}
  DATA=await rb.json();
  try{FEEDBACK=await rf.json();}catch(e){FEEDBACK=[];}
  try{DEFERRED=await rd.json();}catch(e){DEFERRED={summary:{},items:[]};}
  try{ISSUES=await ri.json();}catch(e){ISSUES=[];}
  try{AUTHORS=await ra.json();}catch(e){AUTHORS=[];}
  try{RECAP=await rs.json();}catch(e){RECAP={days:[]};}
  try{ENGINES=await re.json();}catch(e){}
  try{RD=await rr.json();}catch(e){}
  if(RESTORE_REPO){REPO=RESTORE_REPO;RESTORE_REPO=null;}
  try{
    const st=await rst.json();
    if(st&&st.poller_interval_minutes){
      SETTINGS=st;SETTINGS_SYNC_AT=Date.now()/1000;
      if(Number(st.ui_refresh_seconds)&&Number(st.ui_refresh_seconds)!==CURRENT_UI_SEC)
        restartLoadTimer(st.ui_refresh_seconds);
      updatePollCountdownUI();
    }
  }catch(e){}
  renderRdBtn();
  renderSideCounts();
  renderFilter();
  render();
  if(SHOW_MENTIONS)loadMentions();
}
const ENG_NAME={auto:'Auto',claude:'Claude',codex:'Codex',agy:'Agy'};
const RD_ENGINES=['codex','claude','agy'];
function rdLabel(e,o){
  if(e==='auto')return 'Auto · 티어별 자동';
  return [ENG_NAME[e]||e,(o&&o.model)||`${e} 기본`,o&&o.effort].filter(Boolean).join(' · ');}
// 헤더 버튼 — 자동 리뷰가 지금 무엇으로 도는지. 고른 엔진을 못 쓰면 ⚠ (준비된 다른 엔진으로 돈다)
function renderRdBtn(){const b=document.getElementById('rdBtn');if(!b||!RD||!RD.resolved)return;
  const e=RD.engine,ok=engReady(e);
  const txt=document.getElementById('rdBtnTxt');
  const html=`<b>${esc(rdLabel(e,RD.resolved[e]))}</b>${ok?'':' <span class="warn">⚠</span>'}`;
  if(txt)txt.innerHTML=html; else b.innerHTML=`🤖 자동 리뷰 ${html}`;
  b.title=ok?'자동 리뷰 기본값 — 엔진 · 모델 · effort'
    :`${ENG_NAME[e]||e} 를 지금 쓸 수 없습니다(${engReason(e)}) — 준비된 다른 엔진으로 리뷰합니다`;}
// 고른 codex 모델이 지원하는 effort — 'latest' 는 목록 1순위, '' 는 config.toml 모델
function rdCodexEfforts(model){const o=RD.options.codex;
  let slug=model==='latest'?((o.models[0]||{}).slug||''):model;
  if(!slug)slug=o.config.model||'';
  const m=o.models.find(x=>x.slug===slug);
  return m&&m.efforts.length?m.efforts:o.efforts;}
// 고른 모델이 지원하는 effort(codex · agy) — '' 는 그 CLI 기본(codex config.toml · agy 기본)
function rdEfforts(e,model){
  if(e==='codex')return rdCodexEfforts(model);
  const o=RD.options[e];
  if(e!=='agy')return o.efforts;
  let slug=model||'';
  if(!slug)slug=(o.config||{}).model||'';
  const m=(o.models||[]).find(x=>x&&typeof x==='object'&&x.slug===slug);
  if(m)return m.efforts;   // agy 목록의 모델은 가진 effort 만 — 없으면(Orchestrator) --effort 를 거부한다
  return o.efforts;}
function rdModelOpts(e,cur){
  if(e==='codex'){const o=RD.options.codex;const first=(o.models[0]||{}).slug;
    const opts=[['latest','최신 — 목록 1순위'+(first?` (${first})`:'')],
      ['','codex 기본 — config.toml'+(o.config.model?` (${o.config.model})`:'')],
      ...o.models.map(m=>[m.slug,m.slug])];
    if(cur&&!opts.some(([v])=>v===cur))opts.push([cur,cur+' (목록에 없음)']);
    return opts;}
  // agy 는 `agy models` 를 계열로 묶은 목록(models) — 아직 못 받았으면 프리셋(presets)으로 보완
  if(e==='agy'){const o=RD.options.agy||{},b=o.config||{};
    const now=[b.model,b.effort].filter(Boolean).join(' · ');
    const listed=(o.models||[]).length
      ?(o.models||[]).map(m=>typeof m==='string'?m:m.slug).filter(Boolean).filter(rdAgyOk)
      :(o.presets||[]).filter(rdAgyOk);
    const opts=[['','agy 기본'+(now?` (${now})`:'')],...listed.map(m=>[m,m])];
    if(cur&&!opts.some(([v])=>v===cur))opts.push([cur,cur+((o.models||[]).length?' (목록에 없음)':'')]);
    return [...opts,['__custom','직접 입력…']];}
  // claude 모델 목록 + 직접 입력
  const opts=RD.options[e].models.map(m=>[m,m]);
  if(cur&&!opts.some(([v])=>v===cur))opts.push([cur,cur]);
  return [...opts,['__custom','직접 입력…']];}
// 모델 effort 계약(서버 engines.MODEL_EFFORT_CONTRACT · AGY_FAMILY_CONTRACT 와 같은 값) —
// 저장할 수 없는 조합(예: Sol/max, Opus/max, Fable/max, Carbon-xhigh)은 선택지에서 뺀다.
const RD_AGY_SUFFIX=/-(low|medium|high|xhigh|max)$/;
function rdCodexSlug(model){const o=RD.options.codex;
  const slug=model==='latest'?((o.models[0]||{}).slug||''):model;
  return slug||o.config.model||'';}
function rdRunModel(e,model){return e==='codex'?rdCodexSlug(model):(model||'');}
function rdContract(e,model){const o=RD.options||{};
  if(e==='agy')return null;
  return (o.effort_contract||{})[rdRunModel(e,model)]||null;}
function rdAgyFamily(m){const f=(RD.options&&RD.options.agy_family_contract)||{};
  for(const p of Object.keys(f))if((m||'').startsWith(p))return [p,f[p]];
  return null;}
function rdAgyOk(m){const fam=rdAgyFamily(m);return !fam||fam[1].includes(m.slice(fam[0].length));}
function rdAgySuffix(m){return !!rdAgyFamily(m)||RD_AGY_SUFFIX.test(m||'');}
function rdClampEffort(e,model,eff){
  if(e==='agy')return rdAgySuffix(model)?'':eff;
  const allow=rdContract(e,model);
  if(!allow||!eff||allow.includes(eff))return eff;
  return allow.includes('high')?'high':allow[allow.length-1];}
function rdEffortOpts(e,model,guard){
  let list=typeof rdEfforts==='function'?rdEfforts(e,model):(e==='codex'?rdCodexEfforts(model):RD.options[e].efforts);
  if(!list.length)return [['','없음 — 이 모델은 effort 를 고르지 않습니다']];
  const cfg=(RD.options[e]||{}).config||{};
  let base=e==='codex'||(e==='agy'&&!model)?cfg.effort||'':'';
  const allow=guard?rdContract(e,model):null;
  if(allow){
    list=list.filter(x=>allow.includes(x));
    if(base&&!allow.includes(base))base=allow.includes('high')?'high':allow[allow.length-1];
  }
  return [['',base?`기본 (${base})`:(e==='codex'?'기본':'모델 기본')],...list.map(x=>[x,x])];}
// 기본 effort 선택기 — agy 접미사 모델이면 접미사가 effort 라 비활성. 직접 입력 중에도 이것만 다시 그린다.
function rdEffSel(e,cur,setter){
  if(e==='agy'&&rdAgySuffix(cur.model))return '<select disabled><option>모델 접미사로 결정</option></select>';
  return `<select onchange="${setter}('${e}.effort',this.value)">`
    +rdEffortOpts(e,cur.model,true).map(([val,t])=>`<option value="${escA(val)}"${val===cur.effort?' selected':''}>${esc(t)}</option>`).join('')+'</select>';}
// 고급 모델(엄격 감사 · 독립 검증) — effort 는 low/medium/high/xhigh (모델별 계약 제한), agy 는 모델 접미사가 effort
function rdDefaultAdv(){return JSON.parse(JSON.stringify((RD.options&&RD.options.advanced_defaults)||{
  claude:{enabled:false,model:'claude-fable-5-2',effort:'high'},
  codex:{enabled:false,model:'gpt-6.2-astra',effort:'high'},
  agy:{enabled:false,model:'gemini-4-carbon-high',effort:''}}));}
function rdAdvEfforts(e,model){const base=(RD.options&&RD.options.advanced_efforts)||['low','medium','high','xhigh'];
  const allow=e?rdContract(e,model):null;
  return allow?base.filter(x=>allow.includes(x)):base;}
function rdAdvAgyOk(m){
  // 알려진 계열(neon · carbon)은 접미사 정규식과 무관하게 계열 계약부터 본다(carbon-ultra · carbon-xhigh 제외)
  if(m&&m.startsWith('gemini-4-carbon-'))return /-(low|medium|high)$/.test(m)&&rdAgyOk(m);
  if(rdAgyFamily(m))return /-(medium|high|xhigh)$/.test(m)&&rdAgyOk(m);
  return !RD_AGY_SUFFIX.test(m)||/-(medium|high|xhigh)$/.test(m);}
function rdDefaultLight(){return JSON.parse(JSON.stringify((RD.options&&RD.options.light_defaults)||{
  claude:{enabled:false,model:'claude-sonnet-5-5',effort:'medium'},
  codex:{enabled:false,model:'gpt-6.2-sol',effort:'high'},
  agy:{enabled:false,model:'gemini-4-neon-medium',effort:''}}));}
function rdDefaultDeep(){return JSON.parse(JSON.stringify((RD.options&&RD.options.deep_defaults)||{
  claude:{enabled:false,model:'claude-opus-5-5',effort:'high'},
  codex:{enabled:false,model:'gpt-6.2-sol',effort:'xhigh'},
  agy:{enabled:false,model:'gemini-4-neon-high',effort:''}}));}
function rdAdvModelOpts(e,cur){
  let list;
  if(e==='claude')list=['claude-fable-5-2',...RD.options.claude.models];
  else if(e==='codex')list=['gpt-6.2-astra',...RD.options.codex.models.map(m=>m.slug)];
  else{const flat=[...(RD.options.agy.models||[]).flatMap(m=>typeof m==='string'?[m]:(m&&m.slug?(m.efforts&&m.efforts.length?m.efforts.map(ef=>`${m.slug}-${ef}`):[m.slug]):[])),...(RD.options.agy.presets||[])];
    list=['gemini-4-carbon-high','gemini-4-carbon-medium','gemini-4-carbon-low','gemini-4-neon-xhigh',...flat.filter(rdAdvAgyOk)];}
  const opts=[...new Set(list)].map(m=>[m,m]);
  if(cur&&!opts.some(([v])=>v===cur))opts.push([cur,cur+(e==='codex'?' (목록에 없음)':'')]);
  return e==='codex'?opts:[...opts,['__custom','직접 입력…']];}
function rdDeepModelOpts(e,cur){
  let list;
  if(e==='claude')list=['claude-opus-5-5',...RD.options.claude.models];
  else if(e==='codex')list=['gpt-6.2-sol',...RD.options.codex.models.map(m=>m.slug)];
  else{const flat=[...(RD.options.agy.models||[]).flatMap(m=>typeof m==='string'?[m]:(m&&m.slug?(m.efforts&&m.efforts.length?m.efforts.map(ef=>`${m.slug}-${ef}`):[m.slug]):[])),...(RD.options.agy.presets||[])];
    list=['gemini-4-neon-high','gemini-4-neon-xhigh','gemini-4-neon-medium','gemini-4-carbon-high','gemini-4-carbon-medium','gemini-4-carbon-low',...flat.filter(rdAdvAgyOk)];}
  const opts=[...new Set(list)].map(m=>[m,m]);
  if(cur&&!opts.some(([v])=>v===cur))opts.push([cur,cur+(e==='codex'?' (목록에 없음)':'')]);
  return e==='codex'?opts:[...opts,['__custom','직접 입력…']];}
function rdDeepEffSel(e,a){
  if(e==='agy'&&rdAgySuffix(a.model||''))return '<select disabled><option>모델 접미사로 결정</option></select>';
  return `<select onchange="rdDeepSet('${e}','effort',this.value)">`
    +rdAdvEfforts(e,a.model).map(x=>`<option value="${escA(x)}"${x===(a.effort||'high')?' selected':''}>${esc(x)}</option>`).join('')+'</select>';}
function rdDeepBlock(e){const a=(RD_DRAFT.deep||{})[e]||{enabled:false,model:'',effort:''};
  const ck=`deep-${e}`;
  const cur=RD_CUSTOM[ck]?'__custom':a.model;
  const msel=`<select onchange="rdDeepSet('${e}','model',this.value)">`
    +rdDeepModelOpts(e,a.model).map(([val,t])=>`<option value="${escA(val)}"${val===cur?' selected':''}>${esc(t)}</option>`).join('')+'</select>';
  return `<div class="rdax${a.enabled?'':' dis'}">
    <label class="rdax-lbl" title="심층 모델 사용 (고위험·대형 1차 리뷰 및 단일 심층 선택 · Fail-Closed)"><input type="checkbox"${a.enabled?' checked':''} onchange="rdDeepSet('${e}','enabled',this.checked)">심층</label>
    <div class="rdax-mod">${msel}${RD_CUSTOM[ck]
      ?`<input class="rdin" value="${escA(a.model)}" placeholder="모델 이름" spellcheck="false" oninput="rdDeepTyped('${e}',this.value)">`:''}</div>
    <div class="rdax-eff" id="rddeepeff-${e}">${rdDeepEffSel(e,a)}</div>
  </div>`;}
function rdDeepSet(e,k,v){const dp=RD_DRAFT.deep||(RD_DRAFT.deep=rdDefaultDeep());
  const a=dp[e]||(dp[e]={enabled:false,model:'',effort:''});const ck=`deep-${e}`;
  if(k==='enabled')a.enabled=!!v;
  else if(k==='model'&&v==='__custom')RD_CUSTOM[ck]=true;
  else if(k==='model'){RD_CUSTOM[ck]=false;a.model=v;}
  else if(k==='effort'&&rdAdvEfforts().includes(v))a.effort=v;
  rdAdvFix(e,a);
  renderRd();}
function rdDeepTyped(e,v){const a=RD_DRAFT.deep[e];a.model=v.trim();
  rdAdvFix(e,a);
  const w=document.getElementById('rddeepeff-'+e);if(w)w.innerHTML=rdDeepEffSel(e,a);
  const b=document.getElementById('rdSave');if(b)b.disabled=!rdDirty();}
function rdAdvEffSel(e,a){
  if(e==='agy'&&rdAgySuffix(a.model||''))return '<select disabled><option>모델 접미사로 결정</option></select>';
  return `<select onchange="rdAdvSet('${e}','effort',this.value)">`
    +rdAdvEfforts(e,a.model).map(x=>`<option value="${escA(x)}"${x===(a.effort||'high')?' selected':''}>${esc(x)}</option>`).join('')+'</select>';}
function rdAdvBlock(e){const a=(RD_DRAFT.advanced||{})[e]||{enabled:false,model:'',effort:''};
  const ck=`adv-${e}`;
  const cur=RD_CUSTOM[ck]?'__custom':a.model;
  const msel=`<select onchange="rdAdvSet('${e}','model',this.value)">`
    +rdAdvModelOpts(e,a.model).map(([val,t])=>`<option value="${escA(val)}"${val===cur?' selected':''}>${esc(t)}</option>`).join('')+'</select>';
  return `<div class="rdax${a.enabled?'':' dis'}">
    <label class="rdax-lbl" title="고급 모델 사용 (엄격 감사·독립 검증) — 사용 불가 시 임의 전환 없이 보류 (Fail-Closed)"><input type="checkbox"${a.enabled?' checked':''} onchange="rdAdvSet('${e}','enabled',this.checked)">고급</label>
    <div class="rdax-mod">${msel}${RD_CUSTOM[ck]
      ?`<input class="rdin" value="${escA(a.model)}" placeholder="모델 이름" spellcheck="false" oninput="rdAdvTyped('${e}',this.value)">`:''}</div>
    <div class="rdax-eff" id="rdadveff-${e}">${rdAdvEffSel(e,a)}</div>
  </div>`;}
function rdAdvFix(e,a){
  if(e==='agy'){if(rdAgySuffix(a.model||'')||!rdAdvEfforts().includes(a.effort))a.effort='';return;}
  const effs=rdAdvEfforts(e,a.model);
  if(!effs.includes(a.effort))a.effort=effs.includes('high')?'high':(effs[effs.length-1]||'high');}
function rdAdvSet(e,k,v){const adv=RD_DRAFT.advanced||(RD_DRAFT.advanced=rdDefaultAdv());
  const a=adv[e]||(adv[e]={enabled:false,model:'',effort:''});const ck=`adv-${e}`;
  if(k==='enabled')a.enabled=!!v;
  else if(k==='model'&&v==='__custom')RD_CUSTOM[ck]=true;
  else if(k==='model'){RD_CUSTOM[ck]=false;a.model=v;}
  else if(k==='effort'&&rdAdvEfforts().includes(v))a.effort=v;
  rdAdvFix(e,a);
  renderRd();}
// 직접 입력은 글자마다 다시 그리면 커서가 날아가므로 effort 선택기 · 저장 버튼만 고친다
function rdAdvTyped(e,v){const a=RD_DRAFT.advanced[e];a.model=v.trim();
  rdAdvFix(e,a);
  const w=document.getElementById('rdadveff-'+e);if(w)w.innerHTML=rdAdvEffSel(e,a);
  const b=document.getElementById('rdSave');if(b)b.disabled=!rdDirty();}
function rdLightModelOpts(e,cur){
  let list;
  if(e==='claude')list=['claude-sonnet-5-5',...RD.options.claude.models];
  else if(e==='codex')list=['gpt-6.2-sol',...RD.options.codex.models.map(m=>m.slug)];
  else{const flat=[...(RD.options.agy.models||[]).flatMap(m=>typeof m==='string'?[m]:(m&&m.slug?(m.efforts&&m.efforts.length?m.efforts.map(ef=>`${m.slug}-${ef}`):[m.slug]):[])),...(RD.options.agy.presets||[])];
    list=['gemini-4-neon-medium','gemini-4-neon-high','gemini-4-carbon-low',...flat.filter(rdAdvAgyOk)];}
  const opts=[...new Set(list)].map(m=>[m,m]);
  if(cur&&!opts.some(([v])=>v===cur))opts.push([cur,cur+(e==='codex'?' (목록에 없음)':'')]);
  return e==='codex'?opts:[...opts,['__custom','직접 입력…']];}
function rdLightEffSel(e,a){
  if(e==='agy'&&rdAgySuffix(a.model||''))return '<select disabled><option>모델 접미사로 결정</option></select>';
  return `<select onchange="rdLightSet('${e}','effort',this.value)">`
    +rdAdvEfforts(e,a.model).map(x=>`<option value="${escA(x)}"${x===(a.effort||'medium')?' selected':''}>${esc(x)}</option>`).join('')+'</select>';}
function rdLightBlock(e){const a=(RD_DRAFT.light||{})[e]||{enabled:false,model:'',effort:''};
  const ck=`light-${e}`;
  const cur=RD_CUSTOM[ck]?'__custom':a.model;
  const msel=`<select onchange="rdLightSet('${e}','model',this.value)">`
    +rdLightModelOpts(e,a.model).map(([val,t])=>`<option value="${escA(val)}"${val===cur?' selected':''}>${esc(t)}</option>`).join('')+'</select>';
  return `<div class="rdax${a.enabled?'':' dis'}">
    <label class="rdax-lbl" title="경량 모델 (댓글 요약·렌즈·완화 해석 등 보조 작업 전용 · 등록 에이전트 비율대로 분산)"><input type="checkbox"${a.enabled?' checked':''} onchange="rdLightSet('${e}','enabled',this.checked)">경량</label>
    <div class="rdax-mod">${msel}${RD_CUSTOM[ck]
      ?`<input class="rdin" value="${escA(a.model)}" placeholder="모델 이름" spellcheck="false" oninput="rdLightTyped('${e}',this.value)">`:''}</div>
    <div class="rdax-eff" id="rdlighteff-${e}">${rdLightEffSel(e,a)}</div>
  </div>`;}
function rdLightSet(e,k,v){const lt=RD_DRAFT.light||(RD_DRAFT.light=rdDefaultLight());
  const a=lt[e]||(lt[e]={enabled:false,model:'',effort:''});const ck=`light-${e}`;
  if(k==='enabled')a.enabled=!!v;
  else if(k==='model'&&v==='__custom')RD_CUSTOM[ck]=true;
  else if(k==='model'){RD_CUSTOM[ck]=false;a.model=v;}
  else if(k==='effort'&&rdAdvEfforts().includes(v))a.effort=v;
  rdAdvFix(e,a);
  renderRd();}
function rdLightTyped(e,v){const a=RD_DRAFT.light[e];a.model=v.trim();
  rdAdvFix(e,a);
  const w=document.getElementById('rdlighteff-'+e);if(w)w.innerHTML=rdLightEffSel(e,a);
  const b=document.getElementById('rdSave');if(b)b.disabled=!rdDirty();}
function rdDefaultPool(){return {claude:{enabled:true,weight:3},codex:{enabled:false,weight:6},agy:{enabled:false,weight:1}};}
function rdSaved(){return {engine:RD.engine,claude:RD.claude,codex:RD.codex,agy:RD.agy,pool:RD.pool||rdDefaultPool(),
  light:RD.light||rdDefaultLight(),deep:RD.deep||rdDefaultDeep(),advanced:RD.advanced||rdDefaultAdv()};}
function rdDirty(){return JSON.stringify(RD_DRAFT)!==JSON.stringify(rdSaved());}
function rdPoolTotal(pool){return ['claude','codex','agy'].reduce((s,e)=>s+(pool[e]&&pool[e].enabled?Math.max(0,Number(pool[e].weight)||0):0),0);}
function rdPoolSummary(pool){
  const tot=rdPoolTotal(pool);
  if(!tot)return '등록된 에이전트 없음';
  return ['codex','claude','agy'].filter(e=>pool[e]&&pool[e].enabled&&Number(pool[e].weight)>0)
    .map(e=>`${ENG_NAME[e]} ${Math.round(Number(pool[e].weight)*100/tot)}%`).join(' · ');}
function openReviewDefaults(){
  if(!RD||!RD.options){showToast('설정을 불러오는 중입니다 — 잠시 뒤 다시 눌러 주세요',false);return;}
  RD_DRAFT=JSON.parse(JSON.stringify(rdSaved()));
  // L6: 마이그레이션된 단일 기본 엔진이 미등록 상태면 저장이 막히지 않도록 auto로 보정
  if(RD_DRAFT.engine!=='auto'&&RD_DRAFT.pool&&RD_DRAFT.pool[RD_DRAFT.engine]&&!RD_DRAFT.pool[RD_DRAFT.engine].enabled)
    RD_DRAFT.engine='auto';
  RD_CUSTOM={};
  renderRd();document.getElementById('ov').classList.add('show');}
// 엔진 카드 — 등록 토글 + Auto 비율 + 모델 · effort.
function rdNow(e){const d=RD_DRAFT[e];const p=RD_DRAFT.pool[e]||{enabled:e==='claude',weight:1};
  if(!p.enabled)return '미등록 — Auto 모드 및 드롭다운에서 사용하지 않음';
  return RD[e].model===d.model&&RD[e].effort===d.effort
    ?`실제로 돌 모델: ${esc(rdLabel(e,RD.resolved[e]))}`:'바뀜 — 저장하면 다음 리뷰부터 적용';}
function rdCard(e){const d=RD_DRAFT,on=d.engine===e,ok=engReady(e),cur=d[e];
  const p=(d.pool&&d.pool[e])||{enabled:e==='claude',weight:1};
  const reg=!!p.enabled;
  const tot=rdPoolTotal(d.pool||rdDefaultPool());
  const pct=reg&&tot?Math.round((Number(p.weight)||0)*100/tot):0;
  const sel=(k,opts,v)=>`<select onchange="rdSet('${e}.${k}',this.value)">`
    +opts.map(([val,t])=>`<option value="${escA(val)}"${val===v?' selected':''}>${esc(t)}</option>`).join('')+'</select>';
  const tag=on?'<span class="rdtag">자동 리뷰</span>'
    :(ok?(reg?'':'<span class="rdstate">미등록</span>'):`<span class="rdstate">${esc(engReason(e))}</span>`);
  const cd=(RD.cooldowns||{})[e];
  const cdBadge=cd?`<span class="rdcool" title="${escA(cd.retry_hint?`쿼터 소진 · ${cd.retry_hint} 이후 복귀`:'쿼터 소진 · 임시 우회 중')}">⏳ 쿨다운 ${Math.max(1,Math.ceil((cd.remaining_seconds||60)/60))}분</span>`:'';
  const nowTxt=rdNow(e);
  const showNow=!reg||nowTxt.startsWith('바뀜');
  return `<div class="rdeng${on?' on':''}${ok?'':' off'}${reg?'':' unreg'}">
    <div class="rdtop">
      <label class="rdhead"><input type="radio" name="rdeng"${on?' checked':''}${ok&&reg?'':' disabled'} onchange="rdSet('engine','${e}')">
        <span class="rdname">${ENG_NAME[e]}</span></label>
      <label class="rdreg" title="${e==='claude'?'기본 에이전트':'선택 등록 에이전트'}"><input type="checkbox"${reg?' checked':''} onchange="rdPoolToggle('${e}',this.checked)">등록</label>
      <span class="rdw">비율 <input type="number" min="1" max="100" value="${Number(p.weight)||1}"${reg?'':' disabled'} oninput="rdPoolWeight('${e}',this.value)" onblur="this.value=RD_DRAFT.pool['${e}'].weight"><span class="rdpct" id="rdpct-${e}">${reg?pct+'%':'0%'}</span></span>
      ${cdBadge}${tag}
    </div>
    <div class="rdaxes">
      <div class="rdax">
        <span class="rdax-lbl std" title="표준 모델 (일상 PR · 기본 단일 리뷰)">표준</span>
        <div class="rdax-mod">${sel('model',rdModelOpts(e,cur.model),RD_CUSTOM[e]?'__custom':cur.model)}${RD_CUSTOM[e]
          ?`<input class="rdin" value="${escA(cur.model)}" placeholder="${e==='claude'?'예: claude-opus-5-5':'모델 이름'}" spellcheck="false" oninput="rdTyped('${e}',this.value)">`:''}</div>
        <div class="rdax-eff" id="rdeff-${e}">${rdEffSel(e,cur,'rdSet')}</div>
      </div>
      ${rdDeepBlock(e)}
      ${rdAdvBlock(e)}
      ${rdLightBlock(e)}
    </div>
    <div class="rdnow${nowTxt.startsWith('바뀜')?' dirty':''}" id="rdnow-${e}"${showNow?'':' hidden'}>${nowTxt}</div></div>`;}
function rdAutoCard(){const d=RD_DRAFT,on=d.engine==='auto';
  const pool=d.pool||rdDefaultPool();
  const ok=['claude','codex','agy'].some(x=>pool[x]&&pool[x].enabled&&ENGINES&&ENGINES[x]&&ENGINES[x].ready);
  const tag=on?'<span class="rdtag">자동 리뷰에 사용</span>'
    :(ok?'':`<span class="rdstate">사용 가능한 등록 에이전트 없음</span>`);
  return `<div class="rdeng${on?' on':''}${ok?'':' off'}">
    <label class="rdhead"><input type="radio" name="rdeng"${on?' checked':''}${ok?'':' disabled'} onchange="rdSet('engine','auto')">
      <span class="rdname">⚡ Auto (하이브리드)</span>${tag}</label>
    <div class="rdnow">등록된 에이전트 비율대로 균형 배정: <b id="rdPoolSum">${esc(rdPoolSummary(pool))}</b> (미등록 에이전트는 미사용)</div></div>`;}
function rdPoolToggle(e,checked){
  const pool=RD_DRAFT.pool;
  if(!checked){
    const others=['claude','codex','agy'].filter(x=>x!==e&&pool[x]&&pool[x].enabled);
    if(!others.length){showToast('최소 1개 에이전트는 등록되어 있어야 합니다',false);renderRd();return;}
    if(RD_DRAFT.engine===e)RD_DRAFT.engine='auto';
  }
  pool[e].enabled=!!checked;
  if(checked&&(!pool[e].weight||Number(pool[e].weight)<1))pool[e].weight=1;
  renderRd();}
function rdPoolWeight(e,v){
  const n=Math.max(1,Math.min(100,parseInt(v,10)||1));
  RD_DRAFT.pool[e].weight=n;
  const tot=rdPoolTotal(RD_DRAFT.pool);
  ['claude','codex','agy'].forEach(x=>{
    const el=document.getElementById('rdpct-'+x);
    if(el){const p=RD_DRAFT.pool[x];el.textContent=(p&&p.enabled&&tot)?Math.round((Number(p.weight)||0)*100/tot)+'%':'0%';}
  });
  const sum=document.getElementById('rdPoolSum');
  if(sum)sum.textContent=rdPoolSummary(RD_DRAFT.pool);
  const b=document.getElementById('rdSave');if(b)b.disabled=!rdDirty();}
function renderRd(){
  closeDiag();
  const m=document.getElementById('modal');
  m.className='modal mflex rdmodal';
  m.innerHTML=`<div class="mhead"><div class="mhead-simple"><h3>🤖 자동 리뷰 · 에이전트 설정</h3><button type="button" class="mclose" title="닫기 (ESC)" onclick="closeM()">✕</button></div></div>
    <div class="mbody">
    ${typeof renderConfigWarningsHtml==='function'?renderConfigWarningsHtml(RD):''}
    <div class="rdlead"><b>표준</b>(일상) · <b>심층</b>(고위험 1차) · <b>고급</b>(엄격 감사·검증, Fail-Closed) · <b>경량</b>(보조·요약)을 설정합니다. <b>Auto</b>는 비율대로 배정하며 쿼터 소진 엔진은 자동 우회합니다.</div>
    ${rdAutoCard()}
    ${RD_ENGINES.map(rdCard).join('')}
    ${typeof renderModelCatalogMount==='function'?renderModelCatalogMount():''}
    </div>
    <div class="mfoot rdfoot"><span class="rdhint">저장하면 다음에 시작하는 리뷰부터 적용됩니다. 이미 돌고 있는 리뷰는 시작할 때의 모델로 끝납니다.</span>
      <span class="rdbtns"><button onclick="closeM()">취소</button><button class="go" id="rdSave"${rdDirty()?'':' disabled'} onclick="saveRd(event)">저장</button></span></div>`;
  if(typeof initModelCatalogPanel==='function')initModelCatalogPanel();}
function rdSet(path,v){const d=RD_DRAFT;
  if(path==='engine'){d.engine=v;renderRd();return;}
  const [e,k]=path.split('.');
  if(k==='model'&&v==='__custom')RD_CUSTOM[e]=true;   // 지금 값을 채운 입력 칸을 편다
  else{if(k==='model')RD_CUSTOM[e]=false;d[e][k]=v;}
  if((e==='codex'||e==='agy')&&k==='model'&&d[e].effort&&!rdEfforts(e,d[e].model).includes(d[e].effort))
    d[e].effort='';  // 새 모델이 지원하지 않는 effort 는 기본으로
  d[e].effort=rdClampEffort(e,d[e].model,d[e].effort);  // 모델 계약(Sol high/xhigh 등)
  renderRd();}
// 직접 입력은 글자마다 다시 그리면 커서가 날아가므로 effort 선택기 · 저장 버튼 · 안내 줄만 고친다
function rdTyped(e,v){RD_DRAFT[e].model=v.trim();
  RD_DRAFT[e].effort=rdClampEffort(e,RD_DRAFT[e].model,RD_DRAFT[e].effort);
  const w=document.getElementById('rdeff-'+e);if(w)w.innerHTML=rdEffSel(e,RD_DRAFT[e],'rdSet');
  const n=document.getElementById('rdnow-'+e);
  if(n){const txt=rdNow(e);n.innerHTML=txt;n.classList.toggle('dirty',txt.startsWith('바뀜'));n.hidden=!txt.startsWith('바뀜');}
  const b=document.getElementById('rdSave');if(b)b.disabled=!rdDirty();}
async function saveRd(e){e.stopPropagation();
  let j={};
  try{const r=await fetch('/api/review-defaults',{method:'POST',headers:{'Content-Type':'application/json','X-Lookout-Action':'1'},body:JSON.stringify(RD_DRAFT)});j=await r.json();}catch(err){}
  if(!j.ok){showToast('저장하지 못했습니다 — 등록된 에이전트·모델 이름·비율(1~100)·고급 모델(effort low/medium/high/xhigh)을 확인하세요',false);return;}
  try{RD=await (await fetch('/api/review-defaults')).json();}catch(err){}
  renderRdBtn();closeM();load();
  showToast('저장됨 — 다음 리뷰부터 '+esc(rdLabel(RD.engine,RD.resolved[RD.engine])),false);}
// Triage 카드의 Split Button — 기본 1클릭은 Auto(하이브리드), ▾ 드롭다운에서 단일 엔진(Claude/Codex/Agy) 직접 선택
let SPLIT_OPEN_ID=null;
function ensureSplitMenu(){
  let m=document.getElementById('splitMenu');
  if(!m){m=document.createElement('div');m.id='splitMenu';m.className='splitmenu';document.body.appendChild(m);}
  return m;
}
function closeSplitMenu(){
  const m=document.getElementById('splitMenu');
  if(m){m.classList.remove('show');m.innerHTML='';}
  SPLIT_OPEN_ID=null;
}
function pickSplit(e,id,eng,tier){e.stopPropagation();closeSplitMenu();act(e,'start',id,eng,tier);}
function toggleSplit(e,id){
  e.stopPropagation();
  const m=ensureSplitMenu();
  if(SPLIT_OPEN_ID===id&&m.classList.contains('show')){closeSplitMenu();return;}
  const card=DATA.find(x=>x.id===id);
  const ap=card&&card.auto_preview;
  const autoSub=ap?`${formatTierLabelJS(ap.tier,false)} · ${ap.short_label} (예상)`:'하이브리드 · 티어별 자동';
  const ready=['claude','codex','agy'].filter(x=>engRegistered(x)&&engReady(x));
  const sub=eng=>{const o=RD&&RD.resolved&&RD.resolved[eng];
    return o?[o.model||`${eng} 표준`,o.effort].filter(Boolean).join(' · '):`${eng} 단일`;};
  const deepSub=eng=>{const o=RD&&RD.resolved_deep&&RD.resolved_deep[eng];
    return o&&o.enabled?[o.model,o.effort].filter(Boolean).join(' · '):'';};
  const advSub=eng=>{const o=RD&&RD.resolved_advanced&&RD.resolved_advanced[eng];
    return o&&o.enabled?[o.model,o.effort].filter(Boolean).join(' · '):'';};
  m.innerHTML=`<button class="sm-item" onclick="pickSplit(event,${id},'auto')">
      <span class="sm-name">⚡ Auto</span><span class="sm-sub">${esc(autoSub)}</span></button>
    <div class="sm-sep"></div>`
    +ready.map(eng=>{const dp=deepSub(eng),a=advSub(eng);
      return `<button class="sm-item" title="표준 모델 1개로만 리뷰·검증·closure 를 수행합니다" onclick="pickSplit(event,${id},'${eng}','base')">
      <span class="sm-name">${ENG_NAME[eng]} · 표준</span><span class="sm-sub">${esc(sub(eng))}</span></button>`
      +(dp?`<button class="sm-item" title="심층 모델 1개로만 리뷰·검증·closure 를 수행합니다" onclick="pickSplit(event,${id},'${eng}','deep')">
      <span class="sm-name">${ENG_NAME[eng]} · 심층</span><span class="sm-sub">${esc(dp)}</span></button>`:'')
      +(a?`<button class="sm-item" title="고급 모델 1개로만 리뷰·검증·closure 를 수행합니다" onclick="pickSplit(event,${id},'${eng}','advanced')">
      <span class="sm-name">${ENG_NAME[eng]} · 고급</span><span class="sm-sub">${esc(a)}</span></button>`:'');}).join('');
  showSplitMenu(e,id,m);
}
function showSplitMenu(e,id,m){
  m.classList.add('show');
  const rect=e.currentTarget.closest('.splitbtn').getBoundingClientRect();
  const mw=m.offsetWidth||230,mh=m.offsetHeight||160;
  let left=Math.min(rect.right-mw,window.innerWidth-mw-10);
  if(left<10)left=10;
  let top=rect.bottom+6;
  if(top+mh>window.innerHeight-10)top=Math.max(10,rect.top-mh-6);
  m.style.left=left+'px';m.style.top=top+'px';
  SPLIT_OPEN_ID=id;
}
document.addEventListener('click',()=>closeSplitMenu());
document.addEventListener('keydown',ev=>{if(ev.key==='Escape'){if(SPLIT_OPEN_ID!==null){closeSplitMenu();return;}if(document.getElementById('ov').classList.contains('show'))closeM();}});
function reviewButtons(id,ap,isHeld){
  const ready=['claude','codex','agy'].filter(x=>engRegistered(x)&&engReady(x));
  if(!ready.length)
    return `<div class="engnote">⚠️ 리뷰 엔진 미설정 — <code>claude</code>, <code>codex</code> 또는 <code>agy</code> CLI 로그인이 필요합니다.</div>`;
  const autoTip=ap
    ?`Auto 예상: ${ap.tier} — ${(ap.models||[]).join(' + ')||ap.short_label} (${ap.reason||''})`
    :'Auto (하이브리드) — PR 티어별 최적 모델 자동 선택';
  const mainLbl=isHeld?'리뷰 실행 (보류 PR)':'⚡ Auto 리뷰';
  return `<div class="rev"><div class="splitbtn">
    <button class="split-main" title="${escA(autoTip)}" onclick="act(event,'start',${id},'auto')">${mainLbl}</button>
    <button class="split-toggle" title="단일 모델 직접 선택 (Claude · Codex · Agy / 표준·심층·고급)" onclick="toggleSplit(event,${id})">▾</button>
  </div></div>`;
}
async function loadMentions(){
  const r=await fetch('/api/mentions');const M=await r.json();
  const wrap=document.getElementById('mentions');wrap.style.display='';
  const unread=M.filter(m=>m.status==='unread').length;
  let h=`<h2>📢 멘션 / 확인요청 ${unread?`<span class="pill">안읽음 ${unread}</span>`:''}</h2>`;
  if(!M.length){wrap.innerHTML=h+'<div class="mempty">아직 멘션 없음</div>';return;}
  h+='<div class="mlist">';
  M.forEach(m=>{
    const dot=m.status==='unread'?'<span class="unreaddot"></span>':'<span style="width:8px;flex:0 0 auto"></span>';
    const open=m.permalink?`<a class="open" href="${m.permalink}" target="_blank"><button>열기↗</button></a>`:'';
    h+=`<div class="m ${m.status==='unread'?'':'read'}">${dot}
      <div class="body"><div class="meta"><b>@${esc(m.user)}</b> · ${esc(m.channel)}</div>
      <div class="txt">${esc(m.text)}</div></div>
      <div class="acts">${open}
      ${m.status==='unread'?`<button onclick="mAct(${m.id},'read')">읽음</button>`:''}
      <button onclick="mAct(${m.id},'archive')">✕</button></div></div>`;
  });
  wrap.innerHTML=h+'</div>';
}
async function mAct(id,action){
  await fetch('/api/mention-action',{method:'POST',headers:{'Content-Type':'application/json','X-Lookout-Action':'1'},body:JSON.stringify({action,mention_id:id})});
  loadMentions();
}
// 5초 폴링이 보드를 통째로 다시 그린다 — 보드 안에서 타이핑 중이면 그 사이클은 건너뛴다.
function typingInBoard(){
  const a=document.activeElement;
  if(!a||!/^(TEXTAREA|INPUT)$/.test(a.tagName))return false;
  const board=document.getElementById('board');
  return !!(board&&board.contains(a));
}
function render(){
  if(typingInBoard())return;
  if(SPLIT_OPEN_ID!==null){
    // 메뉴가 열린 동안 대상 카드가 유효할 때만 보드 갱신 보류
    const cur=DATA.find(x=>x.id===SPLIT_OPEN_ID);
    if(cur&&(cur.status==='triage'||cur.status==='approve_blocked'))return;
    closeSplitMenu();
  }
  return render_();
}
function render_(){VIEW==='feedback'?renderFeedback():VIEW==='deferred'?renderDeferred():VIEW==='author'?renderByAuthor()
    :VIEW==='epic'?renderEpics():VIEW==='due'?renderDue():VIEW==='recap'?renderRecap():renderLanes(LANES);}
// ── 세션 요약 — 날마다 같은 일을 다룬 세션끼리 묶고, 세션마다 한 줄. 묶음 밖 세션은 잡무 ──
let RECAP={days:[]};
const RC_WD='일월화수목금토';
let RC_DAY='';  // 보고 있는 날 — 5초 새로고침에도 유지, 페이지를 새로 열면 오늘부터
let RC_WANT='';  // #recap/YYYY-MM-DD 로 열렸을 때 — 데이터가 오면 그날로 간다
function rcHm(ts){if(!ts)return '?';const d=new Date(ts*1000);return String(d.getHours()).padStart(2,'0')+':'+String(d.getMinutes()).padStart(2,'0');}
function rcDate(day){const [y,m,d]=day.split('-').map(Number);return {m,d,w:RC_WD[new Date(y,m-1,d).getDay()]};}
function rcPr(u){const m=u.match(/\/([^/]+)\/pull\/(\d+)/);return `<a href="${escA(u)}" target="_blank" title="${escA(u)}">${esc(m?m[1]+'#'+m[2]:u)}</a>`;}
function rcTitle(t){
  const m=(t||'').match(/^([A-Z][A-Z0-9]+-\d+)\s+(.+)$/);
  return m?`<span class="rkey">${esc(m[1])}</span><span class="t">${esc(m[2])}</span>`:`<span class="t">${esc(t)}</span>`;
}
function rcSpan(list){
  const s=list.map(x=>x.start).filter(Boolean),e=list.map(x=>x.end).filter(Boolean);
  return s.length&&e.length?rcHm(Math.min(...s))+'–'+rcHm(Math.max(...e)):'';
}
function rcSession(s){
  const repo=s.repo||'';const tip=[repo,s.branch,s.title].filter(Boolean).join(' · ');
  const a=rcHm(s.start),b=rcHm(s.end);
  return `<div class="srow"><span class="stime">${a===b?a:a+'–'+b}</span>`
    +`<span class="ssum">${esc(s.summary||s.title||'(요약 없음)')}</span>`
    +(repo?`<span class="srepo" title="${escA(tip)}">${esc(repo)}</span>`:'<span></span>')
    +`</div>`;
}
function rcStatus(d){
  if(d.status==='none')return ['아직 없음','#9fabbe'];
  if(d.status==='running')return ['만드는 중','#fbbf24'];
  if(d.status==='failed')return ['실패','#fb7185'];
  if(d.status==='empty')return ['세션 없음','#9fabbe'];
  return d.final?['하루 전체','#4ade80']:[rcHm(d.window_end)+'까지','#60a5fa'];
}
function rcChip(d,today){
  const t=rcDate(d.day);
  const sub=d.status==='none'?'아직 없음':d.status==='running'?'만드는 중':d.status==='failed'?'실패':d.status==='empty'?'세션 없음'
    :`세션 ${d.count}`+(d.final?'':` · ${rcHm(d.window_end)}까지`);
  return `<button class="rcday${d.day===RC_DAY?' on':''}" onclick="rcPick('${escA(d.day)}')">`
    +`<b>${String(t.m).padStart(2,'0')}-${String(t.d).padStart(2,'0')} (${t.w})${d.day===today?'<i>오늘</i>':''}</b><span>${esc(sub)}</span></button>`;
}
function rcPick(day){RC_DAY=day;renderRecap();document.getElementById('board').scrollTop=0;}
function rcGroup(g){
  // 완료 · 진행 같은 판정 대신 세션 기록에 있는 사실만 — PR · 생성/머지 · 커밋
  const facts=[...(g.prs||[]).map(rcPr),...(g.marks||[]).map(m=>`<span class="rmark">${esc(m)}</span>`),
    g.commits?`<span>커밋 ${g.commits}</span>`:''].filter(Boolean).join('');
  return `<div class="rgroup"><div class="rtitle">${rcTitle(g.title)}`
    +(facts?`<span class="rfacts">${facts}</span>`:'')+`</div>`
    +(g.summary?`<div class="rsum">${esc(g.summary)}</div>`:'')
    +((g.sessions||[]).length?`<div class="slist">${g.sessions.map(rcSession).join('')}</div>`:'')+`</div>`;
}
function rcDayBody(d,today){
  const t=rcDate(d.day);const [sl,sc]=rcStatus(d);
  const groups=d.groups||[],chores=d.chores||[];
  const span=rcSpan([...groups.flatMap(g=>g.sessions||[]),...chores]);
  let h=`<div class="rchead"><h2>${t.m}월 ${t.d}일 ${t.w}요일</h2>`
    +`<span class="statuspill" style="${pill(sc)}">${d.status==='running'?'<span class="spin"></span> ':''}${esc(sl)}</span>`
    +`<span class="acts"><button onclick="recapGenerate('${escA(d.day)}')" title="세션이 그대로여도 엔진으로 다시 만든다">`
    +`${d.status==='none'?'✨ 지금 만들기':'↻ 다시 만들기'}</button>`
    +(d.count?`<button onclick="recapCopy('${escA(d.day)}')" title="텍스트로 클립보드에 복사">📋 복사</button>`:'')+`</span></div>`;
  const sub=[];
  if(d.count)sub.push(`<span>세션 ${d.count}개${span?' · '+span:''}</span>`);
  if(groups.length)sub.push(`<span>묶음 ${groups.length}</span>`);
  if(chores.length)sub.push(`<span>잡무 ${chores.length}</span>`);
  if(d.model)sub.push(`<span class="model">${esc(d.model)}</span>`);
  h+=`<div class="rcsub">${sub.join('')}</div>`;
  if(d.status==='failed')h+=`<div class="serr">${esc(d.error||'')} (시도 ${d.attempts}회)${d.count?' — 아래는 지난번 요약입니다':''}</div>`;
  if(d.status==='none')h+=`<div class="rcnote">${d.day===today?'오늘':'이날'} 요약이 아직 없습니다. ✨ 지금 만들기를 누르면 지금까지의 세션으로 만듭니다.</div>`;
  else if(d.status==='empty')h+=`<div class="rcnote">이날은 에이전트 세션이 없습니다.</div>`;
  if(groups.length)h+=`<section class="rcsec">${groups.map(rcGroup).join('')}</section>`;
  if(chores.length)h+=`<section class="rcsec"><h3>잡무<span class="n">${chores.length}</span></h3>`
    +`<div class="rgroup rcchore">${chores.map(rcSession).join('')}</div></section>`;
  return h;
}
function renderRecap(){
  const board=document.getElementById('board');const top=board.scrollTop;
  board.className='board stack';
  const R=RECAP||{days:[]};
  const days=[...(R.days||[])];
  if(R.today&&!days.some(d=>d.day===R.today))days.unshift({day:R.today,status:'none',count:0,groups:[],chores:[]});
  if(R.today&&RC_WANT){if(days.some(d=>d.day===RC_WANT))RC_DAY=RC_WANT;RC_WANT='';}
  if(!days.some(d=>d.day===RC_DAY))RC_DAY=(days[0]||{}).day||'';
  const d=days.find(x=>x.day===RC_DAY);
  const on=!!R.enabled;
  // 자동 요약 설정 줄은 날짜 탭과 따로, 그 위에 — 스위치를 맨 앞에 두고 그 뜻을 바로 옆에 쓴다.
  // (날짜 탭 줄 오른쪽 끝에 붙이면 탭이 많을 때 밀려 내려가고, 탭과 설정이 한 덩어리로 읽혔다)
  const desc=on?`<b>${esc(rcWhen(R))}</b> 에 자동으로 만들고 알림을 띄웁니다`
    :`<b>자동으로 만들지 않습니다</b> — 필요할 때 ✨ 지금 만들기로 만드세요`;
  let h=`<div class="rc"><div class="rcbar">`
    +`<button class="rcsw${on?' on':''}" id="rcsw" role="switch" aria-checked="${on}" onclick="recapToggle()"`
    +` title="${on?'누르면 자동 요약을 끕니다 — 만든 요약은 그대로 남습니다':'누르면 자동 요약을 켭니다'}">`
    +`<span class="track"><span class="knob"></span></span>자동 요약 ${on?'켜짐':'꺼짐'}</button>`
    +`<span class="rcdesc" title="${on?`슬롯 ${R.lead||0}분 전에 오늘 것을 갱신하고, 다음 날 첫 슬롯에 지난 날을 하루 전체로 확정합니다`:'꺼져 있어도 ✨ 지금 만들기 · ↻ 다시 만들기는 동작합니다'}">${desc}</span>`
    +`<span class="grow"></span><span class="rcmodel"${rcFallback(R)?` title="고른 엔진(${escA(ENG_NAME[R.settings.engine]||'')})을 지금 쓸 수 없어 이 엔진으로 만듭니다"`:''}>`
    +`${rcFallback(R)?'⚠ ':''}${esc(R.engine||'')}</span>`
    +`<button class="rcmodelbtn" onclick="openRecapSettings()" title="요약에 쓸 엔진 · 모델 · effort">⚙ 엔진 · 모델</button></div>`
    +`<div class="rcnav">${days.map(x=>rcChip(x,R.today)).join('')}</div>`;
  if(d)h+=rcDayBody(d,R.today);
  board.innerHTML=h+`</div>`;board.scrollTop=top;
}
function rcFallback(R){return !!(R.settings&&R.engine_used&&R.settings.engine!==R.engine_used);}
function rcWhen(R){return (R.slots||[]).join(' · ')+(R.weekdays_only?' (평일)':'');}
// 자동 요약 스위치 — 누르는 즉시 저장. 엔진 · 모델 · effort 는 그대로 둔다
async function recapToggle(){
  const s=(RECAP&&RECAP.settings)||null;if(!s){showToast('설정을 불러오는 중입니다 — 잠시 뒤 다시 눌러 주세요',false);return;}
  const want=!s.enabled,b=document.getElementById('rcsw');if(b)b.disabled=true;
  let j={};
  try{const r=await fetch('/api/recap',{method:'POST',headers:{'Content-Type':'application/json','X-Lookout-Action':'1'},body:JSON.stringify({...s,action:'settings',enabled:want})});j=await r.json();}catch(err){}
  if(!j.ok){if(b)b.disabled=false;showToast('바꾸지 못했습니다',false);return;}
  try{RECAP=await (await fetch('/api/recap')).json();}catch(err){}
  if(VIEW==='recap')renderRecap();
  showToast(want?`자동 요약을 켰어요 — ${esc(rcWhen(RECAP))} 에 만들고 알림을 띄웁니다`
    :'자동 요약을 껐어요 — 지금까지 만든 요약은 그대로 남아 있어요',false);}
// ⚙ 엔진 · 모델 — 요약에 쓸 엔진과 엔진마다의 모델 · effort. 카드 · 목록 · 고르는 방식은 자동 리뷰 창과 같다
const RC_ENGINES=['codex','claude','agy'];
let RCS_DRAFT=null,RCS_CUSTOM={};
function rcsSaved(){const s=(RECAP&&RECAP.settings)||{};
  return JSON.parse(JSON.stringify({enabled:!!s.enabled,engine:s.engine||'codex',
    ...Object.fromEntries(RC_ENGINES.map(e=>[e,s[e]||{model:'',effort:''}]))}));}
function rcsDirty(){return JSON.stringify(RCS_DRAFT)!==JSON.stringify(rcsSaved());}
function openRecapSettings(){
  if(!RECAP||!RECAP.settings||!RD||!RD.options){showToast('설정을 불러오는 중입니다 — 잠시 뒤 다시 눌러 주세요',false);return;}
  RCS_DRAFT=rcsSaved();RCS_CUSTOM={};renderRcs();document.getElementById('ov').classList.add('show');}
function rcsCard(e){const d=RCS_DRAFT,on=d.engine===e,ok=engReady(e),cur=d[e];
  const sel=(k,opts,v)=>`<select onchange="rcsSet('${e}.${k}',this.value)">`
    +opts.map(([val,t])=>`<option value="${escA(val)}"${val===v?' selected':''}>${esc(t)}</option>`).join('')+'</select>';
  const tag=on?(ok?'<span class="rdtag">요약에 사용</span>':`<span class="rdstate">${esc(engReason(e))} — 다른 엔진으로 만듭니다</span>`)
    :(ok?'':`<span class="rdstate">${esc(engReason(e))}</span>`);
  return `<div class="rdeng${on?' on':''}${ok?'':' off'}">
    <label class="rdhead"><input type="radio" name="rcseng"${on?' checked':''}${ok?'':' disabled'} onchange="rcsSet('engine','${e}')">
      <span class="rdname">${ENG_NAME[e]}</span>${tag}</label>
    <div class="rdfields">
      <label>모델${sel('model',rdModelOpts(e,cur.model),RCS_CUSTOM[e]?'__custom':cur.model)}${RCS_CUSTOM[e]
        ?`<input class="rdin" value="${escA(cur.model)}" placeholder="${e==='claude'?'예: claude-sonnet-5-5':'모델 이름'}" spellcheck="false" oninput="rcsTyped('${e}',this.value)">`:''}</label>
      <label>effort<span id="rcseff-${e}">${rdEffSel(e,cur,'rcsSet')}</span></label>
    </div></div>`;}
function renderRcs(){
  closeDiag();
  const m=document.getElementById('modal');m.className='modal mflex rdmodal';
  m.innerHTML=`<div class="mhead"><div class="mhead-simple"><h3>🗂 세션 요약 엔진 · 모델</h3><button type="button" class="mclose" title="닫기 (ESC)" onclick="closeM()">✕</button></div></div>
    <div class="mbody">
    <div class="rdlead">요약에 쓸 엔진을 하나 고르고, 엔진마다 쓸 모델과 effort 를 정합니다. 자동으로 만들 때도,
      ✨ 지금 만들기 · ↻ 다시 만들기를 누를 때도 이걸 씁니다. 고른 엔진을 쓸 수 없으면(설치 · 로그인 안 됨) 쓸 수 있는 엔진으로 만듭니다.
      자동 요약을 켜고 끄는 건 바깥의 <b>자동 요약</b> 스위치에서 합니다.</div>
    ${RC_ENGINES.map(rcsCard).join('')}
    </div>
    <div class="mfoot rdfoot"><span class="rdhint">저장하면 다음에 만드는 요약부터 적용됩니다.</span>
      <span class="rdbtns"><button onclick="closeM()">취소</button><button class="go" id="rcsSave"${rcsDirty()?'':' disabled'} onclick="saveRcs(event)">저장</button></span></div>`;}
function rcsSet(path,v){const d=RCS_DRAFT;
  if(path==='engine'){d.engine=v;renderRcs();return;}
  const [e,k]=path.split('.');
  if(k==='model'&&v==='__custom')RCS_CUSTOM[e]=true;   // 지금 값을 채운 입력 칸을 편다
  else{if(k==='model')RCS_CUSTOM[e]=false;d[e][k]=v;}
  if((e==='codex'||e==='agy')&&k==='model'&&d[e].effort&&!rdEfforts(e,d[e].model).includes(d[e].effort))
    d[e].effort='';  // 새 모델이 지원하지 않는 effort 는 기본으로
  d[e].effort=rdClampEffort(e,d[e].model,d[e].effort);  // 모델 계약 — 저장 거부될 조합을 남기지 않는다
  renderRcs();}
// 직접 입력은 글자마다 다시 그리면 커서가 날아가므로 effort 선택기 · 저장 버튼만 고친다
function rcsTyped(e,v){RCS_DRAFT[e].model=v.trim();
  RCS_DRAFT[e].effort=rdClampEffort(e,RCS_DRAFT[e].model,RCS_DRAFT[e].effort);
  const w=document.getElementById('rcseff-'+e);if(w)w.innerHTML=rdEffSel(e,RCS_DRAFT[e],'rcsSet');
  const b=document.getElementById('rcsSave');if(b)b.disabled=!rcsDirty();}
async function saveRcs(e){e.stopPropagation();
  let j={};
  try{const r=await fetch('/api/recap',{method:'POST',headers:{'Content-Type':'application/json','X-Lookout-Action':'1'},body:JSON.stringify({...RCS_DRAFT,action:'settings'})});j=await r.json();}catch(err){}
  if(!j.ok){showToast('저장하지 못했습니다 — 등록된 에이전트·모델 이름·비율(1~100)을 확인하세요',false);return;}
  try{RECAP=await (await fetch('/api/recap')).json();}catch(err){}
  closeM();if(VIEW==='recap')renderRecap();
  showToast('저장됨 — 다음 요약부터 '+esc(RECAP.engine||''),false);}
async function recapGenerate(day){
  const d=(RECAP.days||[]).find(x=>x.day===day);
  if(d&&d.status==='running'){showToast('이미 만드는 중입니다',false);return;}
  try{
    const r=await fetch('/api/recap',{method:'POST',headers:{'Content-Type':'application/json','X-Lookout-Action':'1'},body:JSON.stringify({action:'generate',day})});
    if(!(await r.json()).ok){showToast('시작하지 못했습니다',false);return;}
  }catch(e){showToast('시작하지 못했습니다',false);return;}
  showToast(`${day.slice(5)} 요약을 만드는 중 — 30초~1분`,true);
  setTimeout(load,1500);
}
async function recapCopy(day){
  const text=((RECAP.days||[]).find(x=>x.day===day)||{}).text||'';let ok=false;
  try{await navigator.clipboard.writeText(text);ok=true;}catch(e){}
  if(!ok){
    const ta=document.createElement('textarea');ta.value=text;document.body.appendChild(ta);ta.select();
    try{ok=document.execCommand('copy');}catch(e){}
    ta.remove();
  }
  showToast(ok?'복사됨':'복사 실패',false);
}
let FB_SHOW_EMPTY=false;
function toggleFbEmpty(show){FB_SHOW_EMPTY=!!show;renderFeedback();}
async function fbAction(e,action,id){
  if(e)e.stopPropagation();
  const r=await fetch('/api/feedback-action',{method:'POST',headers:{'Content-Type':'application/json','X-Lookout-Action':'1'},body:JSON.stringify({action,snapshot_id:id})});
  const j=await r.json();
  if(j.ok){showToast(action==='ack'?'확인 완료 처리됨':'미확인으로 되돌림',false);closeM();await load();}
}
function copyFeedbackPrompt(e){
  if(e)e.stopPropagation();
  const text=AGENT_FEEDBACK_PROMPT||'';
  const done=ok=>showToast(ok?'에이전트 피드백 지침이 복사되었습니다 — AGENTS.md / CLAUDE.md에 붙여넣으세요':'클립보드 복사 실패',false);
  if(navigator.clipboard&&navigator.clipboard.writeText){
    navigator.clipboard.writeText(text).then(()=>done(true)).catch(()=>done(false));
  }else{
    const ta=document.createElement('textarea');ta.value=text;document.body.appendChild(ta);ta.select();
    let ok=false;try{ok=document.execCommand('copy');}catch(_){}
    ta.remove();done(ok);
  }
}
function openFeedbackPromptModal(){
  const m=document.getElementById('modal');
  m.className='modal mflex rdmodal';
  m.innerHTML=`<div class="mhead"><div class="mhead-simple"><h3>📋 개발 에이전트 피드백 지침 (옵트인)</h3><button type="button" class="mclose" title="닫기 (ESC)" onclick="closeM()">✕</button></div></div>
    <div class="mbody">
    <div class="rdlead" style="margin-bottom:10px">아래 지침을 본인 개발 에이전트 설정(<code>AGENTS.md</code> 또는 <code>CLAUDE.md</code>)에 추가하면,
      차단 리뷰 의견 중 정말 <b>효과적</b>이었거나 <b>과도</b>했던 항목만 PR 답글 하단에 숨김 태그로 자동 기록합니다.</div>
    <blockquote class="rdquote">LGTM · 비차단 댓글에는 스키마를 붙이지 않으며, 숨김 HTML 주석(<code>&lt;!-- ... --&gt;</code>)이라 페이지에는 노출되지 않습니다.</blockquote>
    <div class="cmt" style="font-family:ui-monospace,Menlo,monospace;font-size:12px">${esc(AGENT_FEEDBACK_PROMPT)}</div>
    </div>
    <div class="mfoot rdfoot" style="justify-content:flex-end">
      <span class="rdbtns"><button onclick="closeM()">닫기</button><button class="go" onclick="copyFeedbackPrompt(event)">📋 지침 복사</button></span>
    </div>`;
  document.getElementById('ov').classList.add('show');
}
function renderFeedback(){
  const all=viewFeedbackData();
  const withFb=all.filter(f=>f.has_feedback);
  const unread=withFb.filter(f=>!f.acknowledged).length;
  const list=FB_SHOW_EMPTY?all:withFb;
  const board=document.getElementById('board');board.className='board stack';board.innerHTML='';
  const sec=document.createElement('div');sec.className='sec';
  sec.innerHTML=`<h2>💬 피드백 이력 <span class="n">${withFb.length}</span>`
    +(unread?`<span class="pill" style="${pill('#fbbf24')}">미확인 ${unread}</span>`:'')
    +`<span class="h2r" style="display:flex;gap:6px;align-items:center;flex-wrap:wrap">`
    +`<button type="button" class="set-pill${!FB_SHOW_EMPTY?' on':''}" onclick="toggleFbEmpty(false)">피드백 있음 ${withFb.length}</button>`
    +`<button type="button" class="set-pill${FB_SHOW_EMPTY?' on':''}" onclick="toggleFbEmpty(true)">무반응 포함 ${all.length}</button>`
    +`<button type="button" class="hdr-btn" onclick="openFeedbackPromptModal()">📋 에이전트 지침</button>`
    +`</span></h2>`;
  const cc=document.createElement('div');cc.className='mlist';
  if(!list.length){
    cc.innerHTML=FB_SHOW_EMPTY
      ?'<div class="empty">아직 수집된 리뷰 이력이 없습니다</div>'
      :`<div class="empty">아직 수집된 실제 피드백이 없습니다.${all.length?` (무반응 이력 ${all.length}건은 '무반응 포함'에서 볼 수 있습니다)`:''}</div>`;
  }
  list.forEach(f=>cc.appendChild(feedbackItem(f)));
  sec.appendChild(cc);board.appendChild(sec);
}
function setDefFilter(f){DEF_FILTER=f;renderDeferred();}
function fmtDefDate(ts){
  if(!ts)return '';
  const d=new Date(ts*1000);
  const mm=String(d.getMonth()+1).padStart(2,'0'),dd=String(d.getDate()).padStart(2,'0');
  const hh=String(d.getHours()).padStart(2,'0'),mi=String(d.getMinutes()).padStart(2,'0');
  return `${mm}/${dd} ${hh}:${mi}`;
}
function renderDeferred(){
  const all=viewDeferredItems();
  const blkN=all.filter(x=>x.blocking_level==='blocking').length;
  const confN=all.filter(x=>x.status==='deferred').length;
  const pendN=all.filter(x=>x.status==='defer_pending').length;
  const missRefN=all.filter(x=>!x.has_issue_ref).length;
  const hasRefN=all.length-missRefN;
  const overN=all.filter(x=>x.overdue).length;

  let list=all;
  if(DEF_FILTER==='blocking')list=all.filter(x=>x.blocking_level==='blocking');
  else if(DEF_FILTER==='no_issue')list=all.filter(x=>!x.has_issue_ref);
  else if(DEF_FILTER==='has_issue')list=all.filter(x=>x.has_issue_ref);
  else if(DEF_FILTER==='pending')list=all.filter(x=>x.status==='defer_pending');
  else if(DEF_FILTER==='overdue')list=all.filter(x=>x.overdue);

  const byAuthor={};
  all.forEach(x=>{const a=x.author||'(unknown)';byAuthor[a]=(byAuthor[a]||0)+1;});
  const topAuthors=Object.entries(byAuthor).sort((a,b)=>b[1]-a[1]).slice(0,6);

  const board=document.getElementById('board');board.className='board stack';board.innerHTML='';
  const sec=document.createElement('div');sec.className='sec';
  const fBtn=(k,lbl,cnt)=>`<button type="button" class="set-pill${DEF_FILTER===k?' on':''}" onclick="setDefFilter('${k}')">${lbl} ${cnt}</button>`;
  sec.innerHTML=`<h2>📌 추후 반영 추적 <span class="n">${all.length}</span>`
    +(blkN?`<span class="pill" style="${pill('#fb7185')}">원래 차단 ${blkN}</span>`:'')
    +(missRefN?`<span class="pill" style="${pill('#fbbf24')}">이슈 미지정 ${missRefN}</span>`:'')
    +`<span class="h2r" style="display:flex;gap:6px;align-items:center;flex-wrap:wrap">`
    +fBtn('all','전체',all.length)+fBtn('blocking','차단만',blkN)+fBtn('no_issue','이슈 미지정',missRefN)+fBtn('has_issue','이슈 연결됨',hasRefN)+fBtn('pending','확인 대기',pendN)+(overN?fBtn('overdue','기한 초과',overN):'')
    +`</span></h2>`;

  const kpi=document.createElement('div');kpi.className='mgrid';kpi.style.marginBottom='12px';
  kpi.innerHTML=`
    <div class="mstat"><div class="mstat-k">전체 추후 반영</div><div class="mstat-v">${all.length}건 <span style="font-size:11.5px;color:var(--muted);font-weight:500">(확정 ${confN} · 대기 ${pendN})</span></div></div>
    <div class="mstat"><div class="mstat-k">원래 차단 수준</div><div class="mstat-v">${blkN}건 <span style="font-size:11.5px;color:var(--muted);font-weight:500">(비차단 ${all.length-blkN})</span></div></div>
    <div class="mstat"><div class="mstat-k">후속 이슈 연결</div><div class="mstat-v">${hasRefN}건 <span style="font-size:11.5px;color:${missRefN?'var(--warn)':'var(--muted)'};font-weight:600">(미지정 ${missRefN})</span></div></div>
    <div class="mstat"><div class="mstat-k">기한 초과</div><div class="mstat-v" style="color:${overN?'var(--bad)':'var(--ink)'}">${overN}건</div></div>`;
  sec.appendChild(kpi);

  if(topAuthors.length){
    const ast=document.createElement('div');ast.className='mchips';ast.style.marginBottom='12px';
    ast.innerHTML=topAuthors.map(([a,cnt])=>`<span class="mchip" style="font-size:11.5px;padding:3px 9px">@${esc(a)} <b>${cnt}</b></span>`).join('');
    sec.appendChild(ast);
  }

  const cc=document.createElement('div');cc.className='mlist';
  if(!list.length){
    cc.innerHTML='<div class="empty">해당 조건의 추후 반영 항목이 없습니다</div>';
  }else{
    list.forEach(item=>{
      const el=document.createElement('div');
      el.className='m';
      const rc=repoColor(item.repo);
      const blChip=item.blocking_level==='blocking'
        ?`<span class="pill" style="${pill('#fb7185')}">원래 차단</span>`
        :`<span class="pill" style="${pill('#9fabbe')}">${esc(item.blocking_level)}</span>`;
      const stChip=item.status==='deferred'
        ?`<span class="pill" style="${pill('#38bdf8')}">📌 이관 확정</span>`
        :`<span class="pill" style="${pill('#fbbf24')}">👀 답변 대기</span>`;
      const refChip=item.has_issue_ref
        ?(item.follow_up_url
          ?`<a class="pill" href="${escA(item.follow_up_url)}" target="_blank" rel="noopener" onclick="event.stopPropagation()" style="${pill('#4ade80')};text-decoration:none">🎫 ${esc(item.follow_up_ref||'이슈')} ↗</a>`
          :`<span class="pill" style="${pill('#4ade80')}">🎫 ${esc(item.follow_up_ref)}</span>`)
        :`<span class="pill" style="${pill('#fbbf24')}">⚠️ 이슈 미지정</span>`;
      const dueChip=item.follow_up_due
        ?`<span class="pill" style="${pill(item.overdue?'#fb7185':'#9fabbe')}">${item.overdue?'⏰ 기한 초과: ':'📅 '}${esc(item.follow_up_due)}</span>`:'';
      const activeCard=item.card_id?DATA.find(x=>x.id===item.card_id):null;
      const openCardBtn=activeCard
        ?`<button type="button" onclick="event.stopPropagation();openCard(${activeCard.id})">카드 열기</button>`:'';
      const openPrBtn=`<a class="open" href="${escA(item.pr_url)}" target="_blank" rel="noopener" onclick="event.stopPropagation()"><button type="button">PR ↗</button></a>`;
      const loc=item.file?`<code>${esc(item.file)}${item.line?':'+esc(item.line):''}</code>`:'';
      el.innerHTML=`<span class="rdot" style="background:${rc};margin-top:5px"></span>
        <div class="body">
          <div class="meta"><b>${esc(repoShort(item.repo))}#${item.pr}</b> · @${esc(item.author||'?')}${item.updated_at?' · '+fmtDefDate(item.updated_at):''} ${item.pr_title?'· '+esc(item.pr_title.slice(0,80)):''}</div>
          <div class="txt">${esc(item.title||'(제목없음)')}</div>
          ${loc?`<div style="margin-top:4px;font-size:11.5px">${loc}</div>`:''}
          ${item.note?`<div class="meta" style="margin-top:5px;color:var(--muted)">${esc(item.note)}</div>`:''}
          <div class="row" style="margin-top:6px;gap:5px;flex-wrap:wrap">${blChip}${stChip}${refChip}${dueChip}</div>
        </div>
        <div class="acts">${openCardBtn}${openPrBtn}</div>`;
      if(activeCard)el.onclick=()=>openCard(activeCard.id);
      cc.appendChild(el);
    });
  }
  sec.appendChild(cc);board.appendChild(sec);
}
function feedbackItem(f){
  const el=document.createElement('div');
  el.className=`m ${f.unread?'':'read'}`;
  const rc=repoColor(f.repo);
  const stLabel=f.snapshot_type==='pr_closed'?'머지/종료':(f.snapshot_type==='live'?'진행 중':f.snapshot_type);
  const chips=[];
  if(f.effective)chips.push(`<span class="pill" style="${pill('#4ade80')}">✅ 효과적 ${f.effective}</span>`);
  if(f.excessive)chips.push(`<span class="pill" style="${pill('#fb7185')}">⚠️ 과도 ${f.excessive}</span>`);
  if(f.up)chips.push(`<span class="pill">👍 ${f.up}</span>`);
  if(f.down)chips.push(`<span class="pill" style="${pill('#fb7185')}">👎 ${f.down}</span>`);
  if(f.confused)chips.push(`<span class="pill" style="${pill('#fbbf24')}">😕 ${f.confused}</span>`);
  if(f.replies)chips.push(`<span class="pill">💬 답글 ${f.replies}</span>`);
  if(!chips.length)chips.push(`<span class="pill">무반응</span>`);
  const af=Array.isArray(f.agent_feedback)?f.agent_feedback:[];
  const preview=af.length?`<div class="meta" style="margin-top:5px;color:var(--ink)">${af[0].verdict==='excessive'?'⚠️':'✅'} <code>${esc(af[0].rule)}</code>${af[0].reason?' — '+esc(af[0].reason):''}${af.length>1?` 외 ${af.length-1}건`:''}</div>`:'';
  const ackBtn=f.has_feedback
    ?(f.acknowledged
      ?`<button onclick="fbAction(event,'unack',${f.id})" title="미확인으로 되돌리기">✓ 확인됨</button>`
      :`<button class="go" onclick="fbAction(event,'ack',${f.id})" title="이 피드백을 확인 완료 처리합니다">✓ 확인 완료</button>`)
    :'';
  const open=f.comment_url?`<a class="open" href="${f.comment_url}" target="_blank" onclick="event.stopPropagation()"><button>댓글 ↗</button></a>`:'';
  el.innerHTML=`<span class="rdot" style="background:${rc};margin-top:5px"></span>
    <div class="body"><div class="meta"><b>${esc(repoShort(f.repo))}#${f.pr}</b> · ${esc(stLabel)}</div>
    <div class="txt">${esc(f.title||'(제목없음)')}</div>
    <div class="row" style="margin-top:6px">${chips.join('')}</div>${preview}</div>
    <div class="acts">${ackBtn}${open}</div>`;
  el.onclick=()=>openFeedbackModal(f);
  return el;
}
// 에픽별 — product-hub 이슈를 에픽 ▸ 태스크로 묶어 **보여주기만** 한다. 소속은 GitHub
// 네이티브 sub-issue 관계(issue_type/parent)를 그대로 쓴다 — 제목 태그로 추정하지 않는다.
// 에픽이 내게 할당되지 않아 카드가 없어도, 자식이 들고 온 parent 정보로 머리글을 세운다.
// 티켓 진행상태 = GitHub Project 의 Status 필드(읽기 전용). 순서는 '지금 고를 것부터'다.
const TICKET_ORDER=['Ready dev','Developing','Acceptance Test','Ready FV',
  'Feature Verification','Ready RT','Regression Test','Ready Deploy','Done',
  'In requirement','Backlog','NextPatch','Next Patch'];
function trank(s){const i=TICKET_ORDER.indexOf(s);return i<0?99:i;}
function tcolor(s){
  if(s==='Ready dev')return '#4ade80';
  if(s==='Backlog'||s==='In requirement')return '#6b7688';
  if(s==='NextPatch'||s==='Next Patch')return '#a78bfa';
  return s?'#60a5fa':'#6b7688';
}
function epicGroups(list){
  const G=new Map();
  const get=k=>{if(!G.has(k))G.set(k,{key:k,head:null,parent:null,rows:[]});return G.get(k);};
  list.forEach(c=>{
    if(c.issue_type==='Epic'){get('n'+c.pr).head=c;return;}   // 에픽은 머리글이지 행이 아니다
    if(c.parent){const g=get('n'+c.parent.number);if(!g.parent)g.parent=c.parent;g.rows.push(c);return;}
    get('none').rows.push(c);
  });
  const out=[...G.values()];
  out.forEach(g=>{
    g.num=g.head?g.head.pr:(g.parent?g.parent.number:0);
    g.rows.sort((a,b)=>trank(a.ticket_status)-trank(b.ticket_status)||b.pr-a.pr);
  });
  // '소속 없음'은 항상 맨 아래, 나머지는 최신 에픽부터
  out.sort((a,b)=>(a.key==='none')-(b.key==='none')||b.num-a.num);
  return out;
}
function tpill(s){return s?`<span class="pill" style="${pill(tcolor(s))}">🎫 ${esc(s)}</span>`:'';}
function epicHead(g){
  if(g.key==='none')
    return `<div class="ehead"><span>📄</span><span class="etitle">소속 없음</span>`
      +`<span class="n">${g.rows.length}</span></div>`;
  const e=g.head,p=g.parent;
  const disp=e?e.display:p.display, title=(e?e.title:p.title)||'(제목없음)', url=(e?e.url:p.url)||'';
  const sub=(e&&e.sub)||{};
  const bits=[];
  if(e)bits.push(tpill(e.ticket_status));
  // GitHub 진행도와 보드 건수는 **다른 수**다(내게 할당 안 된 자식도 세므로) — 출처를 붙여 적는다
  if(sub.total)bits.push(`<span class="pill" title="GitHub 기준 하위 이슈 진행 — 내게 할당되지 않은 것도 포함">GitHub ${sub.done||0}/${sub.total}</span>`);
  if(!e)bits.push(`<span class="pill" title="에픽 자체는 내게 할당되지 않았습니다">보드 밖</span>`);
  const inner=`<span>🎯</span><span class="enum">${esc(disp)}</span><span class="etitle">${esc(title)}</span>`
    +`<span class="n" title="내게 할당된 하위 태스크">${g.rows.length}</span><span class="ebits">${bits.join('')}</span>`;
  return url?`<a class="ehead" href="${esc(url)}" target="_blank">${inner}</a>`:`<div class="ehead">${inner}</div>`;
}
function issueRow(c){
  const el=document.createElement(c.url?'a':'div');el.className='irow';
  if(c.url){el.href=c.url;el.target='_blank';}
  const who=(c.assignees||[]).join(', ');
  el.innerHTML=`<span class="inum">${esc(c.display)}</span>`
    +`<span class="ititle">${esc(c.title)||'(제목없음)'}</span>`
    +`<span class="imeta">${tpill(c.ticket_status)}${c.issue_type&&c.issue_type!=='Task'?`<span class="pill">${esc(c.issue_type)}</span>`:''}`
    +`${who?`<span>${esc(who)}</span>`:''}</span>`;
  return el;
}
function renderEpics(){
  const board=document.getElementById('board');
  const top=board.scrollTop;
  board.className='board stack';board.innerHTML='';
  const groups=epicGroups(viewData());
  if(!groups.length){
    const sec=document.createElement('div');sec.className='sec';
    sec.innerHTML='<div class="empty">가져온 이슈가 없습니다 — config 의 issue_repos 를 확인하세요</div>';
    board.appendChild(sec);return;
  }
  for(const g of groups){
    const sec=document.createElement('div');sec.className='esec';
    sec.innerHTML=epicHead(g);
    if(!g.rows.length){
      const e=document.createElement('div');e.className='empty';e.textContent='내게 할당된 하위 태스크 없음';
      sec.appendChild(e);
    }else{
      const cc=document.createElement('div');cc.className='erows';
      g.rows.forEach(c=>cc.appendChild(issueRow(c)));
      sec.appendChild(cc);
    }
    board.appendChild(sec);
  }
  board.scrollTop=top;
}
// 기한별 — 에픽별과 같은 ISSUES 를 Target date(org issue field)로 묶는다. 읽기 전용.
// 태스크에 기한이 없으면 부모 에픽의 기한을 물려받되 '에픽 기한' 표시로 출처를 밝힌다 —
// 섞어 놓고 말하지 않으면 내가 정한 날짜인지 에픽 일정인지 구분이 안 된다.
const DUE_KEY='lookout_due_range';
let DUE_RANGE=(()=>{try{return localStorage.getItem(DUE_KEY)||'all';}catch(e){return 'all';}})();
function ymd(d){return d.getFullYear()+'-'+String(d.getMonth()+1).padStart(2,'0')+'-'+String(d.getDate()).padStart(2,'0');}
function addDays(d,n){const x=new Date(d);x.setDate(x.getDate()+n);return x;}
function dueOf(c){
  if(c.target_date)return {date:c.target_date,inherited:false};
  const p=c.parent&&c.parent.target_date;
  return p?{date:p,inherited:true}:{date:'',inherited:false};
}
function dueRanges(){
  const now=new Date();now.setHours(0,0,0,0);
  const today=ymd(now);
  const wkEnd=ymd(addDays(now,(7-now.getDay())%7));          // 이번 주 일요일까지
  const nwkEnd=ymd(addDays(now,(7-now.getDay())%7+7));
  const moEnd=ymd(new Date(now.getFullYear(),now.getMonth()+1,0));
  return [
    ['all','전체',d=>true],
    ['late','지남',d=>d&&d<today],
    ['week','이번 주',d=>d&&d>=today&&d<=wkEnd],
    ['next','다음 주',d=>d&&d>wkEnd&&d<=nwkEnd],
    ['month','이번 달',d=>d&&d>=today&&d<=moEnd],
    ['later','그 뒤',d=>d&&d>nwkEnd],
    ['none','미지정',d=>!d],
  ];
}
function setDueRange(r){DUE_RANGE=r;try{localStorage.setItem(DUE_KEY,r);}catch(e){}render();}
function dday(date){
  const t=new Date();t.setHours(0,0,0,0);
  const n=Math.round((new Date(date+'T00:00:00')-t)/86400000);
  return n===0?'D-day':n>0?'D-'+n:'D+'+(-n);
}
function dueRow(c,d){
  const el=issueRow(c);
  const meta=el.querySelector('.imeta');
  if(d.inherited)meta.insertAdjacentHTML('afterbegin',`<span class="pill" title="이 티켓엔 기한이 없어 부모 에픽의 Target date 를 썼습니다">에픽 기한</span>`);
  if(c.parent)el.querySelector('.ititle').insertAdjacentHTML('afterend',
    `<span class="iepic" title="${esc(c.parent.title)}">🎯 ${esc(c.parent.display)} ${esc(c.parent.title)}</span>`);
  return el;
}
function renderDue(){
  const board=document.getElementById('board');
  const top=board.scrollTop;
  board.className='board stack';board.innerHTML='';
  const list=viewData().map(c=>({c,d:dueOf(c)}));
  const ranges=dueRanges();
  if(!ranges.some(r=>r[0]===DUE_RANGE))DUE_RANGE='all';
  const bar=document.createElement('div');bar.className='duebar';
  bar.innerHTML=ranges.map(([k,label,f])=>
    `<button class="chip ${DUE_RANGE===k?'on':''}" onclick="setDueRange('${k}')">${label} <b>${list.filter(x=>f(x.d.date)).length}</b></button>`).join('');
  board.appendChild(bar);
  const keep=ranges.find(r=>r[0]===DUE_RANGE)[2];
  const G=new Map();
  list.filter(x=>keep(x.d.date)).forEach(x=>{const k=x.d.date||'';if(!G.has(k))G.set(k,[]);G.get(k).push(x);});
  // 가까운 기한부터, 미지정은 맨 아래
  const keys=[...G.keys()].sort((a,b)=>(!a)-(!b)||a.localeCompare(b));
  if(!keys.length){
    const e=document.createElement('div');e.className='empty';e.textContent='해당 기한의 이슈가 없습니다';
    board.appendChild(e);board.scrollTop=top;return;
  }
  const today=ymd(new Date());
  const WD='일월화수목금토';
  for(const k of keys){
    const rows=G.get(k);
    rows.sort((a,b)=>(a.d.inherited-b.d.inherited)||trank(a.c.ticket_status)-trank(b.c.ticket_status)||b.c.pr-a.c.pr);
    const sec=document.createElement('div');sec.className='esec';
    const head=k
      ?`<div class="ehead${k<today?' late':''}"><span>📅</span><span class="enum">${k} (${WD[new Date(k+'T00:00:00').getDay()]})</span>`
        +`<span class="etitle"></span><span class="n">${rows.length}</span><span class="ebits"><span class="pill">${dday(k)}</span></span></div>`
      :`<div class="ehead"><span>📄</span><span class="etitle">기한 미지정</span><span class="n">${rows.length}</span></div>`;
    sec.innerHTML=head;
    const cc=document.createElement('div');cc.className='erows';
    rows.forEach(x=>cc.appendChild(dueRow(x.c,x.d)));
    sec.appendChild(cc);board.appendChild(sec);
  }
  board.scrollTop=top;
}
function renderLanes(lanes){
  lanes=lanes||LANES;
  const board=document.getElementById('board');
  LANE_SCROLL={left:board.scrollLeft};
  board.querySelectorAll('.col .cards').forEach(cards=>LANE_SCROLL[cards.dataset.lane]=cards.scrollTop);
  const byLane={};const statusToLane={};
  lanes.forEach(([k,_lbl,sts])=>{byLane[k]=[];(sts||[k]).forEach(s=>statusToLane[s]=k);});
  viewData().forEach(c=>{const lk=statusToLane[c.status];if(lk&&byLane[lk])byLane[lk].push(c);});
  const inLaneOrder={lgtm:0,commenting:1,verifying:2,reviewing:3,approving:0,approve_blocked:1};
  board.className='board';board.innerHTML='';
  for(const [key,label,sts,hideEmpty] of lanes){
    const list=byLane[key]||[];
    if(hideEmpty&&!list.length)continue;
    if((sts||[]).length>1)list.sort((a,b)=>(inLaneOrder[a.status]??9)-(inLaneOrder[b.status]??9));
    const col=document.createElement('div');col.className='col';
    const cc=document.createElement('div');cc.className='cards';cc.dataset.lane=key;
    if(key==='triage'){
      const activeList=list.filter(c=>!(c.triage_hold&&c.triage_hold.is_held));
      const heldList=list.filter(c=>Boolean(c.triage_hold&&c.triage_hold.is_held));
      heldList.sort((a,b)=>((a.triage_hold.hold_sort_rank??9)-(b.triage_hold.hold_sort_rank??9))||(Number(b.pr||0)-Number(a.pr||0)));
      const cntHtml=heldList.length
        ?`<span class="n-wrap"><span class="n">${activeList.length}</span><span class="n-hold" title="충돌·방치로 하단 보류된 PR ${heldList.length}건">+${heldList.length} 보류</span></span>`
        :`<span class="n">${list.length}</span>`;
      col.innerHTML=`<h2><span class="lh"><span class="dot" style="background:${smeta(key).c}"></span>${label}</span>${cntHtml}</h2>`;
      if(!activeList.length&&!heldList.length){
        cc.innerHTML='<div class="empty">—</div>';
      }else if(!activeList.length&&heldList.length){
        cc.innerHTML='<div class="empty">지금 리뷰할 활성 PR이 없습니다</div>';
      }
      activeList.forEach(c=>cc.appendChild(tile(c)));
      if(heldList.length){
        const cN=heldList.filter(c=>c.triage_hold&&c.triage_hold.is_conflict).length;
        const sN=heldList.filter(c=>c.triage_hold&&['stale','dormant'].includes(c.triage_hold.age_tier)).length;
        const staleLbl=Number((heldList[0].triage_hold&&heldList[0].triage_hold.stale_days)||14);
        const bits=[];
        if(cN)bits.push(`충돌 ${cN}`);
        if(sN)bits.push(`${staleLbl}일+ ${sN}`);
        const det=document.createElement('details');
        det.className='triage-hold-bucket';
        det.open=Boolean(window._TRIAGE_HOLD_OPEN);
        det.addEventListener('toggle',()=>{window._TRIAGE_HOLD_OPEN=det.open;});
        const sum=document.createElement('summary');
        sum.textContent=`⏸ 방치 · 충돌 보류 (${heldList.length}건${bits.length?' · '+bits.join(' · '):''})`;
        det.appendChild(sum);
        const hlist=document.createElement('div');
        hlist.className='triage-hold-list';
        heldList.forEach(c=>hlist.appendChild(tile(c)));
        det.appendChild(hlist);
        cc.appendChild(det);
      }
    }else{
      col.innerHTML=`<h2><span class="lh"><span class="dot" style="background:${smeta(key).c}"></span>${label}</span><span class="n">${list.length}</span></h2>`;
      if(!list.length)cc.innerHTML='<div class="empty">—</div>';
      list.forEach(c=>cc.appendChild(tile(c)));
    }
    col.appendChild(cc);board.appendChild(col);
  }
  board.scrollLeft=LANE_SCROLL.left||0;
  board.querySelectorAll('.col .cards').forEach(cards=>cards.scrollTop=LANE_SCROLL[cards.dataset.lane]||0);
}
function renderByAuthor(){
  const byA={};viewData().forEach(c=>{(byA[c.author||'(unknown)']=byA[c.author||'(unknown)']||[]).push(c)});
  const board=document.getElementById('board');board.className='board stack';board.innerHTML='';
  Object.keys(byA).sort((a,b)=>byA[b].length-byA[a].length).forEach(author=>{
    const list=byA[author];
    const sec=document.createElement('div');sec.className='sec';
    sec.innerHTML=`<h2>👤 ${esc(author)} <span class="n">${list.length}</span><span class="h2r">${autoToggle(author)}</span></h2>`;
    const cc=document.createElement('div');cc.className='cards';
    list.forEach(c=>cc.appendChild(tile(c)));
    sec.appendChild(cc);board.appendChild(sec);
  });
  // 다음 PR 부터 먹는 설정이라, 지금 카드가 없는 사람도 켜고 끌 수 있어야 한다
  if(REPO==='all'){
    const idle=AUTHORS.filter(a=>!byA[a.login]);
    if(idle.length){
      const sec=document.createElement('div');sec.className='sec';
      sec.innerHTML=`<h2>👥 지금 카드 없음 <span class="n">${idle.length}</span></h2><div class="idle">${
        idle.map(a=>`<span class="idlep">@${esc(a.login)} ${autoToggle(a.login)}</span>`).join('')}</div>`;
      board.appendChild(sec);
    }
  }
}
function escA(s){return esc(s).replace(/"/g,'&quot;');}
const TIER_AXIS_LABEL={light:'경량',standard:'표준',deep_single:'심화',large:'심화',multi_agent:'표준+고급',large_security:'표준+고급',sync:'사람확인'};
const TIER_LABEL_KO={light:'경량',standard:'표준',deep_single:'심화',large:'대형',multi_agent:'복수 검증',large_security:'대형·보안',sync:'동기화'};
const RISK_SIGNAL_KO={auth_token_boundary:'인증·토큰·세션 경계',env_secret_ci:'환경변수·시크릿·CI',unsafe_html_redirect:'HTML 삽입·리다이렉트 보안',payment_permission:'결제·권한 분기'};
const DOMAIN_TYPE_KO={text_only:'문서·문구 전용',test_only:'테스트 전용',security_auth:'보안·인증',logic_state_async:'로직·상태·비동기',ui_a11y_compat:'UI·접근성',structure_refactor:'구조·리팩토링',domain_spec:'도메인·정책',skill_instruction_docs:'스킬·지침 문서'};
function formatTierLabelJS(tier,withAxis){
  const k=String(tier||'').trim();
  if(!k)return '';
  const name=TIER_LABEL_KO[k]||k;
  const axis=TIER_AXIS_LABEL[k]||'';
  if(withAxis&&axis&&axis!==name)return `${name} (${axis})`;
  return name;
}
function _fmtReasonParamsJS(inner){
  const bits=[];
  const tm=inner.match(/types=\[([^\]]*)\]/);
  if(tm){
    const ts=tm[1].split(',').map(s=>s.replace(/['"\s]/g,'')).filter(Boolean).map(t=>DOMAIN_TYPE_KO[t]||t);
    if(ts.length)bits.push(ts.join(', '));
  }
  const pl=inner.match(/prod_lines=(\d+)/), pf=inner.match(/prod_files=(\d+)/), om=inner.match(/omitted=(\d+)/);
  const ln=inner.match(/(?:^|,)\s*lines=(\d+)/), fl=inner.match(/(?:^|,)\s*files=(\d+)/);
  const rt=inner.match(/rt=(\d+)/), ob=inner.match(/open_blocking=(\d+)/);
  if(pl)bits.push(`코드 ${pl[1]}줄`);
  else if(ln)bits.push(`${ln[1]}줄`);
  if(pf)bits.push(`${pf[1]}파일`);
  else if(fl)bits.push(`${fl[1]}파일`);
  if(om&&Number(om[1])>0)bits.push(`생략 ${om[1]}개`);
  if(rt)bits.push(`왕복 ${rt[1]}회`);
  if(ob)bits.push(`미해결 차단 ${ob[1]}건`);
  return bits.join(' · ');
}
function formatTierReasonJS(reason){
  const raw=String(reason||'').trim();
  if(!raw)return '';
  const isScoped=raw.startsWith('scoped:');
  const core=isScoped?raw.slice(7).trim():raw;
  const pfx=isScoped?'증분 범위 · ':'';
  if(core==='gap_lens_focus')return pfx+'쟁점 집중 렌즈';
  if(core==='uncertain->standard')return pfx+'분류 미확정→표준';
  if(core==='default_standard')return pfx+'기본 표준';
  return pfx+core.split('+').map(part=>{
    const p=part.trim();
    if(p==='gap_lens_focus')return '쟁점 집중 렌즈';
    if(p==='default_standard')return '기본 표준';
    if(p==='uncertain->standard')return '분류 미확정→표준';
    if(p==='large_or_omitted')return '대형/생략';
    if(p.startsWith('large_or_omitted(')){
      const detail=_fmtReasonParamsJS(p.slice(17,-1));
      return detail?`대형/생략 (${detail})`:'대형/생략';
    }
    if(p.startsWith('risk(')){
      const sigs=p.slice(5,-1).split(',').map(s=>s.trim()).filter(Boolean).map(s=>RISK_SIGNAL_KO[s]||s);
      return sigs.length?sigs.join(', '):'보안·위험 신호';
    }
    if(p.startsWith('converge_deep(')){
      const detail=_fmtReasonParamsJS(p.slice(14,-1));
      return detail?`심층 수렴 (${detail})`:'심층 수렴';
    }
    if(p.startsWith('deep(')){
      const detail=_fmtReasonParamsJS(p.slice(5,-1));
      return detail?`심화 조건 (${detail})`:'심화 조건';
    }
    if(p.startsWith('light(')){
      const detail=_fmtReasonParamsJS(p.slice(6,-1));
      return detail?`경량 대상 (${detail})`:'경량 대상';
    }
    if(p.startsWith('sync_pattern(')){
      const body=p.slice(13,-1).replace(/^branch:/,'브랜치: ').replace(/^title:/,'제목: ');
      return `동기화 PR (${body})`;
    }
    return p;
  }).join(' + ');
}
function autoToggle(login){
  const a=AUTHORS.find(x=>x.login===login);if(!a)return '';
  const tip=(a.auto_review?'자동 리뷰 켜짐 — 새 PR·새 커밋을 바로 대기열에 등록해 리뷰합니다':'자동 리뷰 꺼짐 — 새 PR 은 리뷰 대상에서 기다립니다')
    +'. repo 정책이 막은 곳(예: product-hub)은 켜도 리뷰 대상에 머뭅니다. 설정은 DB 에 저장돼 재시작·업데이트 후에도 유지됩니다.';
  return `<button class="artog ${a.auto_review?'on':''}" data-login="${escA(a.login)}" data-on="${a.auto_review?1:0}" title="${escA(tip)}" onclick="toggleAutoReview(event,this)">🤖 자동 리뷰 ${a.auto_review?'ON':'OFF'}</button>`;
}
async function toggleAutoReview(e,btn){e.stopPropagation();
  const login=btn.dataset.login, next=btn.dataset.on!=='1';
  if(next&&!confirm(`@${login} 의 새 PR·새 커밋을 Triage 없이 바로 리뷰할까요?
리뷰가 끝나면 댓글이 자동으로 게시됩니다(dry_run_comments 설정을 따름).
지금 Triage 에 있는 카드는 그대로입니다 — 필요하면 카드에서 직접 시작하세요.`))return;
  btn.disabled=true;
  let j={};
  try{const r=await fetch('/api/author-setting',{method:'POST',headers:{'Content-Type':'application/json','X-Lookout-Action':'1'},body:JSON.stringify({login,auto_review:next})});j=await r.json();}catch(err){}
  showToast(j.ok?(next?`@${login} 자동 리뷰 켬 — 다음 PR·커밋부터`:`@${login} 자동 리뷰 끔 — 다음 PR 부터 Triage 대기`):'바꿀 수 없습니다',false);
  load();}
function fmtPrHoldTooltip(th){
  if(!th)return '';
  const bits=[];
  if(th.last_commit_at)bits.push('마지막 커밋: '+th.last_commit_at.slice(0,10));
  if(th.pr_created_at)bits.push('생성: '+th.pr_created_at.slice(0,10));
  if(th.pr_updated_at)bits.push('최근 활동: '+th.pr_updated_at.slice(0,10));
  return bits.join(' · ');
}
function tile(c){
  const th=c.triage_hold||null;
  const isHeldTriage=Boolean(c.status==='triage'&&th&&th.is_held);
  const el=document.createElement('article');el.className=isHeldTriage?'card is-held':'card';
  const sm=smeta(c.status);
  el.style.borderLeftColor=stripe(sm.c);
  const rc=repoColor(c.repo);
  const repoPill=`<span class="repopill" style="${pill(rc)}"><span class="rdot" style="background:${rc}"></span>${esc(repoShort(c.repo))}</span>`;
  const multiLaneSt=['reviewing','verifying','commenting','lgtm','approving','review_posting','approve_blocked'].includes(c.status);
  const showStatus=(VIEW!=='lane')||multiLaneSt;
  const statusPill=showStatus?`<span class="statuspill" style="${pill(sm.c)}">${sm.ko}</span>`:'';
  const xbtn=(c.status==='triage'||c.status==='failed')
    ?`<button class="xbtn" title="현재 커밋 숨김 (새 커밋 push 시 자동 복귀)" onclick="ignoreCard(event,${c.id})">✕</button>`:'';
  const rightHead=(statusPill||xbtn)?`<div class="pr-right">${statusPill}${xbtn}</div>`:'';

  // 1-line typographic byline: author · engine/tier (no stacked bordered pills)
  const ap=c.auto_preview;
  let engText='', engTip='', engAuto=false;
  if(c.status==='triage'){
    if(ap){
      const tierTxt=formatTierLabelJS(ap.tier,true);
      const reasonTxt=ap.tier_reason?` · 근거: ${formatTierReasonJS(ap.tier_reason)}`:'';
      engText=`⚡ ${formatTierLabelJS(ap.tier,false)} · ${ap.short_label}`;
      engTip=`Auto 예상: ${tierTxt} [${ap.tier}] — ${(ap.models||[]).join(' + ')||ap.short_label} (${ap.reason||''}${reasonTxt}) · diff 본문 확인 후 상향될 수 있음`;
      engAuto=true;
    }
  }else{
    const baseEng=c.engine==='auto'?'⚡ auto':(c.model?[c.model,c.effort].filter(Boolean).join(' · '):c.engine);
    const tier=(c.pipeline==='hybrid'&&c.hybrid_tier)?c.hybrid_tier:'';
    engText=[baseEng,tier?formatTierLabelJS(tier,false):''].filter(Boolean).join(' · ');
    const baseTip=c.engine==='auto'?'Auto (하이브리드) — PR 티어별 최적 모델 자동 선택':rdLabel(c.engine,c);
    const tierInfo=tier?`티어: ${formatTierLabelJS(tier,true)}${c.hybrid_tier_reason?` · 근거: ${formatTierReasonJS(c.hybrid_tier_reason)}`:''}`:'';
    engTip=tierInfo?`${baseTip} · ${tierInfo}`:baseTip;
    engAuto=c.engine==='auto';
  }
  const authorName=String(c.author||'').trim();
  const authorInit=authorName?Array.from(authorName)[0].toUpperCase():'?';
  const byline=`<div class="cmeta cmeta-stitch">`
    +`<span class="cmeta-author" title="${escA(authorName)}"><span class="cmeta-av" aria-hidden="true">${esc(authorInit)}</span><span class="cmeta-a">${esc(authorName)}</span></span>`
    +(engText?`<span class="cmeta-e${engAuto?' auto':''}" title="${escA(engTip)}">${esc(engText)}</span>`:'')
    +`</div>`;

  // Compact PR classification row (read-only badges on cards to avoid mis-clicks; interactive in detail modal)
  let kindHtml='';
  if(c.insights){
    const ins=c.insights;
    const cm=prCatMeta(ins.category);
    const kbits=[`<span class="kcat" style="${pill(cm.c)}" title="${escA(cm.l)}">${cm.ic} ${cm.s}</span>`];
    if(ins.primary_ticket)
      kbits.push(`<span class="kticket">${esc(ins.primary_ticket)}</span>`);
    if(Array.isArray(ins.related_prs)&&ins.related_prs.length&&c.repo){
      const rpr=ins.related_prs[0];
      kbits.push(`<span class="krel">🔗 #${rpr}</span>`);
    }
    kindHtml=`<div class="ckind">${kbits.join('')}</div>`;
  }

  // Actionable/alert signals ONLY (squircle tags)
  const sigs=[];
  const diagnosable=['commented','approve_blocked'].includes(c.status);
  const metrics=c.health_metrics||{};
  const count=v=>Number.isInteger(v)?v:'–';
  const healthSummary=diagnosable
    ?`<div class="cmeta" title="${metrics.state==='stale'?'최근 집계 갱신 대기':metrics.state==='fresh'?'최근 집계':'집계 대기'}">리뷰 ${count(metrics.non_author_review_turns)}턴 · 커밋 ${count(metrics.commits_total)}개 · 리뷰어 ${count(metrics.distinct_reviewers)}명${metrics.sampled?' · 표본':''}</div>`:'';
  if(diagnosable){
    for(const risk of c.health_risks||[]){
      if(Object.hasOwn(PR_HEALTH_LABEL,risk))sigs.push(`<span class="stag" style="${pill('#fbbf24')}">${PR_HEALTH_LABEL[risk]}</span>`);
    }
  }
  if(c.pathway_audit_invalid&&c.status==='commented')
    sigs.push(`<span class="stag" style="${pill('#fb7185')}">⚠️ 경로 감사 실패 · 승인 차단</span>`);
  if(c.status==='triage'||c.status==='commented'||c.status==='approve_blocked'){
    if(th&&th.is_conflict)
      sigs.push(`<span class="stag" style="${pill('#fb7185')}" title="${escA('base('+(th.base_ref||'기본 브랜치')+')와 머지 충돌이 있어 리베이스/충돌 해결이 필요합니다')}">⚔️ 머지 충돌</span>`);
    else if(th&&th.is_behind&&c.status==='triage')
      sigs.push(`<span class="stag" style="${pill('#9fabbe')}" title="${escA('base('+(th.base_ref||'기본 브랜치')+')보다 뒤처져 있습니다 (충돌 없음)')}">↕ base 뒤처짐</span>`);
    if(th&&typeof th.age_days==='number'){
      const aTip=fmtPrHoldTooltip(th);
      if(th.age_tier==='dormant')
        sigs.push(`<span class="stag" style="${pill('#9fabbe')}" title="${escA('장기 방치('+th.dormant_days+'일+) · '+aTip)}">🧊 ${th.age_days}일 방치</span>`);
      else if(th.age_tier==='stale')
        sigs.push(`<span class="stag" style="${pill('#fbbf24')}" title="${escA('방치('+th.stale_days+'일+) · '+aTip)}">🕰 ${th.age_days}일 무활동</span>`);
      else if(th.age_tier==='aging'&&c.status==='triage')
        sigs.push(`<span class="stag" style="${pill('#9fabbe')}" title="${escA(aTip)}">🕰 ${th.age_days}일 전 커밋</span>`);
    }
  }
  if(c.status==='triage'&&c.prior_reviews>0)
    sigs.push(`<span class="stag" style="${pill(c.open_blocking?'#fb7185':'#38bdf8')}" title="${escA('기존 '+c.prior_reviews+'회 리뷰 완료된 PR의 후속 커밋 ('+(c.prior_reviews+1)+'차)'+(c.open_blocking?' · 미해결 차단 '+c.open_blocking+'건':''))}">🔄 후속${c.open_blocking?' · 차단 '+c.open_blocking+'건':''}</span>`);
  const todo=c.closure&&c.closure.pending||0;
  const dup=c.quiet&&c.quiet.postable||0;
  if(todo||dup)
    sigs.push(`<span class="stag" style="${pill(todo?'#a78bfa':'#6b7688')}">${todo?`👀 확인 대기 ${todo}건`:''}${todo&&dup?' · ':''}${dup?`다른 리뷰어 ${dup}`:''}</span>`);
  if(c.gap_lens&&c.gap_lens.target_count&&['intake','reviewing','verifying','commenting'].includes(c.status))
    sigs.push(`<span class="stag" style="${pill('#a78bfa')}" title="${escA('통과 간극 대상 쟁점 '+c.gap_lens.target_count+'건 집중 렌즈 재리뷰 진행 중')}">🎯 집중 렌즈 ${Number(c.gap_lens.target_count)}건</span>`);
  if(c.foreign_blocking)
    sigs.push(`<span class="stag" data-focus="them" style="${pill('#fb7185')};cursor:pointer" title="${escA('다른 리뷰어가 먼저 올려 중복 게시를 생략한 미해결 차단 '+c.foreign_blocking+'건 — 해소·보류 해제 전까지 승인 차단')}">🧷 타 리뷰어 차단 ${c.foreign_blocking}건</span>`);
  if(c.status==='approve_blocked'&&c.foreign_gap&&c.foreign_gap.has_signal){
    const fg=c.foreign_gap;
    const pgd=fg.pass_gap_digest;
    const glr=fg.gap_lens_resolution;
    const freshPg=Boolean(pgd&&!pgd.stale_head&&!pgd.stale_activity);
    if(fg.verified_clean){
      if(glr&&glr.active){
        sigs.push(`<span class="stag" style="${pill('#4ade80')}" title="${escA('집중 렌즈 재리뷰로 대상 쟁점 '+glr.target_count+'건 비차단·오탐 확정 — 승인 가능')}">🎯 집중 재검토 완료 (${Number(glr.target_count)}건)</span>`);
      }else{
        sigs.push(`<span class="stag" style="${pill('#4ade80')}" title="${escA('타 리뷰어 댓글 '+fg.total_count+'건 통과 간극 대조 완료 — 누락 의심 0건')}">✓ 타 리뷰어 ${Number(fg.total_count)}건 대조 완료</span>`);
      }
    }else if(freshPg&&pgd.missed_count>0){
      sigs.push(`<span class="stag" style="${pill('#fb7185')}" title="${escA('타 리뷰어 지적 대조 결과 내 리뷰 누락 의심 '+pgd.missed_count+'건 — 재검토 권장')}">🔴 누락 의심 ${Number(pgd.missed_count)}건</span>`);
    }else{
      const crN=(fg.changes_requested_reviewers||[]).length;
      const postN=Number(fg.post_review_count||0);
      const preN=Number(fg.pre_review_count||0);
      const totN=Number(fg.total_count||0);
      const isUrgent=crN>0||postN>0;
      let fgLbl=`💬 타 리뷰어 댓글 ${totN}건`;
      if(postN>0&&preN>0)fgLbl=`💬 타 리뷰어 ${totN}건 (리뷰 후 +${postN})`;
      else if(postN>0)fgLbl=`🕒 리뷰 후 타 리뷰어 +${postN}건`;
      else if(crN>0)fgLbl=`💬 타 리뷰어 변경요청 ${crN}명`;
      const fgTipParts=[];
      if(crN>0)fgTipParts.push('변경 요청: '+(fg.changes_requested_reviewers||[]).join(', '));
      if(postN>0)fgTipParts.push('내 리뷰 완료 후 '+postN+'건');
      if(preN>0)fgTipParts.push('내 리뷰 완료 전 '+preN+'건');
      if((fg.reviewers||[]).length)fgTipParts.push('리뷰어: '+(fg.reviewers||[]).join(', '));
      sigs.push(`<span class="stag" style="${pill(isUrgent?'#fb7185':'#fbbf24')}" title="${escA(fgTipParts.join(' · ')||'타 리뷰어 활동 감지')}">${esc(fgLbl)}</span>`);
    }
  }
  if(c.feedback&&c.feedback.needs_inspection)
    sigs.push(`<span class="stag" style="${pill('#fbbf24')}">피드백 확인</span>`);
  if(c.kind==='approve'&&(c.approve_blockers||[]).length)
    sigs.push(`<span class="stag" style="${pill('#fb7185')}" title="승인 전송 전 재검사에서 잔여 차단이 확인되어 승인되지 않습니다">⛔ 승인 보류 · ${esc((c.approve_blockers||[]).map(b=>BLK_LABEL[b]||b).join(', '))}</span>`);
  const blk=Array.isArray(c.lgtm_blockers)?c.lgtm_blockers:[];
  if((c.status==='commented'||c.status==='approve_blocked')&&(c.partial_review||blk.includes('partial_review')))
    sigs.push(`<span class="stag" style="${pill('#fbbf24')}" title="변경 규모가 커서 핵심 파일 우선 부분 검토됨 (비차단 안내)">📦 부분검토 (${(c.omitted_code_files||[]).length}개 미검토)</span>`);
  if(c.status==='commented'&&blk.includes('sync_human_check'))
    sigs.push(`<span class="stag" style="${pill('#fbbf24')}" title="sync/릴리즈 PR은 사람 확인 전까지 자동 LGTM 차단">🔀 Sync 확인 필요</span>`);
  if(c.status==='commented'&&blk.includes('slot_failed'))
    sigs.push(`<span class="stag" style="${pill('#fb7185')}">❌ 슬롯 실패</span>`);
  if((c.circuit_breaker_files||[]).length)
    sigs.push(`<span class="stag" style="${pill('#fb7185')}" title="반복 차단 파일 경고">⚠️ 반복수정 ${(c.circuit_breaker_files||[]).length}건</span>`);
  const rx=c.relax||null;
  if(rx){
    if(rx.pending_count>0){
      const staleP=rx.oldest_pending_sec>=86400;
      const hrs=Math.floor((rx.oldest_pending_sec||0)/3600);
      sigs.push(`<span class="stag" style="${pill(staleP?'#fb7185':'#fbbf24')}" title="${escA('작성자 완화 요청 '+rx.pending_count+'건 대기 중'+(hrs?' (최장 '+hrs+'시간 경과)':''))}">🤝 완화 요청 대기 ${rx.pending_count}건${staleP?' · '+hrs+'h':''}</span>`);
    }
    if(rx.unpublished_reply_count>0)
      sigs.push(`<span class="stag" style="${pill('#fbbf24')}" title="완화 결정의 공개 응답 댓글이 아직 GitHub에 게시되지 않았습니다(dry-run/보류)">🤝 응답 미게시 ${rx.unpublished_reply_count}건</span>`);
    if(rx.mode==='converge_only')
      sigs.push(`<span class="stag" style="${pill('#38bdf8')}" title="완화 수렴 모드 — 기존 리뷰 파일 신규 탐색 중단, 열린 차단 해소 및 신규/고위험 파일만 확인">🎯 수렴 모드</span>`);
    else if(rx.mode==='paused')
      sigs.push(`<span class="stag" style="${pill('#fbbf24')}" title="완화 일시 중단 — 새 커밋이 올라와도 자동 리뷰를 시작하지 않고 triage에 보류합니다">⏸ 완화 일시중단</span>`);
    if(rx.converge_escaped_head&&c.head_sha&&rx.converge_escaped_head===c.head_sha)
      sigs.push(`<span class="stag" style="${pill('#fb7185')}" title="수렴 모드 중 신규 파일·고위험 경로 또는 대형 diff 변경이 감지되어 정상 리뷰를 수행했습니다">🤝 수렴 범위 이탈</span>`);
    if(rx.reopened_after_relax_count>0)
      sigs.push(`<span class="stag" style="${pill('#fb7185')}" title="완화 수락 이후 변경된 코드(hunk)에서 동일 문제가 재발했습니다">🔁 완화 후 재발 ${rx.reopened_after_relax_count}건</span>`);
    if(rx.total_accept_count>0){
      const modeLbl=rx.chip_mode==='auto'?'자동':rx.chip_mode==='mixed'?'수동+자동':rx.chip_mode==='self'?'자기완화':'수동';
      sigs.push(`<span class="stag" style="${pill('#2dd4bf')}" title="${escA('이 PR은 완화 적용('+rx.total_accept_count+'건 · '+modeLbl+') 이력이 있어 머지까지 표시가 유지됩니다')}">🤝 완화 통과 · ${modeLbl}</span>`);
    }
  }
  if(c.status==='done'){
    const ms=c.merge_status;
    if(ms&&ms.readiness){
      const rlist=(Array.isArray(ms.reasons)&&ms.reasons.length)?ms.reasons:[ms.readiness];
      const shownR=rlist.slice(0,2);
      const tipBits=rlist.map(k=>mergeReadinessInfo(k)[0]);
      if(ms.base_ref)tipBits.push('대상: '+ms.base_ref);
      const msTip=tipBits.join(' · ');
      shownR.forEach(k=>{
        const [lb,col]=mergeReadinessInfo(k);
        sigs.push(`<span class="stag" style="${pill(col)}" title="${escA(msTip)}">${lb}</span>`);
      });
    }
    if(c.done_mode==='comment_only')
      sigs.push(`<span class="stag" style="${pill('#66cfef')}">💬 코멘트 게시 · ${c.review_receipt?.already_approved?'기존 승인 있음':'신규 승인 없음'}</span>`);
    else if(c.kind==='approve'&&c.done_mode==='approved')
      sigs.push(`<span class="stag" style="${pill('#4ade80')}">✓ 승인 완료</span>`);
    else if(c.done_mode==='own_pr')
      sigs.push(`<span class="stag" style="${pill('#38bdf8')}" title="본인 PR은 self-approve 불가로 리뷰 통과 후 머지 대기">👤 본인 PR</span>`);
    else if(c.done_mode==='dryrun')
      sigs.push(`<span class="stag" style="${pill('#fbbf24')}" title="dry-run 승인 — 실제 GitHub PR에는 아직 Approve가 전송되지 않았습니다">🧪 dry-run 승인</span>`);
    else if(c.done_mode==='policy_skip')
      sigs.push(`<span class="stag" style="${pill('#9fabbe')}" title="저장소 정책상 자동 승인 생략">정책상 승인 생략</span>`);
  }
  const signalsHtml=sigs.length?`<div class="csignals">${sigs.join('')}</div>`:'';

  // Compact metrics bar: severity dots + count + review turns on left, non-zero closure/feedback on right
  const fCount=c.findings.length;
  const turns=Math.max(Number(c.prior_reviews)||0, Number(c.roundtrip_count)||0);
  const rStats=[];
  if(c.closure){
    const clAcc=c.closure.accepted!==undefined?c.closure.accepted:(c.closure.dismissed||0);
    const clWdr=c.closure.withdrawn||0;
    const clBits=[];
    if(c.closure.resolved)clBits.push(`<span style="color:var(--good);font-weight:700">✓</span>${c.closure.resolved}`);
    if(clAcc)clBits.push(`🤝${clAcc}`);
    if(clWdr)clBits.push(`↩️${clWdr}`);
    if(c.closure.local_accepted)clBits.push(`🧷${c.closure.local_accepted}`);
    if(c.closure.deferred)clBits.push(`📌${c.closure.deferred}`);
    if(c.closure.unresolved)clBits.push(`⚠️${c.closure.unresolved}`);
    if(c.closure.pending)clBits.push(`👀${c.closure.pending}`);
    if(clBits.length){
      const clTip=`해결 ${c.closure.resolved||0} · 답변 수용 ${clAcc} · 철회 ${clWdr} · 추후 반영 ${c.closure.deferred||0} · 미해결 ${c.closure.unresolved||0} · 확인 대기 ${c.closure.pending||0}`;
      rStats.push(`<span class="cstat-g" title="${escA(clTip)}">${clBits.join(' ')}</span>`);
    }
  }
  if(c.feedback){
    const fbBits=[];
    if(c.feedback.up)fbBits.push(`👍${c.feedback.up}`);
    if(c.feedback.down)fbBits.push(`👎${c.feedback.down}`);
    if(c.feedback.confused)fbBits.push(`😕${c.feedback.confused}`);
    if(c.feedback.replies)fbBits.push(`💬${c.feedback.replies}`);
    if(fbBits.length)rStats.push(`<span class="cstat-g" title="리뷰 피드백 스냅샷">${fbBits.join(' ')}</span>`);
  }
  let leftStats='';
  const waitAge=c.status==='done'?fmtWaitAge(c.approved_at):null;
  if(c.status==='done'&&waitAge){
    const ageSpan=`<span${waitAge.stale?' style="color:var(--warn);font-weight:650"':''} title="${escA(waitAge.tip)}">${esc(waitAge.label)}</span>`;
    const turnBit=turns?`<span class="cmeta-sep">·</span><span title="완료된 리뷰 회차">${turns}회차</span>`:'';
    leftStats=`<span class="cstats-l">${ageSpan}${turnBit}</span>`;
  }else if(fCount){
    const maxDots=turns?5:6;
    const shown=c.findings.slice(0,maxDots).map(f=>{
      const s=(f.severity||'low').toLowerCase().replace(/[^a-z0-9_-]/g,'');
      return `<span class="dot ${s||'low'}" title="${escA(f.severity||'')}"></span>`;
    }).join('');
    const extra=fCount>maxDots?`<span>+${fCount-maxDots}</span>`:'';
    const turnBit=turns?`<span class="cmeta-sep">·</span><span title="완료된 리뷰 회차">${turns}회차</span>`:'';
    leftStats=`<span class="cstats-l"><span class="cstats-dots">${shown}</span>${extra}<span>${fCount}건</span>${turnBit}</span>`;
  }else if(turns){
    leftStats=`<span class="cstats-l" title="완료된 리뷰 회차">${turns}회차</span>`;
  }else if(rStats.length){
    leftStats=`<span class="cstats-l">이전 리뷰</span>`;
  }
  const statsHtml=(leftStats||rStats.length)
    ?`<div class="cstats">${leftStats}${rStats.length?`<span class="cstats-r">${rStats.join('')}</span>`:''}</div>`:'';

  // Unified single-container action footer
  let btns='';
  if(c.status==='triage'){
    btns=reviewButtons(c.id,c.auto_preview,isHeldTriage);
  }else{
    const actBtns=[];
    if(diagnosable)actBtns.push(`<button class="csec" title="커밋·리뷰 이력으로 회귀·피드백 충돌·범위 확장 등 리뷰 흐름을 진단합니다" onclick="openDiagnostic(event,${c.id})">🔎 리뷰 흐름 진단</button>`);
    if(c.status==='failed')
      actBtns.push(`<button class="go" onclick="act(event,'retry',${c.id})">↻ 재시도</button>`);
    if(c.kind==='approve')actBtns.push(reviewActionButton(c));
    if(c.status==='approve_blocked'){
      const dw=dryrunApproveWarn(c);
      if(dw)actBtns.push(`<span class="stag dryrun-warn" style="${pill('#fbbf24')}" title="리뷰 댓글은 GitHub에 게시되지 않았습니다. 승인 버튼은 설정에 따라 실제로 전송됩니다.">🧪 ${esc(dw)}</span>`);
    }
    if(['intake','reviewing','verifying','commenting'].includes(c.status))
      actBtns.push(`<button class="stop" onclick="stopReview(event,${c.id})">🛑 리뷰 중단</button>`);
    if(c.status==='done'&&c.url)
      actBtns.push(`<a class="cact-link go" href="${escA(c.url)}" target="_blank" onclick="event.stopPropagation()" title="GitHub PR에서 머지 진행">↗ PR 열기</a>`);
    if((c.kind==='review'&&['commented','lgtm','done'].includes(c.status))||(c.kind==='approve'&&['approve_blocked','done'].includes(c.status)))
      actBtns.push(`<button class="csec" onclick="reReview(event,${c.id},'${escA(c.kind||'')}','${escA(c.status||'')}')">🔄 재 리뷰</button>`);
    if(c.kind==='review'&&c.dryrun_pending)
      actBtns.push(`<button class="go" onclick="publishDryRun(event,${c.id})">💬 dry-run 게시</button>`);
    if(c.kind==='review'&&c.status==='commented'){
      if(blk.includes('partial_review')){
        actBtns.push(`<button class="csec" onclick="drainCoverage(event,${c.id},'${escA(c.engine||'')}')">🔍 남은 파일 리뷰</button>`);
        actBtns.push(`<button class="csec" onclick="overridePartialReview(event,${c.id})">🔓 부분검토 통과</button>`);
      }
      if(blk.includes('sync_human_check'))
        actBtns.push(`<button class="go" onclick="overrideSyncCheck(event,${c.id})">✅ Sync 확인 완료</button>`);
    }
    if(actBtns.length)btns=`<div class="btns cacts">${actBtns.join('')}</div>`;
  }

  const progHtml=renderCardProgress(c.progress);
  el.innerHTML=`<div class="pr"><div class="pr-main"><span class="num">#${c.pr}</span></div><div class="pr-right">${repoPill}${statusPill}${xbtn}</div></div>
    <div class="title">${esc(c.title)||'(제목없음)'}</div>
    ${byline}
    ${kindHtml}
    ${signalsHtml}
    ${healthSummary}
    ${statsHtml}
    ${progHtml}
    ${c.error?`<div class="errline ${c.status==='triage'?'warn':''}" title="${esc(c.error)}">${esc(c.error)}</div>`:''}${btns}`;
  el.onclick=()=>openModal(c);
  el.querySelectorAll('[data-focus]').forEach(b=>{b.onclick=ev=>{ev.stopPropagation();openModal(c,b.dataset.focus);};});
  return el;
}
function fmtDur(sec){
  const s=Math.max(0,Math.round(Number(sec)||0));
  if(s<60)return s+'초';
  const m=Math.floor(s/60),r=s%60;
  return r?`${m}분 ${r}초`:`${m}분`;
}
function fmtEtaShort(rem,over){
  if(over)return '예상 시간 초과';
  if(rem<=10)return '곧 완료';
  return '약 ~'+fmtDur(rem)+' 남음';
}
function fmtVerifyModel(p){
  if(!p||p.stage!=='verifying')return '';
  const base=[p.engine,p.model].filter(Boolean).join('/');
  if(!base)return '';
  return p.effort?`${base} (${p.effort})`:base;
}
function renderCardProgress(p){
  if(!p)return '';
  const left=p.stage==='verifying'&&p.total?`${p.done}/${p.total} · <b>${p.pct}%</b>`:`<b>${p.pct}%</b>`;
  const vMod=fmtVerifyModel(p);
  const vLine=vMod?`<div class="progmeta" style="margin-top:2px;font-size:11px;color:var(--muted)"><span>검증 모델: ${esc(vMod)}</span></div>`:'';
  return `<div class="prog" data-prog-live="card" data-el="${p.elapsed_sec}" data-rem="${p.est_remaining_sec}" data-over="${p.overrun?1:0}" data-ts="${p.server_ts}">
    <div class="progbar" role="progressbar" aria-valuenow="${p.pct}" aria-valuemin="0" aria-valuemax="100" aria-label="${escA(p.phase_label||'진행률')}">
      <div class="progfill${p.overrun?' overrun':''}" style="width:${p.pct}%"></div>
    </div>
    <div class="progmeta"><span>${left}</span><span class="progeta">${fmtEtaShort(p.est_remaining_sec,p.overrun)}</span></div>
    ${vLine}
  </div>`;
}
const SLOT_LABELS={primary:'핵심 로직 검토','primary-logic':'핵심 로직 검토',adversarial:'반례·엣지 검토','adversarial-security':'보안·반례 검토'};
function slotKo(s){return SLOT_LABELS[s]||s||'AI 분석';}
function groupAreasJS(paths,limit){
  const m={};
  (paths||[]).forEach(p=>{
    const parts=String(p||'').split('/').filter(Boolean);
    const area=parts.length>=3?parts.slice(0,2).join('/'):(parts.length>=2?parts[0]:'(root)');
    m[area]=(m[area]||0)+1;
  });
  return Object.entries(m).sort((a,b)=>b[1]-a[1]||a[0].localeCompare(b[0])).slice(0,limit||4);
}
function renderModalProgress(p){
  if(!p)return '';
  const slots=Array.isArray(p.slots)?p.slots:[];
  let slotHtml='';
  if(slots.length){
    slotHtml='<div class="progslots">'+slots.map(s=>{
      const stIcon=s.status==='done'?'✅ 완료':(s.status==='running'?'⏳ 진행 중':'⏸ 대기');
      const timeTxt=s.status==='done'?fmtDur(s.elapsed_sec):(s.status==='running'?`${fmtDur(s.elapsed_sec)} / 예상 ~${fmtDur(s.est_sec)}`:`예상 ~${fmtDur(s.est_sec)}`);
      const label=[s.engine,s.model].filter(Boolean).join(' · ');
      return `<div class="progslot"><span><b>${esc(slotKo(s.slot))}</b> · ${esc(label||'-')}</span><span>${stIcon} (${timeTxt})</span></div>`;
    }).join('')+'</div>';
  }
  const vMod=fmtVerifyModel(p);
  const vModelRow=vMod?`<div class="progbasis">검증 모델: <b>${esc(vMod)}</b></div>`:'';
  const curFile=p.current_file?`<div class="progbasis">현재 파일: <code>${esc(p.current_file)}</code></div>`:'';
  const etaTxt=p.overrun?'예상 시간 초과 (진행 중)':`약 ~${fmtDur(p.est_remaining_sec)} 남음`;
  return `<div class="lbl">진행 현황</div>
    <div class="progbox" data-prog-live="modal" data-el="${p.elapsed_sec}" data-rem="${p.est_remaining_sec}" data-tot="${p.est_total_sec}" data-over="${p.overrun?1:0}" data-ts="${p.server_ts}">
      <div class="proghead"><span>${esc(p.phase_label||'진행 중')}</span><span>${p.pct}%</span></div>
      <div class="progbar" role="progressbar" aria-valuenow="${p.pct}" aria-valuemin="0" aria-valuemax="100">
        <div class="progfill${p.overrun?' overrun':''}" style="width:${p.pct}%"></div>
      </div>
      <div class="progtime">경과 ${fmtDur(p.elapsed_sec)} · 예상 총 ~${fmtDur(p.est_total_sec)} · ${etaTxt}</div>
      ${vModelRow}${curFile}
      <div class="progbasis">추정 근거: ${esc(p.basis||'')}</div>
      ${slotHtml}
    </div>`;
}
function tickProgressUI(){
  updatePollCountdownUI();
  const now=Date.now()/1000;
  document.querySelectorAll('[data-prog-live]').forEach(el=>{
    const ts=Number(el.dataset.ts||0);if(!ts)return;
    const dt=Math.max(0,Math.floor(now-ts));
    const elSec=Number(el.dataset.el||0)+dt;
    const baseRem=Number(el.dataset.rem||0);
    const remSec=Math.max(0,baseRem-dt);
    const over=(el.dataset.over==='1')||(baseRem>0&&dt>baseRem+20);
    if(el.dataset.progLive==='card'){
      const etaEl=el.querySelector('.progeta');
      if(etaEl)etaEl.textContent=fmtEtaShort(remSec,over);
    }else if(el.dataset.progLive==='modal'){
      const tEl=el.querySelector('.progtime');
      const totSec=Math.max(elSec,Number(el.dataset.tot||0));
      if(tEl)tEl.textContent=`경과 ${fmtDur(elSec)} · 예상 총 ~${fmtDur(totSec)} · ${over?'예상 시간 초과 (진행 중)':(remSec<=10?'곧 완료':'약 ~'+fmtDur(remSec)+' 남음')}`;
    }
  });
}
const MERGE_META={
  ready:['🟢 머지 가능','#4ade80'],
  conflict:['⚠️ 충돌 · 리베이스 필요','#fb7185'],
  changes_requested:['🔴 수정 요청됨','#fb7185'],
  ci_failed:['🔴 CI 실패','#fb7185'],
  ci_pending:['⏳ CI 진행 중','#fbbf24'],
  review_required:['👥 추가 승인 필요','#38bdf8'],
  behind:['↕️ 브랜치 뒤처짐','#fbbf24'],
  blocked:['🚧 병합 규칙 대기','#fbbf24'],
  draft:['📝 Draft','#9fabbe'],
  unknown:['🔄 머지 상태 확인 중','#9fabbe'],
};
function mergeReadinessInfo(k){return MERGE_META[k]||MERGE_META.unknown;}
function fmtWaitAge(ts){
  const n=Number(ts||0);
  if(!n)return null;
  const sec=Math.max(0,Math.floor(Date.now()/1000-n));
  const dt=new Date(n*1000);
  const tip='승인·완료 시각: '+dt.toLocaleString('ko-KR',{month:'2-digit',day:'2-digit',hour:'2-digit',minute:'2-digit'});
  if(sec<60)return {label:'방금 완료',stale:false,tip};
  if(sec<3600)return {label:`${Math.floor(sec/60)}분째 대기`,stale:false,tip};
  if(sec<86400)return {label:`${Math.floor(sec/3600)}시간째 대기`,stale:false,tip};
  const days=Math.floor(sec/86400);
  return {label:`${days}일째 대기`,stale:days>=1,tip};
}
const SEVC={high:'#fb7185',blocking:'#fb7185',medium:'#fbbf24','should-fix':'#fbbf24',low:'#2dd4bf',nit:'#2dd4bf'};
const TRIAGE_BRIEF_CACHE={};
function _mdInline(escapedLine, allowLinks=true){
  // Only reformat text inside a token. Escaped link destinations go straight into href.
  return escapedLine.replace(/`([^`]+)`|\[([^\]]+)\]\((https?:\/\/[^\s)]+)\)|(^|[\s(])(https?:\/\/[^\s<)]+)|\*\*((?:`[^`]+`|[^*`])+)\*\*|(^|[\s(])\*([^\s*][^*]*?[^\s*]|[^\s*])\*(?=[\s.,;:!?)]|$)/g,
    (token,code,label,link,urlPrefix,url,strong,emPrefix,em)=>{
      if(code!==undefined)return `<code>${code}</code>`;
      if(strong!==undefined)return `<b>${_mdInline(strong,allowLinks)}</b>`;
      if(em!==undefined)return `${emPrefix}<em>${_mdInline(em,allowLinks)}</em>`;
      if(!allowLinks)return token;
      if(url){
        const m=url.match(/github\.com\/[^/]+\/([^/]+)\/(?:issues|pull)\/(\d+)/);
        label=m?`${m[1]}#${m[2]}`:(url.length>46?url.slice(0,43)+'…':url);
      }else{
        label=_mdInline(label,false);
      }
      return `${urlPrefix||''}<a class="md-a" href="${link||url}" target="_blank" rel="noopener">${label}</a>`;
    });
}
function renderMiniMd(raw){
  const lines=esc(raw||'').split('\n');
  let out='', inUl=false, detailsDepth=0, i=0;
  const closeUl=()=>{if(inUl){out+='</ul>';inUl=false;}};
  while(i<lines.length){
    const ln=lines[i].trim();
    if(!ln){closeUl();i++;continue;}
    // Safe structural <details>/<summary> blocks from GitHub markdown
    if(/^&lt;details&gt;$/i.test(ln)){
      closeUl();out+='<details class="tmore">';detailsDepth++;i++;continue;
    }
    if(/^&lt;\/details&gt;$/i.test(ln)){
      closeUl();if(detailsDepth>0){out+='</details>';detailsDepth--;}i++;continue;
    }
    const sm=ln.match(/^&lt;summary&gt;([\s\S]+?)&lt;\/summary&gt;$/i);
    if(sm){
      closeUl();out+=`<summary>${_mdInline(sm[1])}</summary>`;i++;continue;
    }
    // Blockquote (> ...)
    if(/^&gt;(?:\s|$)/.test(ln)){
      closeUl();
      const qLines=[];
      while(i<lines.length&&/^&gt;(?:\s|$)/.test(lines[i].trim())){
        qLines.push(_mdInline(lines[i].trim().replace(/^&gt;\s?/,'')));
        i++;
      }
      out+=`<blockquote class="md-q">${qLines.join('<br>')}</blockquote>`;
      continue;
    }
    // GFM pipe table
    if(ln.startsWith('|')&&ln.endsWith('|')){
      closeUl();
      const rows=[];
      while(i<lines.length&&lines[i].trim().startsWith('|')){
        const r=lines[i].trim();
        if(!/^\|[\s:-]+(?:\|[\s:-]+)*\|?$/.test(r)){
          const cells=r.replace(/^\||\|$/g,'').split('|').map(x=>x.trim());
          rows.push(cells);
        }
        i++;
      }
      if(rows.length){
        out+='<table class="md-tbl"><thead><tr>'+rows[0].map(c=>`<th>${_mdInline(c)}</th>`).join('')+'</tr></thead>';
        if(rows.length>1)out+='<tbody>'+rows.slice(1).map(r=>'<tr>'+r.map(c=>`<td>${_mdInline(c)}</td>`).join('')+'</tr>').join('')+'</tbody>';
        out+='</table>';
      }
      continue;
    }
    const hm=ln.match(/^#{1,4}\s+(.+)$/);
    if(hm){closeUl();out+=`<div class="md-h">${_mdInline(hm[1])}</div>`;i++;continue;}
    const lm=ln.match(/^(?:[-*•]|\d+\.)\s+(.+)$/);
    if(lm){if(!inUl){out+='<ul class="md-ul">';inUl=true;}out+=`<li>${_mdInline(lm[1])}</li>`;i++;continue;}
    closeUl();
    out+=`<p class="md-p">${_mdInline(ln)}</p>`;
    i++;
  }
  closeUl();
  while(detailsDepth>0){out+='</details>';detailsDepth--;}
  return out;
}
function renderTriageOverviewRow(c,ov){
  if(!ov)return '';
  const hasPrSum=Boolean(ov.pr_summary&&String(ov.pr_summary).trim());
  let bodyHtml='';
  if(hasPrSum){
    bodyHtml=`<div class="tpurpose-sum">${esc(ov.pr_summary)}</div>`;
    if(ov.body_excerpt){
      bodyHtml+=`<details class="tmore"><summary>원본 PR 본문 발췌 보기</summary><div class="md-full tbody">${renderMiniMd(ov.body_excerpt)}</div></details>`;
    }
  }else if(ov.body_excerpt){
    bodyHtml=`<div class="tbody">${renderMiniMd(ov.body_excerpt)}</div>`;
  }else{
    bodyHtml=`<div class="tbody muted">PR 본문 설명이 비어 있습니다. 아래 링크에서 커밋·변경 파일을 확인하세요.</div>`;
  }

  const metaChips=(ov.meta_chips||[]).length
    ?`<div class="tmeta-chips">${ov.meta_chips.map(ch=>`<span class="tmeta-chip">${esc(ch)}</span>`).join('')}</div>`:'';

  const sigList=Array.isArray(ov.structural_signals)?ov.structural_signals:[];
  const sigHtml=sigList.length
    ?`<div class="tsig-list">${sigList.map(sg=>{
        const lv=sg.level==='high'?'high':(sg.level==='warn'?'warn':'info');
        return `<div class="tsig ${lv}"><div class="tsig-lbl">${esc(sg.label||'')}</div>${sg.detail?`<div class="tsig-det">${esc(sg.detail)}</div>`:''}</div>`;
      }).join('')}</div>`:'';

  const focusList=(ov.focus_points)||[];
  const nonGoals=Array.isArray(ov.declared_non_goals)?ov.declared_non_goals:[];
  const focusTitle=ov.lens_cached?'🎯 리뷰 관점 · 위험 신호 (렌즈 재사용)':'🎯 리뷰 관점 · 위험 신호';
  const focusChars=focusList.slice(0,3).reduce((acc,p)=>acc+(p||'').length,0);
  const focusNeedsToggle=focusList.length>3||focusChars>180;
  const focusToggleBtn=focusNeedsToggle
    ?`<button type="button" class="tfocus-btn" onclick="toggleFocusBox(this)">전체 펼치기 ▾</button>`:'';
  const fmtFocusItem=(p)=>{
    const m=String(p||'').match(/^\[([^\]]+)\]\s*(.+)$/);
    if(m)return `<span class="tfocus-tag">${esc(m[1])}</span>${esc(m[2])}`;
    return esc(p);
  };
  const focusUl=focusList.length
    ?`<ul class="tlist">${focusList.map((p,idx)=>`<li${idx>=3?' class="tfocus-extra"':''}><span>•</span><span class="tfocus-txt">${fmtFocusItem(p)}</span></li>`).join('')}</ul>`:'';
  const nonGoalsHtml=nonGoals.length
    ?`<div class="tnongoals"><div class="tnongoals-h">📌 작성자 명시 비범위 (참고)</div><ul>${nonGoals.map(ng=>`<li>${esc(ng)}</li>`).join('')}</ul></div>`:'';
  const focusInner=(sigHtml||focusUl||nonGoalsHtml)
    ?`${sigHtml}${focusUl}${nonGoalsHtml}`
    :`<div class="tbody muted">특이 위험 신호 없음 — 일반 품질·회귀 중심으로 검토합니다.</div>`;

  return `<div class="trow">
    <div class="msec" style="margin-top:0"><div class="lbl">📋 PR 목적</div><div class="msec-box">${bodyHtml}${metaChips}</div></div>
    <div class="msec" style="margin-top:0"><div class="lbl">${focusTitle}${focusToggleBtn}</div><div class="msec-box tfocus-box${focusNeedsToggle?'':' open'}">${focusInner}</div></div>
  </div>`;
}
function renderTriageBriefBody(c,b){
  const isPreReview=(c.status==='triage'||c.status==='intake');
  const ov=(b&&b.overview)||null;
  if(!isPreReview){
    if(!b)return `<div class="tloading"><span class="spin"></span>PR 목적 · 변경 영역 · 위험 신호를 불러오는 중입니다…</div>`;
    let out='';
    if(b.gh_error){
      out+=`<div class="msec" style="margin-top:8px"><div class="msec-box err" style="font-size:12px">⚠️ GitHub 메타데이터 조회 일부 실패 — 로컬 정보 기준으로 표시합니다 (${esc(b.gh_error)})</div></div>`;
    }
    return out+renderTriageOverviewRow(c,ov);
  }
  const ap=c.auto_preview||{};
  const fc=(b&&b.forecast)||{
    tier:ap.tier||'-',
    models:ap.models||(ap.short_label?[ap.short_label]:[]),
    reason:ap.reason||'',
    est_label:b?'':'계산 중…',
    est_basis:'',
  };
  const hc=(b&&b.human_check)||null;
  const fu=(b&&b.followup)||null;
  const lk=(b&&b.links)||{
    pr_url:c.url||'',
    files_url:c.url?c.url+'/files':'',
    commits_url:c.url?c.url+'/commits':'',
    compare_url:'',
  };
  let h='';

  // 1. Compact 1-line pre-review guide banner (only when signals exist)
  if(hc&&hc.recommended&&Array.isArray(hc.reasons)&&hc.reasons.length){
    const lv=hc.level==='high'?'high':'medium';
    const title=lv==='high'?'👀 직접 확인 권장':'📌 규모 참고';
    h+=`<div class="tbanner ${lv}">
      <span class="tbanner-h">${title}</span>
      <span class="tbanner-sep">·</span>
      <span class="tbanner-txt">${esc(hc.reasons.join(' · '))}</span>
    </div>`;
  }

  // 2. Compact 1-line Execution Forecast Bar (Option A)
  const modsText=(fc.models&&fc.models.length)?fc.models.join(' + '):(fc.short_label||'-');
  const sizeText=ov&&(ov.files_count||ov.commits_count)
    ?`${ov.files_count}파일 (+${ov.additions}/-${ov.deletions})${ov.commits_count?` · ${ov.commits_count}커밋`:''}`
    :(fc.reason||'-');
  h+=`<div class="msec"><div class="lbl">⚡ Auto 실행 예측</div>
    <div class="tforecast">
      <span class="tf-tier" title="${escA(fc.tier&&fc.tier!=='-'?`예상 티어: ${formatTierLabelJS(fc.tier,true)}`:'예상 티어')}">⚡ ${esc(fc.tier&&fc.tier!=='-'?formatTierLabelJS(fc.tier,true):'-')}</span>
      <span class="tf-div">|</span>
      <span class="tf-mod" title="배정 모델">${esc(modsText)}</span>
      <span class="tf-div">|</span>
      <span class="tf-size" title="선정 기준 · 규모">${esc(sizeText)}</span>
      <span class="tf-eta" title="${escA(fc.est_basis||'예상 소요 시간')}">⏱ ${esc(fc.est_label||'계산 중…')}</span>
    </div>
  </div>`;

  if(!b){
    h+=`<div class="tloading"><span class="spin"></span>PR 본문 · 변경 영역 · 회차 정보를 불러오는 중입니다…</div>`;
  }else{
    if(b.gh_error){
      h+=`<div class="msec"><div class="msec-box err" style="font-size:12px">⚠️ GitHub 메타데이터 조회 일부 실패 — 로컬 정보 기준으로 표시합니다 (${esc(b.gh_error)})</div></div>`;
    }

    const overviewRow=renderTriageOverviewRow(c,ov);
    let followupHtml='';
    if(fu){
      const deltaMeta=fu.head_changed
        ?(fu.delta_commits_count
          ?`이전 회차(<code>${esc(fu.prev_head)}</code>) 이후 <b>커밋 ${fu.delta_commits_count}건</b>이 추가되었습니다 (+${fu.delta_additions}/-${fu.delta_deletions}).`
          :`이전 회차(<code>${esc(fu.prev_head)}</code>) 이후 새 커밋으로 갱신되었습니다.`)
        :`이전 회차(${fu.turns}회차)와 동일한 커밋입니다.`;
      const obList=fu.open_blocking||[];
      const obShown=obList.slice(0,3);
      const obTotal=Math.max(fu.open_blocking_total||0,obList.length);
      const clAcc=c.closure?(c.closure.accepted!==undefined?c.closure.accepted:(c.closure.dismissed||0)):0;
      const clWdr=c.closure?(c.closure.withdrawn||0):0;
      const clItems=c.closure?[
        [c.closure.resolved,'✓','해결','#4ade80'],
        [clAcc,'🤝','답변 수용','#38bdf8'],
        [clWdr,'↩️','철회','#fb7185'],
        [c.closure.local_accepted||0,'🧷','로컬 해제','#f59e0b'],
        [c.closure.deferred,'📌','추후 반영','#38bdf8'],
        [c.closure.unresolved,'⚠️','미해결','#fb7185'],
        [c.closure.pending,'👀','확인 대기','#a78bfa'],
      ].filter(([n])=>n>0):[];
      followupHtml=`<div class="msec"><div class="lbl">🔄 이전 회차(${fu.turns}회차) 이후 변경 흐름</div>
        <div class="msec-box">
          <div style="font-size:12.5px;color:var(--ink)">${deltaMeta}</div>
          ${obList.length?`<div style="margin-top:10px;display:flex;flex-direction:column;gap:5px">
            <div style="font-size:11.5px;font-weight:700;color:var(--bad)">남은 이전 미해결 차단 (${obTotal}건${obTotal>obShown.length?` · 최근 ${obShown.length}건만 표시`:''})</div>
            ${obShown.map(ob=>`<div class="tblk-item"><div>${ob.foreign?'🧷 [타 리뷰어] ':''}${esc(ob.title)}</div>${ob.file?`<div class="tblk-loc"><code>${esc(ob.file)}${ob.line?':'+esc(ob.line):''}</code></div>`:''}</div>`).join('')}
          </div>`:''}
          ${clItems.length?`<div class="mchips" style="margin-top:9px">${clItems.map(([n,ic,lb,col])=>`<span class="mchip" style="${pill(col)};font-size:11.5px;padding:2px 8px">${ic} ${lb} ${n}</span>`).join('')}</div>`:''}
        </div></div>`;
    }

    // State-dependent layout: 2nd+ turn triage prioritizes follow-up delta & collapses PR brief into 1-line fold
    const isFollowup=Boolean(fu&&(fu.turns>0||(fu.open_blocking&&fu.open_blocking.length)));
    if(isFollowup){
      h+=followupHtml;
      const rawLines=((ov&&(ov.pr_summary||ov.body_excerpt))||'').split(/\r?\n/).map(s=>s.trim()).filter(Boolean);
      const pickedLine=rawLines.find(s=>!/^#+\s/.test(s))||rawLines[0]||'';
      const firstLine=pickedLine.replace(/^#+\s*/,'').replace(/^[-*>]\s*/,'').replace(/(\*\*|__|`|~~)/g,'').trim();
      const sigCnt=(ov&&ov.structural_signals)?ov.structural_signals.length:0;
      const badgeTxt=sigCnt?`신호 ${sigCnt}`:'';
      h+=`<details class="tbrief-fold">
        <summary><span class="tfold-title">📋 PR 목적 · 위험 신호</span>${firstLine?`<span class="tfold-sub" title="${escA(firstLine)}">${esc(firstLine.slice(0,90))}</span>`:''}${badgeTxt?`<span class="tfold-badge">${esc(badgeTxt)}</span>`:''}</summary>
        <div class="tbrief-fold-body">${overviewRow}</div>
      </details>`;
    }else{
      h+=overviewRow;
      h+=followupHtml;
    }
  }

  // 5. Deep-dive GitHub links bar → 모달 하단 고정 영역(renderTriageLinks)으로 분리
  return h;
}
function renderTriageLinks(c,b){
  const ov=(b&&b.overview)||null;
  const lk=(b&&b.links)||{
    pr_url:c.url||'',
    files_url:c.url?c.url+'/files':'',
    commits_url:c.url?c.url+'/commits':'',
    compare_url:'',
  };
  const linkBtns=[];
  if(lk.pr_url)linkBtns.push(`<a class="tlink" href="${escA(lk.pr_url)}" target="_blank">📄 PR 본문 ↗</a>`);
  if(lk.files_url)linkBtns.push(`<a class="tlink" href="${escA(lk.files_url)}" target="_blank">📁 변경 파일${ov&&ov.files_count?` (${ov.files_count})`:''} ↗</a>`);
  if(lk.commits_url)linkBtns.push(`<a class="tlink" href="${escA(lk.commits_url)}" target="_blank">📝 커밋${ov&&ov.commits_count?` (${ov.commits_count})`:''} ↗</a>`);
  if(lk.compare_url)linkBtns.push(`<a class="tlink pri" href="${escA(lk.compare_url)}" target="_blank">🔀 이전 회차 비교 ↗</a>`);
  if(!linkBtns.length)return '';
  return `<div class="tlinks">${linkBtns.join('')}<button type="button" class="tlink-ref" title="GitHub 정보 새로고침" onclick="loadTriageBrief(${c.id},true)">↻ 갱신</button></div>`;
}
function paintTriageBrief(c,b){
  const box=document.getElementById('triageBriefBody');
  if(box&&box.dataset.cardId===String(c.id))box.innerHTML=renderTriageBriefBody(c,b);
  const foot=document.getElementById('triageLinksFoot');
  if(foot&&foot.dataset.cardId===String(c.id)){
    const links=renderTriageLinks(c,b);
    foot.innerHTML=links;
    foot.hidden=!links;
  }
}
function toggleFocusBox(btn){
  const sec=btn.closest('.msec');
  const box=sec&&sec.querySelector('.tfocus-box');
  if(!box)return;
  const open=box.classList.toggle('open');
  btn.textContent=open?'접기 ▴':'전체 펼치기 ▾';
}
async function loadTriageBrief(cardId,force){
  const c=DATA.find(x=>x.id===cardId);if(!c)return;
  const key=cardId+':'+(c.head||'');
  const box=document.getElementById('triageBriefBody');
  if(!force&&TRIAGE_BRIEF_CACHE[key]){
    paintTriageBrief(c,TRIAGE_BRIEF_CACHE[key]);
    return;
  }
  if(force)paintTriageBrief(c,null);
  try{
    const r=await fetch(`/api/triage-brief?card_id=${encodeURIComponent(cardId)}${force?'&refresh=1':''}`);
    if(!r.ok)return;
    const b=await r.json();
    if(!b.gh_error)TRIAGE_BRIEF_CACHE[key]=b;
    paintTriageBrief(c,b);
  }catch(_){}
}
function stripHtmlComments(s){
  return String(s||'').replace(/<!--[\s\S]*?-->/g,'').replace(/\n{3,}/g,'\n\n').trim();
}
function toggleCmtBox(btn){
  const box=btn.closest('.cmtbox');
  if(!box)return;
  const open=box.classList.toggle('open');
  btn.textContent=open?'접기 ▴':'전체 펼치기 ▾';
}
const COMMENT_BODY_CACHE={};
async function loadCommentBody(elId,repo,url){
  const key=repo+':'+url;
  const apply=body=>{
    const el=document.getElementById(elId);
    if(!el)return;
    const clean=stripHtmlComments(body);
    if(!clean){
      el.innerHTML=`<a class="tlink" href="${escA(url)}" target="_blank">💬 원본 댓글 열기 ↗</a>`;
      return;
    }
    const isLong=clean.length>480||clean.split('\n').length>9;
    el.innerHTML=`<div class="cmtbox${isLong?'':' open'}">
      <div class="tbody cmt-clip">${renderMiniMd(clean)}</div>
      <div class="cmt-foot">
        <a href="${escA(url)}" target="_blank">원본 댓글 열기 ↗</a>
        ${isLong?`<button type="button" class="tfocus-btn" onclick="toggleCmtBox(this)">전체 펼치기 ▾</button>`:''}
      </div>
    </div>`;
  };
  if(COMMENT_BODY_CACHE[key]){apply(COMMENT_BODY_CACHE[key]);return;}
  try{
    const r=await fetch(`/api/comment-body?repo=${encodeURIComponent(repo)}&url=${encodeURIComponent(url)}`);
    if(!r.ok){apply('');return;}
    const j=await r.json();
    if(j.ok&&j.body){COMMENT_BODY_CACHE[key]=j.body;apply(j.body);}
    else apply('');
  }catch(_){apply('');}
}
function toggleTrackHist(btn){
  const sec=btn.closest('.msec');
  const box=sec&&sec.querySelector('.mtrack-box');
  if(!box)return;
  const open=box.classList.toggle('open');
  const cnt=btn.dataset.cnt||'';
  btn.textContent=open?'이력 접기 ▴':`이력 보기${cnt?` (${cnt})`:''} ▾`;
}
const LOCAL_ACCEPT_EV='operator local accept (foreign)';
const NB_DELETE_EV='operator removed non-blocking';
// M4: 승인 게이트 카드에서 '댓글은 DRYRUN 인데 승인은 실제로 나간다'를 클릭 전에 알린다.
// 실제 GitHub 승인 본문(approve_comment)에는 절대 섞지 않는다.
function dryrunApproveWarn(c){
  if(c.kind!=='approve'||!['approve_blocked','approving'].includes(c.status))return '';
  const mode=c.dry_run_approve?'승인도 DRYRUN':'승인은 실제 전송';
  const n=c.dryrun_findings_count;
  if(n===null||n===undefined)return `미게시 DRYRUN 지적 확인 불가 · ${mode}`;
  if(n>0)return `미게시 DRYRUN 지적 ${n}건 · ${mode}`;
  return '';
}
const BLK_LABEL={partial_review:'부분검토 미완료',sync_human_check:'동기화 확인 필요',open_blocking:'미해결 차단',foreign_blocking_open:'타 리뷰어 차단',author_decision_pending:'답변 확인 대기',pending_verify:'검증 대기',stale_head:'PR 커밋 이동',slot_failed:'AI 분석 실행 실패',audit_invalid:'경로 감사 실패',gate_source_unknown:'승인 근거 확인 불가(재 리뷰 필요)'};
function findingOutcomeBadge(f){
  const st=f.status||'';
  if(st==='dismissed'){
    const ev=(f.decision_evidence||'').trim();
    if(ev===LOCAL_ACCEPT_EV)return ['로컬 차단 해제','#f59e0b'];
    if(ev===(typeof NB_DELETE_EV!=='undefined'?NB_DELETE_EV:'operator removed non-blocking'))return ['삭제됨','#9fabbe'];
    const isOp=ev==='operator override';
    return isOp?['철회됨','#fb7185']:['답변 수용','#38bdf8'];
  }
  if(st==='deferred')return ['추후 반영','#38bdf8'];
  if(st==='resolved')return ['해결됨','#4ade80'];
  if(st==='rejected'){
    if(f.suppressed_reason==='post_verify_non_blocking_cap')return ['비차단 상한 초과 · 미게시','#9fabbe'];
    if(f.rejected_reason==='signal_gate_rejected_low_signal')return ['실무 영향 낮음 · 미게시','#9fabbe'];
    return ['오탐 제외 · 미게시','#9fabbe'];
  }
  if(st==='unresolved')return ['미해결','#fb7185'];
  if(st==='defer_pending')return ['추후 반영 대기','#a78bfa'];
  if(st==='dismiss_pending')return ['수용 대기','#a78bfa'];
  if(st==='pending_verify')return ['검증 대기','#fbbf24'];
  return null;
}
function openModal(c,focus){
  clearDigestTimer();
  window._OPEN_MODAL_CARD=c;
  window._DIGEST_AUTO_EXPAND_CARD_ID=null;
  clearRelaxReviewTimer();
  closeDiag();
  const m=document.getElementById('modal');const sm=smeta(c.status);
  const rc=repoColor(c.repo);
  const repoPill=`<span class="repopill" style="${pill(rc)}"><span class="rdot" style="background:${rc}"></span>${esc(repoShort(c.repo))}</span>`;
  const turns=Math.max(Number(c.prior_reviews)||0, Number(c.roundtrip_count)||0);
  const metaParts=[`<span>@${esc(c.author||'-')}</span>`, `<code>${esc(c.head||'-')}</code>`];
  if(c.status!=='triage'){
    const engTxt=c.engine==='auto'?'⚡ Auto (하이브리드)':rdLabel(c.engine,c);
    metaParts.push(`<span>${esc(engTxt)}</span>`);
  }
  let mInsightHtml='';
  if(c.insights){
    const ins=c.insights;
    const cm=prCatMeta(ins.category);
    const bits=[`<span class="kcat" style="${pill(cm.c)}">${cm.ic} ${cm.l}</span>`];
    const rm=prRiskMeta(ins.risk);
    if(rm)bits.push(`<span class="kcat" style="${pill(rm.c)}">${rm.ic} ${rm.l}</span>`);
    (ins.tickets||[]).forEach(tkt=>{
      bits.push(`<button type="button" class="kticket" onclick="setPrTicket(event,'${escA(tkt)}')" title="보드에서 ${escA(tkt)} PR 모아보기">🎫 ${esc(tkt)}</button>`);
    });
    (ins.related_prs||[]).forEach(rpr=>{
      if(c.repo)bits.push(`<a class="krel" href="https://github.com/${escA(c.repo)}/pull/${rpr}" target="_blank" title="연관 PR #${rpr} GitHub에서 열기">🔗 연관 #${rpr} ↗</a>`);
    });
    mInsightHtml=`<div class="minsight">${bits.join('')}</div>`;
  }
  let html=`<div class="mhead">
    <div class="mhead-bar">
      <div class="mhead-l">${repoPill}<span class="mpr">#${c.pr}</span><span class="statuspill" style="${pill(sm.c)}">${sm.ko}</span></div>
      <div class="mhead-r"><button type="button" class="mclose" title="닫기 (ESC)" onclick="closeM()">✕</button></div>
    </div>
    <h3>${esc(c.title)||'(제목없음)'}</h3>
    <div class="mmeta">${metaParts.join('<span>·</span>')}</div>
    ${mInsightHtml}
  </div>`;

  // Dedicated 1-screen 0-LLM Launch Briefing for triage AND intake (queue) cards
  if(c.status==='triage'||c.status==='intake'){
    let body='';
    if(c.status==='intake')
      body+=`<div class="tbanner"><span class="tbanner-h" style="color:var(--accent)">⏳ 대기열 등록됨</span><span class="tbanner-sep">·</span><span class="tbanner-txt">실행 중인 리뷰가 끝나면 자동으로 분석을 시작합니다.</span></div>`;
    if(c.status==='triage'&&c.triage_hold&&c.triage_hold.is_held){
      const th=c.triage_hold;
      const rBits=[];
      if(th.is_conflict)rBits.push(`base(${th.base_ref||'기본 브랜치'})와 머지 충돌`);
      if(th.age_tier==='dormant')rBits.push(`마지막 커밋 후 ${th.age_days}일 장기 방치`);
      else if(th.age_tier==='stale')rBits.push(`마지막 커밋 후 ${th.age_days}일 무활동`);
      const tipStr=fmtPrHoldTooltip(th);
      body+=`<div class="msec msec-plain"><div class="fgap-banner${th.is_conflict?' fgap-alert':''}"><span class="tbanner-h" style="color:${th.is_conflict?'var(--bad,#fb7185)':'var(--warn)'}">⏸ 보류 PR</span><span class="tbanner-sep">·</span><span class="tbanner-txt">${esc(rBits.join(' · '))}${tipStr?' ('+esc(tipStr)+')':''} — 자동 리뷰가 보류되며, 새 커밋 push·충돌 해소 시 활성 목록으로 자동 복귀합니다.</span></div></div>`;
    }
    if(c.error)body+=`<div class="msec"><div class="lbl">참고 / 안내</div><div class="msec-box err"><div class="pre">${esc(c.error)}</div></div></div>`;
    if(c.relax&&(c.relax.pending_count||c.relax.total_accept_count||c.relax.mode||c.relax.unpublished_reply_count)){
      body+=`<div class="msec msec-relax-active" id="relaxPanelHost"><div class="lbl"><span>작성자 요청 · 완화 상태</span><button type="button" class="tfocus-btn" id="relaxSyncBtn" style="margin-left:auto" onclick="refreshRelaxForOpenCard()">🔄 댓글 동기화</button><button type="button" class="tfocus-btn" id="relaxReinterpretBtn" title="배포 이전 댓글을 포함해 이 PR의 작성자 답글을 다시 해석합니다" onclick="relaxReinterpret()">🔍 답글 다시 해석</button></div><div id="relaxModeBannerSlot"></div><div id="relaxStatusSlot"></div><div id="relaxPendingSlot"><div class="tloading"><span class="spin"></span>불러오는 중…</div></div><div id="relaxHistorySlot"></div></div>`;
    }
    const cached=TRIAGE_BRIEF_CACHE[c.id+':'+(c.head||'')]||null;
    body+=`<div id="triageBriefBody" data-card-id="${c.id}">${renderTriageBriefBody(c,cached)}</div>`;
    if(c.status==='triage'){
      body+=renderDigestHostHtml(c);
    }
    m.className='modal mflex';
    const footLinks=renderTriageLinks(c,cached);
    m.innerHTML=`${html}<div class="mbody">${body}</div><div class="mfoot tfoot" id="triageLinksFoot" data-card-id="${c.id}"${footLinks?'':' hidden'}>${footLinks}</div>`;
    document.getElementById('ov').classList.add('show');
    window._OPEN_RELAX_CARD=c;
    window._OPEN_DIGEST_CARD=c;
    if(document.getElementById('relaxPanelHost'))loadRelaxPanel(c,false);
    if(document.getElementById('digestPanelHost'))loadDigestPanel(c);
    if(!cached)loadTriageBrief(c.id,false);
    return;
  }

  const isInProgress=['reviewing','verifying','commenting'].includes(c.status);
  let bodyHtml='';
  if(c.progress)bodyHtml+=`<div class="msec msec-plain">${renderModalProgress(c.progress)}</div>`;
  if(c.error)bodyHtml+=`<div class="msec"><div class="lbl">실패 사유</div><div class="msec-box err"><div class="pre">${esc(c.error)}</div></div></div>`;
  const hasRelaxInfo=Boolean(c.relax&&(c.relax.pending_count||c.relax.total_accept_count||c.relax.mode||c.relax.unpublished_reply_count));
  const hasActiveRelax=Boolean(c.relax&&(c.relax.pending_count||c.relax.mode));

  const mblk=c.kind==='approve'?(c.approve_blockers||[]):(c.lgtm_blockers||[]);
  const coverage=c.coverage;
  const hasRealCov=Boolean(coverage||c.hybrid_tier||c.reviewed_files_count||(c.omitted_code_files||[]).length||(c.circuit_breaker_files||[]).length||turns);
  const showCov=c.pipeline==='hybrid'&&(hasRealCov||(!isInProgress&&mblk.length));
  if(showCov){
    const openBlkLbl=c.open_blocking?`미해결 차단 ${c.open_blocking}건`:'미해결 차단';
    const blkLabels={...BLK_LABEL,open_blocking:openBlkLbl,
      foreign_blocking_open:c.foreign_blocking?`타 리뷰어 차단 ${c.foreign_blocking}건`:'타 리뷰어 차단',
      author_decision_pending:c.pending_blocking?`답변 확인 대기 ${c.pending_blocking}건`:'답변 확인 대기'};
    const covParts=[];
    if(c.hybrid_tier){
      const tierKo=formatTierLabelJS(c.hybrid_tier,true);
      const reasonKo=c.hybrid_tier_reason?formatTierReasonJS(c.hybrid_tier_reason):'';
      const reasonTitle=reasonKo?`리뷰 티어: ${tierKo} · ${reasonKo}`:`리뷰 티어: ${tierKo}`;
      covParts.push(`<span class="tf-tier" title="${escA(reasonTitle)}">⚡ ${esc(tierKo)}</span>`);
      if(reasonKo)
        covParts.push(`<span class="tf-size" title="${escA(reasonTitle)}">근거: ${esc(reasonKo)}</span>`);
    }
    if(turns)covParts.push(`<span class="tf-mod">${turns}회차${c.roundtrip_count?` (왕복 ${c.roundtrip_count}회)`:''}</span>`);
    if(coverage){
      covParts.push(`<span class="tf-mod">필수 검토 ${coverage.required_reviewed}/${coverage.required_total}개</span>`);
      if(coverage.optional_reviewed)
        covParts.push(`<span class="tf-size">선택 검토 ${coverage.optional_reviewed}개</span>`);
    }else if(c.reviewed_files_count||c.waived_files_count){
      covParts.push(`<span class="tf-size">누적 검토 ${c.reviewed_files_count||0}개${c.waived_files_count?` · 수동 생략 ${c.waived_files_count}개`:''}</span>`);
    }
    const blkChips=mblk.length
      ?mblk.map(b=>`<span class="stag" style="${pill('#fbbf24')}">${esc(blkLabels[b]||b)}</span>`).join(' ')
      :isInProgress?'<span>검토 중</span>'
      :`<span style="color:var(--good);font-weight:700;font-size:12px">차단 없음</span>`;
    const waived=new Set(coverage?.waived||[]);
    const omitFiles=coverage?.required_pending||(c.omitted_code_files||[]).filter(p=>!waived.has(p));
    const extraBoxes=[];
    const optional=coverage?.optional_omitted||[];
    const excluded=coverage?.excluded||[];
    if(optional.length||waived.size||excluded.length){
      const fileList=(label,reason,files)=>files.length?`<div class="coverage-group">
        <b>${label} ${files.length}개</b> · ${reason}
        <div class="pre">${esc(files.join('\n'))}</div></div>`:'';
      const counts=[excluded.length?`정책 제외 ${excluded.length}개`:'',optional.length?`선택 파일 ${optional.length}개 생략`:'',waived.size?`필수 파일 ${waived.size}개 수동 생략`:''].filter(Boolean);
      extraBoxes.push(`<details class="tmore coverage-more"><summary>${counts.join(' · ')} · 파일과 사유 보기</summary>
        ${fileList('선택 파일','미검토 상태여도 승인을 보류하지 않습니다.',optional)}
        ${fileList('필수 파일','부분검토 통과로 생략했습니다. 검토 완료 수에 포함되지 않습니다.',[...waived])}
        ${fileList('정책 제외','리뷰 당시 제외 규칙에 해당해 검토 대상에서 빠졌습니다.',excluded)}
      </details>`);
    }
    if(omitFiles.length){
      const areas=groupAreasJS(omitFiles,4);
      const areaChips=areas.map(([a,n])=>`<span class="mchip" style="font-size:11px;padding:2px 8px">📁 ${esc(a)} <b>${n}</b></span>`).join('');
      extraBoxes.push(`<div class="msec-box" style="margin-top:8px">
        <div style="font-size:12px;color:var(--ink);line-height:1.5">📦 <b>필수 파일 ${omitFiles.length}개</b>가 남았습니다.${mblk.includes('partial_review')&&c.kind==='review'&&c.status==='commented'?' 이어서 리뷰하거나 부분검토 통과를 선택하세요.':''}</div>
        ${areaChips?`<div class="mchips" style="margin-top:8px">${areaChips}</div>`:''}
        <details class="tmore"><summary>미검토 파일 목록 보기 (${omitFiles.length}개)</summary><div class="pre" style="margin-top:6px;font-size:11.5px;color:var(--muted)">${esc(omitFiles.join('\n'))}</div></details>
      </div>`);
    }
    const oversized=(c.oversize_files||[]).filter(p=>!waived.has(p));
    if(oversized.length)
      extraBoxes.push(`<div class="msec-box" style="margin-top:8px;font-size:12px"><b>예산 초과(단일 파일 대형):</b> ${esc(oversized.join(', '))}</div>`);
    if((c.circuit_breaker_files||[]).length)
      extraBoxes.push(`<div class="msec-box err" style="margin-top:8px;font-size:12px"><b>⚠️ 반복 수정 구간 경고:</b> ${esc(c.circuit_breaker_files.join(', '))}</div>`);
    let mbtns='';
    if(c.kind==='review'&&c.status==='commented'){
      if(mblk.includes('partial_review'))
        mbtns+=`<button class="go" onclick="drainCoverage(event,${c.id},'${escA(c.engine||'')}')">🔍 남은 파일 이어서 리뷰</button><button onclick="overridePartialReview(event,${c.id})">🔓 부분검토 통과</button>`;
      if(mblk.includes('sync_human_check'))
        mbtns+=`<button class="go" onclick="overrideSyncCheck(event,${c.id})">✅ 동기화 사람확인 완료</button>`;
    }
    bodyHtml+=`<div class="msec"><div class="lbl">하이브리드 커버리지 · 차단 게이트</div>
      <div class="tforecast">
        ${covParts.join('<span class="tf-div">|</span>')}
        <span class="tf-eta" style="display:inline-flex;align-items:center;gap:5px">${blkChips}</span>
      </div>
      ${extraBoxes.join('')}
      ${mbtns?`<div class="btns">${mbtns}</div>`:''}
    </div>`;
  }

  // Merge readiness summary bar for done (머지 대기) cards
  if(c.status==='done'&&(c.merge_status||c.approved_at||c.done_mode==='comment_only')){
    const ms=c.merge_status||{};
    const rlist=(Array.isArray(ms.reasons)&&ms.reasons.length)?ms.reasons:(ms.readiness?[ms.readiness]:[]);
    const rChips=rlist.length
      ?rlist.map(k=>{const [lb,col]=mergeReadinessInfo(k);return `<span class="stag" style="${pill(col)}">${lb}</span>`;}).join(' ')
      :`<span style="font-size:12px;color:var(--muted)">PR 동기화 후 머지 상태 표시</span>`;
    const ciMap={SUCCESS:'CI 통과',FAILURE:'CI 실패',PENDING:'CI 진행 중',NONE:'CI 없음'};
    const mParts=[];
    if(ms.base_ref)mParts.push(`<span class="tf-mod">→ ${esc(ms.base_ref)}</span>`);
    if(ms.checks_state)mParts.push(`<span class="tf-size">${ciMap[ms.checks_state]||ms.checks_state}</span>`);
    const wa=fmtWaitAge(c.approved_at);
    if(wa)mParts.push(`<span class="tf-size"${wa.stale?' style="color:var(--warn);font-weight:650"':''} title="${escA(wa.tip)}">${esc(wa.label)}</span>`);
    if(c.done_mode==='comment_only')mParts.push(`<span class="stag" style="${pill('#66cfef')}">💬 코멘트 게시 · 신규 승인 없음</span>`);
    else if(c.done_mode==='own_pr')mParts.push(`<span class="stag" style="${pill('#38bdf8')}">👤 본인 PR</span>`);
    else if(c.done_mode==='dryrun')mParts.push(`<span class="stag" style="${pill('#fbbf24')}">🧪 dry-run 승인</span>`);
    bodyHtml+=`<div class="msec"><div class="lbl">머지 준비 상태</div>
      <div class="tforecast">
        <span style="display:inline-flex;align-items:center;gap:5px;flex-wrap:wrap">${rChips}</span>
        ${mParts.length?`<span class="tf-div">|</span>${mParts.join('<span class="tf-div">·</span>')}`:''}
      </div>
    </div>`;
  }

  // M4/M3: 운영자 경고는 승인 본문 '바깥' 배너로만 — 실제 GitHub 승인 본문에는 섞지 않는다.
  if(c.kind==='approve'){
    const dw=dryrunApproveWarn(c);
    if(dw)bodyHtml+=`<div class="msec msec-plain"><div class="tbanner dryrun-warn"><span class="tbanner-h" style="color:var(--warn)">🧪 ${esc(dw)}</span><span class="tbanner-sep">·</span><span class="tbanner-txt">${c.gate_source_review_id?`리뷰 댓글은 GitHub에 게시되지 않았습니다. 필요하면 CLI <code>./hermes publish-dryrun ${Number(c.gate_source_review_id)}</code> 로 근거 리뷰 #${Number(c.gate_source_review_id)} 의 지적을 먼저 게시하세요.`:'승인 근거 리뷰를 확인할 수 없어 미게시 여부를 판단하지 못했습니다 — 재 리뷰로 근거를 다시 만드세요.'}</span></div></div>`;
    const ab=c.approve_blockers||[];
    if(ab.length)bodyHtml+=`<div class="msec msec-plain"><div class="tbanner approve-hold"><span class="tbanner-h" style="color:var(--bad,#fb7185)">⛔ 승인 보류</span><span class="tbanner-sep">·</span><span class="tbanner-txt">${esc(ab.map(b=>b==='foreign_blocking_open'&&c.foreign_blocking?`미해결 타 리뷰어 차단 ${c.foreign_blocking}건`:(BLK_LABEL[b]||b)).join(', '))} — 승인을 눌러도 전송 전 재검사에서 보류되고 리뷰 카드로 돌아갑니다.</span></div></div>`;
  }
  if(['approve_blocked','done'].includes(c.status)){
    bodyHtml+=renderDigestHostHtml(c);
  }
  // Approval comment preview (approve_blocked/approving) or posted approval comment (done) — above 이전 리뷰
  if(c.status==='review_posting'){
    bodyHtml+=`<div class="msec"><div class="lbl">코멘트 게시 확인 중 ${reviewActionButton(c)}</div>전송 결과가 불확실하면 GitHub 기록을 먼저 확인합니다. 자동 승인하거나 다시 전송하지 않습니다.</div>`;
  }else if(c.kind==='approve'&&c.approve_comment){
    const cleanAp=stripHtmlComments(c.approve_comment);
    if(cleanAp){
      const apLbl=c.done_mode==='comment_only'?'게시한 코멘트 · 신규 승인 없음':c.status==='done'?'승인 리뷰':'승인 선택 시 게시할 내용';
      const isLong=cleanAp.length>480||cleanAp.split('\n').length>9;
      const canOptNote=Boolean(c.status==='approve_blocked'&&c.foreign_gap&&c.foreign_gap.has_signal);
      const draftNote=canOptNote?buildApprovePerspectiveDraft(c):'';
      window._OPEN_APPROVE_BASE_BODY=cleanAp;
      const optNoteHtml=canOptNote?`<div class="ap-note-wrap" style="margin-bottom:8px;padding:8px 10px;border:1px dashed var(--line);border-radius:8px;background:rgba(45,212,191,.04)">
        <label style="display:flex;align-items:center;gap:6px;font-size:12px;font-weight:600;color:var(--ink);cursor:pointer">
          <input type="checkbox" id="apNoteChk_${Number(c.id)}" onchange="toggleApproveNoteBox(${Number(c.id)})">
          <span>작성자·원 리뷰어 확인용 검증 관점 함께 남기기 (예외 공유 · 기본 미첨부)</span>
        </label>
        <div id="apNoteEditor_${Number(c.id)}" hidden style="margin-top:7px">
          <div style="font-size:11px;color:var(--muted);margin-bottom:4px">반박이 아닌 <b>이슈/비이슈 재검증에 도움이 될 관점</b>만 간단히 담아 승인 본문에 덧붙입니다. 원 리뷰어 @멘션은 자동 제거됩니다.</div>
          <textarea id="apNoteTxt_${Number(c.id)}" rows="5" oninput="updateApprovePreview(${Number(c.id)})" style="width:100%;font-size:12px;line-height:1.45;padding:7px 9px;border-radius:6px;border:1px solid var(--line);background:var(--bg);color:var(--ink);font-family:inherit;resize:vertical">${esc(draftNote)}</textarea>
        </div>
      </div>`:'';
      bodyHtml+=`<div class="msec"><div class="lbl">${apLbl} ${reviewActionButton(c)}</div>
        ${optNoteHtml}
        <div class="cmtbox${isLong?'':' open'}" id="apPreviewWrap_${Number(c.id)}">
          <div class="tbody cmt-clip" id="apPreviewBody_${Number(c.id)}">${renderApprovalPreview(cleanAp)}</div>
          ${isLong?`<div class="cmt-foot"><span></span><button type="button" class="tfocus-btn" onclick="toggleCmtBox(this)">전체 펼치기 ▾</button></div>`:''}
        </div>
      </div>`;
    }
  }

  // Closure summary (closed outcomes only — active unresolved/pending live in the ledger groups below)
  const clHist=Array.isArray(c.closure_history)?c.closure_history:[];
  const clAcc=c.closure?(c.closure.accepted!==undefined?c.closure.accepted:(c.closure.dismissed||0)):0;
  const clWdr=c.closure?(c.closure.withdrawn||0):0;
  const clDoneItems=c.closure?[
    [c.closure.resolved,'<span style="color:var(--good);font-weight:700">✓</span>','해결'],
    [clAcc,'🤝','답변 수용'],
    [clWdr,'↩️','철회'],
    [c.closure.local_accepted||0,'🧷','로컬 해제'],
    [c.closure.deferred,'📌','추후 반영'],
  ].filter(([n])=>n>0):[];

  const fbItems=c.feedback?[
    [c.feedback.up,'👍','도움됨'],
    [c.feedback.down,'👎','과도/오탐'],
    [c.feedback.confused,'😕','불명확'],
    [c.feedback.replies,'💬','작성자 답글'],
  ].filter(([n])=>n>0):[];
  const fbInlineHtml=fbItems.length?`<div class="mfeedback-inline"><span class="mfeedback-inline-lbl">GitHub 반응</span>${fbItems.map(([n,ic,lb])=>`<span class="mtrack-it">${ic} ${lb} <b>${n}</b></span>`).join('<span class="tf-div">·</span>')}${c.feedback&&c.feedback.needs_inspection?`<span class="stag" style="${pill('#fbbf24')}">확인 필요</span>`:''}</div>`:'';

  // Briefing fold layer: 1) PR purpose/risks (0-LLM) + 2) Cross-reviewer open thread digest (on-demand)
  const digestEligibleCard=['commented','approve_blocked','done'].includes(c.status);
  if(digestEligibleCard){
    const postCached=TRIAGE_BRIEF_CACHE[c.id+':'+(c.head||'')]||null;
    bodyHtml+=`<details class="tbrief-fold" id="postReviewBriefFold" data-card-id="${c.id}" ontoggle="if(this.open)loadTriageBrief(${c.id},false)">
      <summary><span class="tfold-title">📋 PR 목적 · 위험 신호 보기</span><span class="tfold-sub">펼쳐서 PR 요약·구조적 위험 신호 확인</span></summary>
      <div id="triageBriefBody" data-card-id="${c.id}" class="tbrief-fold-body">${postCached?renderTriageBriefBody(c,postCached):'<div class="tloading"><span class="spin"></span>불러오는 중…</div>'}</div>
    </details>`;
    if(c.status==='commented')bodyHtml+=renderDigestHostHtml(c);
  }

  // Unified Lookout Findings + Author Relax + Closed Lifecycle History Ledger
  const closed=f=>['resolved','dismissed','deferred'].includes(f.status);
  const hasClosedLedger=Boolean(clDoneItems.length||clHist.length||c.findings.some(closed));
  const showReviewCommentsSec=Boolean(c.findings.length||hasRelaxInfo||hasClosedLedger||['commented','approve_blocked'].includes(c.status));
  if(!showReviewCommentsSec&&fbInlineHtml){
    bodyHtml+=`<div class="msec">${fbInlineHtml}</div>`;
  }
  if(showReviewCommentsSec){
    const mine=f=>['dismiss_pending','defer_pending'].includes(f.status);
    const others=f=>f.comment_id==='exists';
    const rejected=f=>f.status==='rejected';
    // M2: 차단 결정 버튼은 처리 가능한 카드(피드백 완료 review)에서만, 비차단 삭제 버튼은 승인 대기·리뷰 카드에서 노출한다.
    const actionable=c.kind==='review'&&c.status==='commented';
    const openBlk=f=>['posted','confirmed','unresolved'].includes(f.status)&&(!f.blocking_level||f.blocking_level==='blocking');
    const openNb=f=>['posted','confirmed','unresolved'].includes(f.status)&&(f.blocking_level==='non_blocking'||f.blocking_level==='nit');
    const canDeleteNb=(c.kind==='approve'&&c.status==='approve_blocked')||(c.kind==='review'&&['commented','lgtm','done'].includes(c.status));
    const nbDelEv=typeof NB_DELETE_EV!=='undefined'?NB_DELETE_EV:'operator removed non-blocking';
    const gateRows=c.findings.filter(mine);
    const oursRows=c.findings.filter(f=>!mine(f)&&!others(f)&&!rejected(f)&&!closed(f));
    const themRows=c.findings.filter(f=>!mine(f)&&others(f)&&!rejected(f)&&!closed(f));
    const rejRows=c.findings.filter(rejected);
    const closedCardRows=c.findings.filter(closed);
    const oursBlk=oursRows.filter(openBlk).length;
    const oursNb=oursRows.length-oursBlk;
    const themBlk=themRows.filter(openBlk).length;
    const themNb=themRows.length-themBlk;
    const initPendingN=Number((c.relax&&c.relax.pending_count)||0);
    const gateTotal=gateRows.length+initPendingN;
    const totalOpenBlk=oursBlk+themBlk;
    const totalOpenNb=oursNb+themNb;

    const hdrChips=[];
    if(gateTotal)hdrChips.push(`<span class="stag" style="${pill('#fbbf24')}">확인 필요 ${gateTotal}건</span>`);
    if(totalOpenBlk)hdrChips.push(`<span class="stag" style="${pill('#fb7185')}">열린 차단 ${totalOpenBlk}건</span>`);
    if(totalOpenNb)hdrChips.push(`<span class="stag" style="${pill('#9fabbe')}">비차단 ${totalOpenNb}건</span>`);
    if(!gateTotal&&!totalOpenBlk&&!totalOpenNb&&hasClosedLedger)hdrChips.push(`<span class="stag" style="${pill('#4ade80')}">열린 지적 없음</span>`);

    const allCopyItems=[...gateRows,...oursRows,...themRows].sort((a,b)=>{
      const ab=(!a.blocking_level||a.blocking_level==='blocking')?0:1;
      const bb=(!b.blocking_level||b.blocking_level==='blocking')?0:1;
      return ab!==bb?ab-bb:(Number(a.id)-Number(b.id));
    });
    window._OPEN_COPY_FINDINGS=allCopyItems;
    const copyAllBtn=allCopyItems.length
      ?`<button type="button" class="tfocus-btn" id="copyAllFindingsBtn" style="margin-left:auto" title="현재 열린 차단·비차단 지적 전체를 사실 검증 요청 프롬프트와 함께 복사합니다" onclick="copyAllFindings(event,this)">📋 전체 복사 (${allCopyItems.length})</button>`
      :'';
    const syncStyle=copyAllBtn?'':' style="margin-left:auto"';
    const syncBtn=`${copyAllBtn}<button type="button" class="tfocus-btn" id="relaxSyncBtn"${syncStyle} title="GitHub PR의 완화 요청 댓글을 동기화합니다" onclick="refreshRelaxForOpenCard()">🔄 댓글 동기화</button><button type="button" class="tfocus-btn" id="relaxReinterpretBtn" title="배포 이전 댓글을 포함해 이 PR의 작성자 답글을 다시 해석합니다" onclick="relaxReinterpret()">🔍 답글 다시 해석</button>`;
    bodyHtml+=`<div class="msec${hasActiveRelax?' msec-relax-active':''}" id="relaxPanelHost"><div class="lbl"><span>리뷰 지적 · 완화</span>${hdrChips.length?`<span style="display:inline-flex;gap:5px;align-items:center;flex-wrap:wrap">${hdrChips.join('')}</span>`:''}${syncBtn}</div>`;
    bodyHtml+=`${fbInlineHtml}<div id="relaxModeBannerSlot"></div><div id="relaxStatusSlot"></div>`;

    const gateHidden=(!gateRows.length&&!initPendingN)?' hidden':'';
    const gateOpen=(gateRows.length||initPendingN)?' open':'';
    const initGateTitle=initPendingN
      ?(gateRows.length?`👀 작성자 답변 · 완화 요청 · ${gateRows.length+initPendingN}건 (답변 ${gateRows.length} · 완화 ${initPendingN})`:`👀 작성자 답변 · 완화 요청 · ${initPendingN}건`)
      :`👀 답변 확인 필요 · ${gateRows.length}건`;
    const renderFindingCard=(f,gk)=>{
      const sc=SEVC[f.severity]||'#6b7688';
      const sevKo={critical:'치명',high:'높음',medium:'보통',low:'낮음',blocking:'차단','should-fix':'수정 권장',nit:'참고'}[f.severity]||f.severity||'?';
      const confKo={high:'높음',medium:'보통',low:'낮음'}[f.confidence]||f.confidence||'?';
      const demoteCatKo={platform_runtime_assumption:'플랫폼·런타임 미확인 전제',base_unexpanded:'기존 동작 · 범위 미확대',debug_or_test_only_caller:'디버그·테스트 전용 호출자',documented_intended_tradeoff:'문서화된 의도적 트레이드오프',low_practical_impact:'실무 실익 부족 · 경계선 참고',rare_recoverable_edge:'드물고 복구 가능한 제한적 영향',verified:'검증 확인'}[f.demote_category||'verified']||f.demote_category||'검증 확인';
      const ob=findingOutcomeBadge(f);
      const origUrl=(typeof f.comment_id==='string'&&/^https:\/\/github\.com\//.test(f.comment_id))?f.comment_id:'';
      const foreignUrl=(typeof f.foreign_comment_url==='string'&&/^https:\/\/github\.com\//.test(f.foreign_comment_url))?f.foreign_comment_url:'';
      const foreignQUrl=(typeof f.foreign_question_comment_url==='string'&&/^https:\/\/github\.com\//.test(f.foreign_question_comment_url))?f.foreign_question_comment_url:'';
      const foreignWho=f.foreign_reviewer?` (${f.foreign_reviewer})`:'';
      const dispHtml=f.latest_disposition?renderFindingDispositionBadge(f.latest_disposition,f.id):'';
      const closedEvHtml=(f.status==='deferred'||f.status==='dismissed')&&f.decision_evidence
        ?`<div class="lbl2">${['operator override',LOCAL_ACCEPT_EV,nbDelEv].includes(f.decision_evidence)?'처리 이력':'작성자 결정 근거'}</div><div class="tbody">${renderMiniMd(f.decision_evidence==='operator override'?'운영자가 직접 의견을 철회했습니다.':f.decision_evidence===LOCAL_ACCEPT_EV?'운영자가 다른 리뷰어의 차단 지적을 로컬에서 수용·해제했습니다(코드 수정 확인 아님).':f.decision_evidence===nbDelEv?'운영자가 비차단 지적을 삭제했습니다.':f.decision_evidence)}</div>`:'';
      return `<div class="finding" data-finding-id="${Number(f.id)}" data-group="${gk}" style="border-left-color:${stripe(sc)}">
        <div class="ft-row"><div class="ft">${esc(f.title)}</div><button type="button" class="tfocus-btn copy-item-btn" title="이 지적 내용과 사실 검증 요청 프롬프트를 복사합니다" onclick="copyFindingItem(event,${Number(f.id)},this)">📋 복사</button></div>
        <div class="meta">
          ${f.blocking_level?`<span class="sevtag" style="${pill(f.blocking_level==='blocking'?'#fb7185':f.blocking_level==='non_blocking'?'#fbbf24':'#9fabbe')}">${esc(f.blocking_level==='blocking'?'차단':f.blocking_level==='non_blocking'?(f.demoted_from==='blocking'?'비차단·검증됨':'비차단'):'참고')}</span>`:''}
          <span class="sevtag" style="${pill(sc)}">${esc(sevKo)}</span>
          <span>확신도 ${esc(confKo)}</span><span>·</span>
          <code>${esc(f.file||'')}${f.line?(':'+esc(f.line)):''}</code>
          ${origUrl?`<a href="${escA(origUrl)}" target="_blank" rel="noopener" style="font-size:11.5px">원본 지적 ↗</a>`:''}
          ${gk==='them'&&foreignUrl?`<a href="${escA(foreignUrl)}" target="_blank" rel="noopener" style="font-size:11.5px">타 리뷰어 댓글${esc(foreignWho)} ↗</a>`:''}
          ${gk==='them'&&foreignQUrl?`<a href="${escA(foreignQUrl)}" target="_blank" rel="noopener" style="font-size:11.5px">확인 질문 댓글 ↗</a>`:''}
          ${f.comment_id==='DRYRUN'?`<span class="sevtag" style="${pill('#9fabbe')}">미게시(DRYRUN)</span>`:''}
          ${ob?`<span class="sevtag" style="${pill(ob[1])};margin-left:auto">${esc(ob[0])}</span>`:''}
        </div>
        ${gk==='ours'?`<div class="finding-relax-link" hidden><span>🤝 위 완화 요청 영역에서 검토·수락/거절을 진행 중입니다</span><button type="button" class="tfocus-btn" onclick="const f=this.closest('.finding');if(!f)return;const exp=f.classList.toggle('finding-expand-body');this.textContent=exp?'원문 접기 ▴':'원문 보기 ▾'">원문 보기 ▾</button></div>`:''}
        ${f.demoted_from==='blocking'&&f.demote_reason?`<div class="tbody" style="margin-bottom:6px;color:var(--muted)">비차단 전환 사유 (${esc(demoteCatKo)}): ${esc(f.demote_reason)}</div>`:''}
        <div class="tbody">${renderMiniMd(f.problem||'')}</div>
        ${f.fix?`<div class="lbl2">제안</div><div class="tbody">${renderMiniMd(f.fix)}</div>`:''}
        ${gk==='them'?(openBlk(f)
          ?`<div class="tbody muted" style="margin-top:6px">다른 리뷰어가 같은 지적을 이미 올려 중복 게시는 생략했습니다. 그 스레드가 해소되거나 운영자가 내 승인 보류를 해제하기 전까지 이 인스턴스의 승인을 막습니다.</div>${dispHtml}<div class="frv-slot" data-finding-review-id="${Number(f.id)}" data-finding-foreign="1"></div>${actionable?renderForeignReleaseDrawer(f,c):''}<div class="btns">${['commented','approve_blocked'].includes(c.status)?`<button type="button" class="rlx-btn rlx-btn-review" data-frv-btn="${Number(f.id)}" title="작성자 맥락·스레드가 옳다고 가정하고, 코드 흐름상 정상 동작 원인과 차단 사유 실제 재현 여부를 AI로 검증합니다 (읽기 전용)" onclick="startFindingReview(${Number(f.id)})">🔎 코드 흐름 재검토</button>`:''}${actionable?`<button type="button" class="rlx-btn btn-withdraw foreign-dismiss" title="PR 공유 댓글 없이 내 승인 보류에서만 즉시 제외합니다" ${fadAttrs(f,c,'operator_dismiss',true)}>내 승인 보류만 해제</button>`:''}</div>`
          :`<div class="tbody muted" style="margin-top:6px">다른 리뷰어가 같은 의견을 이미 올렸습니다. 중복 게시를 피하려고 묶음에서 뺐습니다.</div>${dispHtml}${openNb(f)&&canDeleteNb?`<div class="btns"><button type="button" class="rlx-btn btn-withdraw" title="이 타 리뷰어 중복 비차단 지적을 대시보드 목록에서 삭제합니다 (GitHub 댓글은 유지)" ${fadAttrs(f,c,'dismiss_non_blocking',true,'them')}>🗑️ 삭제</button></div>`:''}`):''}
        ${gk==='ours'?`${dispHtml}${openBlk(f)?`<div class="finding-reply-slot" data-reply-fid="${Number(f.id)}"></div><div class="frv-slot" data-finding-review-id="${Number(f.id)}" data-finding-foreign="0"></div>`:''}${closedEvHtml}<div class="finding-direct-actions">${actionable&&openBlk(f)?renderFindingDispositionDrawer(f,c):''}${(openBlk(f)&&['commented','approve_blocked'].includes(c.status))||(actionable&&openBlk(f))||(openNb(f)&&canDeleteNb)?`<div class="btns">${openBlk(f)&&['commented','approve_blocked'].includes(c.status)?`<button type="button" class="rlx-btn rlx-btn-review" data-frv-btn="${Number(f.id)}" title="작성자 맥락·스레드가 옳다고 가정하고, 코드 흐름상 정상 동작 원인과 차단 사유 실제 재현 여부를 AI로 검증합니다 (읽기 전용)" onclick="startFindingReview(${Number(f.id)})">🔎 코드 흐름 재검토</button>`:''}${actionable&&openBlk(f)?`<button type="button" class="rlx-btn btn-withdraw" ${fadAttrs(f,c,'operator_dismiss',false)}>의견 철회</button>`:''}${openNb(f)&&canDeleteNb?`<button type="button" class="rlx-btn btn-withdraw" title="이 비차단 지적을 삭제해 승인·게시 예정 댓글과 목록에서 제외합니다" ${fadAttrs(f,c,'dismiss_non_blocking',false,'ours')}>🗑️ 삭제</button>`:''}</div>`:''}</div>`:''}
        ${gk==='gate'?`${dispHtml}<div class="lbl2">작성자 답변</div><div class="tbody">${renderMiniMd(f.decision_evidence||'')}</div>${f.status==='defer_pending'?`<div class="lbl2">추후 반영 참조</div><div class="tbody">${renderMiniMd(f.decision_follow_up||'참조 없음')}</div>`:''}<div class="frv-slot" data-finding-review-id="${Number(f.id)}" data-finding-foreign="0" data-finding-gate="1"></div>${['commented','approve_blocked'].includes(c.status)||actionable?`<div class="btns">${['commented','approve_blocked'].includes(c.status)?`<button type="button" class="rlx-btn rlx-btn-review" data-frv-btn="${Number(f.id)}" data-frv-gate="1" title="작성자 답변·테스트 맥락이 옳다고 가정하고, 실제 코드 흐름에서 정상 동작하는 원인과 차단 사유 재현 여부를 AI로 검증합니다 (읽기 전용)" onclick="startFindingReview(${Number(f.id)})">🔎 작성자 맥락 코드 검증</button>`:''}${actionable?`<button class="rlx-btn go" ${fadAttrs(f,c,'accept_author_decision',false)}>답변 수용</button>`:''}</div>`:''}${actionable&&['posted','confirmed','unresolved','dismiss_pending','defer_pending'].includes(f.status)?renderFindingDispositionDrawer(f,c):''}`:''}
        ${gk==='rej'?`${dispHtml}${closedEvHtml}`:''}
      </div>`;
    };
    bodyHtml+=`<details class="grp" id="relaxGateGroup" data-gate-count="${gateRows.length}"${gateHidden}${gateOpen}><summary id="relaxGateSummary">${initGateTitle}</summary><div id="relaxPendingSlot">${initPendingN?'<div class="tloading" style="margin:10px"><span class="spin"></span>완화 요청을 불러오는 중…</div>':''}</div><div class="rlx-subhdr" id="relaxGateSubhdr"${gateRows.length?'':' hidden'}>💬 자동 해소 검증 감지 답변 · ${gateRows.length}건 — 아래 '답변 수용'으로 차단을 해제할 수 있습니다</div>${gateRows.map(f=>renderFindingCard(f,'gate')).join('')}<div id="relaxNonBlockingSlot"></div></details>`;

    const oursSub=oursBlk&&oursNb?` (차단 ${oursBlk} · 비차단 ${oursNb})`:oursBlk?` (차단 ${oursBlk})`:' (비차단 참고)';
    const themSub=themBlk?` — 미해결 차단 ${themBlk}건 (승인 차단 중)`:' (비차단 참고)';
    const activeGroups=[
      {k:'ours', sum:`내 지적 · ${oursRows.length}건${oursSub}`, rows:oursRows},
      {k:'them', sum:`타 리뷰어 중복 지적 · ${themRows.length}건${themSub}`, rows:themRows},
    ].filter(g=>g.rows.length);
    activeGroups.forEach(g=>{
      const oursNeedsAttn=g.k==='ours'&&g.rows.some(f=>openBlk(f)&&f.latest_disposition&&f.latest_disposition.disposition==='request_evidence');
      const open=(g.k===focus||(g.k==='ours'&&oursBlk>0)||(g.k==='them'&&themBlk>0)||oursNeedsAttn)?' open':'';
      bodyHtml+=`<details class="grp" data-grp-key="${g.k}"${open}><summary>${g.sum}</summary>${g.rows.map(f=>renderFindingCard(f,g.k)).join('')}</details>`;
    });

    // Deduplicated closed findings history (PR-wide closure_history + current card closed findings) + relax decision history
    const closedById=new Map();
    closedCardRows.forEach(f=>{closedById.set(Number(f.id),f);});
    const mergedHist=[];
    const seenHistIds=new Set();
    closedCardRows.forEach(f=>{
      const fid=Number(f.id);
      if(!clHist.some(h=>Number(h.id)===fid)&&!seenHistIds.has(fid)){
        seenHistIds.add(fid);
        mergedHist.push(f);
      }
    });
    clHist.forEach(h=>{
      const hid=Number(h.id);
      if(seenHistIds.has(hid))return;
      seenHistIds.add(hid);
      const rich=closedById.get(hid);
      mergedHist.push(rich?{...h,...rich}:h);
    });
    const fmtHistEv=(rawEv)=>{
      const s=String(rawEv||'').trim();
      if(!s)return '';
      if(s===LOCAL_ACCEPT_EV)return esc('내 승인 보류만 해제 — 타 리뷰어 지적, 코드 수정 확인 아님');
      if(s===nbDelEv)return esc('운영자 비차단 지적 삭제');
      if(s==='operator override')return esc('운영자 직접 철회');
      if(s.startsWith('relax_request:')){
        const rest=s.slice('relax_request:'.length);
        const isInf=rest.startsWith('inferred:');
        const tail=isInf?rest.slice('inferred:'.length):rest;
        const urlM=tail.match(/https:\/\/github\.com\/[^\s]+/);
        const url=urlM?urlM[0]:'';
        const lbl=isInf?'작성자 답글 완화 요청(추정) 수락으로 철회됨':'작성자 완화 요청 수락으로 철회됨';
        return `${esc(lbl)}${url?` · <a href="${escA(url)}" target="_blank" rel="noopener">원본 답글 ↗</a>`:''}`;
      }
      if(s.startsWith('self_relax:'))return esc('본인 PR 완화 처리');
      return esc(s);
    };
    const canRestoreHist=h=>{
      if(!h||h.status!=='dismissed')return false;
      const isApproveBlk=c.kind==='approve'&&c.status==='approve_blocked';
      const isRevEdit=c.kind==='review'&&['commented','lgtm','done'].includes(c.status);
      if(!isApproveBlk&&!isRevEdit)return false;
      const isNb=h.blocking_level==='non_blocking'||h.blocking_level==='nit';
      if(c.kind==='review'&&c.status==='done'&&!isNb)return false;
      const sameHead=Boolean(c.head_sha)&&(h.head_sha||'')===(c.head_sha||'');
      const sameCard=Number(h.card_id)===Number(c.id);
      const sameSrc=Boolean(c.gate_source_review_id)&&Number(h.card_id)===Number(c.gate_source_review_id);
      if(isNb)return isApproveBlk?(sameHead||sameSrc):sameCard;
      const isPosted=typeof h.comment_id==='string'&&(/^https:\/\/github\.com\//.test(h.comment_id)||h.comment_id==='posted');
      return sameHead||sameCard||sameSrc||h.comment_id==='exists'||isPosted;
    };
    const histRowsHtml=mergedHist.map(h=>{
      const b=findingOutcomeBadge(h)||[h.status,'#9fabbe'];
      const evHtml=fmtHistEv(h.decision_evidence);
      const loc=h.file?`<code>${esc(h.file)}${h.line?':'+esc(h.line):''}</code>`:'';
      const origUrl=(typeof h.comment_id==='string'&&/^https:\/\/github\.com\//.test(h.comment_id))?h.comment_id:'';
      const shareUrl=(typeof h.decision_comment_id==='string'&&/^https:\/\/github\.com\//.test(h.decision_comment_id))?h.decision_comment_id:'';
      const dispHtml=h.latest_disposition?renderFindingDispositionBadge(h.latest_disposition,h.id):'';
      const fuTxt=h.decision_follow_up?`<div class="mtrack-row-ev">추후 반영 참조: ${esc(h.decision_follow_up)}</div>`:'';
      const restoreBtn=canRestoreHist(h)
        ?`<button type="button" class="tfocus-btn" style="margin-left:auto" title="철회·삭제된 지적을 다시 활성 목록으로 되돌립니다" ${fadAttrs(h,c,'restore_finding',h.comment_id==='exists',h.comment_id==='exists'?'them':'ours')}>↩️ 되돌리기</button>`
        :'';
      return `<div class="mtrack-row" data-finding-id="${Number(h.id)}">
        <div class="mtrack-row-top">
          <span class="sevtag" style="${pill(b[1])}">${esc(b[0])}</span>
          <span class="mtrack-row-t">${esc(h.title)}</span>
          ${loc}
          ${origUrl?`<a href="${escA(origUrl)}" target="_blank" rel="noopener" style="font-size:11.5px">원본 ↗</a>`:''}
          ${shareUrl?`<a href="${escA(shareUrl)}" target="_blank" rel="noopener" style="font-size:11.5px">공유 댓글 ↗</a>`:''}
          ${restoreBtn}
        </div>
        ${dispHtml}
        ${evHtml?`<div class="mtrack-row-ev">${evHtml}</div>`:''}
        ${fuTxt}
      </div>`;
    }).join('');
    const histSumChips=clDoneItems.map(([n,ic,lb])=>`<span class="mtrack-it">${ic} ${lb} <b>${n}</b></span>`).join('<span class="tf-div">·</span>');
    const histInitVisible=Boolean(clDoneItems.length||mergedHist.length);
    bodyHtml+=`<details class="grp" id="relaxHistGroup" data-grp-key="hist" data-has-closure="${histInitVisible?'1':'0'}"${histInitVisible?'':' hidden'}>
      <summary><span>누적 처리 이력</span>${histSumChips?`<span class="mtrack-sum-chips">${histSumChips}</span>`:''}<span id="relaxHistExtraBadge" class="mtrack-sum-chips"></span></summary>
      <div class="mtrack-list">
        ${histRowsHtml}
        <div id="relaxHistorySlot"></div>
      </div>
    </details>`;

    if(rejRows.length){
      const rejOpen=(focus==='rej')?' open':'';
      bodyHtml+=`<details class="grp" data-grp-key="rej"${rejOpen}><summary>검증 기각 (미게시) · ${rejRows.length}건</summary>${rejRows.map(f=>renderFindingCard(f,'rej')).join('')}</details>`;
    }

    if(!gateRows.length&&!oursRows.length&&!themRows.length&&!rejRows.length&&!histInitVisible){
      bodyHtml+=`<div id="relaxEmptyHint" style="font-size:12px;color:var(--muted)"${hasRelaxInfo?' hidden':''}>표시할 리뷰 지적이나 대기 중인 완화 요청이 없습니다.</div>`;
    }
    bodyHtml+='</div>';
  }

  const pendingCommentFetches=[];
  if(c.comments.length){
    const hasPosted=c.comments.some(cm=>cm.url||cm.type==='comment_posted'||cm.type==='comment_dryrun_published'||cm.type==='comment_post_recovered');
    const cmtLbl=hasPosted?'게시된 댓글':'게시 예정 댓글';
    bodyHtml+=`<div class="msec"><div class="lbl">${cmtLbl}</div>`;
    c.comments.forEach((cm,idx)=>{
      const clean=stripHtmlComments(cm.body||'');
      const draftTag=(hasPosted&&cm.type==='comment_dryrun')?`<div style="margin-bottom:6px"><span class="stag" style="${pill('#fbbf24')}">미게시 초안 (DRYRUN)</span></div>`:'';
      if(clean){
        const isLong=clean.length>480||clean.split('\n').length>9;
        bodyHtml+=`<div class="cmtbox${isLong?'':' open'}">
          ${draftTag}<div class="tbody cmt-clip">${renderMiniMd(clean)}</div>
          ${(cm.url||isLong)?`<div class="cmt-foot">
            ${cm.url?`<a href="${escA(cm.url)}" target="_blank">원본 댓글 열기 ↗</a>`:'<span></span>'}
            ${isLong?`<button type="button" class="tfocus-btn" onclick="toggleCmtBox(this)">전체 펼치기 ▾</button>`:''}
          </div>`:''}
        </div>`;
      }else if(cm.url){
        const elId=`cmtLazy_${c.id}_${idx}`;
        bodyHtml+=`<div id="${elId}" class="tloading"><span class="spin"></span>게시된 댓글 본문을 불러오는 중입니다…</div>`;
        pendingCommentFetches.push([elId,c.repo,cm.url]);
      }
    });
    bodyHtml+='</div>';
  }

  // Unified GitHub links bar fixed in modal footer (outside scroll area)
  const detailFoot=c.url?`<div class="mfoot tfoot"><div class="tlinks">
      <a class="tlink" href="${escA(c.url)}" target="_blank">📄 PR 본문 ↗</a>
      <a class="tlink" href="${escA(c.url+'/files')}" target="_blank">📁 변경 파일 ↗</a>
      <a class="tlink" href="${escA(c.url+'/commits')}" target="_blank">📝 커밋 ↗</a>
    </div></div>`:'';

  m.className='modal mflex modal-detail';
  m.innerHTML=`${html}<div class="mbody">${bodyHtml}</div>${detailFoot}`;
  document.getElementById('ov').classList.add('show');
  window._OPEN_RELAX_CARD=c;
  window._OPEN_DIGEST_CARD=c;
  if(document.getElementById('relaxPanelHost'))loadRelaxPanel(c,false);
  if(document.getElementById('digestPanelHost'))loadDigestPanel(c);
  pendingCommentFetches.forEach(([elId,repo,url])=>loadCommentBody(elId,repo,url));
}
function reviewActionButton(c){
  const plan=c.review_submission;
  if(c.kind!=='approve')return '';
  if(c.status==='review_posting')return `<button class="csec" onclick="checkReviewPost(event,${Number(c.id)})">게시 결과 확인</button>`;
  if(!plan)return '';
  const id=Number(c.id);
  if(plan.after_comment)return `<button class="csec" onclick="submitGate(event,${id},'approve')" ${plan.can_approve?'':'disabled'}>추가로 승인하기</button>`;
  return `<div class="splitbtn approve-split">
    <button class="split-main" onclick="submitGate(event,${id},'approve')" ${plan.can_approve?'':'disabled'}>Approve</button>
    <button class="split-toggle" aria-label="게시 방식 선택" title="코멘트만 게시" onclick="toggleGateMenu(event,${id})">▾</button>
  </div>`;
}
function toggleGateMenu(e,id){
  e.stopPropagation();
  if(SPLIT_OPEN_ID===id){closeSplitMenu();return;}
  const plan=reviewTarget(id)?.review_submission;
  if(!plan||plan.after_comment)return;
  const m=ensureSplitMenu();
  m.innerHTML=`<button class="sm-item" onclick="submitGate(event,${id},'approve')" ${plan.can_approve?'':'disabled'}>
    <span class="sm-name">Approve</span><span class="sm-sub">GitHub 승인</span></button>
    <div class="sm-sep"></div>
    <button class="sm-item" onclick="submitGate(event,${id},'comment')" ${plan.comment_disabled?'disabled':''}>
    <span class="sm-name">코멘트만 게시</span><span class="sm-sub">승인 없음</span></button>`;
  showSplitMenu(e,id,m);
  m.querySelector('button:enabled')?.focus();
}
function renderProvenanceBadge(prov){
  if(!prov||typeof prov!=='object'||!prov.level)return '';
  const meta={
    code_verified:['#4ade80','✅ '+(prov.label||'실제 코드 확인')],
    partial_code:['#fbbf24','△ '+(prov.label||'코드 부분 확인')],
    comment_only:['#9fabbe','💬 '+(prov.label||'댓글 원문만 인용')],
    unverified:['#fbbf24','⚠️ '+(prov.label||'근거 미확인')],
  }[prov.level];
  if(!meta)return '';
  return `<span class="sevtag" style="${pill(meta[0])}" title="서버가 head 커밋 원본 코드에서 직접 검증한 근거 등급">${esc(meta[1])}</span>`;
}
function renderCodeCitationsHtml(citations,rejectedCount){
  const list=Array.isArray(citations)?citations.filter(c=>c&&c.path&&c.snippet):[];
  const rej=Number(rejectedCount||0);
  if(!list.length&&!rej)return '';
  const hdrNote=rej>0?`<span style="color:var(--warn);font-weight:500">미검증 인용 ${rej}건 서버 제외</span>`:'';
  if(!list.length){
    return `<div class="ccite-wrap"><div class="ccite-hdr"><span>⚠️ 검증된 코드 출처 없음</span>${hdrNote}</div></div>`;
  }
  const cards=list.map(ci=>{
    const safeUrl=(typeof ci.url==='string'&&/^https:\/\/github\.com\//.test(ci.url))?ci.url:'';
    const loc=ci.loc_label||((ci.path.split('/').pop()||ci.path)+':L'+Number(ci.start_line||1)+(ci.end_line&&ci.end_line>ci.start_line?'-L'+Number(ci.end_line):''));
    const linkHtml=safeUrl
      ?`<a class="ccite-link" href="${escA(safeUrl)}" target="_blank" rel="noopener" title="${escA(ci.path)} GitHub에서 해당 줄 열기">${esc(loc)} ↗</a>`
      :`<span class="ccite-link" title="${escA(ci.path)}">${esc(loc)}</span>`;
    return `<div class="ccite-card"><div class="ccite-top"><span class="sevtag" style="${pill('#4ade80')}">✅ 실제 코드</span>${linkHtml}${ci.role?`<span class="ccite-role">— ${esc(ci.role)}</span>`:''}</div><pre class="ccite-pre">${esc(ci.snippet)}</pre></div>`;
  }).join('');
  return `<div class="ccite-wrap"><div class="ccite-hdr"><span>검증된 코드 근거 (서버 원문 발췌 · ${list.length}건)</span>${hdrNote}</div>${cards}</div>`;
}
function renderSourceFilesFoot(loaded,missing){
  const lArr=Array.isArray(loaded)?loaded.filter(Boolean):[];
  const mArr=Array.isArray(missing)?missing.filter(Boolean):[];
  if(!lArr.length&&!mArr.length)return '';
  const bits=[];
  if(lArr.length){
    const chips=lArr.slice(0,8).map(p=>`<code title="${escA(p)}">${esc(String(p).split('/').pop()||p)}</code>`).join(' ');
    bits.push(`<span>📄 확인한 원본 파일: ${chips}${lArr.length>8?` 외 ${lArr.length-8}개`:''}</span>`);
  }
  if(mArr.length){
    const mchips=mArr.slice(0,5).map(p=>`<code title="${escA(p)}">${esc(String(p).split('/').pop()||p)}</code>`).join(' ');
    bits.push(`<span style="color:var(--warn)">⚠️ 미확보: ${mchips}${mArr.length>5?` 외 ${mArr.length-5}개`:''}</span>`);
  }
  return `<div class="ccite-files">${bits.join('')}</div>`;
}
function jumpToGapLensFinding(findingId){
  const el=document.querySelector(`.finding[data-finding-id="${Number(findingId)}"]`);
  if(!el)return;
  const grp=el.closest('details.grp');
  if(grp)grp.open=true;
  if(typeof el.scrollIntoView==='function')el.scrollIntoView({behavior:'smooth',block:'center'});
  el.classList.remove('finding-flash');
  void el.offsetWidth;
  el.classList.add('finding-flash');
  setTimeout(()=>el.classList.remove('finding-flash'),2200);
}
function renderGapLensOutcomesHtml(glr,compact){
  if(!glr)return '';
  const items=Array.isArray(glr.outcomes)?glr.outcomes:[];
  if(!items.length){
    return `<div class="fgap-outcomes"><div class="fgap-out-item">워크트리 코드 추적 결과 대상 쟁점에서 PR 범위 내 재현 가능한 차단 결함이 확인되지 않아 통과했습니다.</div></div>`;
  }
  const rows=items.map(o=>{
    const isRej=o.outcome==='rejected';
    const bTxt=isRej?'✅ 오탐 제외':'🟡 비차단 판정';
    const bCol=isRej?'#4ade80':'#fbbf24';
    const fname=o.file?String(o.file).split('/').pop():'';
    const loc=fname?`<code>${esc(fname)}${o.line?':'+esc(o.line):''}</code>`:'';
    const jumpBtn=o.finding_id?`<button type="button" class="tfocus-btn" style="margin-left:auto" onclick="jumpToGapLensFinding(${Number(o.finding_id)})">해당 지적 펼치기 ↘</button>`:'';
    const whyTxt=o.rationale||'집중 재검토에서 머지 차단 사유까지는 아닌 것으로 판정했습니다.';
    const resHtml=(!compact&&o.residual_check)?`<div class="fgap-out-res">🔍 잔여 확인 전제: ${esc(o.residual_check)}</div>`:(compact&&o.residual_check?`<div class="fgap-out-res">🔍 잔여 확인: ${esc(o.residual_check)}</div>`:'');
    return `<div class="fgap-out-item">
      <div class="fgap-out-head"><span class="stag" style="${pill(bCol)}">${bTxt}</span><b>${esc(o.title||'대상 쟁점')}</b>${loc}${jumpBtn}</div>
      <div class="fgap-out-why"><b>왜 비차단·오탐인가:</b> ${esc(whyTxt)}</div>
      ${resHtml}
    </div>`;
  }).join('');
  return `<div class="fgap-outcomes">${rows}</div>`;
}
// The digest describes review evidence. Separate approval gates remain authoritative.
function gapPanelState(card,data={}){
  const fg=card.foreign_gap||{}, d=data.digest, last=fg.pass_gap_digest;
  const res=d?.status==='ready'&&d.result?.mode==='pass_gap'?d.result:null;
  const pg=res?.pass_gap, vc=pg?.verdict_counts||{};
  const head=res?data.stale_head:last?.stale_head;
  const activity=res?data.stale_activity:last?.stale_activity;
  const stale=Boolean(head||activity||data.stale_head||data.stale_activity);
  const lens=fg.gap_lens_resolution;
  const focused=Boolean(res&&lens?.active&&!stale&&
    (lens.digest_id===d.id||lens.digest_id===pg?.cleared_by_digest)
    &&!pg?.pending_count&&!pg?.focus_remaining&&!res.needs_review?.length&&!res.unclassified?.length
    &&!(res.groups||[]).some(g=>g.external_only&&g.gap_verdict==='needs_check'));
  const cleared=focused||(!res&&!stale&&fg.verified_clean&&lens?.active);
  const missed=Number(res?vc.likely_missed_blocker:last?.missed_count)||0;
  const needs=Number(res?vc.needs_check:last?.needs_check_count)||0;
  const pending=res?Math.max(Number(pg?.pending_count||0),(res.needs_review||[]).length+(res.unclassified||[]).length):Number(last?.pending_count||0);
  const legacy=res?d.legacy!==false:last?.legacy;
  const requests=fg.changes_requested_reviewers||[];
  const blockers=card.approve_blockers||[];
  const reasons=[], notes=[];
  let level='neutral';
  const hold=text=>{level='hold';reasons.push(text)};
  const warn=text=>{if(level!=='hold')level='verify';reasons.push(text)};
  if(blockers.length)hold('승인 보류');
  if(card.triage_hold?.is_conflict)hold('머지 충돌');
  if(requests.length)hold('변경 요청 '+requests.length+'명');
  if(!cleared&&!stale){
    if(missed||pg?.recommended_action?.action==='hold_and_recheck')
      hold((blockers.length?'차단 재검토 권장':'승인 보류 권장')+(missed?' · 누락 의심 '+missed+'건':''));
    if(needs)warn('확인 필요 '+needs+'건');
    if(pending)warn('미검토 '+pending+'건');
    if(pg?.focus_remaining)warn('집중 검토 잔여 '+Number(pg.focus_remaining)+'건');
    if(!needs&&!pending&&pg?.recommended_action?.action==='verify_before_approve')warn('승인 전 확인 필요');
    if(legacy)warn('이전 기준 · 재대조 권장');
  }
  if(stale&&missed)warn('이전 누락 의심 '+missed+'건');
  if(head||data.stale_head)warn('새 커밋 · 이전 대조');
  if(activity||data.stale_activity)warn('새 댓글 · 이전 대조');
  if(data.local_dryrun_blocking_count>0)warn('미게시 차단 지적');
  if(fg.health_state==='stale'&&(res||fg.verified_clean))warn('댓글 동기화 필요');
  if(data.mode_mismatch)warn('경량 요약 · 대조 필요');
  if(d?.status==='failed')warn('대조 실패');
  if(data.loadError)warn('대조 조회 실패');
  if(d?.status==='running')reasons.push('간극 대조 중…');
  const urgent=level==='hold'||level==='verify';
  if(!reasons.length){
    if(cleared){level='clean';reasons.push('✓ 집중 재리뷰 통과 · '+Number(lens.target_count||0)+'건')}
    else if(res||fg.verified_clean){level='clean';reasons.push('✓ 차단 의견 차이 없음')}
    else if(fg.has_signal)reasons.push('지적 '+Number(fg.total_count||0)+'건 · 대조 가능');
    else if(['pending','uncollected','stale'].includes(fg.health_state))reasons.push('댓글 동기화 대기 중');
    else reasons.push('대조 가능');
  }
  if(requests.length)notes.push('변경 요청 '+requests.join(', '));
  if(fg.post_review_count)notes.push('내 리뷰 후 +'+Number(fg.post_review_count)+'건');
  if(fg.pre_review_count)notes.push('내 리뷰 전 '+Number(fg.pre_review_count)+'건');
  if(fg.reviewers?.length)notes.push('리뷰어 '+fg.reviewers.join(', '));
  if(fg.health_state==='stale')notes.push('최신 댓글 동기화 중');
  if(card.triage_hold?.is_conflict)notes.push('기준 브랜치와 머지 충돌이 있습니다.');
  const hide=!urgent&&!d&&!last&&!fg.has_signal&&!fg.verified_clean&&fg.health_state==='fresh';
  return {level,focused,urgent,hide,stale,label:reasons.join(' · '),context:notes.join(' · ')};
}
function gapBadge(state){
  return `<span class="gap-status gap-${state.level}">${esc(state.label)}</span>`;
}
function renderApprovalPreview(text){
  const match=String(text).match(/(?:^|\n)<sub>((?:리뷰 모델|검증:)[^<>\n]*)<\/sub>\s*$/);
  return match?renderMiniMd(text.slice(0,match.index))+'<small class="review-model">'+esc(match[1])+'</small>':renderMiniMd(text);
}
function syncForeignGapFromDigest(card,data){
  if(!card||!card.foreign_gap||!data)return;
  const d=data.digest||null;
  const res=(d&&d.status==='ready'&&d.result&&d.result.mode==='pass_gap')?d.result:null;
  if(!res)return;
  const pg=res.pass_gap||{};
  const vc=pg.verdict_counts||{};
  const missedN=Number(vc.likely_missed_blocker||0);
  const needsN=Number(vc.needs_check||0);
  const staleHead=Boolean(data.stale_head);
  const staleAct=Boolean(data.stale_activity);
  const pending=Math.max(Number(pg.pending_count||0),(res.needs_review||[]).length+(res.unclassified||[]).length);
  const legacy=d.legacy!==false;
  card.foreign_gap.pass_gap_digest={
    pending_count:pending,legacy,focus_count:pg.focus_ids?.length,
    id:d.id,
    stale_head:staleHead,
    stale_activity:staleAct,
    missed_count:missedN,
    needs_check_count:needsN,
    non_blocking_count:Number(vc.contract_non_blocking||0),
    ledger_count:Number(vc.already_in_ledger||0),
    total_groups:Number(d.group_count||0),
  };
  const glr=card.foreign_gap.gap_lens_resolution;
  const glrActive=Boolean(glr&&glr.active&&(glr.digest_id===d.id||glr.digest_id===pg.cleared_by_digest)&&!pg.focus_remaining&&!(res.groups||[]).some(g=>g.external_only&&g.gap_verdict==='needs_check'));
  if(glr&&!glrActive)glr.active=false;
  const clean=Boolean(!pending&&!staleHead&&!staleAct&&!(card.foreign_gap.changes_requested_reviewers||[]).length&&((!legacy&&missedN===0&&needsN===0)||glrActive));
  card.foreign_gap.verified_clean=clean;
  card.foreign_gap.needs_confirm=Boolean(card.status==='approve_blocked'&&card.foreign_gap.has_signal&&!clean);
  if(Array.isArray(DATA)){
    const boardCard=DATA.find(x=>x&&x.id===card.id);
    if(boardCard)boardCard.foreign_gap={...card.foreign_gap};
  }
}
function buildStartConfirmMsg(c){
  const th=c&&c.triage_hold;
  if(!th||!th.is_held)return '';
  const lines=['보류 상태의 PR입니다:'];
  if(th.is_conflict)lines.push(`- ⚔️ 현재 base(${th.base_ref||'기본 브랜치'})와 머지 충돌이 있어 리베이스 후 재리뷰가 필요할 수 있습니다.`);
  if(th.age_tier==='dormant')lines.push(`- 🧊 마지막 커밋 이후 ${Number(th.age_days)}일이 지난 장기 방치 PR입니다.`);
  else if(th.age_tier==='stale')lines.push(`- 🕰 마지막 커밋 이후 ${Number(th.age_days)}일이 지난 방치 PR입니다.`);
  lines.push('\n그래도 지금 리뷰를 시작할까요?');
  return lines.join('\n');
}
function buildApproveConfirmMsg(c){
  const fg=c&&c.foreign_gap;
  const th=c&&c.triage_hold;
  const hasFg=Boolean(fg&&fg.needs_confirm);
  const hasConflict=Boolean(th&&th.is_conflict);
  if(!hasFg&&!hasConflict)return '';
  const lines=[];
  if(hasConflict){
    lines.push(`⚔️ 현재 base(${th.base_ref||'기본 브랜치'})와 머지 충돌이 있어 승인 후에도 리베이스가 필요합니다.`);
  }
  if(hasFg){
    lines.push('이 PR에는 타 리뷰어의 미해결 활동이 감지되었습니다:');
    const bits=[];
    if((fg.changes_requested_reviewers||[]).length)bits.push('변경 요청(CHANGES_REQUESTED): '+fg.changes_requested_reviewers.join(', '));
    if(Number(fg.post_review_count||0)>0)bits.push('내 리뷰 완료 후 작성: '+Number(fg.post_review_count)+'건');
    if(Number(fg.pre_review_count||0)>0)bits.push('내 리뷰 완료 전 작성: '+Number(fg.pre_review_count)+'건');
    if((fg.reviewers||[]).length)bits.push('참여 리뷰어: '+fg.reviewers.join(', '));
    if(bits.length)lines.push('- '+bits.join('\n- '));
    const pgd=fg.pass_gap_digest;
    if(pgd&&!pgd.stale_head&&!pgd.stale_activity){
      if(pgd.pending_count)lines.push('미검토 후보 '+Number(pgd.pending_count)+'건이 남아 있습니다.');
      if(pgd.legacy)lines.push('이전 기준으로 대조한 결과입니다.');
      if(pgd.missed_count>0)lines.push(`⚠️ 통과 간극 대조에서 '내 리뷰 누락 의심' ${Number(pgd.missed_count)}건이 발견되었습니다.`);
      if(pgd.needs_check_count>0)lines.push(`⚠️ 통과 간극 대조에서 '확인 필요' ${Number(pgd.needs_check_count)}건이 남아 있습니다.`);
    }else if(pgd&&(pgd.stale_head||pgd.stale_activity)){
      lines.push('ℹ️ 이전 대조 이후 새 변경/댓글이 있습니다.');
    }
  }
  lines.push(hasFg
    ?'\n그래도 이 PR을 승인(Approve)할까요?\n(먼저 상세 모달의 "타 리뷰어 지적 대조"로 원인을 확인할 수 있습니다.)'
    :'\n그래도 이 PR을 승인(Approve)할까요?');
  return lines.join('\n');
}
function clearDigestTimer(){
  if(window._DIGEST_TIMER){clearTimeout(window._DIGEST_TIMER);window._DIGEST_TIMER=null;}
}
function renderDigestHostHtml(c){
  const isPassGap=Boolean(c&&['approve_blocked','done'].includes(c.status));
  const autoLbl=isPassGap?'자동(심층)':'자동(경량)';
  const engOpts=[['',autoLbl],['claude','Claude'],['codex','Codex'],['agy','Antigravity']]
    .map(([v,l])=>`<option value="${v}">${l}</option>`).join('');
  const titleTxt=isPassGap?'✨ 타 리뷰어 지적 대조':'✨ 전체 리뷰어 미해결 쟁점 요약';
  const startLbl=isPassGap?'✨ 통과 간극 대조':'✨ 요약 생성';
  const state=isPassGap?gapPanelState(c):null;
  const initial=state?gapBadge(state):'<span class="tloading"><span class="spin"></span>확인 중…</span>';
  return `<div class="msec cd-collapsed${isPassGap?' gap-panel':''}" id="digestPanelHost"><div class="lbl"><button type="button" class="cd-title-toggle" id="digestTitleToggle" aria-expanded="false" aria-controls="digestPanelBody" title="요약 섹션 펼치기" onclick="toggleDigestPanel()"><span>${titleTxt}</span></button><span id="digestHeadBadges" role="status" style="display:inline-flex;gap:5px;align-items:center">${initial}</span><span class="cd-ctrl"><select id="digestEngine" title="요약 엔진">${engOpts}</select><button type="button" class="go" id="digestStartBtn" onclick="startDigestForOpenCard(false)">${startLbl}</button><button type="button" id="digestRefreshBtn" onclick="startDigestForOpenCard(false)" hidden title="새 댓글·커밋이 없으면 캐시를 재사용합니다">🔄 최신화</button><button type="button" id="digestForceBtn" onclick="startDigestForOpenCard(true)" hidden title="이전 캐시를 쓰지 않고 LLM으로 다시 요약합니다">🔄 새로 요약</button><button type="button" class="btn-withdraw" id="digestCancelBtn" onclick="cancelDigestForOpenCard()" hidden>중단</button></span></div>${state?'<div id="gapContext">'+esc(state.context)+'</div>':''}<div id="digestPanelBody" hidden><div class="tloading"><span class="spin"></span>요약 상태 확인 중…</div></div></div>`;
}
function setDigestCollapsed(collapsed,byUser){
  const host=document.getElementById('digestPanelHost');
  const body=document.getElementById('digestPanelBody');
  const titleBtn=document.getElementById('digestTitleToggle');
  if(!host||!body)return;
  const isCol=Boolean(collapsed);
  host.classList.toggle('cd-collapsed',isCol);
  body.hidden=isCol;
  if(byUser)host.dataset.foldUser='1';
  if(titleBtn){
    titleBtn.setAttribute('aria-expanded',String(!isCol));
    titleBtn.title=isCol?'요약 섹션 펼치기':'요약 섹션 접기';
  }
}
function toggleDigestPanel(){
  const host=document.getElementById('digestPanelHost');
  if(!host)return;
  setDigestCollapsed(!host.classList.contains('cd-collapsed'),true);
}
async function loadDigestPanel(card){
  clearDigestTimer();
  if(!card)return;
  try{
    const r=await fetch('/api/comment-digest?card_id='+encodeURIComponent(card.id),{cache:'no-store'});
    const j=await r.json();
    if(!window._OPEN_DIGEST_CARD||window._OPEN_DIGEST_CARD.id!==card.id)return;
    if(!j.ok){
      const badges=document.getElementById('digestHeadBadges');
      if(badges)badges.innerHTML=card.foreign_gap?gapBadge(gapPanelState(card,{loadError:true})):'조회 실패';
      const b=document.getElementById('digestPanelBody');
      if(b)b.innerHTML=`<div class="msec-box err" style="font-size:12px">불러오기 실패: ${esc(j.error||'unknown')}</div>`;
      setDigestCollapsed(false,false);
      return;
    }
    renderDigestPanel(card,j);
    if(j.digest&&j.digest.status==='running'){
      window._DIGEST_TIMER=setTimeout(()=>{
        if(window._OPEN_DIGEST_CARD&&window._OPEN_DIGEST_CARD.id===card.id)loadDigestPanel(card);
      },1800);
    }
  }catch(e){
    if(window._OPEN_DIGEST_CARD&&window._OPEN_DIGEST_CARD.id===card.id){
      const badges=document.getElementById('digestHeadBadges');
      if(badges)badges.innerHTML=card.foreign_gap?gapBadge(gapPanelState(card,{loadError:true})):'조회 실패';
      const b=document.getElementById('digestPanelBody');
      if(b)b.innerHTML='<div class="msec-box err" style="font-size:12px">요약 상태를 불러오지 못했습니다.</div>';
      setDigestCollapsed(false,false);
    }
  }
}
function renderDigestPanel(card,data){
  const host=document.getElementById('digestPanelHost');
  const body=document.getElementById('digestPanelBody');
  const badges=document.getElementById('digestHeadBadges');
  const startBtn=document.getElementById('digestStartBtn');
  const refreshBtn=document.getElementById('digestRefreshBtn');
  const forceBtn=document.getElementById('digestForceBtn');
  const cancelBtn=document.getElementById('digestCancelBtn');
  const engSel=document.getElementById('digestEngine');
  if(!body)return;
  const d=data.digest||null;
  const isRunning=Boolean(d&&d.status==='running');
  const isReady=Boolean(d&&d.status==='ready'&&d.result);
  const isPassGapCard=Boolean(data.recommended_mode==='pass_gap'||['approve_blocked','done'].includes(card.status));
  const isPassGapResult=Boolean(isReady&&d.result&&d.result.mode==='pass_gap');
  const modeMismatch=Boolean(data.mode_mismatch);
  const glr=card?.foreign_gap?.gap_lens_resolution;
  const gap=isPassGapCard?gapPanelState(card,data):null;
  const reviewed=gap?.focused;
  const context=document.getElementById('gapContext');
  if(context&&gap)context.textContent=gap.context;
  if(host&&gap){
    host.hidden=gap.hide;
    // Keep manual folding across polls, but surface a newly arrived warning.
    const warning=gap.urgent?gap.label:'';
    if(warning&&warning!==host.dataset.warning)host.dataset.foldUser='';
    host.dataset.warning=warning;
  }
  const canRun=Boolean(data.eligible);
  const userToggled=Boolean(host&&host.dataset.foldUser==='1');
  const autoExpand=window._DIGEST_AUTO_EXPAND_CARD_ID===card.id;
  window._OPEN_DIGEST_ID=d?d.id:null;
  const expand=autoExpand||gap?.urgent;

  if(startBtn){startBtn.hidden=isRunning||isReady;startBtn.disabled=!canRun;}
  if(refreshBtn){
    refreshBtn.hidden=!isReady;
    refreshBtn.disabled=!canRun;
    refreshBtn.textContent=modeMismatch?'✨ 통과 간극 대조':(isPassGapCard?'근거 최신화':'🔄 최신화');
    if(isPassGapCard)refreshBtn.title='댓글·PR 본문·연결 이슈를 다시 확인하고 입력이 같으면 결과를 재사용합니다.';
  }
  if(forceBtn){
    forceBtn.hidden=!isReady;forceBtn.disabled=!canRun;
    forceBtn.textContent=isPassGapCard?'🔄 간극 재대조':'🔄 새로 요약';
    if(isPassGapCard)forceBtn.title='이전 캐시를 사용하지 않고 전체 지적을 다시 대조합니다. 집중 코드 재리뷰는 실행하지 않습니다.';
  }
  if(cancelBtn){cancelBtn.hidden=!isRunning;}
  if(engSel){engSel.disabled=isRunning||!canRun;}

  if(badges&&gap)badges.innerHTML=gapBadge(gap);
  else if(badges){
    const bList=[];
    if(isReady)bList.push(`<span class="stag" style="${pill(d.group_count?'#2dd4bf':'#4ade80')}">핵심 ${d.group_count}건</span>`);
    else if(isRunning)bList.push(`<span class="stag" style="${pill('#60a5fa')}">요약 중…</span>`);
    else if(d?.status==='failed')bList.push(`<span class="stag" style="${pill('#fb7185')}">실패</span>`);
    else bList.push('<span class="cd-subhint">사람·봇·Lookout 스레드 통합</span>');
    if(data.stale_head||data.stale_activity)bList.push(`<span class="stag" style="${pill('#fbbf24')}">${data.stale_head?'새 커밋 있음':'새 댓글 있음'}</span>`);
    badges.innerHTML=bList.join('');
  }

  const localDry=Number(data.local_dryrun_blocking_count||0);
  const localNote=localDry>0?`<div style="margin-top:6px;font-size:11.5px;color:var(--warn)">🧪 로컬 미게시 Lookout 차단 ${localDry}건은 아래 리뷰 지적 · 완화 섹션에서 확인하세요.</div>`:'';

  if(isRunning){
    const pg=d.progress||{label:'요약 진행 중…',pct:20,elapsed_sec:0};
    const mins=Math.floor((pg.elapsed_sec||0)/60),secs=String((pg.elapsed_sec||0)%60).padStart(2,'0');
    body.innerHTML=`<div class="progbox"><div class="proghead"><span class="diag-prog-title"><span class="spin" aria-hidden="true"></span><span>${esc(pg.label||'요약 진행 중…')}</span></span><span class="diag-pct">${Number(pg.pct||0)}%</span></div><div class="progbar"><div class="progfill" style="width:${Number(pg.pct||0)}%"></div></div><div class="progtime"><span>경과 ${mins}:${secs}</span><span>${esc(d.model||d.engine||'')}</span></div></div>`;
    if(!userToggled)setDigestCollapsed(Boolean(gap&&!expand),false);
    return;
  }
  if(d&&d.status==='failed'){
    body.innerHTML=`<div class="msec-box err" style="font-size:12px">요약 실패: ${esc(d.error||'unknown')}</div>${localNote}`;
    if(!userToggled)setDigestCollapsed(false,false);
    return;
  }
  if(!isReady){
    const emptyDesc=isPassGapCard
      ?'버튼을 누르면 타 리뷰어 미해결 지적을 수집하고, PR diff · 우리 원장(기각/비차단/해소 이력) · 리뷰 기준(scope-and-blocking)과 대조해 <b>왜 내 리뷰는 통과했는지</b>를 코드 근거와 함께 설명합니다. (읽기 전용 · GitHub 댓글 없음)'
      :'버튼을 누르면 마지막 커밋·미해결 스레드 기준의 모든 리뷰어(사람·봇·Lookout) 차단 코멘트를 쉬운 한국어로 정규화하고 유사 쟁점끼리 묶어 보여 줍니다. (GitHub에 댓글을 올리지 않습니다)';
    body.innerHTML=`<div style="font-size:12px;color:var(--muted);line-height:1.55">${emptyDesc}</div>${localNote}`;
    if(!userToggled)setDigestCollapsed(!expand&&!(localDry>0),false);
    return;
  }

  const res=d.result;
  const bnd=res.boundary||{};
  const pgInfo=isPassGapResult?(res.pass_gap||{}):null;
  const groups=Array.isArray(res.groups)?res.groups:[];
  const needsRev=Array.isArray(res.needs_review)?res.needs_review:[];
  const unclass=Array.isArray(res.unclassified)?res.unclassified:[];
  const omitted=Array.isArray(res.omitted)?res.omitted:[];

  const barBits=[];
  if(bnd.anchor_sha)barBits.push(`기준 커밋 <code>${esc(bnd.anchor_sha)}</code>`);
  barBits.push(`새 라운드 ${Number(bnd.current_candidates||0)}건 · 이전 라운드 미해결 ${Number(bnd.carried_candidates||0)}건`);
  if(d.reused_from_id)barBits.push(`캐시 재사용 (#${Number(d.reused_from_id)})`);
  if(bnd.threads_unavailable)barBits.push('⚠️ 스레드 상태 조회 실패(이전 인라인 보수적 이월)');
  if(bnd.threads_truncated)barBits.push('⚠️ 스레드 500건 상한 도달');
  if(bnd.candidates_omitted)barBits.push(`후보 ${Number(bnd.candidates_omitted)}건 생략`);
  let out=`<div class="cd-bar"><div><b>기준</b>: ${barBits.join(' · ')}</div>${bnd.anchor_reason?`<div style="margin-top:3px">${esc(bnd.anchor_reason)}</div>`:''}${localNote}</div>`;

  // The latest digest belongs to the PR and can predate this card's review.
  const historicalGap=isPassGapResult&&!isPassGapCard;
  if(historicalGap){
    out+='<div class="cd-warnbox"><b>이전 대조 결과</b> · 현재 리뷰 상태는 최신화 버튼으로 다시 확인하세요.</div>';
  }else if(gap&&pgInfo){
    const vc=pgInfo.verdict_counts||{};
    const missedN=Number(vc.likely_missed_blocker||0);
    const dc=pgInfo.disposition_counts;
    const nbN=Number(dc?dc.reference:vc.contract_non_blocking||0);
    const ledN=Number(vc.already_in_ledger||0);
    const needsN=Number(vc.needs_check||0);
    let rec=pgInfo.recommended_action||(missedN>0
      ?{action:'hold_and_recheck',label:'승인 보류 · 차단 재검토 권장',summary:'내 리뷰가 실제 결함을 놓쳤을 가능성이 높습니다. 내 통과 판단을 그대로 승인하지 말고, 아래 지적을 확인한 뒤 재리뷰하거나 수정 후 승인하세요.'}
      :(needsN>0
        ?{action:'verify_before_approve',label:'승인 전 직접 확인 필요 (판단 유보)',summary:'코드만으로 차단·통과를 자동 단정할 수 없는 쟁점이 남아 있습니다. 아래 확인 포인트를 직접 확인한 뒤 승인 또는 보류를 결정하세요.'}
        :{action:'keep_pass',label:'내 통과 판단 유지 권장 (승인 가능)',summary:'타 리뷰어 지적은 모두 우리 기준상 비차단·범위 밖이거나 기존 원장에서 처리된 항목입니다. 내 통과 판단을 유지하고 승인할 수 있습니다.'}));
    if(gap.stale){
      rec={action:'verify_before_approve',label:'이전 대조 결과',summary:'새 커밋이나 댓글이 있습니다. 근거를 최신화해 현재 상태를 확인하세요.'};
    }else if(gap.urgent&&rec.action==='keep_pass'){
      rec={action:'verify_before_approve',label:'승인 전 확인 필요',summary:'대조 결과와 별도로 남아 있는 경고를 확인하세요.'};
    }
    const sumCls=rec.action==='hold_and_recheck'?' has-missed':(rec.action==='verify_before_approve'?' has-needs':' is-clean');
    const decIcon=rec.action==='hold_and_recheck'?'🔴':(rec.action==='verify_before_approve'?'🟠':'✅');
    const decCls=rec.action==='hold_and_recheck'?'act-hold':(rec.action==='verify_before_approve'?'act-verify':'act-keep');
    const pills=[];
    if(!reviewed&&missedN)pills.push(`<span class="sevtag" style="${pill('#fb7185')}">🔴 누락 의심 ${missedN}건</span>`);
    if(!reviewed&&needsN)pills.push(`<span class="sevtag" style="${pill('#fbbf24')}">🟠 확인 필요 ${needsN}건</span>`);
    for(const [key,label] of Object.entries({lens_cleared:'집중 재리뷰 통과 유지',deferred:'후속 처리 예정',resolved:'해결 완료',prerequisite_met:'선행 조건 충족',refuted:'기각'})){
      if(dc?.[key])pills.push('<span class="sevtag">'+label+' '+Number(dc[key])+'건</span>');
    }
    if(pgInfo.checked_at)pills.push('<span class="sevtag">근거 확인 '+esc(pgInfo.checked_at)+'</span>');
    if(pgInfo.partial_context_count)pills.push('<span class="sevtag">일부 문맥 생략 또는 조회 불가 '+Number(pgInfo.partial_context_count)+'건</span>');
    if(pgInfo.focus_remaining)pills.push('<span class="sevtag">집중 검토 한도 초과 '+Number(pgInfo.focus_remaining)+'건</span>');
    if(nbN)pills.push(`<span class="sevtag" style="${pill('#2dd4bf')}">🟡 기준상 비차단 ${nbN}건</span>`);
    if(ledN)pills.push(`<span class="sevtag" style="${pill('#9fabbe')}">⚪ 원장 처리 ${ledN}건</span>`);
    if(Number(pgInfo.file_context_count||0)>0)pills.push(`<span class="sevtag" style="${pill('#38bdf8')}" title="로컬 캐시 미러에서 지적 대상 파일의 전체 원본 코드를 함께 읽어 대조했습니다">📄 원본 파일 ${Number(pgInfo.file_context_count)}개 확인</span>`);
    if(!pgInfo.diff_available)pills.push(`<span class="sevtag" style="${pill('#fbbf24')}">⚠️ diff 미확보 (보수 판정)</span>`);
    else if(Number(pgInfo.diff_omitted_count||0)>0)pills.push(`<span class="sevtag" style="${pill('#9fabbe')}">diff ${Number(pgInfo.diff_omitted_count)}개 파일 생략</span>`);
    if(pgInfo.review_completed_at)pills.push(`<span style="font-size:11px;color:var(--muted)">내 리뷰 완료: <code>${esc(pgInfo.review_completed_at)}</code></span>`);
    const glrActive=reviewed&&!gap.urgent;
    const focusTotal=pgInfo.focus_ids?.length??(missedN+needsN);
    const canFocusRerevBanner=Boolean(!reviewed&&!data.stale_head&&!data.stale_activity&&focusTotal>0&&card.kind==='approve'&&['approve_blocked','done'].includes(card.status));
    const fFoot=renderSourceFilesFoot(pgInfo.file_context_paths,pgInfo.missing_source_paths);
    const glrResolvedHtml=reviewed
      ?`<div style="margin-top:8px"><div style="color:var(--good);font-weight:650;font-size:12px">✅ 집중 렌즈 판정 근거${(Array.isArray(glr.reviewer_models)&&glr.reviewer_models.length)?' ('+esc(glr.reviewer_models.join(', '))+')':''}</div>${renderGapLensOutcomesHtml(glr,false)}</div>`
      :(canFocusRerevBanner
        ?`<div class="cd-gap-actions" style="border-top:1px solid var(--line);padding-top:7px;margin-top:8px"><span>집중 재리뷰는 대상 쟁점 <b>${focusTotal}건</b>의 코드 경로를 다른 계열의 모델로 추적합니다.</span><button type="button" class="tfocus-btn" style="border-color:rgba(167,139,250,.55);color:#c4b5fd" onclick="startGapLensRereview(event,${Number(card.id)},${Number(d.id||0)},${focusTotal})">🎯 대상 쟁점만 집중 재리뷰 (${focusTotal}건)</button></div>`
        :'');
    const subLead=rec.summary||'';
    const pgSumHtml=pgInfo.summary
      ?(reviewed&&!pgInfo.cleared_by_digest?`<div style="margin-top:6px;font-size:11.5px;color:var(--muted)"><b>이전 대조 요약 (재검토 전)</b>: ${esc(pgInfo.summary)}</div>`:`<div><b>요약 근거</b>: ${esc(pgInfo.summary)}</div>`)
      :'';
    const decision=glrActive?'':`<div class="cd-gap-decision ${decCls}">${decIcon} 결론: ${esc(rec.label||'')}</div><div class="cd-gap-sub">${esc(subLead)}</div>`;
    out+=`<div class="cd-gap-sum${glrActive?' is-clean':sumCls}">${decision}${glrResolvedHtml}${pgSumHtml}${pills.length?`<div class="cd-gap-pills">${pills.join('')}</div>`:''}${fFoot}</div>`;
  }else if(modeMismatch){
    out+=`<div class="cd-warnbox" style="margin-top:0;margin-bottom:10px"><b>ℹ️ 경량 요약 캐시 표시 중</b> — 이전 리뷰 단계에서 생성된 요약입니다. 우측 상단 <b>✨ 통과 간극 대조</b>를 눌러 PR diff · 원장 · 계약 기준 비교를 실행하세요.</div>`;
  }

  if(!historicalGap&&!reviewed&&!(gap?.urgent&&isPassGapResult))out+=`<div class="cd-headline">${esc(res.headline||'')}</div>`;

  const evMeta={
    strong:['✅ 코드 근거 명확','#4ade80','ev-strong'],
    needs_verification:['🔍 확인 필요','#38bdf8','ev-needs'],
    weak:['⚠️ 근거 미약·추정','#fbbf24','ev-weak'],
  };
  const gvMeta={
    likely_missed_blocker:['🔴 내 리뷰 누락 의심 · 차단 재검토','#fb7185','gv-missed'],
    contract_non_blocking:['🟡 우리 기준 비차단 · 범위 밖','#2dd4bf','gv-nb'],
    already_in_ledger:['⚪ 기존 원장 처리됨','#9fabbe','gv-ledger'],
    needs_check:['🟠 확인 필요','#fbbf24','gv-needs'],
  };
  const gdReasonLabel={
    unverified_prerequisite:"선행 변경 반영 여부 미확인",
    unverified_impact:"비차단 근거 미확인",
    risk_conflict:"중대 위험 또는 미해결 원장과 충돌",
    no_matching_ledger_finding:'일치하는 로컬 원장 항목이 없어 확인 필요로 조정됨',
    diff_unavailable:'PR 변경 내용을 가져오지 못해 확인 필요로 조정됨',
    affected_files_omitted_from_diff:'대상 파일이 변경 요약 예산에서 생략되어 확인 필요로 조정됨',
    all_code_citations_invalid:'제출된 코드 출처(파일·행)가 현재 커밋에서 검증되지 않아 확인 필요로 조정됨',
    no_verified_code_citation:'서버 검증된 실제 코드 출처가 없어 확인 필요로 조정됨',
    no_code_evidence:'구체적 코드 근거가 제시되지 않아 확인 필요로 조정됨',
  };
  if(groups.length){
    // 접힘 UI — 제목·태그만 보이고, 펼치면 핵심 문제·해소 조건·근거·원문을 본다.
    // 재렌더(갱신·폴링) 때 사용자가 펼친 항목은 제목 기준으로 유지한다.
    const openKeys=new Set([...body.querySelectorAll('details.cd-group[open]')].map(el=>el.dataset.gkey));
    out+=`<div class="cd-gbar"><span>핵심 쟁점 ${groups.length}건</span><button type="button" class="tfocus-btn" onclick="toggleDigestGroups(this)">모두 펼치기 ▾</button></div>`;
    groups.forEach(g=>{
      const em=evMeta[g.evidence_strength]||evMeta.needs_verification;
      const cleared=reviewed&&['likely_missed_blocker','needs_check'].includes(g.gap_verdict);
      const gm=cleared?['✓ 집중 재리뷰 통과','#4ade80','gv-nb']:(isPassGapResult&&g.gap_verdict)?(gvMeta[g.gap_verdict]||gvMeta.needs_check):null;
      const tags=[];
      if(gm){
        tags.push(`<span class="sevtag" style="${pill(gm[1])}" title="${escA(g.gap_verdict_downgraded?(gdReasonLabel[g.gap_downgrade_reason]||'확인 필요로 조정됨'):'내 리뷰 통과 간극 판정')}">${esc(g.disposition_label||gm[0])}${g.gap_verdict_downgraded?' (확인 전환)':''}</span>`);
        const pBadge=renderProvenanceBadge(g.provenance);
        if(pBadge)tags.push(pBadge);
      }
      if(isPassGapResult&&g.timing_vs_review){
        if(g.timing_vs_review==='after_review')tags.push(`<span class="sevtag" style="${pill('#f97316')}" title="내 리뷰 완료 시각 이후 작성/편집된 코멘트">🕒 내 리뷰 이후 작성</span>`);
        else if(g.timing_vs_review==='both')tags.push(`<span class="sevtag" style="${pill('#f97316')}" title="내 리뷰 완료 전·후 코멘트가 함께 포함됨">🕒 리뷰 전·후 혼재</span>`);
        else if(g.timing_vs_review==='before_review')tags.push(`<span class="sevtag" style="${pill('#9fabbe')}" title="내 리뷰 완료 시각 이전에 이미 작성되어 있던 코멘트">내 리뷰 이전 작성</span>`);
      }
      tags.push(`<span class="sevtag" style="${pill('#9fabbe')}">${esc(g.category_label||g.category||'기타')}</span>`);
      tags.push(`<span class="sevtag" style="${pill(em[1])}" title="${escA(g.evidence_downgraded?'근거 부족으로 확인 필요로 조정됨: '+(g.downgrade_reasons||[]).join(', '):'근거 강도')}">${em[0]}${g.evidence_downgraded?' (확인 전환)':''}</span>`);
      if((g.distinct_reviewers||0)>=2)
        tags.push(`<span class="sevtag" style="${pill('#a78bfa')}">🔗 리뷰어 ${Number(g.distinct_reviewers)}명 공통 지적</span>`);
      else if((g.source_count||0)>=2)
        tags.push(`<span class="sevtag" style="${pill('#a78bfa')}">🔗 코멘트 ${Number(g.source_count)}건 통합</span>`);
      if(g.round==='carried')tags.push(`<span class="sevtag" style="${pill('#fbbf24')}">이전 라운드 미해결</span>`);
      else if(g.round==='both')tags.push(`<span class="sevtag" style="${pill('#fbbf24')}">이월 포함</span>`);
      if(g.has_author_reply)tags.push(`<span class="sevtag" style="${pill('#2dd4bf')}">💬 작성자 답변 있음</span>`);

      const srcs=(Array.isArray(g.sources)?g.sources:[]).map(s=>{
        const icon=s.author_kind==='lookout'?'🤖':s.author_kind==='other_bot'?'🤖':'👤';
        const loc=s.path?` (${s.path}${s.line?':'+s.line:''})`:'';
        const flags=[];
        if(s.boundary_uncertain)flags.push('⏱ 경계 불확실');
        if(s.edited_after_floor)flags.push('✏️ 기준 후 편집');
        if(s.reviewer_approved_after)flags.push('✓ 리뷰어 이후 승인');
        if(s.truncated)flags.push('…잘림');
        const lbl=`${icon} ${s.author_login||'리뷰어'}${loc}${flags.length?' · '+flags.join(' '):''}`;
        const tip=(s.quote_verified?'원문 발췌: ':'원문 앞부분 발췌(인용 미검증): ')+(s.quote||'');
        const safeUrl=(typeof s.url==='string'&&/^https:\/\/github\.com\//.test(s.url))?s.url:'';
        return safeUrl
          ?`<a class="cd-src" href="${escA(safeUrl)}" target="_blank" rel="noopener" title="${escA(tip)}">${esc(lbl)} ↗</a>`
          :`<span class="cd-src" title="${escA(tip)}">${esc(lbl)}</span>`;
      }).join('');

      let gapBoxHtml='';
      if(gm){
        const rfStKo={posted:'게시됨',confirmed:'확정',unresolved:'미해결',resolved:'해결됨',dismissed:'제외·수용',deferred:'추후 반영',rejected:'오탐 제외',dismiss_pending:'수용 대기',defer_pending:'추후 반영 대기',pending_verify:'검증 대기'};
        const rfBlKo={blocking:'차단',non_blocking:'비차단',nit:'참고'};
        const relChips=(Array.isArray(g.related_findings)?g.related_findings:[]).map(rf=>{
          const stTxt=rfStKo[rf.status]||rf.status||'';
          const blTxt=(rf.blocking_level&&rf.blocking_level!=='blocking')?(' · '+(rfBlKo[rf.blocking_level]||rf.blocking_level)):'';
          return `<span class="cd-src" title="${escA((rf.file||'')+(rf.line?':'+rf.line:'')+' · '+(rf.title||''))}">원장 #${Number(rf.id)} (${esc(stTxt)}${esc(blTxt)})</span>`;
        }).join('');
        const glrActiveG=reviewed;
        const focusCntG=pgInfo.focus_ids?.length??(Number(pgInfo.verdict_counts?.likely_missed_blocker||0)+Number(pgInfo.verdict_counts?.needs_check||0));
        const canReRev=Boolean(!glrActiveG&&!data.stale_head&&!data.stale_activity&&(pgInfo.focus_ids?.includes(g.group_id)??['likely_missed_blocker','needs_check'].includes(g.gap_verdict))&&card.kind==='approve'&&['approve_blocked','done'].includes(card.status));
        const downNote=g.gap_verdict_downgraded?`<span style="font-size:11px;font-weight:500;color:var(--warn)">${esc(gdReasonLabel[g.gap_downgrade_reason]||'확인 필요로 조정됨')}</span>`:'';
        const gActFallback={
          likely_missed_blocker:'권장: 승인 보류 · 차단 전환 검토',
          contract_non_blocking:'권장: 내 통과 판단 유지 (우리 기준 비차단)',
          already_in_ledger:'권장: 내 통과 판단 유지 (원장 기처리)',
          needs_check:'권장: 승인 전 해당 코드 직접 확인 후 결정',
        };
        const gActLbl=historicalGap?'이전 대조 근거':cleared?'집중 재리뷰에서 차단 사유 없음 · 아래는 이전 대조 근거':g.group_action_label||gActFallback[g.gap_verdict]||'';
        const citesHtml=renderCodeCitationsHtml(g.code_citations,g.rejected_citation_count);
        gapBoxHtml=`<div class="cd-gap-box ${gm[2]}">
          <div class="cd-gap-head"><span>${esc(gActLbl||'내 리뷰 통과 간극 분석')}</span>${downNote}</div>
          ${(g.context_refs||[]).map(r=>'<div class="cd-evnote">'+esc([r.id,r.state,r.inclusion,r.lookup==='ok'?'':r.lookup].filter(Boolean).join(' · '))+'</div>').join('')}
          ${[g.defer_quote,g.issue_quote].filter(Boolean).map(q=>'<div class="cd-gap-code">'+esc(q)+'</div>').join('')}
          ${g.gap_reason?`<div>${esc(g.gap_reason)}</div>`:''}
          ${citesHtml||(g.gap_code_evidence?`<div class="cd-gap-code">${esc(g.gap_code_evidence)}</div>`:'')}
          ${citesHtml&&g.gap_code_evidence?`<div class="cd-evnote">요약 근거: ${esc(g.gap_code_evidence)}</div>`:''}
          ${g.next_check_point?`<div class="cd-gap-check"><b>확인 포인트:</b> ${esc(g.next_check_point)}</div>`:''}
          ${relChips?`<div class="cd-gap-ledger">${relChips}</div>`:''}
          ${canReRev?`<div class="cd-gap-actions"><span>읽기 전용 분석입니다 — 이 쟁점들만 워크트리 끝까지 정밀 추적해 차단/비차단을 확정할 수 있습니다.</span><button type="button" class="tfocus-btn" style="border-color:rgba(167,139,250,.55);color:#c4b5fd" onclick="startGapLensRereview(event,${Number(card.id)},${Number(d.id||0)},${Math.max(1,focusCntG)})">🎯 쟁점 집중 재리뷰</button></div>`:''}
        </div>`;
      }

      const gkey=String(g.plain_title||'')+'|'+String(g.category||'');
      const cardAccent=gm?gm[2]:em[2];
      const shouldOpen=openKeys.has(gkey)||(!cleared&&isPassGapResult&&['likely_missed_blocker','needs_check'].includes(g.gap_verdict)&&!openKeys.size);
      out+=`<details class="cd-group ${cardAccent}" data-gkey="${escA(gkey)}"${shouldOpen?' open':''}>
        <summary class="cd-gsum"><div class="cd-gtags">${tags.join('')}</div>
        <div class="cd-gtitle">${esc(g.plain_title||'')}</div></summary>
        <div class="cd-gbody">
        ${gapBoxHtml}
        ${g.plain_problem?`<div class="cd-row"><span class="cd-k">핵심 문제:</span>${esc(g.plain_problem)}</div>`:''}
        ${g.plain_done_criteria?`<div class="cd-row"><span class="cd-k">해소 조건:</span>${esc(g.plain_done_criteria)}</div>`:''}
        ${g.evidence_note?`<div class="cd-evnote">근거 메모: ${esc(g.evidence_note)}</div>`:''}
        ${srcs?`<div class="cd-srcs">${srcs}</div>`:''}
        </div>
      </details>`;
    });
  }else{
    out+=`<div style="font-size:12.5px;color:var(--good);font-weight:600;padding:4px 0">현재 남아 있는 핵심 차단 지적이 없습니다.</div>`;
  }

  if(needsRev.length||unclass.length){
    const wItems=[...needsRev.map(x=>({tag:'분류 확인 필요',x})),...unclass.map(x=>({tag:'미분류 누락',x}))];
    const wRows=wItems.map(({tag,x})=>{
      const safeUrl=(typeof x.url==='string'&&/^https:\/\/github\.com\//.test(x.url))?x.url:'';
      return `<div class="cd-exrow"><span class="sevtag" style="${pill('#fbbf24')}">${esc(tag)}</span><b>${esc(x.author_login||'')}</b><span>${esc(x.excerpt||'')}</span>${safeUrl?`<a href="${escA(safeUrl)}" target="_blank" rel="noopener">원문 ↗</a>`:''}</div>`;
    }).join('');
    out+=`<div class="cd-warnbox"><b>⚠️ 자동 제외 보류 / 미분류 코멘트 (${wItems.length}건)</b><div class="cd-exlist">${wRows}</div></div>`;
  }

  if(omitted.length){
    const omRows=omitted.slice(0,25).map(o=>{
      const safeUrl=(typeof o.url==='string'&&/^https:\/\/github\.com\//.test(o.url))?o.url:'';
      return `<div class="cd-exrow"><b>${esc(o.author_login||'')}</b><span>${esc(o.excerpt||'')}</span>${safeUrl?`<a href="${escA(safeUrl)}" target="_blank" rel="noopener">원문 ↗</a>`:''}</div>`;
    }).join('');
    out+=`<details class="tmore"><summary>후보 상한으로 생략된 코멘트 보기 (${omitted.length}건)</summary><div class="cd-exlist">${omRows}</div></details>`;
  }

  body.innerHTML=out;
  syncDigestGroupToggle(body);
  if(gap&&isPassGapResult)syncForeignGapFromDigest(card,data);
  if(!userToggled)setDigestCollapsed(!expand,false);
}
function syncDigestGroupToggle(body){
  const btn=body&&body.querySelector('.cd-gbar .tfocus-btn');
  if(!btn)return;
  const all=[...body.querySelectorAll('details.cd-group')];
  const allOpen=all.length&&all.every(el=>el.open);
  btn.textContent=allOpen?'모두 접기 ▴':'모두 펼치기 ▾';
  all.forEach(el=>{if(!el.dataset.tgl){el.dataset.tgl='1';el.addEventListener('toggle',()=>syncDigestGroupToggle(body));}});
}
function toggleDigestGroups(btn){
  const body=btn.closest('#digestPanelBody');
  if(!body)return;
  const all=[...body.querySelectorAll('details.cd-group')];
  const open=!all.every(el=>el.open);
  all.forEach(el=>{el.open=open;});
  syncDigestGroupToggle(body);
}
async function startDigestForOpenCard(force){
  const card=window._OPEN_DIGEST_CARD;
  if(!card)return;
  const engSel=document.getElementById('digestEngine');
  const engine=engSel?engSel.value:'';
  try{
    const r=await fetch('/api/comment-digest/start',{method:'POST',headers:{'Content-Type':'application/json','X-Lookout-Action':'1'},
      body:JSON.stringify({card_id:card.id,engine,force:Boolean(force)})});
    const j=await r.json();
    if(!j.ok){
      const errMap={
        digest_limit:'다른 PR의 요약·대조가 진행 중입니다(동시 실행 상한). 완료 후 다시 시도하세요.',
        digest_active:'이 PR의 요약·대조가 이미 실행 중입니다.',
        pr_not_open:'이미 닫히거나 머지된 PR에서는 새로 대조할 수 없습니다.',
        card_not_current:'PR에 새 커밋이 올라왔습니다. 보드를 새로고침한 뒤 다시 시도하세요.',
        model_unavailable:'사용 가능한 분석 모델이 없습니다. 엔진 설정·쿨다운을 확인하세요.',
        remote_unavailable:'GitHub PR 정보를 불러오지 못했습니다. 잠시 후 다시 시도하세요.',
        card_not_eligible:'현재 카드 상태에서는 요약·대조를 실행할 수 없습니다.',
      };
      const msg=errMap[j.error]||('요약 시작 실패: '+esc(j.error||'unknown'));
      showToast(msg,false);
      return;
    }
    window._DIGEST_AUTO_EXPAND_CARD_ID=card.id;
    const host=document.getElementById('digestPanelHost');
    if(host)host.dataset.foldUser='';
    setDigestCollapsed(false,false);
    loadDigestPanel(card);
  }catch(e){showToast('요약 요청 중 네트워크 오류가 발생했습니다',false);}
}
async function cancelDigestForOpenCard(){
  if(!window._OPEN_DIGEST_ID)return;
  try{
    const r=await fetch('/api/comment-digest/cancel',{method:'POST',headers:{'Content-Type':'application/json','X-Lookout-Action':'1'},
      body:JSON.stringify({digest_id:window._OPEN_DIGEST_ID})});
    const j=await r.json();
    if(j.ok)showToast('차단 지적 요약을 중단했습니다',false);
    window._DIGEST_AUTO_EXPAND_CARD_ID=null;
    if(window._OPEN_DIGEST_CARD)loadDigestPanel(window._OPEN_DIGEST_CARD);
  }catch(e){showToast('요약 중단 요청 중 오류가 발생했습니다',false);}
}
window._RELAX_REVIEW_TIMER=null;
window._RELAX_SUGGESTED_NOTES={};
window._RELAX_LOAD_GEN=0;
window._RELAX_POLL_ERRS=0;
window._RELAX_HAD_RUNNING=false;
function clearRelaxReviewTimer(){
  window._RELAX_LOAD_GEN=(window._RELAX_LOAD_GEN||0)+1;
  if(window._RELAX_REVIEW_TIMER){clearTimeout(window._RELAX_REVIEW_TIMER);window._RELAX_REVIEW_TIMER=null;}
}
async function refreshRelaxForOpenCard(){
  if(window._OPEN_RELAX_CARD)await loadRelaxPanel(window._OPEN_RELAX_CARD,true);
}
async function loadRelaxPanel(card,doSync){
  clearRelaxReviewTimer();
  const gen=window._RELAX_LOAD_GEN;
  const host=document.getElementById('relaxPanelHost');
  if(!host||!card)return;
  const syncBtn=document.getElementById('relaxSyncBtn');
  if(doSync){
    if(syncBtn){syncBtn.disabled=true;syncBtn.textContent='동기화 중…';}
    try{
      const sr=await fetch('/api/relax/sync',{method:'POST',headers:{'Content-Type':'application/json','X-Lookout-Action':'1'},
        body:JSON.stringify({repo:card.repo,pr:card.pr})});
      const sj=await sr.json();
      if(!sj.ok){showToast('댓글 동기화 실패: '+esc(sj.reason||'unknown'),false);return;}
    }catch(e){showToast('완화 댓글 동기화에 실패했습니다.',false);return;}
    finally{if(syncBtn){syncBtn.disabled=false;syncBtn.textContent='🔄 댓글 동기화';}}
  }
  try{
    const qs=`repo=${encodeURIComponent(card.repo)}&pr=${encodeURIComponent(card.pr)}`;
    const r=await fetch('/api/relax?'+qs,{cache:'no-store'});
    const j=await r.json();
    if(gen!==window._RELAX_LOAD_GEN||!window._OPEN_RELAX_CARD||window._OPEN_RELAX_CARD.id!==card.id)return;
    if(!j.ok){showToast('완화 상태 불러오기 실패: '+esc(j.reason||'unknown'),false);return;}
    window._RELAX_POLL_ERRS=0;
    window._OPEN_RELAX_DATA=j;
    renderRelaxPanel(card,j);
    renderFindingReviews(j);
    const wasRunning=Boolean(window._RELAX_HAD_RUNNING);
    const frMap=(j.finding_reviews&&typeof j.finding_reviews==='object')?j.finding_reviews:{};
    const hasRunning=(Array.isArray(j.requests)&&j.requests.some(x=>x.latest_review&&x.latest_review.status==='running'))
      ||(Array.isArray(j.inferred_sources)&&j.inferred_sources.some(x=>x.infer_state==='queued'||x.infer_state==='running'))
      ||Object.values(frMap).some(rv=>rv&&rv.status==='running');
    window._RELAX_HAD_RUNNING=hasRunning;
    if(hasRunning){
      window._RELAX_REVIEW_TIMER=setTimeout(()=>{
        if(gen===window._RELAX_LOAD_GEN&&window._OPEN_RELAX_CARD&&window._OPEN_RELAX_CARD.id===card.id)loadRelaxPanel(card,false);
      },2000);
    }else if(wasRunning&&!doSync){
      load();
    }
    if(doSync){
      const pCnt=Number((j.summary&&j.summary.pending_count)||0);
      const repCnt=(Array.isArray(j.inferred_sources)?j.inferred_sources:[]).filter(
        x=>x.status==='active'&&x.infer_state==='done'&&!x.child_count&&Array.isArray(x.result_summary)&&x.result_summary.some(s=>s.intent==='fixed'||s.intent==='question')
      ).length;
      if(pCnt){
        showToast(`완화 요청 ${pCnt}건을 확인했습니다`,false);
      }else if(hasRunning){
        showToast('작성자 답글 해석을 진행 중입니다…',false);
      }else if(repCnt){
        showToast(`완화 요청은 없으나 작성자 답변(수정 보고/질문) ${repCnt}건을 확인했습니다`,false);
      }else{
        showToast('새 완화 요청이나 작성자 답변이 없습니다',false);
      }
      load();
    }
  }catch(e){
    if(gen!==window._RELAX_LOAD_GEN||!window._OPEN_RELAX_CARD||window._OPEN_RELAX_CARD.id!==card.id)return;
    if(doSync)showToast('완화 상태를 불러오지 못했습니다.',false);
    // S5: bounded retry on transient error while a review is running
    if(window._RELAX_HAD_RUNNING&&(window._RELAX_POLL_ERRS||0)<3){
      window._RELAX_POLL_ERRS=(window._RELAX_POLL_ERRS||0)+1;
      window._RELAX_REVIEW_TIMER=setTimeout(()=>{
        if(gen===window._RELAX_LOAD_GEN&&window._OPEN_RELAX_CARD&&window._OPEN_RELAX_CARD.id===card.id)loadRelaxPanel(card,false);
      },3000*window._RELAX_POLL_ERRS);
    }
  }
}
function relaxAiRecommend(disp,verdict,req){
  // M13: AI 처분을 요청의 scope·action 과 함께 매핑한다 — 실제 수락 버튼이 실행하는 처분과 다르면 차이를 안내한다.
  const scope=(req&&req.scope)||'finding';
  const act=(req&&req.requested_action)||'';
  const acceptLike=disp==='dismiss_false_positive'||disp==='accept_defer'||(!disp&&verdict==='accept');
  const declineLike=disp==='keep_blocking'||disp==='request_evidence'||(!disp&&verdict==='decline');
  const unsure=['#fbbf24','⚠️ 권장 행동: 근거 확인 후 수락 또는 거절 결정'];
  if(scope==='pr'){
    const modeKo=act==='pause_pr'?'리뷰 중단':'수렴 모드';
    if(acceptLike)return ['#4ade80',`✅ 권장 행동: 수락 (${modeKo}) — AI 검토가 요청 근거를 뒷받침합니다`];
    if(declineLike)return ['#fb7185',`🛑 권장 행동: 거절 (유지) — ${act==='pause_pr'?'자동 리뷰를 계속합니다':'수렴 모드 없이 리뷰를 계속합니다'}`];
    return unsure;
  }
  if(disp==='request_evidence')return ['#fbbf24','🛑 권장 행동: 거절 (지적 유지 · 추가 확인 요청) — 아래 초안으로 확인 질문을 남긴 뒤 재판정'];
  if(disp==='keep_blocking'||(!disp&&verdict==='decline'))return ['#fb7185','🛑 권장 행동: 거절 (지적 유지 · 수정 필요)'];
  if(disp==='dismiss_false_positive'){
    if(act==='dismiss')return ['#34d399','✅ 권장 행동: 수락 (지적 철회) — 결함 전제가 반증됨'];
    if(act==='defer')return ['#fbbf24','✅ AI는 지적 철회(오탐으로 닫기)를 권고 — 현재 요청은 추후 반영(defer)이므로 수락하면 후속 이슈·기한이 남습니다. 추후 반영이 필요 없다면 거절 후 검토 결정에서 오탐으로 닫기를 선택하세요'];
    return unsure;
  }
  if(disp==='accept_defer'){
    if(act==='defer')return ['#4ade80','📌 권장 행동: 수락 (추후 반영) — 후속 이슈·기한 확인 후 차단 해제'];
    if(act==='dismiss')return ['#fbbf24','📌 AI는 추후 반영(defer)을 권고 — 현재 요청은 지적 철회(dismiss)이므로 바로 수락하지 말고 거절 후 후속 이슈·기한을 요청하세요'];
    return unsure;
  }
  if(!disp&&verdict==='accept'&&(act==='dismiss'||act==='defer'))return ['#4ade80',act==='defer'?'✅ 권장 행동: 수락 (추후 반영)':'✅ 권장 행동: 수락 (지적 철회)'];
  return unsure;
}
function renderRelaxAiReviewHtml(reqId,rv,req){
  if(!rv)return '';
  if(rv.status==='running'){
    const p=rv.progress||{};
    const pct=Math.max(8,Math.min(96,Number(p.pct||20)));
    const elSec=Number(p.elapsed_sec||0);
    const mins=Math.floor(elSec/60),secs=String(elSec%60).padStart(2,'0');
    const lbl=p.label||'대상 지적·관련 diff 재검토 중…';
    const meta=[rv.model||rv.engine,rv.effort].filter(Boolean).join(' · ');
    return `<div class="rlx-ai-box">
      <div class="rlx-ai-head">
        <span><span class="spin" aria-hidden="true"></span> <b>AI 집중 검토 진행 중</b> · ${esc(lbl)}</span>
        <span style="font-size:11.5px;color:var(--muted)">${mins}:${secs}${meta?' · '+esc(meta):''}</span>
      </div>
      <div class="progbar" style="height:5px;margin-top:4px"><div class="progfill" style="width:${pct}%"></div></div>
    </div>`;
  }
  if(rv.status==='failed'){
    return `<div class="rlx-ai-box v-decline">
      <div class="rlx-ai-head"><b style="color:var(--bad)">AI 검토 실패</b><span style="font-size:11.5px;color:var(--muted)">${esc(rv.error||'unknown')}</span></div>
    </div>`;
  }
  if(rv.status==='ready'&&rv.result){
    const res=rv.result;
    const disp=res.disposition||rv.disposition||'';
    const dispMeta={
      keep_blocking:['v-decline','#fb7185','🚫','차단 유지'],
      accept_defer:['v-accept','#4ade80','📌','추후 반영 수락'],
      request_evidence:['v-needs','#fbbf24','❓','추가 확인 요청'],
      dismiss_false_positive:['v-accept','#34d399','✅','오탐으로 닫기'],
    }[disp];
    const vCls=dispMeta?dispMeta[0]:(res.verdict==='accept'?'v-accept':(res.verdict==='decline'?'v-decline':'v-needs'));
    const vCol=dispMeta?dispMeta[1]:(res.verdict==='accept'?'#4ade80':(res.verdict==='decline'?'#fb7185':'#fbbf24'));
    const vIcon=dispMeta?dispMeta[2]:(res.verdict==='accept'?'✅':(res.verdict==='decline'?'❌':'⚠️'));
    const vLbl=res.disposition_label||rv.disposition_label||(dispMeta?dispMeta[3]:(res.verdict_label||rv.verdict_label||'검토 완료'));
    const defSt=res.defect_status||rv.defect_status||'';
    const defCol=defSt==='confirmed'?'#fb7185':(defSt==='refuted'?'#34d399':'#9fabbe');
    const defLbl=res.defect_status_label||rv.defect_status_label||'';
    const defPill=defLbl?` <span class="stag" style="${pill(defCol)}" title="결함 유무(머지 차단 결정과 분리)">${esc(defLbl)}</span>`:'';
    const meta=[rv.model||rv.engine,rv.effort].filter(Boolean).join(' · ');
    const stMap={supported:['✓ 작성자 주장 확인','#4ade80','작성자 주장이 코드·근거와 일치함'],partial:['△ 부분 확인','#fbbf24','작성자 주장의 일부만 확인됨'],refuted:['✕ 코드와 불일치','#fb7185','작성자 주장이 코드·근거와 일치하지 않음'],unverified:['? 미확인','#9fabbe','제공된 변경 내용·근거만으로 단정 불가']};
    const checks=Array.isArray(res.checks)?res.checks:[];
    const checkHtml=checks.length?`<ul class="rlx-ai-checks">${checks.map(ch=>{
      const sm=stMap[ch.status]||stMap.unverified;
      return `<li style="display:block;padding:4px 0"><div><span class="stag" style="${pill(sm[1])}" title="${sm[2]}">${sm[0]}</span> <b>작성자 주장:</b> ${esc(ch.claim)}</div>${ch.evidence?`<div style="margin-top:3px;color:var(--muted)"><b>검토 근거:</b> ${esc(ch.evidence)}</div>`:''}</li>`;
    }).join('')}</ul>`:'';
    const qHtml=res.decision_question?`<div class="disp-q-box"><b>❓ 판정을 바꿀 질문:</b> ${esc(res.decision_question)}${res.verification_method?`<div style="margin-top:3px;font-size:11.5px;color:var(--muted)"><b>확인 방법:</b> ${esc(res.verification_method)}</div>`:''}</div>`:'';
    const risks=Array.isArray(res.residual_risks)?res.residual_risks:[];
    const riskHtml=risks.length?`<div class="rlx-ai-risks"><b>잔여 확인 사항:</b> ${risks.map(x=>esc(x)).join(' · ')}</div>`:'';
    const files=Array.isArray(res.scoped_files)?res.scoped_files:[];
    const scopeTxt=(files.length?`검토 파일 ${files.length}개`:'관련 diff 없음')+(res.scoped_finding_count?` · 연관 지적 ${Number(res.scoped_finding_count)}건`:'');
    const isStale=Boolean(rv.stale);
    // M13: 오래된 결과에는 행동 배너를 내지 않고 재검토만 안내한다.
    const staleWarn=isStale?`<div class="rlx-ai-risks" style="margin-bottom:6px">⚠️ 오래된 검토 결과입니다 — 다시 검토 후 결정하세요</div>`:'';
    let applyBtn='';
    if(res.suggested_note&&!isStale){
      window._RELAX_SUGGESTED_NOTES[reqId]=res.suggested_note;
      applyBtn=`<button type="button" class="rlx-ai-apply" onclick="applyRelaxSuggestedNote(${reqId})">📝 사유 초안 입력창에 적용</button>`;
    }
    const rec=relaxAiRecommend(disp,res.verdict,req);
    const recHtml=isStale?'':`<div class="rlx-ai-rec" style="margin:6px 0 4px;padding:5px 9px;border-radius:6px;background:rgba(255,255,255,.04);border-left:3px solid ${rec[0]};font-size:12px;font-weight:650">${esc(rec[1])}</div>`;
    return `<div class="rlx-ai-box ${vCls}">
      ${staleWarn}
      <div class="rlx-ai-head">
        <span><span class="stag" style="${pill(vCol)}">${vIcon} ${esc(vLbl)}</span>${defPill} <b style="margin-left:4px">${esc(res.summary||'')}</b></span>
        ${meta?`<span style="font-size:11px;color:var(--muted)">${esc(meta)}</span>`:''}
      </div>
      ${recHtml}${qHtml}${checkHtml}${riskHtml}
      <div class="rlx-ai-foot"><span>${esc(scopeTxt)}</span>${applyBtn}</div>
    </div>`;
  }
  return '';
}
function applyRelaxSuggestedNote(reqId){
  const el=document.getElementById('rlxNote_'+reqId);
  const txt=window._RELAX_SUGGESTED_NOTES[reqId]||'';
  if(el&&txt){el.value=txt;el.focus();showToast('AI 사유 초안을 입력창에 채웠습니다 (최종 수락/거절은 직접 선택하세요)',false);}
}
function fmtRelaxTs(iso){
  if(!iso)return '';
  const d=new Date(iso);
  if(Number.isNaN(d.getTime()))return '';
  const mm=String(d.getMonth()+1).padStart(2,'0');
  const dd=String(d.getDate()).padStart(2,'0');
  const hh=String(d.getHours()).padStart(2,'0');
  const mi=String(d.getMinutes()).padStart(2,'0');
  return `${mm}/${dd} ${hh}:${mi}`;
}
function fmtRelaxEpoch(sec){
  const n=Number(sec);
  if(!n||Number.isNaN(n))return '';
  return fmtRelaxTs(new Date(n*1000).toISOString());
}
function jumpToFindingCard(fid){
  const m=document.getElementById('modal');
  if(!m)return;
  const el=m.querySelector(`[data-finding-id="${Number(fid)}"]`);
  if(!el)return;
  let p=el.parentElement;
  while(p&&p!==m){if(p.tagName==='DETAILS')p.open=true;p=p.parentElement;}
  el.scrollIntoView({behavior:'smooth',block:'center'});
  el.classList.add('finding-flash');
  setTimeout(()=>el.classList.remove('finding-flash'),1600);
}
function renderRelaxPanel(card,data){
  const host=document.getElementById('relaxPanelHost');
  const modeSlot=document.getElementById('relaxModeBannerSlot');
  const statusSlot=document.getElementById('relaxStatusSlot');
  const pendSlot=document.getElementById('relaxPendingSlot');
  const nbSlot=document.getElementById('relaxNonBlockingSlot');
  const histSlot=document.getElementById('relaxHistorySlot');
  if(!host||!pendSlot)return;
  // Preserve any in-progress typed notes, candidate selections, open compact controls, and NB fold state across polls (M4)
  const savedNotes={};
  const savedCands={};
  const savedOpenItems=new Set();
  if(host.querySelectorAll){
    host.querySelectorAll('input[id^="rlxNote_"],input[id^="rlxFu_"],input[id^="rlxDue_"],input[id^="rlxBatchNote_"]').forEach(inp=>{savedNotes[inp.id]=inp.value;});
    host.querySelectorAll('select[id^="rlxCand_"]').forEach(sel=>{savedCands[sel.id]=sel.value;});
    host.querySelectorAll('details.rlx-item-ctrl[open][data-req-id]').forEach(el=>{savedOpenItems.add(String(el.dataset.reqId));});
  }
  const prevNbGrp=document.getElementById('relaxNbGroup');
  const hadNb=Boolean(prevNbGrp);
  const nbWasOpen=Boolean(prevNbGrp&&prevNbGrp.open);
  const s=data.summary||{};
  const reqs=Array.isArray(data.requests)?data.requests:[];
  const canDecideFinding=Boolean(data.can_decide_finding);
  const inGateGroup=Boolean(document.getElementById('relaxGateGroup'));

  if(modeSlot){
    if(s.mode){
      const mLbl=s.mode==='converge_only'?'🎯 수렴 모드 활성 (기존 리뷰 파일 신규 탐색 중단)':'⏸ PR 자동 리뷰 일시 중단됨';
      modeSlot.innerHTML=`<div class="msec-box" style="margin-bottom:8px;display:flex;align-items:center;justify-content:space-between;gap:8px;flex-wrap:wrap">
        <div style="font-size:12px"><b>${mLbl}</b>${s.mode_head?' · 기준 '+esc(s.mode_head.slice(0,10)):''}</div>
        <div class="btns" style="margin:0">
          <button type="button" onclick="relaxClearMode('${escA(card.repo)}',${card.pr},false)">모드 해제</button>
          ${s.mode==='paused'?`<button type="button" class="go" onclick="relaxClearMode('${escA(card.repo)}',${card.pr},true)">해제 후 대기 카드 리뷰 시작</button>`:''}
        </div>
      </div>`;
    }else{
      modeSlot.innerHTML='';
    }
  }

  const isNonBlockingReq=r=>r.scope==='finding'&&r.finding_blocking_level&&r.finding_blocking_level!=='blocking';
  const pending=reqs.filter(r=>r.status==='pending_manual'&&!isNonBlockingReq(r));
  const blockingPending=pending;
  const queuedReqs=reqs.filter(r=>r.status==='queued'&&!isNonBlockingReq(r));
  const classify=reqs.filter(r=>(r.status==='low_confidence'||r.status==='needs_classification')&&!isNonBlockingReq(r));
  const history=reqs.filter(r=>{
    if(['pending_manual','queued','low_confidence','needs_classification','superseded'].includes(r.status))return false;
    if(r.requested_action==='none')return false;
    if(r.status==='withdrawn'&&['before_latest_review','operator_ignored','foreign_rule_target'].includes(r.invalid_reason))return false;
    return true;
  });
  const pendingByFid={};
  pending.forEach(r=>{
    if(r.scope==='finding'&&r.finding_id){
      const k=Number(r.finding_id);
      (pendingByFid[k]=pendingByFid[k]||[]).push(r.id);
    }
  });
  const srcs=Array.isArray(data.inferred_sources)?data.inferred_sources:[];
  const srcById={};
  srcs.forEach(x=>{srcById[Number(x.id)]=x;});
  const hasBusySrc=srcs.some(x=>x.infer_state==='queued'||x.infer_state==='running');
  host.classList.toggle('msec-relax-active', Boolean(pending.length||s.mode||hasBusySrc||classify.length||queuedReqs.length));

  const cardCls=inGateGroup?'finding':'msec-box';
  const cardStyle=inGateGroup?'border-left-color:#fbbf24':'margin-bottom:8px;border-left:3px solid #fbbf24';
  const reqActMap={dismiss:'지적 철회',defer:'추후 반영',converge_only:'수렴 모드',pause_pr:'자동 리뷰 중단'};
  const acceptBtnMap={dismiss:'수락 (지적 철회)',defer:'수락 (추후 반영)',converge_only:'수락 (수렴 모드)',pause_pr:'수락 (리뷰 중단)'};
  const renderPendingCard=(r,compact)=>{
    const ageMin=Math.floor((r.age_seconds||0)/60);
    const ageTxt=ageMin>=1440?`${Math.floor(ageMin/1440)}일 ${Math.floor((ageMin%1440)/60)}시간 경과`:ageMin>=60?`${Math.floor(ageMin/60)}시간 ${ageMin%60}분 경과`:`${ageMin}분 경과`;
    const roleKo=r.requester_role==='assignee'?'담당자(assignee)':'PR 작성자';
    const warn0=(r.requested_action==='converge_only'&&(s.roundtrip_count||0)===0)
      ?'<div style="margin-top:6px;font-size:11.5px;color:var(--warn)">⚠️ 아직 리뷰 왕복(roundtrip)이 0회입니다. 첫 리뷰 직후 수렴 모드 적용 전 근거를 확인하세요.</div>':'';
    let targetSel='';
    if(r.scope==='finding'&&r.target_status==='ambiguous_target'&&Array.isArray(r.candidate_findings)&&r.candidate_findings.length){
      const opts='<option value="">-- 대상 지적 선택 --</option>'+r.candidate_findings.map(cf=>`<option value="${cf.id}">${esc(cf.file)}${cf.line?':'+esc(cf.line):''} — ${esc(cf.title)}</option>`).join('');
      targetSel=`<div style="margin-top:6px;font-size:12px"><label>대상 지적 선택 (동일 rule 다중 매칭): <select id="rlxCand_${r.id}" style="margin-left:4px">${opts}</select></label></div>`;
    }else if(r.scope==='finding'&&r.target_status==='unmatched_target'){
      targetSel=`<div style="margin-top:6px;font-size:11.5px;color:var(--warn)">⚠️ 현재 열린 내 지적 중 일치하는 대상을 찾지 못했습니다 (${esc(r.target_file||'*')}:${esc(r.rule||'')}).</div>`;
    }
    const needCommented=r.scope==='finding'&&r.requested_action==='dismiss'&&r.origin!=='inferred';
    const acceptDis=(needCommented&&!canDecideFinding)||(r.scope==='finding'&&r.target_status==='unmatched_target');
    const acceptTip=(needCommented&&!canDecideFinding)?'리뷰 진행 중이거나 피드백 완료 상태가 아니므로 완료 후 결정할 수 있습니다':`${r.action_label} 적용`;
    const rv=r.latest_review||null;
    const rvRunning=Boolean(rv&&rv.status==='running');
    const rvReady=Boolean(rv&&rv.status==='ready');
    const rvHtml=renderRelaxAiReviewHtml(r.id,rv,r);
    const reviewBtns=rvRunning
      ?`<button type="button" class="rlx-btn rlx-btn-review" disabled>검토 중…</button><button type="button" class="rlx-btn" onclick="cancelRelaxReview(${rv.id})">중단</button>`
      :`<button type="button" class="rlx-btn rlx-btn-review" title="작성자 완화 요청의 타당성을 코드·diff와 대조해 AI로 검토합니다 (읽기 전용)" onclick="startRelaxReview(${r.id})">${rvReady?'🔄 타당성 재검토':'🔍 타당성 검토'}</button>`;
    const inf=r.origin==='inferred';
    const isDefer=r.requested_action==='defer';
    const reqActTitle=reqActMap[r.requested_action]||r.action_label;
    const acceptBtnLbl=acceptBtnMap[r.requested_action]||'수락';
    const declineBtnLbl=r.scope==='finding'?'거절 (지적 유지)':'거절 (유지)';
    const sib=(inf&&r.source_id)?relaxSiblingCounts(reqs,r.source_id):null;
    const bundleHint=(!compact&&sib&&sib.total>=2)?`<div class="rlx-bundle-hint" style="margin-top:5px;font-size:11px;color:var(--muted)">💬 같은 답글의 요청 ${esc(relaxSiblingDesc(sib))}이 모두 결정되면 GitHub에 1개 댓글로 묶어 게시됩니다.</div>`:'';
    const blkPill=r.scope==='finding'
      ?`<span class="stag" style="${pill(r.finding_blocking_level&&r.finding_blocking_level!=='blocking'?'#fbbf24':'#fb7185')}">${r.finding_blocking_level&&r.finding_blocking_level!=='blocking'?'비차단':'차단'}</span> `
      :'';
    const dupN=(r.scope==='finding'&&r.finding_id)?(pendingByFid[Number(r.finding_id)]||[]).length:0;
    const dupBadge=dupN>=2?`<span class="stag" style="${pill('#a78bfa')}" title="같은 지적에 대해 서로 다른 답글에서 생성된 중복 대기 요청입니다">🔁 중복 요청 ${dupN}건</span> `:'';
    const dupHint=dupN>=2?`<div style="margin-top:5px;font-size:11px;color:#c4b5fd">🔁 같은 지적에 대한 대기 요청이 ${dupN}건 있습니다 — 최신 답글 1건을 처리하거나 불필요한 답글은 '🚫 이 답글 제외'로 정리하세요.</div>`:'';
    const infBadge=inf?`<span class="stag" style="${pill('#60a5fa')}" title="작성자 답글에서 추정한 요청입니다 (토큰 없음)">🔍 추정</span> `:'';
    const infInfo=inf?`<div style="margin-top:6px;font-size:11.5px;color:var(--muted)">요청 의도 분류: <b>${esc(reqActTitle)}</b>${r.confidence!=null?' · '+esc(Number(r.confidence).toFixed(2)):''}${r.finding_title?` · 대상 지적: ${esc(r.finding_title)}${r.finding_line?' (L'+esc(String(r.finding_line))+')':''}`:''}${r.source_stale?' · <span style="color:var(--warn)">⚠️ 원문이 수정되어 재해석 대기</span>':''}</div>`:'';
    const bodyHtml0=inf
      ?`<blockquote style="margin:6px 0 0;padding:4px 10px;border-left:3px solid var(--line);font-size:12px;white-space:pre-wrap">${esc(r.quote||r.evidence_text||'')}</blockquote>`
      :`<div class="tbody" style="margin-top:6px;font-size:12px">${renderMiniMd(r.evidence_text||'')}</div>`;
    const deferInputs=(inf&&isDefer)?`<div style="display:flex;gap:6px;flex-wrap:wrap">
          <input type="text" class="rlx-note-input" style="flex:2;min-width:160px" id="rlxFu_${r.id}" placeholder="후속 참조 (이슈 URL/번호 · 선택)">
          <input type="text" class="rlx-note-input" style="flex:1;min-width:110px" id="rlxDue_${r.id}" placeholder="기한/마일스톤 (선택 · 예: 2026-12-31)">
        </div>`:'';
    const notePh=(inf&&isDefer)?'메모 / 처리 사유 (선택 · 거절 시 필수)':'처리 사유 입력 (거절 시 필수 · 공개 응답 댓글에 포함)';
    const ctrlInner=`<div class="rlx-controls">
      ${deferInputs}
      <input type="text" class="rlx-note-input" id="rlxNote_${r.id}" placeholder="${escA(notePh)}">
      <div class="rlx-bar">
        <div class="rlx-bar-left">${reviewBtns}</div>
        <div class="rlx-bar-right">
          <button type="button" class="rlx-btn rlx-btn-decline" onclick="relaxDecide(${r.id},'decline','none',null)">${esc(declineBtnLbl)}</button>
          <button type="button" class="rlx-btn rlx-btn-accept" ${acceptDis?'disabled':''} title="${escA(acceptTip)}" onclick="relaxDecide(${r.id},'accept','${escA(r.requested_action)}',${r.finding_id||'null'})">${esc(acceptBtnLbl)}</button>
        </div>
      </div>
    </div>`;
    const openCtrl=Boolean(isDefer||rvRunning||targetSel||savedNotes['rlxNote_'+r.id]||savedOpenItems.has(String(r.id)));
    const ctrlHtml=compact
      ?`<details class="rlx-item-ctrl" data-req-id="${r.id}"${openCtrl?' open':''}><summary>⚙️ 개별 검토 · 사유 입력 · 수락/거절</summary>${ctrlInner}</details>`
      :ctrlInner;
    return `<div class="${cardCls}" style="${cardStyle}">
      <div style="display:flex;align-items:center;justify-content:space-between;gap:8px;flex-wrap:wrap">
        <div style="font-size:12.5px;font-weight:700">${blkPill}${infBadge}${dupBadge}🤝 작성자 요청: ${esc(reqActTitle)} · <span style="font-weight:500;color:var(--muted)">${esc(r.reason_label)}</span></div>
        <span class="stag" style="${pill(r.age_seconds>=86400?'#fb7185':'#fbbf24')}">${esc(ageTxt)}</span>
      </div>
      <div style="font-size:11.5px;color:var(--muted);margin-top:4px">요청자 @${esc(r.requester_login)} (${roleKo}) · ${r.scope==='finding'?`<code>${esc(r.target_file||'*')}:${esc(r.rule||'')}</code>`:'PR 전체'} · ${r.attempt_no}회차${r.source_comment_url?` · <a href="${escA(r.source_comment_url)}" target="_blank" rel="noopener">원본 댓글 ↗</a>`:''}</div>
      ${bodyHtml0}${infInfo}${dupHint}${bundleHint}
      ${warn0}${targetSel}${rvHtml}
      ${ctrlHtml}
    </div>`;
  };
  const renderPendingGroupList=(list,subHdrText)=>{
    if(!list.length)return '';
    const infBySource={};
    const tokenPending=[];
    list.forEach(r=>{
      if(r.origin==='inferred'&&r.source_id){
        (infBySource[r.source_id]=infBySource[r.source_id]||[]).push(r);
      }else{
        tokenPending.push(r);
      }
    });
    const infGroups=Object.entries(infBySource).sort(([sidA,rowsA],[sidB,rowsB])=>{
      const sA=srcById[Number(sidA)],sB=srcById[Number(sidB)];
      const tsA=(sA&&sA.remote_created_at)||(rowsA[0]&&rowsA[0].comment_updated_at)||'';
      const tsB=(sB&&sB.remote_created_at)||(rowsB[0]&&rowsB[0].comment_updated_at)||'';
      if(tsA!==tsB)return tsB.localeCompare(tsA);
      return Number(sidB)-Number(sidA);
    });
    const infHtml=infGroups.map(([sid,rows])=>{
      const sObj=srcById[Number(sid)]||{};
      const author=sObj.author_login||(rows[0]&&rows[0].requester_login)||'';
      const tsTxt=fmtRelaxTs(sObj.remote_created_at||(rows[0]&&rows[0].comment_updated_at)||'');
      const cUrl=sObj.comment_url||(rows[0]&&rows[0].source_comment_url)||'';
      const prev=sObj.body_preview||'';
      const trigLbl=sObj.trigger_kind?(RELAX_TRIG_KO[sObj.trigger_kind]||sObj.trigger_kind):'';
      const compact=rows.length>=2;
      return `<div class="rlx-src-grp">
        <div class="rlx-src-grp-head">
          <div>💬 <b>@${esc(author)}</b> 답글${tsTxt?' · <span style="color:var(--muted)">'+esc(tsTxt)+'</span>':''}${trigLbl?` <span class="stag" style="${pill('#9fabbe')}">${esc(trigLbl)}</span>`:''} <span class="stag" style="${pill('#60a5fa')}">추정 요청 ${rows.length}건</span></div>
          <div style="display:inline-flex;align-items:center;gap:6px;flex-wrap:wrap">
            ${cUrl?`<a href="${escA(cUrl)}" target="_blank" rel="noopener" style="font-size:11.5px">원본 댓글 ↗</a>`:''}
            <button type="button" class="tfocus-btn" title="이 답글의 대기 요청을 GitHub 응답 없이 대상에서 제외합니다" onclick="ignoreRelaxSource(${Number(sid)})">🚫 이 답글 제외</button>
          </div>
        </div>
        ${prev?`<div class="rlx-src-grp-prev">${esc(prev)}</div>`:''}
        ${rows.map(r=>renderPendingCard(r,compact)).join('')}
        ${renderRelaxBatchBars(rows,reqs,srcs)}
      </div>`;
    }).join('');
    return (subHdrText?`<div class="rlx-subhdr">${esc(subHdrText)}</div>`:'')+infHtml+tokenPending.map(r=>renderPendingCard(r,false)).join('');
  };

  const gateGrpEl=document.getElementById('relaxGateGroup');
  const gCnt=gateGrpEl?Number((gateGrpEl.dataset&&gateGrpEl.dataset.gateCount)||0):0;
  const blkSub=(inGateGroup&&gCnt>0&&blockingPending.length)?`🤝 머지 차단 완화 요청 · ${blockingPending.length}건`:'';
  const blkHtml=renderPendingGroupList(blockingPending,blkSub);
  pendSlot.innerHTML=blkHtml;
  if(nbSlot)nbSlot.innerHTML='';

  const activeRelaxFids=new Set(pending.filter(r=>r.scope==='finding'&&r.finding_id).map(r=>Number(r.finding_id)));
  const repliesByFid={};
  srcs.forEach(x=>{
    if(x.status!=='active'||x.infer_state!=='done'||x.child_count)return;
    const sums=Array.isArray(x.result_summary)?x.result_summary:[];
    sums.forEach(sm=>{
      if(!sm||!sm.finding_id)return;
      if(sm.intent!=='fixed'&&sm.intent!=='question')return;
      const fid=Number(sm.finding_id);
      if(!fid)return;
      const arr=(repliesByFid[fid]=repliesByFid[fid]||[]);
      if(!arr.some(e=>e.src.id===x.id))arr.push({src:x,intent:sm.intent});
    });
  });
  const linkedSrcMap={};
  if(host.querySelectorAll){
    host.querySelectorAll('.finding[data-group="ours"][data-finding-id]').forEach(el=>{
      const fid=Number(el.dataset&&el.dataset.findingId||0);
      const hasRx=fid>0&&activeRelaxFids.has(fid);
      if(el.classList)el.classList.toggle('finding-has-relax',hasRx);
      const lnk=el.querySelector?el.querySelector('.finding-relax-link'):null;
      if(lnk)lnk.hidden=!hasRx;
    });
    host.querySelectorAll('.finding-reply-slot[data-reply-fid]').forEach(slot=>{
      const fid=Number(slot.dataset&&slot.dataset.replyFid||0);
      const list=repliesByFid[fid]||[];
      const cardEl=slot.closest?slot.closest('.finding'):null;
      const fTitle=(cardEl&&cardEl.querySelector&&cardEl.querySelector('.ft'))?String(cardEl.querySelector('.ft').textContent||'').trim():'';
      const dispEl=cardEl&&cardEl.querySelector?cardEl.querySelector('.disp-box'):null;
      const dispBadge=cardEl&&cardEl.querySelector?cardEl.querySelector(`.disp-replied-badge[data-disp-replied="${fid}"]`):null;
      if(!list.length){
        slot.innerHTML='';
        if(dispBadge)dispBadge.hidden=true;
        return;
      }
      if(dispBadge){
        const dispTs=dispEl?Number(dispEl.dataset&&dispEl.dataset.dispTs||0):0;
        const dispKind=dispEl?String(dispEl.dataset&&dispEl.dataset.dispKind||''):'';
        const hasNewer=list.some(({src})=>{
          if(!dispTs||dispKind==='request_evidence')return true;
          const t=src.remote_created_at?Date.parse(src.remote_created_at)/1000:0;
          return !t||t>=dispTs-60;
        });
        dispBadge.hidden=!hasNewer;
      }
      list.forEach(({src,intent})=>{
        const sid=Number(src.id);
        if(sid&&!linkedSrcMap[sid]){
          linkedSrcMap[sid]={fid,title:fTitle,intent,author:src.author_login||'',ts:fmtRelaxTs(src.remote_created_at||''),url:src.comment_url||''};
        }
      });
      slot.innerHTML=list.map(({src,intent})=>{
        const iLbl=intent==='fixed'?'✅ 수정 완료 보고':'❓ 작성자 질문';
        const iCol=intent==='fixed'?'#34d399':'#38bdf8';
        const tsTxt=fmtRelaxTs(src.remote_created_at||'');
        return `<div class="finding-reply-box">
          <div class="finding-reply-head">
            <span>💬 <b>작성자 답변 (@${esc(src.author_login||'')})</b> <span class="stag" style="${pill(iCol)}">${iLbl}</span>${tsTxt?' · <span style="color:var(--muted)">'+esc(tsTxt)+'</span>':''}</span>
            ${src.comment_url?`<a href="${escA(src.comment_url)}" target="_blank" rel="noopener">원본 댓글 ↗</a>`:''}
          </div>
          <div class="tbody">${renderMiniMd(src.body_full||src.body_preview||'')}</div>
        </div>`;
      }).join('');
    });
    if(Object.keys(linkedSrcMap).length>0&&!(host.dataset&&host.dataset.oursAutoExpanded)){
      const oursGrp=host.querySelector('details.grp[data-grp-key="ours"]');
      if(oursGrp)oursGrp.open=true;
      if(host.dataset)host.dataset.oursAutoExpanded='1';
    }
  }

  const statusParts=[
    renderRelaxActiveSources(srcs),
    renderRelaxQueuedList(queuedReqs,srcs),
    renderRelaxClassifyList(classify,srcs),
    renderRelaxNonActionableSources(srcs,linkedSrcMap),
    renderRelaxExcludedSources(srcs),
  ].filter(Boolean).join('');
  if(statusSlot){
    statusSlot.innerHTML=statusParts;
  }else if(statusParts){
    pendSlot.insertAdjacentHTML('beforeend',statusParts);
  }

  const gateGrp=document.getElementById('relaxGateGroup');
  const gateSum=document.getElementById('relaxGateSummary');
  const gateSub=document.getElementById('relaxGateSubhdr');
  if(gateGrp&&gateSum){
    if(gateSub)gateSub.hidden=(gCnt===0);
    const blkTotal=gCnt+blockingPending.length;
    const wasHidden=gateGrp.hidden;
    gateGrp.hidden=(blkTotal===0);
    // S5: Only auto-open when transitioning from hidden->visible; preserve user's collapsed state on polls
    if(blkTotal>0&&wasHidden)gateGrp.open=true;
    if(blkTotal>0){
      const bits=[];
      if(gCnt)bits.push(`답변 ${gCnt}`);
      if(blockingPending.length)bits.push(`차단 완화 ${blockingPending.length}`);
      gateSum.textContent=`👀 머지 차단 확인 · ${blkTotal}건${bits.length?` (${bits.join(' · ')})`:''}`;
    }else{
      gateSum.textContent=`👀 답변 확인 필요 · ${gCnt}건`;
    }
  }

  const histGrp=document.getElementById('relaxHistGroup');
  const histExtra=document.getElementById('relaxHistExtraBadge');
  if(histSlot){
    if(history.length){
      const hRows=history.slice(0,8).map(r=>{
        const wdLbl=r.invalid_reason==='operator_ignored'?'운영자 제외':(r.invalid_reason==='before_latest_review'?'이전 라운드 제외':'작성자 철회');
        const stKo={accepted:'수락됨',declined:'거절됨',invalid:'형식 오류('+(r.invalid_reason||'')+')',withdrawn:wdLbl,superseded:'대체됨'}[r.status]||r.status;
        const stCol={accepted:'#2dd4bf',declined:'#fb7185',invalid:'#9fabbe',withdrawn:'#9fabbe'}[r.status]||'#9fabbe';
        const pubBtn=(r.status==='accepted'||r.status==='declined')&&(r.reply_status==='dryrun'||r.reply_status==='post_unknown')
          ?(r.reply_status==='post_unknown'
            ?`<button type="button" class="tfocus-btn" onclick="relaxReconcileReply(${r.id})">게시 상태 확인</button>`
            :`<button type="button" class="tfocus-btn" onclick="relaxPublishReply(${r.id})">💬 응답 댓글 게시</button>`)
          :(r.reply_comment_url?`<a href="${escA(r.reply_comment_url)}" target="_blank" rel="noopener" style="font-size:11.5px">응답 댓글 ↗</a>`:'');
        const editWarn=r.edited_after_decision?' <span class="stag" style="'+pill('#fbbf24')+'">결정 후 수정됨</span>':'';
        return `<div style="padding:6px 0;border-bottom:1px solid var(--line);font-size:12px;display:flex;align-items:center;justify-content:space-between;gap:8px;flex-wrap:wrap">
          <div>${r.origin==='inferred'?`<span class="stag" style="${pill('#60a5fa')}">🔍 추정</span> `:''}<span class="stag" style="${pill(stCol)}">${esc(stKo)}</span> <b>${esc(r.applied_label||r.action_label)}</b> · @${esc(r.requester_login)}${r.decision_reason?' — '+esc(r.decision_reason.slice(0,120)):''}${editWarn}</div>
          <div>${pubBtn}</div>
        </div>`;
      }).join('');
      const hasUnpublishedReply=history.some(r=>(r.status==='accepted'||r.status==='declined')&&(r.reply_status==='dryrun'||r.reply_status==='post_unknown'));
      if(histGrp){
        histGrp.hidden=false;
        if(hasUnpublishedReply)histGrp.open=true;
        if(histExtra)histExtra.innerHTML=`${histGrp.dataset&&histGrp.dataset.hasClosure==='1'?'<span class="tf-div">·</span>':''}<span class="mtrack-it">💬 완화 결정 <b>${history.length}</b></span>`;
        histSlot.innerHTML=`<div style="margin-top:4px;padding-top:6px;border-top:1px dashed var(--line)"><div style="font-size:11.5px;font-weight:700;color:var(--muted);margin-bottom:4px">완화 요청 결정 이력 (${history.length}건)</div>${hRows}${renderRelaxSourceReplies(srcs)}</div>`;
      }else{
        const histOpen=(!pending.length&&history.some(r=>r.status==='accepted'||r.status==='declined'))?' open':'';
        histSlot.innerHTML=`<details class="tmore"${histOpen} style="margin-top:8px"><summary>완화 처리 이력 (${history.length}건)</summary><div style="margin-top:6px">${hRows}${renderRelaxSourceReplies(srcs)}</div></details>`;
      }
    }else{
      histSlot.innerHTML='';
      if(histExtra)histExtra.innerHTML='';
      if(histGrp&&histGrp.dataset&&histGrp.dataset.hasClosure!=='1')histGrp.hidden=true;
    }
  }

  const emptyHint=document.getElementById('relaxEmptyHint');
  if(emptyHint){
    emptyHint.hidden=Boolean(s.mode||pending.length||history.length||classify.length||queuedReqs.length||srcs.length);
  }
  Object.entries(savedNotes).forEach(([id,val])=>{
    const el=document.getElementById(id);
    if(el&&val)el.value=val;
  });
  Object.entries(savedCands).forEach(([id,val])=>{
    const el=document.getElementById(id);
    if(el&&val&&Array.from(el.options).some(o=>o.value===val))el.value=val;
  });
}
function renderRelaxBatchBars(pending,reqs,srcs){
  const groups={};
  const prLeft={};
  pending.filter(r=>r.origin==='inferred'&&r.scope==='finding'&&r.source_id).forEach(r=>{(groups[r.source_id]=groups[r.source_id]||[]).push(r);});
  // S06: 대기열(queued)의 PR 전체 요청도 남은 형제로 센다
  (reqs||pending).filter(r=>r.origin==='inferred'&&r.scope==='pr'&&r.source_id&&(r.status==='pending_manual'||r.status==='queued')).forEach(r=>{prLeft[r.source_id]=(prLeft[r.source_id]||0)+1;});
  return Object.entries(groups).filter(([,rows])=>rows.length>=2).map(([sid,rows])=>{
    const sObj=(srcs||[]).find(x=>Number(x.id)===Number(sid));
    const sTs=sObj?fmtRelaxTs(sObj.remote_created_at):'';
    const who=sObj&&sObj.author_login?` (@${esc(sObj.author_login)}${sTs?' · '+esc(sTs):''})`:'';
    return `<div class="msec-box" style="margin-bottom:8px;border-left:3px solid #60a5fa">
      <div style="font-size:12px;font-weight:700">⚡ 이 답글의 추정 요청 ${rows.length}건 일괄 결정${who}</div>
      <div style="font-size:11.5px;color:var(--muted);margin-top:3px">항목별 입력(사유·후속 참조·기한)을 그대로 쓰고, 비어 있는 사유는 아래 공통 사유로 채웁니다. 한 번에 기록하고 카드 전이는 1회만 수행합니다.</div>
      ${prLeft[sid]?`<div style="font-size:11.5px;color:#fbbf24;margin-top:3px">⚠ 이 답글에는 PR 전체 요청 ${prLeft[sid]}건이 따로 남아 있습니다. 일괄 결정은 지적 항목만 처리하며, PR 전체 요청은 아래 개별 카드에서 결정해야 묶음 응답이 게시됩니다.</div>`:''}
      <div class="rlx-controls">
        <input type="text" class="rlx-note-input" id="rlxBatchNote_${sid}" placeholder="공통 처리 사유 (거절 시 필수)">
        <div class="rlx-bar"><div class="rlx-bar-left"><button type="button" class="rlx-btn rlx-btn-review" title="이 답글의 모든 완화 요청에 대해 AI 타당성 검토를 시작합니다 (읽기 전용)" onclick="startRelaxReviewBatch(${Number(sid)})">🔍 일괄 타당성 검토</button></div><div class="rlx-bar-right">
          <button type="button" class="rlx-btn rlx-btn-decline" onclick="relaxBatchDecide(${Number(sid)},'decline')">일괄 거절</button>
          <button type="button" class="rlx-btn rlx-btn-accept" onclick="relaxBatchDecide(${Number(sid)},'accept')">일괄 수락</button>
        </div></div>
      </div>
    </div>`;
  }).join('');
}
function relaxSiblingCounts(reqs,sourceId){
  // S06: 같은 원문의 묶음 회신을 막는 형제 — pending + queued, scope 별
  const rows=(reqs||[]).filter(x=>x.origin==='inferred'&&x.source_id===sourceId&&(x.status==='pending_manual'||x.status==='queued'));
  return {total:rows.length,pending:rows.filter(x=>x.status==='pending_manual').length,queued:rows.filter(x=>x.status==='queued').length,
    finding:rows.filter(x=>x.scope==='finding').length,pr:rows.filter(x=>x.scope==='pr').length};
}
function relaxSiblingDesc(ps){
  if(!ps||!Number(ps.total))return '';
  const bits=[];
  if(Number(ps.finding))bits.push(`지적 ${Number(ps.finding)}건`);
  if(Number(ps.pr))bits.push(`PR 전체 ${Number(ps.pr)}건`);
  if(Number(ps.queued))bits.push(`대기열 ${Number(ps.queued)}건 포함`);
  return `${Number(ps.total)}건`+(bits.length?` (${bits.join(' · ')})`:'');
}
function relaxSiblingToast(j){
  const ps=j&&j.pending_siblings;
  return (j&&j.reply_status==='pending_siblings'&&ps&&Number(ps.total))?` — 같은 답글의 남은 요청 ${relaxSiblingDesc(ps)}이 결정되면 1개 댓글로 묶어 게시됩니다`:'';
}
const RELAX_SRC_REASON_KO={
  mention_without_unique_post:'열린 리뷰 댓글이 여러 개여서 대상 미특정',
  mention_without_unique_target:'본문에서 대상 지적을 특정하지 못함',
  no_eligible_targets:'현재 열린 내 지적이 없음',
  recipient_conflict:'다른 사용자와 함께 멘션되어 보류',
  before_deploy_cutoff:'배포 이전 댓글 (답글 다시 해석으로 수동 실행 가능)',
  no_engine:'사용 가능한 경량 엔진 없음 (재시도 대기)',
  launch_failed:'해석 워커 실행 실패 (재시도 대기)',
  contract_invalid:'AI 분류 응답 형식 오류',
  timeout:'해석 시간 초과',
  orphaned:'해석 워커 중단됨',
  before_latest_review:'최신 리뷰 이전 라운드 댓글',
  operator_ignored:'운영자가 대상에서 제외',
  foreign_rule_target:'타 리뷰어 지적(외부 rule slug) 대상 댓글',
  no_request:'완화 요청 없음',
  ok:'분류 완료',
};
const RELAX_TRIG_KO={mention:'@멘션',link:'댓글 링크','mention+link':'@멘션·링크',reply_signal:'완화 신호 감지',manual_reply:'수동 해석'};
function relaxSrcReasonText(x){
  const code=x.infer_reason||x.status_reason||'';
  return RELAX_SRC_REASON_KO[code]||code;
}
function renderRelaxActiveSources(srcs){
  const items=(srcs||[]).filter(x=>{
    if(x.status==='deleted'||x.status==='excluded'||x.status==='token_owned'||x.status==='unauthorized'||x.status==='ignored'||x.status==='stale_round')return false;
    if(x.infer_state==='queued'||x.infer_state==='running')return true;
    if(x.status==='held'||x.status==='before_cutoff')return true;
    if(x.needs_classification||x.infer_state==='failed'||x.infer_state==='unknown')return true;
    if(x.infer_state==='done'&&!x.child_count&&x.infer_reason&&!['ok','no_request','no_eligible_targets'].includes(x.infer_reason))return true;
    return false;
  });
  if(!items.length)return '';
  return items.map(x=>{
    const isBusy=(x.infer_state==='queued'||x.infer_state==='running');
    const stLbl=x.infer_state==='running'?'해석 중':(x.infer_state==='queued'?'해석 대기':(x.status==='held'?'보류':(x.status==='before_cutoff'?'배포 이전':'해석 보류/실패')));
    const stCol=isBusy?'#60a5fa':((x.infer_state==='failed'||x.needs_classification)?'#fb7185':'#fbbf24');
    const trigLbl=RELAX_TRIG_KO[x.trigger_kind]||x.trigger_kind||'답글';
    const rsn=relaxSrcReasonText(x);
    const engMeta=x.infer_state==='running'?[x.model||x.engine,x.effort].filter(Boolean).join(' · '):'';
    return `<div class="msec-box" style="margin-bottom:8px;border-left:3px solid ${stCol}">
      <div style="display:flex;align-items:center;justify-content:space-between;gap:8px;flex-wrap:wrap;font-size:12px">
        <div>${isBusy?'<span class="spin" style="margin-right:4px"></span>':''}<span class="stag" style="${pill(stCol)}">${esc(stLbl)}</span> <span class="stag" style="${pill('#9fabbe')}">${esc(trigLbl)}</span> <b>@${esc(x.author_login||'')}</b>${engMeta?' · <span style="color:var(--muted)">'+esc(engMeta)+'</span>':''}${rsn?' · <span style="color:var(--muted)">'+esc(rsn)+'</span>':''}</div>
        <div style="display:inline-flex;align-items:center;gap:6px;flex-wrap:wrap">
          ${x.comment_url?`<a href="${escA(x.comment_url)}" target="_blank" rel="noopener" style="font-size:11.5px">원본 댓글 ↗</a>`:''}
          ${!isBusy?`<button type="button" class="tfocus-btn" title="이 답글을 대상에서 제외합니다" onclick="ignoreRelaxSource(${Number(x.id)})">🚫 이 답글 제외</button>`:''}
        </div>
      </div>
      ${x.body_preview?`<blockquote style="margin:6px 0 0;padding:4px 10px;border-left:3px solid var(--line);font-size:12px;white-space:pre-wrap;color:var(--muted)">${esc(x.body_preview)}</blockquote>`:''}
    </div>`;
  }).join('');
}
function renderRelaxNonActionableSources(srcs,linkedMap){
  const items=(srcs||[]).filter(x=>x.status==='active'&&x.infer_state==='done'&&!x.child_count&&['ok','no_request','no_eligible_targets'].includes(x.infer_reason));
  if(!items.length)return '';
  const intentKo={fixed:'수정 완료 보고',question:'질문',none:'완화 요청 아님'};
  const isReply=x=>Array.isArray(x.result_summary)&&x.result_summary.some(s=>s.intent==='fixed'||s.intent==='question');
  const replyItems=items.filter(isReply);
  const otherItems=items.filter(x=>!isReply(x));
  const lmap=(linkedMap&&typeof linkedMap==='object')?linkedMap:{};
  const linkedReplies=replyItems.filter(x=>Boolean(lmap[Number(x.id)]));
  const unlinkedReplies=replyItems.filter(x=>!lmap[Number(x.id)]);
  const fmtRows=(list,rich)=>list.map(x=>{
    const sum=Array.isArray(x.result_summary)&&x.result_summary.length
      ?x.result_summary.map(s=>`${s.ref}:${intentKo[s.intent]||s.intent}`).join(', '):relaxSrcReasonText(x)||'완화 요청 없음';
    const tsTxt=fmtRelaxTs(x.remote_created_at||'');
    const bodyHtml=rich&&(x.body_full||x.body_preview)
      ?`<div class="tbody" style="margin-top:5px;padding:6px 9px;border-left:3px solid #38bdf8;background:var(--panel);border-radius:0 6px 6px 0">${renderMiniMd(x.body_full||x.body_preview)}</div>`
      :(x.body_preview?`<blockquote style="margin:4px 0 0;padding:2px 8px;border-left:3px solid var(--line);white-space:pre-wrap;color:var(--muted)">${esc(x.body_preview)}</blockquote>`:'');
    return `<div style="padding:6px 0;border-bottom:1px solid var(--line);font-size:12px">
      <div><b>@${esc(x.author_login||'')}</b> <span class="stag" style="${pill(rich?'#38bdf8':'#9fabbe')}">${esc(RELAX_TRIG_KO[x.trigger_kind]||x.trigger_kind||'답글')}</span> · <span style="color:var(--muted)">${esc(sum)}${tsTxt?' · '+esc(tsTxt):''}</span>${x.comment_url?` · <a href="${escA(x.comment_url)}" target="_blank" rel="noopener">원본 댓글 ↗</a>`:''}</div>
      ${bodyHtml}
    </div>`;
  }).join('');
  let out='';
  if(linkedReplies.length){
    out+=linkedReplies.map(x=>{
      const t=lmap[Number(x.id)];
      const iLbl=t.intent==='fixed'?'수정 완료 보고':'작성자 질문';
      const iCol=t.intent==='fixed'?'#34d399':'#38bdf8';
      const titleCut=t.title?(t.title.length>56?t.title.slice(0,56)+'…':t.title):`지적 #${t.fid}`;
      return `<div class="rlx-jump-bar">
        <div>💬 <b>@${esc(t.author||x.author_login||'')}</b> <span class="stag" style="${pill(iCol)}">${iLbl}</span> · <span>${esc(titleCut)}</span>${t.ts?' · <span style="color:var(--muted)">'+esc(t.ts)+'</span>':''}</div>
        <div style="display:inline-flex;align-items:center;gap:8px;flex-wrap:wrap">
          ${t.url?`<a href="${escA(t.url)}" target="_blank" rel="noopener" style="font-size:11.5px">원본 댓글 ↗</a>`:''}
          <button type="button" class="tfocus-btn" onclick="jumpToFindingCard(${Number(t.fid)})">해당 지적으로 이동 ↘</button>
        </div>
      </div>`;
    }).join('');
  }
  if(unlinkedReplies.length){
    out+=`<details class="tmore" open style="margin-top:8px"><summary>💬 감지된 작성자 답변 · 수정 보고/질문 (${unlinkedReplies.length}건)</summary><div style="margin-top:6px">${fmtRows(unlinkedReplies,true)}</div></details>`;
  }
  if(otherItems.length){
    out+=`<details class="tmore" style="margin-top:8px"><summary>감지된 작성자 답글 · 요청 아님 (${otherItems.length}건)</summary><div style="margin-top:6px">${fmtRows(otherItems,false)}</div></details>`;
  }
  return out;
}
function renderRelaxQueuedList(queuedReqs,srcs){
  if(!queuedReqs||!queuedReqs.length)return '';
  const srcById={};
  (srcs||[]).forEach(x=>{srcById[Number(x.id)]=x;});
  const rows=queuedReqs.map(r=>{
    const sObj=r.source_id?srcById[Number(r.source_id)]:null;
    const tsTxt=fmtRelaxTs((sObj&&sObj.remote_created_at)||r.comment_updated_at||'');
    const cUrl=(sObj&&sObj.comment_url)||r.source_comment_url||'';
    return `<div style="padding:6px 0;border-bottom:1px solid var(--line);font-size:12px">
      <div style="display:flex;align-items:center;justify-content:space-between;gap:8px;flex-wrap:wrap">
        <div><span class="stag" style="${pill('#9fabbe')}">⏳ 대기열</span> <b>${esc(r.intent_label||r.action_label)}</b> · @${esc(r.requester_login||'')}${tsTxt?' ('+esc(tsTxt)+')':''}${r.confidence!=null?' · 요청 의도 분류 '+esc(Number(r.confidence).toFixed(2)):''}${r.finding_title?' · '+esc(r.finding_title):''}${cUrl?` · <a href="${escA(cUrl)}" target="_blank" rel="noopener">원본 댓글 ↗</a>`:''}</div>
        ${r.source_id?`<button type="button" class="tfocus-btn" title="이 답글의 요청을 대상에서 제외합니다" onclick="ignoreRelaxSource(${Number(r.source_id)})">🚫 이 답글 제외</button>`:''}
      </div>
      ${r.quote?`<blockquote style="margin:4px 0 0;padding:2px 8px;border-left:3px solid var(--line);white-space:pre-wrap">${esc(r.quote)}</blockquote>`:''}
    </div>`;
  }).join('');
  return `<details class="tmore" open style="margin-top:8px"><summary>⏳ 상한 초과 대기열 (${queuedReqs.length}건)</summary><div style="margin-top:6px;font-size:11.5px;color:var(--muted)">PR당 동시 대기 상한(5건)을 넘어 순서대로 대기 중인 요청입니다. 위 요청을 처리하거나 불필요한 답글을 제외하면 자동으로 올라옵니다.</div><div style="margin-top:4px">${rows}</div></details>`;
}
function renderRelaxClassifyList(classify,srcs){
  if(!classify.length)return '';
  const stKo={low_confidence:'분류 신뢰 낮음',needs_classification:'출력 계약 위반'};
  const rows=classify.map(r=>`<div style="padding:6px 0;border-bottom:1px solid var(--line);font-size:12px">
      <div style="display:flex;align-items:center;justify-content:space-between;gap:8px;flex-wrap:wrap">
        <div><span class="stag" style="${pill('#60a5fa')}">🔍 추정</span> <span class="stag" style="${pill('#9fabbe')}">${esc(stKo[r.status]||r.status)}</span>
        <b>${esc(r.intent_label||r.action_label)}</b>${r.confidence!=null?' · 요청 의도 분류 '+esc(Number(r.confidence).toFixed(2)):''}${r.finding_title?' · '+esc(r.finding_title):''}${r.invalid_reason?' · '+esc(r.invalid_reason):''}${r.source_comment_url?` · <a href="${escA(r.source_comment_url)}" target="_blank" rel="noopener">원본 댓글 ↗</a>`:''}</div>
        <div style="display:inline-flex;align-items:center;gap:6px;flex-wrap:wrap">
          ${r.status==='low_confidence'?`<button type="button" class="tfocus-btn" onclick="promoteAndReviewRelax(${r.id})">⬆️ 요청으로 올려 검토</button>`:''}
          ${r.source_id?`<button type="button" class="tfocus-btn" title="이 답글의 요청을 대상에서 제외합니다" onclick="ignoreRelaxSource(${Number(r.source_id)})">🚫 이 답글 제외</button>`:''}
        </div>
      </div>
      ${r.quote?`<blockquote style="margin:4px 0 0;padding:2px 8px;border-left:3px solid var(--line);white-space:pre-wrap">${esc(r.quote)}</blockquote>`:''}
    </div>`).join('');
  return `<details class="tmore" open style="margin-top:8px"><summary>분류 확인 필요 (${classify.length}건)</summary><div style="margin-top:6px;font-size:11.5px;color:var(--muted)">자동 실행되지 않는 목록입니다. 신뢰도가 낮은 항목은 '요청으로 올려 검토'로 타당성 검토를 진행할 수 있습니다.</div><div style="margin-top:4px">${rows}</div></details>`;
}
function renderRelaxExcludedSources(srcs){
  const items=(srcs||[]).filter(x=>x.status==='ignored'||x.status==='stale_round'||(x.status==='excluded'&&x.status_reason==='foreign_rule_target'));
  if(!items.length)return '';
  const rows=items.map(x=>{
    const isIgn=x.status==='ignored';
    const isForeign=x.status==='excluded'&&x.status_reason==='foreign_rule_target';
    const stLbl=isIgn?'운영자 제외':(isForeign?'타 리뷰어 대상':'이전 라운드');
    const stCol=isIgn?'#9fabbe':'#6b7688';
    const tsTxt=fmtRelaxTs(x.remote_created_at||'');
    const rsn=relaxSrcReasonText(x);
    return `<div style="padding:6px 0;border-bottom:1px solid var(--line);font-size:12px">
      <div style="display:flex;align-items:center;justify-content:space-between;gap:8px;flex-wrap:wrap">
        <div><span class="stag" style="${pill(stCol)}">${esc(stLbl)}</span> <b>@${esc(x.author_login||'')}</b>${tsTxt?' · <span style="color:var(--muted)">'+esc(tsTxt)+'</span>':''}${rsn?' · <span style="color:var(--muted)">'+esc(rsn)+'</span>':''}${x.comment_url?` · <a href="${escA(x.comment_url)}" target="_blank" rel="noopener">원본 댓글 ↗</a>`:''}</div>
        ${isIgn?`<button type="button" class="tfocus-btn" onclick="restoreRelaxSource(${Number(x.id)})">↩️ 제외 해제</button>`:''}
      </div>
      ${x.body_preview?`<blockquote style="margin:4px 0 0;padding:2px 8px;border-left:3px solid var(--line);white-space:pre-wrap;color:var(--muted)">${esc(x.body_preview)}</blockquote>`:''}
    </div>`;
  }).join('');
  return `<details class="tmore" style="margin-top:8px"><summary>제외 · 이전 라운드 답글 (${items.length}건)</summary><div style="margin-top:6px">${rows}</div></details>`;
}
function renderRelaxSourceReplies(srcs){
  return srcs.filter(x=>['ready','dryrun','post_unknown','posting','posted','skipped'].includes(x.reply_status)).map(x=>{
    const btn=(x.reply_status==='post_unknown'||x.reply_status==='posting')
      ?`<button type="button" class="tfocus-btn" onclick="relaxSourceReply(${x.id},'reconcile')">게시 상태 확인</button>`
      :x.reply_status==='skipped'?`<span style="font-size:11.5px;color:var(--muted)">응답 생략 · ${esc(x.reply_reason||'')}</span>`
      :(x.reply_status==='posted'
        ?(x.reply_comment_url?`<a href="${escA(x.reply_comment_url)}" target="_blank" rel="noopener" style="font-size:11.5px">묶음 응답 댓글 ↗</a>`:'')
        :`<button type="button" class="tfocus-btn" onclick="relaxSourceReply(${x.id},'publish')">💬 묶음 응답 댓글 게시</button>`);
    const rawBody=String(x.reply_body||'').replace(/\n?<!--\s*hermes:relax-post=[^>]+-->\s*$/,'').trim();
    const previewHtml=rawBody
      ?(x.reply_status==='posted'
        ?`<details class="tmore" style="margin-top:6px;width:100%"><summary style="font-size:11.5px;color:var(--muted)">게시된 묶음 응답 본문 보기</summary><pre style="margin:4px 0 0;padding:8px 10px;background:var(--bg2);border:1px solid var(--line);border-radius:6px;white-space:pre-wrap;word-break:break-word;font-size:11.5px;font-family:inherit;line-height:1.45">${esc(rawBody)}</pre></details>`
        :`<div style="margin-top:6px;width:100%"><div style="font-size:11px;color:var(--muted);margin-bottom:3px">게시될 묶음 응답 초안:</div><pre style="margin:0;padding:8px 10px;background:var(--bg2);border:1px solid var(--line);border-radius:6px;white-space:pre-wrap;word-break:break-word;font-size:11.5px;font-family:inherit;line-height:1.45">${esc(rawBody)}</pre></div>`)
      :'';
    return `<div style="padding:6px 0;border-bottom:1px solid var(--line);font-size:12px">
      <div style="display:flex;align-items:center;justify-content:space-between;gap:8px;flex-wrap:wrap">
        <div><span class="stag" style="${pill('#60a5fa')}">🔍 추정</span> @${esc(x.author_login||'')} 답글 묶음 응답 · ${esc(x.reply_status)}</div><div>${btn}</div>
      </div>
      ${previewHtml}
    </div>`;
  }).join('');
}
async function relaxBatchDecide(sourceId,decision){
  const data=window._OPEN_RELAX_DATA||{};
  const rows=(Array.isArray(data.requests)?data.requests:[]).filter(r=>r.status==='pending_manual'&&r.origin==='inferred'&&r.scope==='finding'&&r.source_id===sourceId);
  if(!rows.length){showToast('일괄 결정할 항목이 없습니다',false);return;}
  const bEl=document.getElementById('rlxBatchNote_'+sourceId);
  const common=bEl?bEl.value.trim():'';
  const val=id=>{const el=document.getElementById(id);return el?el.value.trim():'';};
  const decisions=rows.map(r=>({request_id:r.id,decision,applied_action:decision==='accept'?r.requested_action:null,
    note:val('rlxNote_'+r.id)||common,follow_up_ref:val('rlxFu_'+r.id),follow_up_due:val('rlxDue_'+r.id)}));
  if(decision==='decline'&&decisions.some(d=>!d.note)){showToast('거절 시 공개 응답에 포함할 사유를 입력해야 합니다',false);if(bEl)bEl.focus();return;}
  if(!confirm(`이 답글의 추정 요청 ${rows.length}건을 일괄 ${decision==='accept'?'수락':'거절'}할까요?`))return;
  try{
    const r=await fetch('/api/relax/batch-decision',{method:'POST',headers:{'Content-Type':'application/json','X-Lookout-Action':'1'},
      body:JSON.stringify({source_id:sourceId,decisions})});
    const j=await r.json();
    if(!j.ok){showToast(j.reason==='follow_up_or_memo_required'?'후속 참조나 메모가 없는 추후 반영 항목이 있습니다'
      :(j.reason==='follow_up_due_required'?'추후 반영 항목의 기한을 입력해야 합니다':'일괄 처리 실패: '+esc(j.reason||'unknown')),false);return;}
    showToast(`추정 요청 ${rows.length}건을 일괄 ${decision==='accept'?'수락':'거절'}했습니다`+relaxSiblingToast(j),false);
    await load();
    if(window._OPEN_RELAX_CARD)await loadRelaxPanel(window._OPEN_RELAX_CARD,false);
  }catch(e){showToast('일괄 처리 중 오류가 발생했습니다',false);}
}
async function relaxReinterpret(){
  const card=window._OPEN_RELAX_CARD;
  if(!card)return;
  if(!confirm('이 PR의 작성자 답글을 다시 해석할까요? (배포 이전 댓글 포함 · AI 분류 호출이 발생할 수 있습니다)'))return;
  const btn=document.getElementById('relaxReinterpretBtn');
  if(btn){btn.disabled=true;btn.textContent='해석 요청 중…';}
  try{
    const r=await fetch('/api/relax/reinterpret',{method:'POST',headers:{'Content-Type':'application/json','X-Lookout-Action':'1'},
      body:JSON.stringify({repo:card.repo,pr:card.pr})});
    const j=await r.json();
    if(!j.ok){showToast('다시 해석 실패: '+esc(j.reason||'unknown'),false);return;}
    const n=(j.queued_ids||[]).length;
    showToast(n?`답글 ${n}건을 해석 대기열에 올렸습니다`:'해석할 새 답글이 없습니다',false);
    await loadRelaxPanel(card,false);
  }catch(e){showToast('다시 해석 요청 중 오류가 발생했습니다',false);}
  finally{if(btn){btn.disabled=false;btn.textContent='🔍 답글 다시 해석';}}
}
async function ignoreRelaxSource(sourceId){
  if(!confirm('이 답글을 완화 요청 대상에서 제외할까요? (GitHub 댓글은 게시하지 않으며, 대기 중인 추정 요청만 로컬에서 정리됩니다)'))return;
  try{
    const r=await fetch('/api/relax/source-ignore',{method:'POST',headers:{'Content-Type':'application/json','X-Lookout-Action':'1'},
      body:JSON.stringify({source_id:sourceId})});
    const j=await r.json();
    if(!j.ok){showToast('답글 제외 실패: '+esc(j.reason||'unknown'),false);return;}
    const wN=(j.withdrawn||[]).length;
    showToast(wN?`답글을 제외하고 대기 요청 ${wN}건을 정리했습니다`:'답글을 대상에서 제외했습니다',false);
    await load();
    if(window._OPEN_RELAX_CARD)await loadRelaxPanel(window._OPEN_RELAX_CARD,false);
  }catch(e){showToast('답글 제외 중 오류가 발생했습니다',false);}
}
async function restoreRelaxSource(sourceId){
  try{
    const r=await fetch('/api/relax/source-restore',{method:'POST',headers:{'Content-Type':'application/json','X-Lookout-Action':'1'},
      body:JSON.stringify({source_id:sourceId})});
    const j=await r.json();
    if(!j.ok){showToast('제외 해제 실패: '+esc(j.reason||'unknown'),false);return;}
    showToast('답글 제외를 해제하고 다시 해석 대기열에 올렸습니다',false);
    await load();
    if(window._OPEN_RELAX_CARD)await loadRelaxPanel(window._OPEN_RELAX_CARD,false);
  }catch(e){showToast('제외 해제 중 오류가 발생했습니다',false);}
}
async function relaxSourceReply(sourceId,mode){
  if(mode==='publish'&&!confirm('저장된 묶음 응답 댓글을 GitHub PR에 실제로 게시할까요?'))return;
  const r=await fetch(mode==='publish'?'/api/relax/source-reply-publish':'/api/relax/source-reply-reconcile',{method:'POST',headers:{'Content-Type':'application/json','X-Lookout-Action':'1'},
    body:JSON.stringify({source_id:sourceId,force_publish_dryrun:mode==='publish'})});
  const j=await r.json();
  showToast(j.ok?('응답 상태: '+esc(j.reply_status||'')):('처리 보류/실패: '+esc(j.reason||'')),false);
  await load();
  if(window._OPEN_RELAX_CARD)await loadRelaxPanel(window._OPEN_RELAX_CARD,false);
}
const RELAX_REVIEW_ERR_KO={
  request_not_pending:'이미 처리되었거나 대기 상태가 아닌 요청입니다 (목록을 새로고침합니다)',
  request_not_found:'대상 완화 요청을 찾을 수 없습니다',
  pr_not_open:'열린 PR이 아니어서 검토할 수 없습니다',
  remote_unavailable:'GitHub PR 정보를 불러오지 못했습니다',
  head_unavailable:'PR 최신 커밋 정보를 확인할 수 없습니다',
  model_unavailable:'사용 가능한 검토 모델이 없습니다',
  review_active:'이미 타당성 검토가 진행 중입니다',
  review_limit:'동시 타당성 검토 한도에 도달했습니다 (잠시 후 다시 시도하세요)',
  launch_failed:'검토 워커 실행에 실패했습니다',
};
async function startRelaxReview(reqId){
  try{
    const r=await fetch('/api/relax/review-start',{method:'POST',headers:{'Content-Type':'application/json','X-Lookout-Action':'1'},
      body:JSON.stringify({request_id:reqId})});
    const j=await r.json();
    if(!j.ok){
      const code=String(j.error||j.reason||'unknown');
      const ko=RELAX_REVIEW_ERR_KO[code];
      showToast('검토 시작 실패: '+(ko?`${ko} (${esc(code)})`:esc(code)),false);
      if(code==='request_not_pending'&&window._OPEN_RELAX_CARD)await loadRelaxPanel(window._OPEN_RELAX_CARD,false);
      return;
    }
    window._RELAX_HAD_RUNNING=true;
    window._RELAX_POLL_ERRS=0;
    showToast('작성자 완화 요청의 타당성 검토를 시작했습니다 (읽기 전용)',false);
    if(window._OPEN_RELAX_CARD)await loadRelaxPanel(window._OPEN_RELAX_CARD,false);
  }catch(e){showToast('검토 요청 중 오류가 발생했습니다',false);}
}
async function startRelaxReviewBatch(sourceId){
  const data=window._OPEN_RELAX_DATA||{};
  const rows=(Array.isArray(data.requests)?data.requests:[]).filter(
    r=>r.status==='pending_manual'&&r.origin==='inferred'&&r.scope==='finding'&&r.source_id===sourceId&&!(r.latest_review&&r.latest_review.status==='running')
  );
  if(!rows.length){showToast('검토를 시작할 대기 항목이 없습니다',false);return;}
  let started=0,busy=0,failed=0;
  for(const row of rows){
    try{
      const r=await fetch('/api/relax/review-start',{method:'POST',headers:{'Content-Type':'application/json','X-Lookout-Action':'1'},
        body:JSON.stringify({request_id:row.id})});
      const j=await r.json();
      if(j.ok)started++;
      else if(j.error==='concurrency_limit')busy++;
      else failed++;
    }catch(e){failed++;}
  }
  if(started){window._RELAX_HAD_RUNNING=true;window._RELAX_POLL_ERRS=0;}
  const parts=[];
  if(started)parts.push(`${started}건 타당성 검토 시작`);
  if(busy)parts.push(`${busy}건은 동시 실행 한도로 대기(완료 후 다시 클릭)`);
  if(failed)parts.push(`${failed}건 시작 실패`);
  showToast(parts.join(' · ')||'검토 시작 실패',false);
  if(window._OPEN_RELAX_CARD)await loadRelaxPanel(window._OPEN_RELAX_CARD,false);
}
async function promoteAndReviewRelax(reqId){
  try{
    const pr=await fetch('/api/relax/promote',{method:'POST',headers:{'Content-Type':'application/json','X-Lookout-Action':'1'},
      body:JSON.stringify({request_id:reqId})});
    const pj=await pr.json();
    if(!pj.ok){showToast('승격 실패: '+esc(pj.reason||'unknown'),false);return;}
    await startRelaxReview(reqId);
  }catch(e){showToast('요청 승격 중 오류가 발생했습니다',false);}
}
async function cancelRelaxReview(reviewId){
  try{
    const r=await fetch('/api/relax/review-cancel',{method:'POST',headers:{'Content-Type':'application/json','X-Lookout-Action':'1'},
      body:JSON.stringify({review_id:reviewId})});
    const j=await r.json();
    if(!j.ok){showToast('중단 실패: '+esc(j.error||j.reason||'unknown'),false);return;}
    if(window._OPEN_RELAX_CARD)await loadRelaxPanel(window._OPEN_RELAX_CARD,false);
  }catch(e){showToast('중단 요청 중 오류가 발생했습니다',false);}
}
const FINDING_REVIEW_ERR_KO={
  finding_not_found:'대상 지적을 찾을 수 없습니다',
  finding_not_open:'이미 처리되었거나 열린 상태가 아닌 지적입니다',
  finding_not_blocking:'차단 항목이 아니어서 재검토 대상이 아닙니다',
  pr_not_open:'열린 PR이 아니어서 검토할 수 없습니다',
  remote_unavailable:'GitHub PR 정보를 불러오지 못했습니다',
  head_unavailable:'PR 최신 커밋 정보를 확인할 수 없습니다',
  model_unavailable:'사용 가능한 검토 모델이 없습니다',
  review_active:'이미 차단 여부 재검토가 진행 중입니다',
  review_limit:'동시 차단 재검토 한도에 도달했습니다 (잠시 후 다시 시도하세요)',
  launch_failed:'검토 워커 실행에 실패했습니다',
};
function renderFindingReviewHtml(fid,rv,isForeign,isGate){
  if(!rv)return '';
  if(rv.status==='running'){
    const p=rv.progress||{label:'작성자 맥락·코드 흐름 검증 중',pct:20,elapsed_sec:0};
    const pct=Math.max(8,Math.min(95,Number(p.pct||20)));
    const sec=Number(p.elapsed_sec||0);
    const mins=Math.floor(sec/60),secs=String(sec%60).padStart(2,'0');
    const meta=[rv.model||rv.engine,rv.effort].filter(Boolean).join(' · ');
    return `<div class="rlx-ai-box v-needs" style="margin-top:8px">
      <div class="rlx-ai-head">
        <span><span class="spin"></span><b>${esc(p.label||'작성자 맥락·코드 흐름 검증 중')}</b></span>
        <span style="display:inline-flex;align-items:center;gap:8px"><span style="font-size:11.5px;color:var(--muted)">${mins}:${secs}${meta?' · '+esc(meta):''}</span><button type="button" class="rlx-btn" onclick="cancelFindingReview(${Number(rv.id)})">중단</button></span>
      </div>
      <div class="progbar" style="height:5px;margin-top:4px"><div class="progfill" style="width:${pct}%"></div></div>
    </div>`;
  }
  if(rv.status==='failed'){
    return `<div class="rlx-ai-box v-decline" style="margin-top:8px">
      <div class="rlx-ai-head"><b style="color:var(--bad)">코드 흐름 AI 검증 실패</b><span style="font-size:11.5px;color:var(--muted)">${esc(rv.error||'unknown')}</span></div>
    </div>`;
  }
  if(rv.status==='ready'&&rv.result){
    const res=rv.result;
    const bv=res.blocking_verdict||rv.verdict||'needs_check';
    const vMeta={
      keep_blocking:['v-decline','#fb7185','🚫','차단 유지 필요'],
      downgrade_non_blocking:['v-accept','#fbbf24','🟡','비차단·해제 권장'],
      false_positive:['v-accept','#34d399','✅','오탐·해제 권장'],
      needs_check:['v-needs','#fbbf24','❓','추가 확인 필요'],
    }[bv]||['v-needs','#fbbf24','⚠️',res.verdict_label||rv.verdict_label||'검토 완료'];
    const rpSt=res.repro_in_code_flow||rv.repro_in_code_flow||'';
    const rpCol=rpSt==='not_reproducible'?'#34d399':(rpSt==='edge_only'?'#fbbf24':(rpSt==='reproducible'?'#fb7185':'#9fabbe'));
    const rpLbl=res.repro_status_label||rv.repro_status_label||'';
    const rpPill=rpLbl?` <span class="stag" style="${pill(rpCol)}">${esc(rpLbl)}</span>`:'';
    const defSt=res.defect_status||rv.defect_status||'';
    const defCol=defSt==='confirmed'?'#fb7185':(defSt==='refuted'?'#34d399':'#9fabbe');
    const defLbl=res.defect_status_label||rv.defect_status_label||'';
    const defPill=defLbl?` <span class="stag" style="${pill(defCol)}">${esc(defLbl)}</span>`:'';
    const scSt=res.in_pr_scope||rv.in_pr_scope||'';
    const scCol=scSt==='in_scope'?'#fb7185':(scSt==='out_of_scope'?'#4ade80':'#9fabbe');
    const scLbl=res.in_pr_scope_label||rv.in_pr_scope_label||'';
    const scPill=scLbl?` <span class="stag" style="${pill(scCol)}">${esc(scLbl)}</span>`:'';
    const provPill=res.provenance?(' '+renderProvenanceBadge(res.provenance)):'';
    const frvDownReason={
      no_checks:'검증 체크가 없어 확인 필요로 조정됨',
      unverified_evidence:'미확인 근거가 남아 확인 필요로 조정됨',
      all_code_citations_invalid:'제출된 코드 출처가 현재 커밋에서 검증되지 않아 확인 필요로 조정됨',
      no_verified_code_citation:'서버 검증된 실제 코드 출처가 없어 확인 필요로 조정됨',
    }[res.evidence_downgrade_reason||'']||'';
    const downWarn=res.evidence_downgraded&&frvDownReason?`<div class="rlx-ai-risks" style="margin:4px 0">🛡️ <b>자동 확인 전환 (근거 부족):</b> ${esc(frvDownReason)}</div>`:'';
    const citesHtml=renderCodeCitationsHtml(res.code_citations,res.rejected_citation_count);
    const meta=[rv.model||rv.engine,rv.effort,res.reused_from_id?`캐시 #${Number(res.reused_from_id)}`:''].filter(Boolean).join(' · ');
    const isStale=Boolean(rv.stale);
    const staleWarn=isStale?`<div class="rlx-ai-risks" style="margin-bottom:6px">⚠️ PR 커밋이 변경되어 오래된 검증 결과입니다 — 다시 검증하세요</div>`:'';
    let recCol='#fbbf24',recTxt='❓ 참고: 추가 확인 필요 — 변경 내용만으로 동작 원인을 단정할 수 없어 아래 핵심 질문 확인 후 결정하세요';
    if(bv==='keep_blocking'){
      recCol='#fb7185';
      recTxt=isGate
        ?'🛑 참고: 차단 유지 권장 — 작성자 맥락을 반영해도 아래 코드 흐름에서 결함이 재현됩니다 (수용 전 확인 필요)'
        :(isForeign
          ?'🛑 참고: 차단 유지 권장 — 코드 흐름상 실제 차단 사유가 재현됩니다 (타 리뷰어 스레드 해결 대기)'
          :'🛑 참고: 차단 유지 권장 — 코드 흐름상 실제 차단 사유가 재현됩니다 (수정 필요)');
    }else if(bv==='false_positive'){
      recCol='#34d399';
      recTxt=isGate
        ?'✅ 제안: 답변 수용 권장 — 작성자 맥락대로 코드 흐름상 정상 동작하며 기존 차단 사유가 재현되지 않습니다'
        :(isForeign
          ?'✅ 제안: 내 승인 보류 해제 권장 — 코드 흐름상 기존 차단 사유가 재현되지 않습니다'
          :'✅ 제안: 의견 철회 권장 — 코드 흐름상 기존 차단 사유가 재현되지 않습니다');
    }else if(bv==='downgrade_non_blocking'){
      recCol='#fbbf24';
      recTxt=isGate
        ?'🟡 제안: 답변 수용(추후 반영·비차단) 권장 — 기본 흐름은 정상 동작하며 머지를 막을 수준은 아닙니다'
        :(isForeign
          ?'🟡 제안: 내 승인 보류 해제 검토 — 기본 흐름은 정상 동작하며 머지 차단 사유로 과도합니다'
          :'🟡 제안: 의견 철회 또는 비차단 전환 검토 — 기본 흐름은 정상 동작하며 머지 차단 사유로 과도합니다');
    }
    const recHtml=isStale?'':`<div class="rlx-ai-rec" style="margin:6px 0 4px;padding:5px 9px;border-radius:6px;background:rgba(255,255,255,.04);border-left:3px solid ${recCol};font-size:12px;font-weight:650">${esc(recTxt)}</div>`;
    const ctxHtml=res.author_context_analysis?`<div style="margin:5px 0 5px;padding:5px 9px;border-radius:6px;background:var(--panel);border:1px solid var(--line);font-size:12px;color:var(--ink);line-height:1.5"><b>🧭 작성자 맥락 · 동작 원인:</b> ${esc(res.author_context_analysis)}</div>`:'';
    const ratHtml=res.blocking_rationale?`<div style="margin:4px 0 6px;font-size:12px;color:var(--ink)"><b>판단 사유:</b> ${esc(res.blocking_rationale)}</div>`:'';
    const stMap={supported:['✓ 근거 확인','#4ade80'],partial:['△ 부분 확인','#fbbf24'],refuted:['✕ 불일치·반박','#fbbf24'],unverified:['? 미확인','#9fabbe']};
    const checks=Array.isArray(res.checks)?res.checks:[];
    const checkHtml=checks.length?`<ul class="rlx-ai-checks">${checks.map(ch=>{
      const sm=stMap[ch.status]||stMap.unverified;
      return `<li style="display:block;padding:4px 0"><div><span class="stag" style="${pill(sm[1])}">${sm[0]}</span> <b>검증 항목:</b> ${esc(ch.claim)}</div>${ch.evidence?`<div style="margin-top:3px;color:var(--muted)"><b>근거:</b> ${esc(ch.evidence)}</div>`:''}</li>`;
    }).join('')}</ul>`:'';
    const qHtml=res.decision_question?`<div class="disp-q-box"><b>❓ 판정을 바꿀 질문:</b> ${esc(res.decision_question)}${res.verification_method?`<div style="margin-top:3px;font-size:11.5px;color:var(--muted)"><b>확인 방법:</b> ${esc(res.verification_method)}</div>`:''}</div>`:'';
    const risks=Array.isArray(res.residual_risks)?res.residual_risks:[];
    const riskHtml=risks.length?`<div class="rlx-ai-risks"><b>수용·해제 시 잔여 확인 사항:</b> ${risks.map(x=>esc(x)).join(' · ')}</div>`:'';
    const files=Array.isArray(res.scoped_files)?res.scoped_files:[];
    const scopeTxt=(files.length?`검토 파일 ${files.length}개`:'관련 diff 없음')+(res.author_reply_count?` · 작성자 맥락 ${Number(res.author_reply_count)}건 참조`:'')+(res.referenced_commit_count?` · 언급 커밋 ${Number(res.referenced_commit_count)}건 참조`:'');
    const srcFilesHtml=renderSourceFilesFoot(res.source_file_paths,res.missing_source_paths);
    return `<div class="rlx-ai-box ${vMeta[0]}" style="margin-top:8px">
      ${staleWarn}
      <div class="rlx-ai-head">
        <span><span class="stag" style="${pill(vMeta[1])}">${vMeta[2]} ${esc(vMeta[3])}</span>${rpPill}${defPill}${scPill}${provPill} <b style="margin-left:4px">${esc(res.summary||'')}</b></span>
        ${meta?`<span style="font-size:11px;color:var(--muted)">${esc(meta)}</span>`:''}
      </div>
      ${recHtml}${downWarn}${ctxHtml}${ratHtml}${citesHtml}${qHtml}${checkHtml}${riskHtml}${srcFilesHtml}
      <div class="rlx-ai-foot"><span>${esc(scopeTxt)}</span><button type="button" class="rlx-ai-apply" title="이전 캐시를 쓰지 않고 LLM으로 새로 재검토합니다" onclick="startFindingReview(${Number(fid)},true)">🔄 새로 재검토</button></div>
    </div>`;
  }
  return '';
}
function renderFindingReviews(data){
  const map=(data&&data.finding_reviews&&typeof data.finding_reviews==='object')?data.finding_reviews:{};
  window._LATEST_FINDING_REVIEWS=map;
  document.querySelectorAll('.frv-slot[data-finding-review-id]').forEach(slot=>{
    const fid=String(slot.dataset.findingReviewId||'');
    const isForeign=slot.dataset.findingForeign==='1';
    const isGate=slot.dataset.findingGate==='1';
    const rv=map[fid]||null;
    slot.innerHTML=renderFindingReviewHtml(Number(fid),rv,isForeign,isGate);
    const btn=document.querySelector(`[data-frv-btn="${fid}"]`);
    if(btn){
      const running=Boolean(rv&&rv.status==='running');
      const ready=Boolean(rv&&rv.status==='ready');
      const gateBtn=btn.dataset.frvGate==='1';
      btn.disabled=running;
      btn.textContent=running
        ?'코드 흐름 검증 중…'
        :(gateBtn
          ?(ready?'🔄 작성자 맥락 재검증':'🔎 작성자 맥락 코드 검증')
          :(ready?'🔄 코드 흐름 재검토':'🔎 코드 흐름 재검토'));
    }
    syncDispReviewOption(Number(fid));
    syncForeignReleaseReviewOption(Number(fid));
  });
}
async function startFindingReview(findingId,force){
  try{
    const r=await fetch('/api/finding-review/start',{method:'POST',headers:{'Content-Type':'application/json','X-Lookout-Action':'1'},
      body:JSON.stringify({finding_id:findingId,force:Boolean(force)})});
    const j=await r.json();
    if(!j.ok){
      const code=String(j.error||j.reason||'unknown');
      const ko=FINDING_REVIEW_ERR_KO[code];
      showToast('검증 시작 실패: '+(ko?`${ko} (${esc(code)})`:esc(code)),false);
      return;
    }
    window._RELAX_HAD_RUNNING=true;
    window._RELAX_POLL_ERRS=0;
    showToast(force?'캐시를 무시하고 코드 흐름을 새로 재검토합니다 (읽기 전용)':'작성자 맥락 기준 코드 흐름 재현 검증을 시작했습니다 (동일 입력 시 캐시 재사용)',false);
    if(window._OPEN_RELAX_CARD)await loadRelaxPanel(window._OPEN_RELAX_CARD,false);
  }catch(e){showToast('검증 요청 중 오류가 발생했습니다',false);}
}
async function cancelFindingReview(reviewId){
  try{
    const r=await fetch('/api/finding-review/cancel',{method:'POST',headers:{'Content-Type':'application/json','X-Lookout-Action':'1'},
      body:JSON.stringify({review_id:reviewId})});
    const j=await r.json();
    if(!j.ok){showToast('중단 실패: '+esc(j.error||j.reason||'unknown'),false);return;}
    if(window._OPEN_RELAX_CARD)await loadRelaxPanel(window._OPEN_RELAX_CARD,false);
  }catch(e){showToast('중단 요청 중 오류가 발생했습니다',false);}
}
async function relaxDecide(reqId,decision,appliedAction,defaultFindingId){
  const noteEl=document.getElementById('rlxNote_'+reqId);
  const note=noteEl?noteEl.value.trim():'';
  if(decision==='decline'&&!note){showToast('거절 시 공개 응답에 포함할 사유를 입력해야 합니다',false);if(noteEl)noteEl.focus();return;}
  const candEl=document.getElementById('rlxCand_'+reqId);
  if(decision==='accept'&&candEl&&!candEl.value){showToast('대상 지적을 먼저 선택하세요',false);candEl.focus();return;}
  const findingId=candEl?(candEl.value?Number(candEl.value):null):(defaultFindingId||null);
  const fuEl=document.getElementById('rlxFu_'+reqId);
  const dueEl=document.getElementById('rlxDue_'+reqId);
  const follow_up_ref=fuEl?fuEl.value.trim():'';
  const follow_up_due=dueEl?dueEl.value.trim():'';
  const r=await fetch('/api/relax/decision',{method:'POST',headers:{'Content-Type':'application/json','X-Lookout-Action':'1'},
    body:JSON.stringify({request_id:reqId,decision,applied_action:appliedAction,finding_id:findingId,note,follow_up_ref,follow_up_due})});
  const j=await r.json();
  if(!j.ok){showToast(j.reason==='follow_up_or_memo_required'?'후속 참조나 메모를 입력해야 추후 반영을 수락할 수 있습니다'
    :(j.reason==='follow_up_due_required'?'추후 반영을 수락하려면 기한을 입력해야 합니다':'처리 실패: '+esc(j.reason||'unknown')),false);return;}
  const toastMsg=(decision==='accept'?'완화 요청을 수락했습니다':'완화 요청을 거절했습니다')+relaxSiblingToast(j);
  showToast(toastMsg,false);
  await load();
  if(window._OPEN_RELAX_CARD)await loadRelaxPanel(window._OPEN_RELAX_CARD,false);
}
function renderFindingDispositionBadge(d,fid){
  if(!d)return '';
  const m={
    keep_blocking:['#fb7185','🚫','차단 유지'],
    request_evidence:['#fbbf24','❓','추가 확인 요청'],
    downgrade_non_blocking:['#fbbf24','🟡','비차단 전환'],
    out_of_scope:['#38bdf8','🔀','PR 범위 벗어남'],
    accept_defer:['#4ade80','📌','추후 반영 수락'],
    dismiss_false_positive:['#34d399','✅','오탐으로 닫기'],
  }[d.disposition]||['#9fabbe','⚖️',d.disposition_label||d.disposition];
  const defCol=d.defect_status==='confirmed'?'#fb7185':(d.defect_status==='refuted'?'#34d399':'#9fabbe');
  const bits=[];
  if(d.decision_question)bits.push(`<div><b>❓ 판정을 바꿀 질문:</b> ${esc(d.decision_question)}${d.verification_method?' <span style="color:var(--muted)">(확인: '+esc(d.verification_method)+')</span>':''}</div>`);
  if(d.follow_up_ref||d.follow_up_due)bits.push(`<div><b>📌 추후 반영:</b> ${esc(d.follow_up_ref||'-')}${d.follow_up_due?' · 기한 '+esc(d.follow_up_due):''}</div>`);
  if(d.reason)bits.push(`<div style="color:var(--muted)">${esc(d.reason)}</div>`);
  const targetFid=Number(fid||d.finding_id||0);
  const tsTxt=fmtRelaxEpoch(d.created_at);
  const safeUrl=(typeof d.comment_url==='string'&&/^https:\/\/github\.com\//.test(d.comment_url))?d.comment_url:'';
  const rightMeta=(tsTxt||safeUrl)?`<span class="disp-head-r">${tsTxt?`<span>${esc(tsTxt)}</span>`:''}${safeUrl?`<a href="${escA(safeUrl)}" target="_blank" rel="noopener">원본 댓글 ↗</a>`:''}</span>`:'';
  return `<div class="disp-box" data-disp-ts="${Number(d.created_at||0)}" data-disp-kind="${escA(d.disposition||'')}">
    <div class="disp-head">
      <span class="stag" style="${pill(m[0])}">${m[1]} ${esc(d.disposition_label||m[2])}</span>
      ${d.defect_status_label?`<span class="stag" style="${pill(defCol)}">${esc(d.defect_status_label)}</span>`:''}
      ${d.same_person_judgment?`<span class="stag" style="${pill('#a78bfa')}">👤 동일 담당자 판단</span>`:''}
      ${d.hard_floor_flag?`<span class="stag" style="${pill('#fb7185')}">🛡️ Hard-Floor</span>`:''}
      ${targetFid?`<span class="stag disp-replied-badge" data-disp-replied="${targetFid}" hidden style="${pill('#34d399')}">✅ 답변 수신</span>`:''}
      ${rightMeta}
    </div>
    ${bits.join('')}
  </div>`;
}
function renderFindingDispositionDrawer(f,c){
  const fid=Number(f.id);
  const cur=f.latest_disposition||{};
  const defDisp=cur.disposition||'keep_blocking';
  const defSt=cur.defect_status||'confirmed';
  return `<details class="disp-drawer">
    <summary>⚖️ 검토 결정 기록 (차단 유지 · 추가 확인 요청 · 비차단 전환 · PR 범위 벗어남 · 추후 반영 · 오탐으로 닫기)</summary>
    <div class="disp-form" id="dispForm_${fid}">
      <div class="disp-grid">
        <select class="disp-inp" id="dispType_${fid}" onchange="onDispTypeChange(${fid})">
          <option value="keep_blocking"${defDisp==='keep_blocking'?' selected':''}>🚫 차단 유지 (머지 차단 유지)</option>
          <option value="request_evidence"${defDisp==='request_evidence'?' selected':''}>❓ 추가 확인 요청 (차단 유지·질문 1개)</option>
          <option value="downgrade_non_blocking"${defDisp==='downgrade_non_blocking'?' selected':''}>🟡 비차단 전환 (차단→비차단·보류 해제)</option>
          <option value="out_of_scope"${defDisp==='out_of_scope'?' selected':''}>🔀 PR 범위 벗어남 (범위 밖·보류 해제)</option>
          <option value="accept_defer"${defDisp==='accept_defer'?' selected':''}>📌 추후 반영 수락 (사유만 필수)</option>
          <option value="dismiss_false_positive"${defDisp==='dismiss_false_positive'?' selected':''}>✅ 오탐으로 닫기 (문제 없음 확인·해제)</option>
        </select>
        <select class="disp-inp" id="dispDefect_${fid}" title="결함 존재 여부(머지 차단과 분리)">
          <option value="confirmed"${defSt==='confirmed'?' selected':''}>결함 존재</option>
          <option value="unverified"${defSt==='unverified'?' selected':''}>결함 미확인</option>
          <option value="refuted"${defSt==='refuted'?' selected':''}>문제 없음 확인</option>
        </select>
      </div>
      <div id="dispEvFields_${fid}"${defDisp==='request_evidence'?'':' hidden'}>
        <input class="disp-inp" id="dispQ_${fid}" type="text" placeholder="판정을 바꿀 핵심 질문 1개 (필수)" value="${escA(cur.decision_question||'')}" oninput="updateDispPreview(${fid})" style="margin-bottom:5px">
        <input class="disp-inp" id="dispVer_${fid}" type="text" placeholder="확인 방법 — 테스트·로그·호출 경로 등 (선택)" value="${escA(cur.verification_method||'')}" oninput="updateDispPreview(${fid})">
      </div>
      <div id="dispDeferFields_${fid}"${defDisp==='accept_defer'?'':' hidden'}>
        <div class="disp-grid">
          <input class="disp-inp" id="dispFuRef_${fid}" type="text" placeholder="후속 이슈/링크 (선택)" value="${escA(cur.follow_up_ref||'')}" oninput="updateDispPreview(${fid})">
          <input class="disp-inp" id="dispFuDue_${fid}" type="text" placeholder="기한/마일스톤 예: 2026-12-20 (선택)" value="${escA(cur.follow_up_due||'')}" oninput="updateDispPreview(${fid})">
        </div>
      </div>
      <input class="disp-inp" id="dispReason_${fid}" type="text" placeholder="${defDisp==='request_evidence'?'추가 메모 (선택)':'판단 근거 / 전환·보류 해제 사유 (필수)'}" value="${escA(cur.reason||'')}" oninput="updateDispPreview(${fid})">
      <div id="dispHfWarn_${fid}" class="disp-warn" hidden>🛡️ 보안·계정격리·데이터안전(Hard-Floor) 항목의 차단을 해제하려 합니다. 판단 근거와 리스크를 반드시 재확인하세요.</div>
      <div class="disp-post-opts">
        <label>
          <input type="checkbox" id="dispPost_${fid}" onchange="onDispPostChange(${fid})"> 💬 GitHub PR에 검토 결과 댓글 게시
        </label>
        <label id="dispRevSumWrap_${fid}" class="disp-post-sub" hidden>
          <input type="checkbox" id="dispRevSum_${fid}" onchange="this.dataset.userTouched='1';updateDispPreview(${fid})"> 🧭 작성자 맥락 재검증 결과 요약 포함 <span id="dispRevSumHint_${fid}" style="color:var(--muted)"></span>
        </label>
        <div id="dispPreview_${fid}" class="disp-preview" hidden></div>
      </div>
      <div class="disp-foot">
        <label style="font-size:11.5px;color:var(--muted);display:inline-flex;align-items:center;gap:5px;cursor:pointer">
          <input type="checkbox" id="dispHf_${fid}"${cur.hard_floor_flag?' checked':''} onchange="onDispTypeChange(${fid})"> 🛡️ Hard-Floor (보안·계정격리·데이터안전)
        </label>
        <button type="button" class="rlx-btn rlx-btn-review" id="dispSubmitBtn_${fid}" onclick="submitFindingDisposition(${fid},this)">⚖️ 결정 저장</button>
      </div>
    </div>
  </details>`;
}
function _readyFindingReviewFor(fid){
  const map=window._LATEST_FINDING_REVIEWS||{};
  const rv=map[String(fid)]||null;
  return (rv&&rv.status==='ready'&&rv.result)?rv:null;
}
function syncDispReviewOption(fid){
  const postEl=document.getElementById('dispPost_'+fid);
  const wrapEl=document.getElementById('dispRevSumWrap_'+fid);
  const sumEl=document.getElementById('dispRevSum_'+fid);
  const hintEl=document.getElementById('dispRevSumHint_'+fid);
  if(!wrapEl||!sumEl)return;
  const rv=_readyFindingReviewFor(fid);
  const wantPost=Boolean(postEl&&postEl.checked);
  if(!wantPost){
    wrapEl.hidden=true;
    return;
  }
  wrapEl.hidden=false;
  if(rv){
    sumEl.disabled=false;
    if(!sumEl.dataset.userTouched)sumEl.checked=sumEl.defaultChecked=true;
    if(hintEl)hintEl.textContent=rv.stale?'(이전 커밋 검증 결과)':'';
  }else{
    sumEl.disabled=true;
    sumEl.checked=sumEl.defaultChecked=false;
    if(hintEl)hintEl.textContent='(먼저 위 작성자 맥락 코드 검증을 실행하면 포함할 수 있습니다)';
  }
  updateDispPreview(fid);
}
function onDispPostChange(fid){
  const postEl=document.getElementById('dispPost_'+fid);
  const btn=document.getElementById('dispSubmitBtn_'+fid);
  const wantPost=Boolean(postEl&&postEl.checked);
  if(btn)btn.textContent=wantPost?'💬 결정 저장 · 댓글 게시':'⚖️ 결정 저장';
  syncDispReviewOption(fid);
  updateDispPreview(fid);
}
function _dispHasReviewSummary(fid){
  const postEl=document.getElementById('dispPost_'+fid);
  const sumEl=document.getElementById('dispRevSum_'+fid);
  return Boolean(postEl&&postEl.checked&&sumEl&&!sumEl.disabled&&sumEl.checked&&_readyFindingReviewFor(fid));
}
function _syncDispReasonPlaceholder(fid){
  const rEl=document.getElementById('dispReason_'+fid);
  const tEl=document.getElementById('dispType_'+fid);
  if(!rEl)return;
  const v=tEl?tEl.value:'';
  if(_dispHasReviewSummary(fid)){
    rEl.placeholder='추가 메모 (선택 — 재검증 요약으로 대체됨)';
  }else if(v==='request_evidence'){
    rEl.placeholder='추가 메모 (선택)';
  }else{
    rEl.placeholder='판단 근거 / 전환·보류 해제 사유 (필수)';
  }
}
function updateDispPreview(fid){
  _syncDispReasonPlaceholder(fid);
  const postEl=document.getElementById('dispPost_'+fid);
  const prevEl=document.getElementById('dispPreview_'+fid);
  if(!prevEl)return;
  if(!postEl||!postEl.checked){prevEl.hidden=true;return;}
  const dispLabels={keep_blocking:'차단 유지',request_evidence:'추가 확인 요청',downgrade_non_blocking:'비차단 전환',out_of_scope:'PR 범위 벗어남',accept_defer:'추후 반영 수락',dismiss_false_positive:'오탐으로 닫기'};
  const defLabels={confirmed:'결함 존재',unverified:'미확인',refuted:'문제 없음 확인'};
  const disp=(document.getElementById('dispType_'+fid)||{}).value||'keep_blocking';
  const def=(document.getElementById('dispDefect_'+fid)||{}).value||'unverified';
  const reason=((document.getElementById('dispReason_'+fid)||{}).value||'').trim();
  const fuRef=((document.getElementById('dispFuRef_'+fid)||{}).value||'').trim();
  const fuDue=((document.getElementById('dispFuDue_'+fid)||{}).value||'').trim();
  const q=((document.getElementById('dispQ_'+fid)||{}).value||'').trim();
  const ver=((document.getElementById('dispVer_'+fid)||{}).value||'').trim();
  const sumEl=document.getElementById('dispRevSum_'+fid);
  const rv=_readyFindingReviewFor(fid);
  const lines=[`[게시 미리보기]`, `- 결정: ${dispLabels[disp]||disp} (${defLabels[def]||def})`];
  if(reason)lines.push(`- 사유: ${reason}`);
  if(disp==='accept_defer'&&(fuRef||fuDue))lines.push(`- 추후 반영: ${fuRef||'미지정'}${fuDue?' (기한: '+fuDue+')':''}`);
  if(disp==='request_evidence'&&q)lines.push(`- 확인 요청 질문: ${q}`);
  if(ver)lines.push(`- 확인 방법: ${ver}`);
  if(sumEl&&sumEl.checked&&rv&&rv.result){
    const r=rv.result;
    lines.push('', `> 작성자 맥락 · 코드 흐름 검증 요약${r.repro_status_label?' ('+r.repro_status_label+')':''}`);
    if(r.summary)lines.push(`> - 결론: ${r.summary}`);
    if(r.author_context_analysis)lines.push(`> - 동작 원인 분석: ${r.author_context_analysis}`);
    if(r.blocking_rationale)lines.push(`> - 판단 사유: ${r.blocking_rationale}`);
  }
  prevEl.textContent=lines.join('\n');
  prevEl.hidden=false;
}
function onDispTypeChange(fid){
  const tEl=document.getElementById('dispType_'+fid);
  const dEl=document.getElementById('dispDefect_'+fid);
  const evEl=document.getElementById('dispEvFields_'+fid);
  const dfEl=document.getElementById('dispDeferFields_'+fid);
  const rEl=document.getElementById('dispReason_'+fid);
  const hfEl=document.getElementById('dispHf_'+fid);
  const warnEl=document.getElementById('dispHfWarn_'+fid);
  if(!tEl)return;
  const v=tEl.value;
  if(evEl)evEl.hidden=(v!=='request_evidence');
  if(dfEl)dfEl.hidden=(v!=='accept_defer');
  if(rEl)_syncDispReasonPlaceholder(fid);
  if(dEl){
    if(v==='dismiss_false_positive')dEl.value='refuted';
    else if(v==='request_evidence')dEl.value='unverified';
    else dEl.value='confirmed';
  }
  if(warnEl){
    warnEl.hidden=!(hfEl&&hfEl.checked&&['accept_defer','dismiss_false_positive','downgrade_non_blocking','out_of_scope'].includes(v));
  }
  updateDispPreview(fid);
}
async function submitFindingDisposition(fid,btn){
  const disposition=(document.getElementById('dispType_'+fid)||{}).value||'';
  const defect_status=(document.getElementById('dispDefect_'+fid)||{}).value||'unverified';
  const reason=((document.getElementById('dispReason_'+fid)||{}).value||'').trim();
  const follow_up_ref=((document.getElementById('dispFuRef_'+fid)||{}).value||'').trim();
  const follow_up_due=((document.getElementById('dispFuDue_'+fid)||{}).value||'').trim();
  const decision_question=((document.getElementById('dispQ_'+fid)||{}).value||'').trim();
  const verification_method=((document.getElementById('dispVer_'+fid)||{}).value||'').trim();
  const hard_floor_flag=Boolean((document.getElementById('dispHf_'+fid)||{}).checked);
  const post_comment=Boolean((document.getElementById('dispPost_'+fid)||{}).checked);
  const sumEl=document.getElementById('dispRevSum_'+fid);
  const include_review_summary=Boolean(post_comment&&sumEl&&!sumEl.disabled&&sumEl.checked);
  if(disposition==='request_evidence'&&!decision_question){showToast('추가 확인 요청 시 판정을 바꿀 핵심 질문 1개를 입력하세요',false);return;}
  if(disposition==='accept_defer'&&!reason&&!include_review_summary){
    showToast('추후 반영 사유를 입력하거나 재검증 결과 요약을 포함하세요',false);return;
  }
  if(['keep_blocking','dismiss_false_positive','downgrade_non_blocking','out_of_scope'].includes(disposition)&&!reason&&!include_review_summary){showToast('판단 근거 또는 사유를 입력하거나 재검증 결과 요약을 포함하세요',false);return;}
  if(post_comment){
    const sumMsg=include_review_summary?'(작성자 맥락 재검증 결과 요약 포함)':'(검토 결정 내용만)';
    if(!confirm(`검토 결정을 저장하고 GitHub PR에 댓글${sumMsg}을 실제로 게시할까요?`))return;
  }
  if(btn)btn.disabled=true;
  try{
    const r=await fetch('/api/finding-disposition',{method:'POST',headers:{'Content-Type':'application/json','X-Lookout-Action':'1'},
      body:JSON.stringify({finding_id:fid,disposition,defect_status,reason,follow_up_ref,follow_up_due,decision_question,verification_method,hard_floor_flag,post_comment,include_review_summary,force_publish_dryrun:post_comment})});
    const j=await r.json();
    if(!j.ok){showToast('결정 저장 실패: '+esc(j.error||j.reason||'unknown'),false);return;}
    if(post_comment){
      if(j.comment_posted){
        showToast(`검토 결정 저장 및 GitHub 댓글 게시 완료${j.review_summary_included?' (재검증 요약 포함)':''}`,false);
      }else{
        showToast(`검토 결정은 저장됐으나 댓글 게시 실패 (${esc(j.comment_error||'unknown')})`,false);
      }
    }else{
      showToast(`검토 결정 기록 완료: ${j.disposition_label||disposition}`,false);
    }
    await load();
  }catch(e){showToast('검토 결정 저장 중 오류가 발생했습니다',false);}
  finally{if(btn)btn.disabled=false;}
}
function renderForeignReleaseDrawer(f,c){
  const fid=Number(f.id);
  const acked=Boolean(f.foreign_ack_posted);
  const revName=String(f.foreign_reviewer||'').replace(/^@+/,'').replace(/`/g,'');
  const fUrl=(typeof f.foreign_comment_url==='string'&&/^https:\/\/github\.com\//.test(f.foreign_comment_url))?f.foreign_comment_url:'';
  const qUrl=(typeof f.foreign_question_comment_url==='string'&&/^https:\/\/github\.com\//.test(f.foreign_question_comment_url))?f.foreign_question_comment_url:'';
  const qHead=String(f.foreign_question_head_sha||'');
  const qSameHead=Boolean(qUrl&&qHead&&qHead===(c.head_sha||''));
  const ackBadge=acked?` <span class="stag" style="${pill('#38bdf8')}">참조 댓글 게시됨 · 공유 권장</span>`:'';
  const qBadge=qSameHead?` <span class="stag" style="${pill('#a78bfa')}">질문 댓글 게시됨</span>`:'';
  return `<details class="disp-drawer" id="frelDrawer_${fid}" ontoggle="if(this.open)syncForeignReleaseReviewOption(${fid})">
    <summary>🔓 로컬 차단 해제 · PR 근거 공유<span id="frelVerdictBadge_${fid}"></span>${ackBadge}${qBadge}</summary>
    <div class="disp-form" id="frelForm_${fid}" data-card-id="${escA(String(c.id))}" data-head="${escA(c.head_sha||'')}" data-status="${escA(f.status||'')}" data-cid="${escA(f.comment_id==null?'':String(f.comment_id))}" data-updated="${escA(f.updated_at==null?'':String(f.updated_at))}" data-title="${escA(f.title||'')}" data-file="${escA(f.file||'')}" data-line="${escA(f.line==null?'':String(f.line))}" data-reviewer="${escA(revName)}" data-furl="${escA(fUrl)}" data-acked="${acked?'1':'0'}" data-qurl="${escA(qUrl)}" data-qhead="${escA(qHead)}">
      <select class="disp-inp" id="frelMode_${fid}" onchange="this.dataset.userTouched='1';onForeignReleaseModeChange(${fid})">
        <option value="hold_question">❓ 보류 유지 · 추가 확인 질문만 PR 공유 (차단 유지)</option>
        <option value="release_needs_check">🔓 보류 해제 · 판단 유보(추가 확인 필요) 위임 공유</option>
        <option value="release_non_blocking" id="frelOptNb_${fid}" selected>🔓 보류 해제 · 비차단 의견 (또는 로컬만 해제)</option>
      </select>
      <div id="frelEvFields_${fid}" hidden>
        <input class="disp-inp" id="frelQ_${fid}" type="text" placeholder="추가 확인 질문 — 판정을 바꿀 핵심 질문" oninput="this.dataset.userTouched='1';updateForeignReleasePreview(${fid})" style="margin-bottom:5px">
        <input class="disp-inp" id="frelVer_${fid}" type="text" placeholder="확인 방법 — 코드·테스트 확인 절차 (선택)" oninput="this.dataset.userTouched='1';updateForeignReleasePreview(${fid})">
      </div>
      <input class="disp-inp" id="frelReason_${fid}" type="text" placeholder="판단 근거 입력 (예: 가드 확인됨 · 제 기준 비차단 의견)" oninput="updateForeignReleasePreview(${fid})">
      <div id="frelWarn_${fid}" class="disp-warn" hidden></div>
      <div id="frelQPostedNote_${fid}" class="disp-warn-amber" hidden></div>
      <div class="disp-post-opts">
        <label>
          <input type="checkbox" id="frelPost_${fid}"${acked?' checked':''} onchange="this.dataset.userTouched='1';onForeignReleasePostChange(${fid})"> <span id="frelPostLbl_${fid}">💬 GitHub PR에 내 보류 해제 및 코드 근거 공유</span>
        </label>
        <label id="frelRevSumWrap_${fid}" class="disp-post-sub"${acked?'':' hidden'}>
          <input type="checkbox" id="frelRevSum_${fid}" onchange="this.dataset.userTouched='1';updateForeignReleasePreview(${fid})"> 🧭 코드 흐름 재검토 결과 요약 포함 <span id="frelRevSumHint_${fid}" style="color:var(--muted)"></span>
        </label>
        <div id="frelPreview_${fid}" class="disp-preview" hidden></div>
      </div>
      <div class="disp-foot">
        <span id="frelFootHint_${fid}" style="font-size:11px;color:var(--muted)">원 지적은 원 리뷰어 판단에 맡기고 내 승인 보류만 해제합니다</span>
        <button type="button" class="rlx-btn btn-withdraw" id="frelSubmitBtn_${fid}" onclick="submitForeignRelease(${fid},this)">${acked?'💬 로컬 해제 · PR 근거 공유':'🔓 로컬 차단 해제'}</button>
      </div>
    </div>
  </details>`;
}
function _effectiveForeignCommentMode(mode,bv){
  if(mode==='hold_question')return 'hold_question';
  if(mode==='release_needs_check')return 'release_needs_check';
  if(bv==='keep_blocking')return 'release_override';
  return 'release_non_blocking';
}
function _foreignReviewVerdict(rv){
  if(!rv||!rv.result)return '';
  return String(rv.result.blocking_verdict||rv.verdict||'').trim().toLowerCase();
}
function syncForeignReleaseReviewOption(fid){
  const form=document.getElementById('frelForm_'+fid);
  const modeEl=document.getElementById('frelMode_'+fid);
  const optNbEl=document.getElementById('frelOptNb_'+fid);
  const badgeEl=document.getElementById('frelVerdictBadge_'+fid);
  const qEl=document.getElementById('frelQ_'+fid);
  const verEl=document.getElementById('frelVer_'+fid);
  const postEl=document.getElementById('frelPost_'+fid);
  const wrapEl=document.getElementById('frelRevSumWrap_'+fid);
  const sumEl=document.getElementById('frelRevSum_'+fid);
  const hintEl=document.getElementById('frelRevSumHint_'+fid);
  if(!wrapEl||!sumEl)return;
  const rv=_readyFindingReviewFor(fid);
  const bv=_foreignReviewVerdict(rv);
  if(badgeEl){
    const bMeta={
      needs_check:['#fbbf24','❓ 추가 확인 필요'],
      keep_blocking:['#fb7185','🚫 차단 유지 권장'],
      downgrade_non_blocking:['#fbbf24','🟡 비차단·해제 권장'],
      false_positive:['#34d399','✅ 오탐·해제 권장'],
    }[bv]||null;
    badgeEl.innerHTML=bMeta?` <span class="stag" style="${pill(bMeta[0])}">${bMeta[1]}</span>`:'';
  }
  if(optNbEl){
    optNbEl.textContent=bv==='keep_blocking'
      ?'🔓 보류 해제 · 재검토 예외 해제 (사유 필수)'
      :'🔓 보류 해제 · 비차단 의견 (또는 로컬만 해제)';
  }
  if(modeEl&&!modeEl.dataset.userTouched){
    const autoMode=(bv==='needs_check')?'hold_question':'release_non_blocking';
    // 기본값도 자동 선택에 맞춘다 — 페이지의 lookoutBusy 가 사용자가 바꾼 선택을 이 값과 비교한다
    [...modeEl.options].forEach(o=>{o.defaultSelected=o.value===autoMode;});
    modeEl.value=autoMode;
  }
  if(rv&&rv.result){
    const rvId=String(rv.id||'');
    if(qEl&&(!qEl.dataset.userTouched||(qEl.dataset.rvId&&qEl.dataset.rvId!==rvId&&!qEl.value.trim()))){
      // defaultValue 도 맞춘다 — 페이지의 lookoutBusy 가 '사용자가 고쳤나'를 이 값과 비교한다
      qEl.value=qEl.defaultValue=String(rv.result.decision_question||'').trim();
      qEl.dataset.rvId=rvId;
    }
    if(verEl&&(!verEl.dataset.userTouched||(verEl.dataset.rvId&&verEl.dataset.rvId!==rvId&&!verEl.value.trim()))){
      verEl.value=verEl.defaultValue=String(rv.result.verification_method||'').trim();
      verEl.dataset.rvId=rvId;
    }
  }
  const mode=modeEl?modeEl.value:'release_non_blocking';
  const acked=Boolean(form&&form.dataset&&form.dataset.acked==='1');
  if(postEl){
    if(mode==='hold_question'){
      postEl.checked=postEl.defaultChecked=true;
      postEl.disabled=true;
    }else{
      postEl.disabled=false;
      if(!postEl.dataset.userTouched){
        postEl.checked=postEl.defaultChecked=(acked||mode==='release_needs_check');
      }
    }
  }
  const wantPost=Boolean(postEl&&postEl.checked);
  if(!wantPost){
    wrapEl.hidden=true;
  }else{
    wrapEl.hidden=false;
    if(rv){
      sumEl.disabled=false;
      if(!sumEl.dataset.userTouched)sumEl.checked=sumEl.defaultChecked=true;
      if(hintEl)hintEl.textContent=rv.stale?'(이전 커밋 재검토 결과)':'';
    }else{
      sumEl.disabled=true;
      sumEl.checked=sumEl.defaultChecked=false;
      if(hintEl)hintEl.textContent='(먼저 아래 코드 흐름 재검토를 실행하면 포함할 수 있습니다)';
    }
  }
  _syncForeignReleaseChrome(fid);
  updateForeignReleasePreview(fid);
}
function _syncForeignReleaseChrome(fid){
  const form=document.getElementById('frelForm_'+fid);
  const modeEl=document.getElementById('frelMode_'+fid);
  const evEl=document.getElementById('frelEvFields_'+fid);
  const postEl=document.getElementById('frelPost_'+fid);
  const postLbl=document.getElementById('frelPostLbl_'+fid);
  const hintEl=document.getElementById('frelFootHint_'+fid);
  const btn=document.getElementById('frelSubmitBtn_'+fid);
  const warnEl=document.getElementById('frelWarn_'+fid);
  const qNoteEl=document.getElementById('frelQPostedNote_'+fid);
  const rv=_readyFindingReviewFor(fid);
  const bv=_foreignReviewVerdict(rv);
  const mode=modeEl?modeEl.value:'release_non_blocking';
  const effMode=_effectiveForeignCommentMode(mode,bv);
  const wantPost=Boolean(postEl&&postEl.checked);
  const d=(form&&form.dataset)||{};
  const qSameHead=Boolean(d.qurl&&d.qhead&&d.qhead===(d.head||''));
  if(evEl)evEl.hidden=!(mode==='hold_question'||mode==='release_needs_check');
  if(postLbl){
    postLbl.textContent=mode==='hold_question'
      ?'💬 GitHub PR에 추가 확인 질문 댓글 게시 (내 승인 보류는 유지)'
      :(mode==='release_needs_check'
        ?'💬 GitHub PR에 판단 유보(추가 확인 필요) · 중복 보류 해제 공유'
        :'💬 GitHub PR에 내 보류 해제 및 코드 근거 공유');
  }
  if(hintEl){
    hintEl.textContent=mode==='hold_question'
      ?'로컬 승인 차단은 유지하고 작성자·원 리뷰어에게 확인 질문만 공유합니다'
      :(mode==='release_needs_check'
        ?'판단을 단정하지 않고 원 리뷰어 확인에 위임하며 내 승인 보류만 해제합니다'
        :'원 지적은 원 리뷰어 판단에 맡기고 내 승인 보류만 해제합니다');
  }
  if(btn){
    btn.classList.remove('btn-withdraw','rlx-btn-review');
    if(mode==='hold_question'){
      btn.classList.add('rlx-btn-review');
      btn.textContent='❓ 확인 질문 댓글 게시 (보류 유지)';
      btn.disabled=qSameHead;
    }else{
      btn.classList.add('btn-withdraw');
      btn.disabled=false;
      btn.textContent=wantPost
        ?(mode==='release_needs_check'?'💬 보류 해제 · 판단 유보 공유':'💬 로컬 해제 · PR 근거 공유')
        :'🔓 로컬 차단 해제';
    }
  }
  if(qNoteEl){
    if(mode==='hold_question'&&qSameHead){
      qNoteEl.innerHTML=`ℹ️ 현재 커밋에 이미 <a href="${escA(d.qurl)}" target="_blank" rel="noopener">확인 질문 댓글 ↗</a>을 게시했습니다. 답변 확인 후 위 선택을 보류 해제로 바꾸거나 새 커밋에서 다시 질문할 수 있습니다.`;
      qNoteEl.hidden=false;
    }else{
      qNoteEl.hidden=true;
    }
  }
  if(warnEl){
    const downgraded=Boolean(rv&&rv.result&&rv.result.evidence_downgraded);
    if(effMode==='release_override'){
      warnEl.className='disp-warn';
      warnEl.textContent='🛑 코드 흐름 재검토 결과는 차단 유지 권장입니다. 그래도 보류를 해제·공유하려면 운영자 판단 근거를 직접 입력하세요.';
      warnEl.hidden=false;
    }else if(mode==='release_non_blocking'&&bv==='needs_check'){
      warnEl.className='disp-warn-amber';
      warnEl.textContent='⚠️ 재검토 판정이 추가 확인 필요입니다. 직접 확인해 비차단으로 단정할 때만 이 모드를 쓰고, 미확인이면 위에서 보류 유지·질문 공유 또는 판단 유보 위임을 선택하세요.';
      warnEl.hidden=false;
    }else if((mode==='hold_question'||mode==='release_needs_check')&&downgraded){
      warnEl.className='disp-warn-amber';
      warnEl.textContent='🛡️ 미확인 근거로 확인 필요 상태로 조정된 결과입니다. 댓글 요약에 판정 주의 안내가 자동 포함되며, 위 확인 질문을 구체화해 게시할 수 있습니다.';
      warnEl.hidden=false;
    }else{
      warnEl.hidden=true;
    }
  }
}
function onForeignReleaseModeChange(fid){
  syncForeignReleaseReviewOption(fid);
}
function onForeignReleasePostChange(fid){
  syncForeignReleaseReviewOption(fid);
}
function updateForeignReleasePreview(fid){
  const form=document.getElementById('frelForm_'+fid);
  const modeEl=document.getElementById('frelMode_'+fid);
  const postEl=document.getElementById('frelPost_'+fid);
  const prevEl=document.getElementById('frelPreview_'+fid);
  const rEl=document.getElementById('frelReason_'+fid);
  const qEl=document.getElementById('frelQ_'+fid);
  const verEl=document.getElementById('frelVer_'+fid);
  const sumEl=document.getElementById('frelRevSum_'+fid);
  const rv=_readyFindingReviewFor(fid);
  const bv=_foreignReviewVerdict(rv);
  const mode=modeEl?modeEl.value:'release_non_blocking';
  const effMode=_effectiveForeignCommentMode(mode,bv);
  const hasSum=Boolean(postEl&&postEl.checked&&sumEl&&!sumEl.disabled&&sumEl.checked&&rv&&rv.result);
  if(rEl){
    if(effMode==='release_override'){
      rEl.placeholder='운영자 판단 근거 입력 (차단 유지 판정 예외 해제·PR 공유 시 필수)';
    }else if(mode==='hold_question'||mode==='release_needs_check'){
      rEl.placeholder='추가 메모 (선택 — 위 확인 질문·재검토 요약과 함께 공유)';
    }else{
      rEl.placeholder=hasSum?'추가 메모 (선택 — 코드 흐름 재검토 요약으로 대체됨)':'판단 근거 입력 (PR 공유 시 필수)';
    }
  }
  if(!prevEl)return;
  if(!postEl||!postEl.checked){prevEl.hidden=true;return;}
  const d=(form&&form.dataset)||{};
  const revRef=d.reviewer?('`'+d.reviewer+'` 의 '):'타 리뷰어의 ';
  const headBit=(d.head||'').slice(0,10)?('`'+d.head.slice(0,10)+'` 기준 '):'';
  const reason=((rEl&&rEl.value)||'').trim();
  const qTxt=((qEl&&qEl.value)||'').trim()||(hasSum?String(rv.result.decision_question||'').trim():'');
  const verTxt=((verEl&&verEl.value)||'').trim()||(hasSum?String(rv.result.verification_method||'').trim():'');
  const loc=d.file?(' (`'+d.file+(d.line?':'+d.line:'')+'`)'):'';
  let lead='',noteLine='';
  if(effMode==='hold_question'){
    lead=`🤖 ${headBit}앞서 참조했던 ${revRef}지적에 대해 코드 흐름을 재검토했으나, 현재 제공된 코드 맥락만으로 차단 여부를 단정하기 어려워 추가 확인을 요청합니다(판단 유보 · 제 쪽 승인 보류 유지).`;
    noteLine='- 참고: 원 지적의 최종 수정·해소 판단은 원 리뷰어를 따르며, 추가 확인 전까지 제 쪽 승인 보류를 유지합니다.';
  }else if(effMode==='release_needs_check'){
    lead=`🤖 ${headBit}앞서 참조했던 ${revRef}지적에 대해 코드 흐름을 재검토했으나, 현재 제공된 코드 맥락만으로 차단 여부를 단정하기 어려워 추가 확인이 필요합니다(판단 유보). 최종 확인·해소는 원 리뷰어 판단에 위임하고 제 쪽 중복 승인 보류만 해제합니다.`;
    noteLine='- 참고: 판단을 단정하지 않고 위임하는 공유이며, 원 지적의 최종 수정·해소 여부는 원 리뷰어 판단을 따릅니다.';
  }else if(effMode==='release_override'){
    lead=`🤖 ${headBit}앞서 참조했던 ${revRef}지적에 대해 자동 코드 흐름 재검토에서는 차단 유지 의견이 제시되었으나, 운영자 검토 결과 아래 사유로 제 쪽 승인 보류만 해제합니다.`;
    noteLine='- 참고: 원 지적의 최종 수정·해소 여부는 원 리뷰어 판단을 따릅니다.';
  }else{
    lead=`🤖 ${headBit}앞서 참조했던 ${revRef}지적에 대해 코드 흐름을 재검토한 결과, 제 기준에서는 머지 차단 사유까지는 아니라고 판단해 제 쪽 승인 보류를 해제(비차단 의견) 합니다.`;
    noteLine='- 참고: 원 지적의 최종 수정·해소 여부는 원 리뷰어 판단을 따릅니다.';
  }
  const lines=['[게시 미리보기]',lead,`- 대상 항목: ${d.title||'(제목 없음)'}${loc}`];
  if(effMode==='hold_question'||effMode==='release_needs_check'){
    if(qTxt)lines.push(`- 추가 확인 질문: ${qTxt}`);
    if(verTxt)lines.push(`- 확인 방법: ${verTxt}`);
  }
  if(reason)lines.push(`- ${(effMode==='hold_question'||effMode==='release_needs_check')?'추가 메모':'판단 근거'}: ${reason}`);
  lines.push(noteLine);
  if(hasSum){
    const r=rv.result;
    const bvLbl={needs_check:'추가 확인 필요',keep_blocking:'차단 유지 권장',downgrade_non_blocking:'비차단·해제 권장',false_positive:'오탐·해제 권장'}[bv]||'';
    const hdrParts=[];
    if(bvLbl&&(effMode==='hold_question'||effMode==='release_needs_check'||effMode==='release_override'||bv==='needs_check'||bv==='keep_blocking'))hdrParts.push(bvLbl);
    if(r.evidence_downgraded)hdrParts.push('자동 확인 전환');
    if(r.repro_status_label)hdrParts.push(r.repro_status_label);
    lines.push('', `> 코드 흐름 재검토 요약${hdrParts.length?' ('+hdrParts.join(' · ')+')':''}`);
    if(r.evidence_downgraded){
      const dgMap={no_checks:'검증 체크가 없어 확인 필요로 조정됨',unverified_evidence:'미확인 근거가 남아 확인 필요로 조정됨',all_code_citations_invalid:'제출된 코드 출처가 현재 커밋에서 검증되지 않아 확인 필요로 조정됨',no_verified_code_citation:'서버 검증된 실제 코드 출처가 없어 확인 필요로 조정됨'};
      lines.push(`> - 판정 주의 (자동 확인 전환): ${dgMap[r.evidence_downgrade_reason||'']||'근거 부족으로 확인 필요로 조정됨'} — 서버가 자동으로 '추가 확인 필요'로 조정했습니다(아래 요약 원문은 조정 전 초안일 수 있음).`);
    }
    if(r.summary)lines.push(`> - 결론: ${r.summary}`);
    if(r.author_context_analysis)lines.push(`> - 동작 원인 분석: ${r.author_context_analysis}`);
    if(r.blocking_rationale)lines.push(`> - 판단 사유: ${r.blocking_rationale}`);
    if(effMode!=='hold_question'&&effMode!=='release_needs_check'){
      if(r.decision_question)lines.push(`> - 추가 확인 질문: ${r.decision_question}`);
      if(r.verification_method)lines.push(`> - 확인 방법: ${r.verification_method}`);
    }
  }
  prevEl.textContent=lines.join('\n');
  prevEl.hidden=false;
}
async function submitForeignRelease(fid,btn){
  const form=document.getElementById('frelForm_'+fid);
  if(!form)return;
  const d=form.dataset||{};
  const mode=(document.getElementById('frelMode_'+fid)||{}).value||'release_non_blocking';
  const rv=_readyFindingReviewFor(fid);
  const bv=_foreignReviewVerdict(rv);
  const effMode=_effectiveForeignCommentMode(mode,bv);
  const reason=((document.getElementById('frelReason_'+fid)||{}).value||'').trim();
  const decision_question=((document.getElementById('frelQ_'+fid)||{}).value||'').trim();
  const verification_method=((document.getElementById('frelVer_'+fid)||{}).value||'').trim();
  const post_comment=(effMode==='hold_question')?true:Boolean((document.getElementById('frelPost_'+fid)||{}).checked);
  const sumEl=document.getElementById('frelRevSum_'+fid);
  const include_review_summary=Boolean(post_comment&&sumEl&&!sumEl.disabled&&sumEl.checked&&rv);
  if(effMode==='hold_question'){
    if(d.qurl&&d.qhead&&d.qhead===(d.head||'')){
      showToast('현재 커밋에 이미 확인 질문 댓글을 게시했습니다',false);
      return;
    }
    if(!decision_question&&!reason&&!include_review_summary){
      showToast('추가 확인 질문·메모를 입력하거나 코드 흐름 재검토 요약을 포함하세요',false);
      return;
    }
    const q=`내 승인 보류는 그대로 유지하고, GitHub PR에 추가 확인 질문 댓글${include_review_summary?' (재검토 요약 포함)':''}을 실제로 게시할까요?\n원 리뷰어의 GitHub 스레드와 이 인스턴스의 승인 차단은 유지됩니다.`;
    if(!confirm(q))return;
  }else{
    if(post_comment&&effMode==='release_override'&&!reason){
      showToast('재검토 판정이 차단 유지입니다. PR에 공유하려면 운영자 판단 근거를 직접 입력하세요',false);
      return;
    }
    if(post_comment&&effMode==='release_needs_check'&&!decision_question&&!reason&&!include_review_summary){
      showToast('추가 확인 질문·메모를 입력하거나 코드 흐름 재검토 요약을 포함하세요',false);
      return;
    }
    if(post_comment&&effMode==='release_non_blocking'&&!reason&&!include_review_summary){
      showToast('PR 공유 댓글을 올리려면 판단 근거를 입력하거나 코드 흐름 재검토 요약을 포함하세요',false);
      return;
    }
    let q='';
    if(post_comment){
      if(effMode==='release_override'){
        q=`🛑 재검토 판정이 차단 유지 권장입니다.\n그래도 로컬 승인 보류를 해제하고, 운영자 예외 판단 댓글${include_review_summary?' (재검토 요약 포함)':''}을 GitHub PR에 게시할까요?\n원 리뷰어의 GitHub 스레드는 그대로 남습니다.`;
      }else if(effMode==='release_needs_check'){
        q=`타 리뷰어 차단 지적의 로컬 승인 보류를 해제하고, GitHub PR에 판단 유보(추가 확인 필요 · 원 리뷰어 위임) 댓글${include_review_summary?' (재검토 요약 포함)':''}을 실제로 게시할까요?\n원 리뷰어의 GitHub 스레드는 그대로 남습니다.`;
      }else{
        const warnPfx=(bv==='needs_check')?'⚠️ 재검토 판정이 추가 확인 필요이지만 비차단 의견으로 공유합니다.\n\n':'';
        q=`${warnPfx}타 리뷰어 차단 지적의 로컬 승인 보류를 해제하고, GitHub PR에 보류 해제 및 근거 댓글${include_review_summary?' (재검토 요약 포함)':''}을 실제로 게시할까요?\n원 리뷰어의 GitHub 스레드는 그대로 남습니다.`;
      }
    }else{
      const warnPfx=(bv==='keep_blocking')?'🛑 주의: 최신 코드 흐름 재검토 판정은 차단 유지 필요입니다.\n\n':(bv==='needs_check'?'❓ 참고: 최신 코드 흐름 재검토 판정은 추가 확인 필요입니다.\n\n':'');
      q=`${warnPfx}다른 리뷰어가 올린 이 차단 지적을 로컬에서 수용(해제)할까요?\n코드 수정 확인이 아니라, 이 Lookout 인스턴스의 승인 차단에서만 제외합니다.`;
    }
    if(!confirm(q))return;
  }
  const payload={
    action:effMode==='hold_question'?'foreign_share_question':'operator_dismiss',
    finding_id:Number(fid),
    post_comment,
    comment_mode:effMode,
    reason,
    decision_question:(effMode==='hold_question'||effMode==='release_needs_check')?decision_question:'',
    verification_method:(effMode==='hold_question'||effMode==='release_needs_check')?verification_method:'',
    include_review_summary,
    force_publish_dryrun:post_comment,
  };
  if(d.cardId)payload.card_id=Number(d.cardId);
  if(d.head)payload.head_sha=d.head;
  if(d.status)payload.expected_status=d.status;
  if(d.cid!==undefined)payload.expected_comment_id=d.cid;
  if(d.updated!==undefined&&d.updated!=='')payload.expected_updated_at=Number(d.updated);
  if(btn)btn.disabled=true;
  let postedHoldQ=false;
  try{
    const r=await fetch('/api/finding-action',{method:'POST',headers:{'Content-Type':'application/json','X-Lookout-Action':'1'},body:JSON.stringify(payload)});
    const j=await r.json();
    if(!j.ok){
      const REJ={head_moved:'PR에 새 커밋이 올라와 처리하지 않았습니다 — 새 리뷰 카드에서 다시 확인하세요',newer_attempt:'같은 PR의 더 새 리뷰가 있어 처리하지 않았습니다',finding_changed:'그 사이 지적 상태가 바뀌어 처리하지 않았습니다 — 새로 고침 후 다시 확인하세요',card_changed:'그 사이 카드 상태가 바뀌어 처리하지 않았습니다',card_not_commented:'피드백 완료 카드에서만 처리할 수 있습니다',card_required:'대상 리뷰 카드를 확인할 수 없어 처리하지 않았습니다 — 새로 고침 후 다시 시도하세요',card_mismatch:'대상 리뷰 카드가 이 지적과 맞지 않아 처리하지 않았습니다',not_on_board:'이 카드에서 처리할 수 있는 지적이 아니어서 처리하지 않았습니다 — 새로 고침 후 다시 확인하세요',head_mismatch:'화면의 커밋과 카드의 커밋이 달라 처리하지 않았습니다 — 새로 고침 후 다시 확인하세요',pr_view_failed:'PR 상태를 확인할 수 없어 처리하지 않았습니다',pr_not_open:'열린(비draft) PR이 아니라 처리하지 않았습니다',reason_required:'차단 유지 판정 예외 해제·공유 시 운영자 판단 근거를 직접 입력하세요',not_foreign_finding:'타 리뷰어 중복 지적에만 사용할 수 있습니다',bad_comment_mode:'잘못된 공유 모드입니다'};
      showToast(REJ[j.reason]||'요청을 처리할 수 없습니다',false);
      return;
    }
    if(effMode==='hold_question'){
      if(j.comment_posted){
        postedHoldQ=true;
        showToast(`추가 확인 질문 댓글 게시 완료 — 내 승인 보류는 유지됩니다${j.review_summary_included?' (재검토 요약 포함)':''}`,false);
        closeM();
        load();
      }else{
        showToast(`확인 질문 댓글 미게시 (${esc(j.comment_error||'unknown')})`,false);
      }
      return;
    }
    let msg=j.transitioned?'로컬 해제됨 — 모든 차단 해소, LGTM/승인 단계로 이동합니다 ✅':'타 리뷰어 차단을 로컬에서 해제했습니다';
    if(post_comment){
      if(j.comment_posted)msg+=` · PR 공유 댓글 게시 완료${j.review_summary_included?' (재검토 요약 포함)':''}`;
      else msg+=` · 단, 공유 댓글 미게시 (${esc(j.comment_error||'unknown')})`;
    }
    showToast(msg,!!j.transitioned);
    closeM();
    load();
  }catch(e){showToast('요청 처리 중 오류가 발생했습니다',false);}
  finally{if(btn&&!postedHoldQ)btn.disabled=false;}
}
async function relaxPublishReply(reqId){
  if(!confirm('저장된 완화 응답 댓글을 GitHub PR에 실제로 게시할까요?'))return;
  const r=await fetch('/api/relax/publish-reply',{method:'POST',headers:{'Content-Type':'application/json','X-Lookout-Action':'1'},
    body:JSON.stringify({request_id:reqId,force_publish_dryrun:true})});
  const j=await r.json();
  if(!j.ok){showToast('게시 보류/실패: '+esc(j.reason||'unknown'),false);return;}
  showToast('완화 응답 댓글을 게시했습니다',false);
  await load();
  if(window._OPEN_RELAX_CARD)await loadRelaxPanel(window._OPEN_RELAX_CARD,false);
}
async function relaxReconcileReply(reqId){
  const r=await fetch('/api/relax/reconcile-reply',{method:'POST',headers:{'Content-Type':'application/json','X-Lookout-Action':'1'},
    body:JSON.stringify({request_id:reqId})});
  const j=await r.json();
  showToast(j.ok?('복구 결과: '+esc(j.reply_status||'')):('복구 실패: '+esc(j.reason||'')),false);
  await load();
  if(window._OPEN_RELAX_CARD)await loadRelaxPanel(window._OPEN_RELAX_CARD,false);
}
async function relaxClearMode(repo,pr,resumeTriage){
  const r=await fetch('/api/relax/clear-mode',{method:'POST',headers:{'Content-Type':'application/json','X-Lookout-Action':'1'},
    body:JSON.stringify({repo,pr,resume_triage:Boolean(resumeTriage)})});
  const j=await r.json();
  if(!j.ok){showToast('해제 실패: '+esc(j.reason||''),false);return;}
  showToast(resumeTriage?'완화 모드를 해제하고 대기 카드를 리뷰 대기열로 올렸습니다':'완화 모드를 해제했습니다',false);
  await load();
  if(window._OPEN_RELAX_CARD)await loadRelaxPanel(window._OPEN_RELAX_CARD,false);
}
function openFeedbackModal(f){
  closeDiag();
  const m=document.getElementById('modal');const rc=repoColor(f.repo);
  const badgeColor=f.unread?'#fbbf24':(f.acknowledged?'#4ade80':'#6b7688');
  const badgeText=f.unread?'미확인 피드백':(f.acknowledged?'확인 완료':'무반응');
  const af=Array.isArray(f.agent_feedback)?f.agent_feedback:[];
  const ghBtn=f.comment_url?`<a class="mgh" href="${escA(f.comment_url)}" target="_blank">원본 댓글 ↗</a>`:'';
  let html=`<div class="mhead">
    <div class="mhead-bar">
      <div class="mhead-l"><span class="repopill" style="${pill(rc)}"><span class="rdot" style="background:${rc}"></span>${esc(repoShort(f.repo))}</span><span class="mpr">#${f.pr}</span><span class="statuspill" style="${pill(badgeColor)}">${badgeText}</span></div>
      <div class="mhead-r">${ghBtn}<button type="button" class="mclose" title="닫기 (ESC)" onclick="closeM()">✕</button></div>
    </div>
    <h3>${esc(f.title)||'(제목없음)'}</h3>
    <div class="mmeta"><span>${esc(f.repo)}</span><span>·</span><span>card #${f.card_id}</span></div>
  </div>`;
  let fbBody='';
  if(af.length){
    fbBody+=`<div class="msec"><div class="lbl">에이전트 구조화 피드백 (${af.length}건)</div>`;
    af.forEach(item=>{
      const isEx=item.verdict==='excessive';
      fbBody+=`<div class="finding" style="border-left-color:${isEx?'#fb7185':'#4ade80'}">
        <div class="meta"><span class="sevtag" style="${pill(isEx?'#fb7185':'#4ade80')}">${isEx?'⚠️ 과도':'✅ 효과적'}</span>
        <code>${esc(item.rule)}</code>${item.url?`<a href="${escA(item.url)}" target="_blank" style="margin-left:auto">답글 열기 ↗</a>`:''}</div>
        <div class="pre">${esc(item.reason||'(사유 없음)')}</div></div>`;
    });
    fbBody+='</div>';
  }
  fbBody+=`<div class="msec"><div class="lbl">GitHub 반응 · 답글</div>
    <div class="msec-box"><div class="mchips">
      <span class="mchip">👍 ${f.up||0}</span><span class="mchip">👎 ${f.down||0}</span>
      <span class="mchip">😕 ${f.confused||0}</span><span class="mchip">💬 답글 ${f.replies||0}건</span>
    </div></div></div>`;
  const fbBtns=[];
  if(f.has_feedback){
    fbBtns.push(f.acknowledged
      ?`<button onclick="fbAction(event,'unack',${f.id})">미확인으로 되돌리기</button>`
      :`<button class="go" onclick="fbAction(event,'ack',${f.id})">✓ 확인 완료</button>`);
  }
  fbBtns.push(`<button onclick="closeM()">닫기</button>`);
  m.className='modal mflex';
  m.innerHTML=`${html}<div class="mbody">${fbBody}</div><div class="mfoot"><div class="mfoot-r">${fbBtns.join('')}</div></div>`;
  document.getElementById('ov').classList.add('show');
}
// The board poll only refreshes cards. Diagnostic polling owns this modal session.
const DIAG_STATUS={
  running:'분석 중', ready:'게시 초안 준비', failed:'분석 종료', posting:'게시 중',
  post_unknown:'게시 결과 미확인', posted:'게시 완료',
};
const DIAG_ERRORS={
  card_not_eligible:'현재 카드에서 진단을 시작할 수 없습니다.',
  card_not_current:'PR의 최신 커밋과 카드가 다릅니다. 보드를 새로 고침하세요.',
  model_unavailable:'선택한 모델과 실행 옵션의 사용 가능 여부를 확인하지 못했습니다.',
  diagnostic_active:'이 PR에 진행 중인 진단 또는 게시가 있습니다.',
  diagnostic_limit:'동시 진단 실행 한도에 도달했습니다.',
  diagnostic_post_busy:'이 진단의 게시 요청이 아직 진행 중입니다.',
  remote_unavailable:'GitHub에서 최신 PR 상태를 확인하지 못했습니다.',
  pr_not_publishable:'열린 상태의 초안이 아닌 PR에서만 게시할 수 있습니다.',
  silent:'저장소 정책으로 진단 댓글 게시가 제한됩니다.',
  post_paused:'긴급 게시 일시중지(Post Pause)가 켜져 있어 게시할 수 없습니다. 설정에서 일시중지를 해제한 뒤 다시 시도하세요.',
  dry_run_active:'Dry-run 정책이 적용 중입니다.',
  stale_head:'분석 이후 PR에 새 커밋이 올라왔습니다.',
  invalid_comment_body:'초안은 비밀 값 없이 최대 20줄과 3,000자로 작성하세요.',
  post_unknown:'게시 결과를 확인할 수 없습니다. 상태 확인 후 다시 진행하세요.',
  reconcile_unavailable:'GitHub에서 댓글을 조회하지 못했습니다.',
  reconcile_wait:'아직 게시된 댓글이 확인되지 않았습니다. 게시 시도 후 30초가 지나면 상태를 다시 확인하세요.',
  identity_unavailable:'게시 계정을 확인하지 못했습니다.',
  launch_failed:'진단 프로세스를 시작하지 못했습니다.',
  input_failed:'진단에 필요한 PR 자료를 수집하지 못했습니다.',
  analysis_failed:'진단 엔진 실행에 실패했습니다.',
  invalid_result:'모델 결과가 진단 형식을 만족하지 않았습니다.',
  artifact_write_failed:'진단 결과를 저장하지 못했습니다.',
  cancelled:'진단을 취소했습니다.',
  orphaned:'진단 프로세스가 종료됐거나 실행 기한이 지났습니다.',
};
const DIAG_ICON_PLAY='<svg viewBox="0 0 24 24" fill="currentColor" aria-hidden="true"><path d="M8 5.14v13.72a1 1 0 0 0 1.52.85l10.6-6.86a1 1 0 0 0 0-1.7L9.52 4.29A1 1 0 0 0 8 5.14z"/></svg>';
const DIAG_ICON_STOP='<svg viewBox="0 0 24 24" fill="currentColor" aria-hidden="true"><rect x="6" y="6" width="12" height="12" rx="2.2"/></svg>';
const DIAG_ICON_CHEV='<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.4" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><polyline points="6 9 12 15 18 9"/></svg>';
const DIAG_VISIBLE_RUNS=4;
let DIAG=null;
function stopDiagPoll(d){
  if(d&&d.timer!==null){clearInterval(d.timer);d.timer=null;}
}
function closeDiagRunMenu(){
  const m=diagNode('diagRunMenu');
  if(m)m.hidden=true;
}
function setDiagHistoryDisabled(disabled){
  const h=diagNode('diagHistory');
  if(h&&typeof h.querySelectorAll==='function'){
    for(const b of h.querySelectorAll('button'))b.disabled=disabled;
  }
}
function selectDiagRun(d,id){
  if(DIAG!==d||d.busy)return;
  closeDiagRunMenu();
  stopDiagPoll(d);
  resetDiagCancel(d);
  loadDiagnostic(d,Number(id),true);
}
function renderDiagHistory(d,entries,activeId){
  const host=diagNode('diagHistory');
  if(!host)return;
  const list=entries||[];
  host.hidden=!list.length;
  host.replaceChildren();
  if(!list.length)return;
  const shown=list.slice(0,DIAG_VISIBLE_RUNS);
  const rest=list.slice(DIAG_VISIBLE_RUNS);
  const seqOf=(entry,idx)=>entry.seq!=null?entry.seq:(list.length-idx);
  const makeChip=(entry,idx)=>{
    const seq=seqOf(entry,idx);
    const btn=document.createElement('button');
    btn.type='button';
    btn.className='diag-run-chip'+(entry.id===activeId?' on':'');
    const stLbl=DIAG_STATUS[entry.status]||entry.status;
    const sha=(entry.head_sha||'').slice(0,10);
    btn.title=`#${seq} · ${stLbl}${sha?' · '+sha:''}`;
    btn.setAttribute('aria-pressed',entry.id===activeId?'true':'false');
    btn.disabled=Boolean(d.busy);
    btn.innerHTML=`<span class="diag-dot st-${esc(entry.status||'failed')}" aria-hidden="true"></span><span>#${seq}</span>`;
    btn.onclick=(ev)=>{if(ev)ev.stopPropagation();selectDiagRun(d,entry.id);};
    return btn;
  };
  shown.forEach((entry,idx)=>host.appendChild(makeChip(entry,idx)));
  if(rest.length){
    const activeRestIdx=rest.findIndex(e=>e.id===activeId);
    const activeRest=activeRestIdx>=0?rest[activeRestIdx]:null;
    const activeRestSeq=activeRest?seqOf(activeRest,DIAG_VISIBLE_RUNS+activeRestIdx):null;
    const more=document.createElement('button');
    more.type='button';
    more.className='diag-run-chip diag-run-more'+(activeRest?' on':'');
    more.disabled=Boolean(d.busy);
    more.title=`이전 진단 ${rest.length}건 더보기`;
    more.innerHTML=activeRest
      ? `<span class="diag-dot st-${esc(activeRest.status||'failed')}" aria-hidden="true"></span><span>#${activeRestSeq}</span>${DIAG_ICON_CHEV}`
      : `<span>+${rest.length}</span>${DIAG_ICON_CHEV}`;
    const pop=document.createElement('div');
    pop.id='diagRunMenu';
    pop.className='diag-run-menu';
    pop.hidden=true;
    rest.forEach((entry,rIdx)=>{
      const seq=seqOf(entry,DIAG_VISIBLE_RUNS+rIdx);
      const row=document.createElement('button');
      row.type='button';
      row.className='diag-run-mi'+(entry.id===activeId?' on':'');
      const stLbl=DIAG_STATUS[entry.status]||entry.status;
      const sha=(entry.head_sha||'').slice(0,8);
      row.innerHTML=`<span class="diag-dot st-${esc(entry.status||'failed')}" aria-hidden="true"></span><span class="mi-id">#${seq}</span><span class="mi-st">${esc(stLbl)}</span><span class="mi-sha">${esc(sha)}</span>`;
      row.onclick=(ev)=>{if(ev)ev.stopPropagation();selectDiagRun(d,entry.id);};
      pop.appendChild(row);
    });
    more.onclick=(ev)=>{if(ev)ev.stopPropagation();pop.hidden=!pop.hidden;};
    host.appendChild(more);
    host.appendChild(pop);
  }
}
document.addEventListener('click',ev=>{
  const host=diagNode('diagHistory');
  if(!host||typeof host.contains!=='function'||!host.contains(ev.target))closeDiagRunMenu();
});
function resetDiagCancel(d){
  if(!d)return;
  if(d.cancelTimer!==null){clearTimeout(d.cancelTimer);d.cancelTimer=null;}
  d.cancelArmed=false;
  if(DIAG===d){
    const btn=diagNode('diagCancel');
    if(btn){
      btn.classList.remove('armed');
      btn.innerHTML=DIAG_ICON_STOP+'<span>진단 중단</span>';
      btn.title='진행 중인 리뷰 흐름 진단을 중단합니다';
    }
  }
}
function closeDiag(){stopDiagPoll(DIAG);resetDiagCancel(DIAG);closeDiagRunMenu();DIAG=null;}
function diagNode(id){return document.getElementById(id);}
function syncDiagFoot(){
  const foot=diagNode('diagFoot');
  if(!foot)return;
  const hasMsg=Boolean((diagNode('diagMessage')?.textContent||'').trim());
  const hasBtn=['diagPost','diagReconcile','diagLink'].some(id=>{
    const el=diagNode(id);return Boolean(el&&!el.hidden);
  });
  foot.hidden=!hasMsg&&!hasBtn;
}
function diagMessage(d,msg){
  if(DIAG===d&&diagNode('diagMessage')){
    diagNode('diagMessage').textContent=msg;
    syncDiagFoot();
  }
}
function diagError(d,code){diagMessage(d,Object.hasOwn(DIAG_ERRORS,code)?DIAG_ERRORS[code]:'진단 요청을 처리할 수 없습니다.');}
function diagPoll(d,active){
  if(!active){stopDiagPoll(d);return;}
  if(d.timer===null)d.timer=setInterval(()=>loadDiagnostic(d,d.id),2000);
}
function showDiagnostic(d,payload){
  if(DIAG!==d)return;
  const item=payload.diagnostic;
  d.id=item?item.id:null;
  d.status=item?item.status:'';
  const histList=payload.history||[];
  const hasHist=Boolean(histList.length);
  const activeId=item?item.id:null;
  const menu=JSON.stringify(histList)+'|'+String(activeId);
  if(menu!==d.history){
    renderDiagHistory(d,histList,activeId);
    d.history=menu;
  }
  const isRunning=d.status==='running';
  const isBusyState=['running','posting'].includes(d.status);
  const prog=diagNode('diagProg');
  if(prog){
    prog.hidden=!isRunning;
    if(isRunning){
      const p=item&&item.progress;
      const pct=Math.max(0,Math.min(100,Number(p&&p.pct!=null?p.pct:10)));
      const lbl=(p&&p.label)||'리뷰 흐름 진단 진행 중…';
      const elSec=Number(p&&p.elapsed_sec!=null?p.elapsed_sec:0);
      const mins=Math.floor(elSec/60), secs=String(elSec%60).padStart(2,'0');
      const modelTxt=[item&&item.head_sha?item.head_sha.slice(0,10):'',item&&(item.model||item.engine),item&&item.effort].filter(Boolean).join(' · ');
      const pLabel=diagNode('diagProgLabel');if(pLabel)pLabel.textContent=lbl;
      const pPct=diagNode('diagProgPct');if(pPct)pPct.textContent=pct+'%';
      const pFill=diagNode('diagProgFill');if(pFill)pFill.style.width=pct+'%';
      const pMeta=diagNode('diagProgMeta');if(pMeta)pMeta.textContent=`경과 ${mins}:${secs}`;
      const pModel=diagNode('diagProgModel');if(pModel)pModel.textContent=modelTxt;
    }
  }
  const state=diagNode('diagState');
  state.textContent=item?[item.head_sha?item.head_sha.slice(0,8):'',item.model||item.engine,item.effort,item.verdict].filter(Boolean).join(' · '):'';
  state.hidden=!state.textContent||isRunning;
  const empty=diagNode('diagEmpty');
  if(empty)empty.hidden=Boolean(item);
  const report=diagNode('diagReport');
  const draft=diagNode('diagDraft');
  const hasReport=Boolean(item&&item.report_md);
  const resultKey=hasReport?String(item.id):'';
  if(resultKey!==d.resultKey){
    report.innerHTML=hasReport?renderMiniMd(item.report_md):'';
    draft.value=item?(d.edits.get(item.id)??item.comment_draft??''):'';
    d.resultKey=resultKey;
  }
  report.hidden=!hasReport;
  const repSec=diagNode('diagReportSec');
  if(repSec){
    repSec.hidden=!hasReport&&(isRunning||!hasHist);
    if(hasReport)repSec.classList.remove('no-body');else repSec.classList.add('no-body');
  }
  draft.hidden=!item||!item.comment_draft||item.status==='posted';
  const draftSec=diagNode('diagDraftSec');
  if(draftSec)draftSec.hidden=draft.hidden;
  const canPost=Boolean(item&&item.status==='ready');
  draft.readOnly=!canPost;
  const startBtn=diagNode('diagStart');
  startBtn.hidden=isRunning;
  startBtn.disabled=d.busy||isBusyState;
  startBtn.innerHTML=DIAG_ICON_PLAY+'<span>진단 실행</span>';
  const engSel=diagNode('diagEngine');if(engSel)engSel.disabled=d.busy||isBusyState;
  const advChk=diagNode('diagAdvanced');if(advChk)advChk.disabled=d.busy||isBusyState;
  const cancelBtn=diagNode('diagCancel');
  if(!isRunning)resetDiagCancel(d);
  cancelBtn.hidden=!isRunning;
  cancelBtn.disabled=d.busy;
  if(isRunning&&!d.busy&&!d.cancelArmed){
    cancelBtn.classList.remove('armed');
    cancelBtn.innerHTML=DIAG_ICON_STOP+'<span>진단 중단</span>';
    cancelBtn.title='진행 중인 리뷰 흐름 진단을 중단합니다';
  }
  diagNode('diagPost').hidden=!canPost;
  diagNode('diagReconcile').hidden=!['posting','post_unknown'].includes(d.status);
  const link=diagNode('diagLink');
  const url=item&&item.posted_comment_url||'';
  link.hidden=d.status!=='posted'||!/^https:\/\/github\.com\/[\w.-]+\/[\w.-]+\/pull\/\d+#issuecomment-\d+$/.test(url);
  if(!link.hidden)link.href=url;
  if(item&&item.error)diagError(d,item.error);
  else diagMessage(d,'');
  syncDiagFoot();
  diagPoll(d,isRunning);
}
async function loadDiagnostic(d,id,select=false){
  if(DIAG!==d||(!select&&(d.loading||d.busy)))return;
  const request=++d.request;
  d.loading=true;
  try{
    const suffix=id?'id='+id:'card_id='+d.card.id;
    const r=await fetch('/api/diagnostic?'+suffix,{cache:'no-store'});
    const j=await r.json();
    if(DIAG!==d||request!==d.request)return;
    if(j.ok)showDiagnostic(d,j);else diagError(d,j.error);
  }catch(e){if(request===d.request)diagError(d,'remote_unavailable');}
  finally{if(request===d.request)d.loading=false;}
}
function openDiagnostic(ev,cardId){
  if(ev)ev.stopPropagation();
  const card=DATA.find(c=>c.id===cardId);
  if(!card)return;
  closeDiag();
  const d={card,id:null,status:'',resultKey:'',history:null,timer:null,cancelTimer:null,cancelArmed:false,
           request:0,busy:false,loading:false,edits:new Map()};
  DIAG=d;
  const modal=diagNode('modal');
  modal.className='modal mflex diagmodal';
  const prTag=card.repo&&card.pr!=null?`<span class="diag-repo">${esc(card.repo)} #${card.pr}</span>`:'';
  const headTag=card.head?`<code>${esc(card.head)}</code>`:'';
  const titleTag=card.title?`<span class="diag-title">${esc(card.title)}</span>`:'';
  const riskTags=(card.health_risks||[])
    .filter(r=>Object.hasOwn(PR_HEALTH_LABEL,r))
    .map(r=>`<span class="stag" style="${pill('#fbbf24')}">${PR_HEALTH_LABEL[r]}</span>`).join('');
  const hm=card.health_metrics||{};
  const mParts=[];
  if(hm.non_author_review_turns!=null)mParts.push(`리뷰 ${hm.non_author_review_turns}턴`);
  if(hm.non_merge_commits!=null)mParts.push(`커밋 ${hm.non_merge_commits}개`);
  if(hm.distinct_reviewers!=null)mParts.push(`리뷰어 ${hm.distinct_reviewers}명`);
  const metaTag=mParts.length?`<span class="diag-meta">${esc(mParts.join(' · '))}</span>`:'';
  const ctxHtml=[prTag,headTag,riskTags,metaTag].filter(Boolean).join('');
  const defDiagEng=(SETTINGS&&SETTINGS.overrides&&SETTINGS.overrides.diagnostic_default_engine)||'';
  const defDiagAdv=(SETTINGS&&SETTINGS.overrides&&SETTINGS.overrides.diagnostic_use_advanced_default!==undefined)?Boolean(SETTINGS.overrides.diagnostic_use_advanced_default):true;
  const diagEngSelOpts=[['','기본값'],['claude','Claude'],['codex','Codex'],['agy','Antigravity']]
    .map(([v,l])=>`<option value="${v}"${defDiagEng===v?' selected':''}>${l}</option>`).join('');
  modal.innerHTML=`<div class="mhead">
      <div class="mhead-simple"><h3>🔎 PR 리뷰 흐름 · 회귀 진단</h3><button type="button" class="mclose" title="닫기 (ESC)" onclick="closeM()" aria-label="닫기">✕</button></div>
      ${ctxHtml?`<div class="diag-ctx">${ctxHtml}</div>`:''}
      ${titleTag?`<div class="diag-ctx">${titleTag}</div>`:''}
    </div>
    <div class="mbody">
      <div class="diag-bar">
        <div class="diag-opts">
          <label class="diag-field">실행 엔진 <select class="diag-select" id="diagEngine">${diagEngSelOpts}</select></label>
          <span class="diag-sep" aria-hidden="true"></span>
          <label class="diag-sw"><input type="checkbox" id="diagAdvanced"${defDiagAdv?' checked':''}><span class="diag-track"><span class="diag-knob"></span></span><span class="diag-sw-lbl">고급 모델 우선</span></label>
        </div>
        <div class="diag-actions">
          <button class="diag-run" id="diagStart">${DIAG_ICON_PLAY}<span>진단 실행</span></button>
          <button class="diag-cancel" id="diagCancel" title="진행 중인 리뷰 흐름 진단을 중단합니다" hidden>${DIAG_ICON_STOP}<span>진단 중단</span></button>
        </div>
      </div>
      <div class="progbox" id="diagProg" hidden>
        <div class="proghead"><span class="diag-prog-title"><span class="spin" aria-hidden="true"></span><span id="diagProgLabel">리뷰 흐름 진단 진행 중…</span></span><span class="diag-pct" id="diagProgPct">0%</span></div>
        <div class="progbar"><div class="progfill" id="diagProgFill" style="width:0%"></div></div>
        <div class="progtime"><span id="diagProgMeta">경과 0:00</span><span id="diagProgModel"></span></div>
      </div>
      <div id="diagEmpty">아직 실행된 리뷰 흐름 진단이 없습니다. 위에서 엔진을 선택한 뒤 수동으로 진단을 실행하세요.<br>진단 결과와 댓글 초안을 먼저 확인·편집한 뒤 원할 때만 GitHub에 게시할 수 있습니다.</div>
      <div class="diag-sec" id="diagReportSec" hidden>
        <div class="diag-sec-head">
          <div class="diag-sec-left">
            <div class="diag-sec-title">진단 리포트</div>
            <div class="diag-runs" id="diagHistory" role="group" aria-label="이전 진단" hidden></div>
          </div>
          <span id="diagState" hidden></span>
        </div>
        <div class="tbody diag-sec-body" id="diagReport"></div>
      </div>
      <div class="diag-sec" id="diagDraftSec" hidden>
        <div class="diag-sec-head">
          <div class="diag-sec-title">GitHub PR 코멘트 초안</div>
          <span class="diag-sec-hint">게시 전 편집 가능</span>
        </div>
        <div class="diag-sec-body"><textarea id="diagDraft" rows="14" maxlength="3000" aria-label="게시할 진단 초안" hidden></textarea></div>
      </div>
    </div>
    <div class="mfoot diag-foot" id="diagFoot" hidden>
      <p id="diagMessage" role="status"></p>
      <div class="rdbtns">
        <a class="diag-link" id="diagLink" target="_blank" rel="noopener" hidden>GitHub 댓글 열기 ↗</a>
        <button class="diag-reconcile" id="diagReconcile" title="게시 도중 응답이 유실됐을 때 GitHub에 실제 댓글이 올라갔는지 확인해 상태를 복구합니다" hidden>게시 상태 확인</button>
        <button class="go" id="diagPost" hidden>코멘트 게시</button>
      </div>
    </div>`;
  diagNode('diagStart').onclick=()=>diagnosticAction(d,'start',{
    card_id:cardId,engine:diagNode('diagEngine').value,use_advanced:diagNode('diagAdvanced').checked,
  });
  diagNode('diagCancel').onclick=()=>{
    if(DIAG!==d||d.busy||d.status!=='running')return;
    const btn=diagNode('diagCancel');
    if(!d.cancelArmed){
      d.cancelArmed=true;
      btn.classList.add('armed');
      btn.innerHTML=DIAG_ICON_STOP+'<span>중단 확인</span>';
      btn.title='한 번 더 누르면 진행 중인 리뷰 흐름 진단을 즉시 중단합니다';
      d.cancelTimer=setTimeout(()=>resetDiagCancel(d),4000);
      return;
    }
    resetDiagCancel(d);
    diagnosticAction(d,'cancel',{diagnostic_id:d.id});
  };
  diagNode('diagPost').onclick=()=>{
    const body=diagNode('diagDraft').value;
    if(window.confirm('편집한 진단 초안을 GitHub PR에 게시할까요?'))
      diagnosticAction(d,'post',{diagnostic_id:d.id,comment_body:body});
  };
  diagNode('diagDraft').oninput=ev=>{if(d.id)d.edits.set(d.id,ev.target.value);};
  diagNode('diagReconcile').onclick=()=>diagnosticAction(d,'reconcile',{diagnostic_id:d.id});
  diagNode('ov').classList.add('show');
  loadDiagnostic(d,null,true);
}
async function diagnosticAction(d,action,data){
  if(DIAG!==d||d.busy)return;
  d.busy=true;
  d.request++;
  d.loading=false;
  const controls=['diagStart','diagCancel','diagPost','diagReconcile','diagDraft','diagEngine','diagAdvanced'].map(diagNode).filter(Boolean);
  for(const el of controls)el.disabled=true;
  setDiagHistoryDisabled(true);
  closeDiagRunMenu();
  if(action==='start'){
    const sb=diagNode('diagStart');if(sb)sb.innerHTML='<span class="diag-spin" aria-hidden="true"></span><span>시작 중…</span>';
  }else if(action==='cancel'){
    const cb=diagNode('diagCancel');if(cb)cb.innerHTML='<span class="diag-spin" aria-hidden="true"></span><span>중단 중…</span>';
  }else{
    diagMessage(d,'요청 처리 중…');
  }
  let reload=false;
  try{
    const call=async()=>{
      const response=await fetch('/api/diagnostic/'+action,{method:'POST',
        headers:{'Content-Type':'application/json','X-Lookout-Action':'1'},body:JSON.stringify(data)});
      return response.json();
    };
    let j=await call();
    while(DIAG===d&&action==='post'&&!j.ok){
      if(j.error==='stale_head'&&j.cur_head&&j.cur_head!==data.confirmed_remote_head&&
          window.confirm('최신 커밋 '+j.cur_head+'에 이전 커밋의 진단을 게시할까요?')){
        data.confirmed_remote_head=j.cur_head;
      }else if(j.error==='dry_run_active'&&!data.force_publish_dryrun&&
          window.confirm('Dry-run 설정이 적용 중입니다. GitHub에 실제로 게시할까요?')){
        data.force_publish_dryrun=true;
      }else break;
      if(DIAG!==d||diagNode('diagDraft').value!==data.comment_body)return;
      j=await call();
    }
    if(DIAG!==d)return;
    if(j.ok||j.error==='post_unknown'){
      if(action==='cancel'&&j.ok){
        d.id=null;
        showToast('리뷰 흐름 진단을 중단했습니다',false);
      }else{
        d.id=j.id||d.id;
      }
      reload=true;
    }else diagError(d,j.error);
  }catch(e){diagError(d,'remote_unavailable');}
  finally{
    if(DIAG===d){
      d.busy=false;
      for(const el of controls)el.disabled=false;
      setDiagHistoryDisabled(false);
      const busyState=['running','posting'].includes(d.status);
      diagNode('diagStart').disabled=busyState;
      const engSel=diagNode('diagEngine');if(engSel)engSel.disabled=busyState;
      const advChk=diagNode('diagAdvanced');if(advChk)advChk.disabled=busyState;
      if(reload)await loadDiagnostic(d,d.id,true);
      else{
        const sb=diagNode('diagStart');if(sb)sb.innerHTML=DIAG_ICON_PLAY+'<span>진단 실행</span>';
        resetDiagCancel(d);
      }
    }
  }
}
function closeM(){clearDigestTimer();window._OPEN_MODAL_CARD=null;window._OPEN_COPY_FINDINGS=null;window._DIGEST_AUTO_EXPAND_CARD_ID=null;clearRelaxReviewTimer();if(typeof closeGuidelinesModal==='function')closeGuidelinesModal();window._OPEN_DIGEST_CARD=null;window._OPEN_DIGEST_ID=null;window._OPEN_RELAX_CARD=null;closeDiag();closeSplitMenu();document.getElementById('ov').classList.remove('show')}
document.getElementById('ov').onclick=e=>{if(e.target.id==='ov')closeM()};
const ACT_MSG={start:'대기열에 등록됨 — 곧 리뷰를 시작합니다 ⏳',rereview:'재 리뷰 대기열에 등록됨 — 곧 분석을 시작합니다 🔄',gap_lens_rereview:'대상 쟁점 집중 렌즈 재리뷰 대기열 등록됨 — 곧 정밀 추적을 시작합니다 🎯',unblock:'승인 요청 확인 중 ✅',ignore:'목록에서 제외됨',stop:'리뷰 중단됨 🛑',drain_coverage:'남은 파일 이어서 리뷰 대기열 등록 🔍',override_partial_review:'부분검토 통과 처리됨 🔓',override_sync_human_check:'동기화 사람확인 완료 처리됨 ✅'};
function buildApprovePerspectiveDraft(c){
  const fg=(c&&c.foreign_gap)||{};
  const glr=fg.gap_lens_resolution||{};
  const outcomes=Array.isArray(glr.outcomes)?glr.outcomes:[];
  const lines=['- **참고 검증 관점** (이슈 여부 확인 참고 · 수정 전 검토 제안):'];
  if(outcomes.length){
    outcomes.slice(0,2).forEach(o=>{
      const loc=o.file?(o.line?`${o.file}:${o.line}`:o.file):'';
      const why=String(o.rationale||o.title||'').replace(/@([A-Za-z0-9_-]+)/g,'`$1`').trim();
      if(loc&&why)lines.push(`  - \`${loc}\` — ${why}`);
      else if(why)lines.push(`  - ${why}`);
      const chk=String(o.residual_check||'').replace(/@([A-Za-z0-9_-]+)/g,'`$1`').trim();
      if(chk)lines.push(`  - 확인해 볼 점: ${chk}`);
    });
  }else{
    lines.push('  - `파일:행` — 제 기준 검토에서 확인한 기존 가드·정상 흐름 근거를 1줄로 적어주세요.');
    lines.push('  - 확인해 볼 점: 수정 전에 위 경로가 실제로 도달하는지 함께 확인해 보시면 불필요한 회귀를 줄이는 데 도움이 될 것 같습니다.');
  }
  lines.push('  - 제 기준에서는 위 관점으로 승인했으며, 실제 이슈 여부와 최종 반영 판단은 작성자·원 리뷰어 확인에 맡깁니다.');
  return lines.join('\n');
}
function reviewTarget(id){
  return window._OPEN_MODAL_CARD?.id===id&&document.getElementById('ov')?.classList.contains('show')
    ?window._OPEN_MODAL_CARD:DATA.find(c=>c.id===id);
}
async function postReviewAction(c,action,extra={}){
  const response=await fetch('/api/action',{method:'POST',headers:{'Content-Type':'application/json','X-Lookout-Action':'1'},
    body:JSON.stringify({action,card_id:c.id,head_sha:c.review_head,...extra})});
  return response.json();
}
async function checkReviewPost(e,id){
  e.stopPropagation();
  const c=reviewTarget(id);
  if(!c)return;
  try{
    let result=await postReviewAction(c,'review_check');
    if(result.not_found&&confirm('GitHub에서 게시 결과를 찾지 못했습니다. PR에서 미게시 상태를 직접 확인한 경우에만 대기로 되돌리세요. 다시 전송하거나 승인하지 않습니다.')){
      result=await postReviewAction(c,'review_reset');
    }
    showToast(result.ok?(result.mode==='reset'?'승인 대기로 돌아갔습니다.':'코멘트 게시를 확인했습니다.'):esc(result.reason),false);
  }catch{showToast('게시 결과를 조회하지 못했습니다.',false)}
  closeM();load();
}
const submittingGates=new Set();
async function submitGate(e,id,mode){
  e.stopPropagation();
  closeSplitMenu();
  const c=reviewTarget(id),plan=c?.review_submission;
  if(!plan||submittingGates.has(id))return;
  const approve=mode==='approve';
  let note='';
  if(approve){
    if(!plan.can_approve)return;
    const warning=buildApproveConfirmMsg(c);
    if(!confirm(plan.approval_dry_run?'승인 시뮬레이션을 진행할까요?':(warning||'GitHub 승인을 제출할까요? 내 승인으로 머지 조건이 충족될 수 있습니다.')))return;
    if(document.getElementById('apNoteChk_'+id)?.checked)note=document.getElementById('apNoteTxt_'+id)?.value||'';
  }else if(mode!=='comment'||plan.after_comment||plan.comment_disabled)return;
  submittingGates.add(id);
  try{
    const result=await postReviewAction(c,approve?'review_approve':'review_comment',{
      revision:plan.revision,note,confirm_approval:approve});
    if(!result.ok){
      if(approve&&result.held){
        closeM();
        showToast(result.reason?'승인 보류 — '+esc(result.reason)+(result.review_restored?' · 리뷰 카드로 돌아갔습니다':' · 승인 근거 리뷰를 확인할 수 없어 게이트는 승인 대기(보류)에 머뭅니다 — 재 리뷰가 필요합니다'):'승인할 수 없습니다 — 게이트 상태를 확인하세요',false);
        return;
      }
      throw new Error(result.reason||'게시 상태를 확인하세요.');
    }
    closeM();
    showToast(approve?'승인 요청을 접수했습니다.':'코멘트만 게시했습니다.',false);
  }catch(err){
    showToast(esc(err.message)+' 카드 상태를 확인하세요.',false);
  }finally{
    submittingGates.delete(id);
    load();
  }
}

function mergeApproveBodyWithNote(baseBody,note){
  const clean=String(note||'').trim().replace(/(?<![\w`])@([A-Za-z0-9](?:[A-Za-z0-9_-]{0,38}))/g,'`$1`');
  if(!clean)return baseBody||'';
  const base=String(baseBody||'');
  const sigIdx=base.lastIndexOf('\n<sub>');
  if(sigIdx>0)return base.slice(0,sigIdx)+'\n\n'+clean+base.slice(sigIdx);
  return base+(base?'\n\n':'')+clean;
}
function toggleApproveNoteBox(cardId){
  const chk=document.getElementById('apNoteChk_'+cardId);
  const ed=document.getElementById('apNoteEditor_'+cardId);
  if(ed)ed.hidden=!(chk&&chk.checked);
  updateApprovePreview(cardId);
}
function updateApprovePreview(cardId){
  const chk=document.getElementById('apNoteChk_'+cardId);
  const txt=document.getElementById('apNoteTxt_'+cardId);
  const box=document.getElementById('apPreviewBody_'+cardId);
  const wrap=document.getElementById('apPreviewWrap_'+cardId);
  if(!box)return;
  const note=(chk&&chk.checked&&txt)?txt.value:'';
  const merged=mergeApproveBodyWithNote(window._OPEN_APPROVE_BASE_BODY||'',note);
  box.innerHTML=renderApprovalPreview(merged);
  if(wrap&&chk&&chk.checked)wrap.classList.add('open');
}
async function act(e,action,id,engine,tier,digestId){e.stopPropagation();
  if(action==='start'){
    const startCard=(window._OPEN_DIGEST_CARD&&window._OPEN_DIGEST_CARD.id===id)
      ?window._OPEN_DIGEST_CARD
      :(Array.isArray(DATA)?DATA.find(x=>x&&x.id===id):null);
    const smsg=buildStartConfirmMsg(startCard);
    if(smsg&&!confirm(smsg))return;
  }
  let approveNote=null;
  if(action==='unblock'){
    const targetCard=(window._OPEN_DIGEST_CARD&&window._OPEN_DIGEST_CARD.id===id)
      ?window._OPEN_DIGEST_CARD
      :(Array.isArray(DATA)?DATA.find(x=>x&&x.id===id):null);
    const chk=document.getElementById('apNoteChk_'+id);
    const txt=document.getElementById('apNoteTxt_'+id);
    if(chk&&chk.checked&&txt&&txt.value.trim())approveNote=txt.value.trim();
    else approveNote='';
    const cmsg=buildApproveConfirmMsg(targetCard);
    if(cmsg&&!confirm(cmsg))return;
  }
  showToast(ACT_MSG[action]||'처리됨', action!=='ignore');
  let j={};
  try{
    const body=engine?{action,card_id:id,engine}:{action,card_id:id};
    if(engine&&tier)body.model_tier=tier;
    if(digestId!=null&&Number(digestId)>0)body.digest_id=Number(digestId);
    if(action==='unblock'&&approveNote!==null)body.approve_note=approveNote;
    const r=await fetch('/api/action',{method:'POST',headers:{'Content-Type':'application/json','X-Lookout-Action':'1'},body:JSON.stringify(body)});
    j=await r.json();
  }catch(err){}
  if(action==='unblock'&&j&&j.ok===false)
    showToast(j.reason?'승인 보류 — '+esc(j.reason)+(j.review_restored?' · 리뷰 카드로 돌아갔습니다':' · 승인 근거 리뷰를 확인할 수 없어 게이트는 승인 대기(보류)에 머뭅니다 — 재 리뷰가 필요합니다'):'승인할 수 없습니다 — 게이트 상태를 확인하세요',false);
  if(['start','rereview','gap_lens_rereview','drain_coverage','override_partial_review','override_sync_human_check'].includes(action)&&j&&j.ok===false)
    showToast(action==='gap_lens_rereview'?'집중 렌즈 재리뷰를 시작할 수 없습니다 — 최신 통과 간극 대조의 대상 쟁점·PR 상태를 확인하세요':(action==='rereview'||action==='drain_coverage'?'요청을 시작할 수 없습니다 — PR/head 상태를 확인하세요':action==='start'?'시작할 수 없습니다 — '+(engine?engReason(engine)||'엔진 상태 확인':'엔진 상태 확인'):'상태를 변경할 수 없습니다 — 카드 상태를 확인하세요'),false);
  closeM();load();}
function showToast(msg,spin){
  let t=document.getElementById('toast');
  if(!t){t=document.createElement('div');t.id='toast';t.className='toast';document.body.appendChild(t);}
  t.innerHTML=(spin?'<span class="spin"></span>':'')+msg;
  t.classList.add('show');clearTimeout(window._tt);
  window._tt=setTimeout(()=>t.classList.remove('show'),2600);
}
function stopReview(e,id){e.stopPropagation();
  if(confirm('진행 중인 리뷰를 중단할까요? (분석을 종료하고 목록에서 제외합니다)'))act(e,'stop',id);}
function startGapLensRereview(e,id,digestId,count){e.stopPropagation();
  const n=Math.max(1,Number(count||1));
  const msg=`PR 전체를 다시 훑지 않고, 통과 간극의 대상 쟁점 ${n}건만 집중 렌즈(심층 · 타 계열 우선)로 워크트리 끝까지 정밀 재검토할까요?\n\n- 차단 확정 시: 타 리뷰어 원 댓글 링크 참조 안내 후 피드백 완료로 전환\n- 비차단·오탐 확정 시: 현재 커밋에서 집중 재검토 완료로 종결 (승인 대기 루프 종료)`;
  if(confirm(msg))act(e,'gap_lens_rereview',id,null,null,digestId);}
function reReview(e,id,kind,status){e.stopPropagation();
  if(kind==='approve'&&['approve_blocked','done'].includes(status)){
    const cObj=(window._OPEN_DIGEST_CARD&&window._OPEN_DIGEST_CARD.id===id)
      ?window._OPEN_DIGEST_CARD
      :(Array.isArray(DATA)?DATA.find(x=>x&&x.id===id):null);
    const fg=cObj&&cObj.foreign_gap;
    const pgd=fg&&fg.pass_gap_digest;
    const glrActive=Boolean(fg&&fg.gap_lens_resolution&&fg.gap_lens_resolution.active);
    const focusN=(pgd&&!pgd.stale_head&&!pgd.stale_activity)?(pgd.focus_count??(Number(pgd.missed_count||0)+Number(pgd.needs_check_count||0))):0;
    if(!glrActive&&focusN>0){
      const promptFocus=`최신 통과 간극 대조에 미해결 대상 쟁점 ${focusN}건이 있습니다.\n\n[확인] 🎯 대상 쟁점 ${focusN}건만 집중 렌즈 재리뷰 (권장 — 심층 타 계열 우선)\n[취소] 다음 창에서 전체 PR 재리뷰 선택`;
      if(confirm(promptFocus)){act(e,'gap_lens_rereview',id,null,null,pgd.id||0);return;}
    }
  }
  const msg=(kind==='review'&&status==='commented')
    ?'커밋 변경 없이 현재 head를 다시 리뷰할까요?\n피드백 완료 상태의 재리뷰 결과는 GitHub에 자동 게시되지 않고 dry-run 초안으로 저장됩니다. 확인 후 "💬 dry-run 게시"로 올릴 수 있습니다.'
    :'커밋 변경 없이 현재 head를 다시 리뷰할까요? 기존 승인 대기 게이트는 취소됩니다.';
  if(confirm(msg))act(e,'rereview',id);}
function ignoreCard(e,id){e.stopPropagation();
  if(confirm('현재 커밋을 목록에서 숨길까요?\n(리뷰하지 않으며, 작성자가 새 커밋을 push하면 자동으로 다시 나타납니다.)'))act(e,'ignore',id);}
function publishDryRun(e,id){e.stopPropagation();
  if(confirm('dry-run 댓글을 실제 GitHub PR 댓글로 게시할까요?'))act(e,'publish_dryrun',id);}
function drainCoverage(e,id,engine){e.stopPropagation();
  if(confirm('남은 미검토 프로덕션 파일을 이어서 리뷰할까요?'))act(e,'drain_coverage',id,engine);}
function overridePartialReview(e,id){e.stopPropagation();
  if(confirm('현재 미검토 프로덕션 파일들의 검토를 생략하고 부분검토 통과 처리할까요?'))act(e,'override_partial_review',id);}
function overrideSyncCheck(e,id){e.stopPropagation();
  if(confirm('이 sync/릴리즈 PR의 사람 확인을 완료하고 LGTM 차단을 해제할까요?'))act(e,'override_sync_human_check',id);}
function buildFindingVerifyPrompt(c,items){
  const list=Array.isArray(items)?items.filter(Boolean):[];
  if(!list.length)return '';
  const single=list.length===1;
  const sevKoMap={critical:'치명',high:'높음',medium:'보통',low:'낮음',blocking:'차단','should-fix':'수정 권장',nit:'참고'};
  const confKoMap={high:'높음',medium:'보통',low:'낮음'};
  const lines=[
    single
      ?'아래 코드 리뷰 지적이 실제 코드 기준으로 사실인지 정밀 검증해 주세요.'
      :`아래 코드 리뷰 지적 ${list.length}건이 실제 코드 기준으로 사실인지 항목별로 정밀 검증해 주세요.`,
    '- 실제 파일·호출 경로·설정·기존 동작을 직접 확인해 사실 여부(유효 / 오탐 / 과도한 지적)와 차단/비차단 타당성을 코드 근거(파일:라인)와 함께 판단해 주세요.',
    '- 지적이 사실이라면 최소 수정 방안을, 오탐이거나 의도된 동작이라면 반증 근거를 정리해 주세요.',
    '',
  ];
  if(c){
    const headTxt=c.head_sha?String(c.head_sha).slice(0,10):(c.head||'');
    const prRef=(c.repo&&c.pr)?`${c.repo}#${c.pr}`:(c.pr?`#${c.pr}`:'');
    if(prRef||c.title)lines.push(`PR: ${prRef}${headTxt?` (head: \`${headTxt}\`)`:''}${c.title?` — ${c.title}`:''}`);
    if(c.url)lines.push(`URL: ${c.url}`);
    lines.push('');
  }
  list.forEach((f,idx)=>{
    const bl=f.blocking_level==='non_blocking'?'비차단':(f.blocking_level==='nit'?'참고':'차단');
    const sev=sevKoMap[f.severity]||f.severity||'';
    const conf=confKoMap[f.confidence]||f.confidence||'';
    const loc=f.file?`${f.file}${f.line?`:${f.line}`:''}`:'';
    const prefix=single?'':`${idx+1}. `;
    const tag=sev?`[${bl} · ${sev}]`:`[${bl}]`;
    lines.push(`### ${prefix}${tag} ${f.title||'(제목 없음)'}`);
    if(loc)lines.push(`- 위치: \`${loc}\``);
    const metaBits=[bl];
    if(sev)metaBits.push(`심각도: ${sev}`);
    if(conf)metaBits.push(`확신도: ${conf}`);
    lines.push(`- 구분: ${metaBits.join(' · ')}`);
    if(f.comment_id==='exists'||f.foreign){
      const who=f.foreign_reviewer?` (@${String(f.foreign_reviewer).replace(/^@+/,'')})`:'';
      const furl=(typeof f.foreign_comment_url==='string'&&f.foreign_comment_url)?` · ${f.foreign_comment_url}`:'';
      lines.push(`- 출처: 타 리뷰어 중복 지적${who}${furl}`);
    }else if(typeof f.comment_id==='string'&&/^https:\/\/github\.com\//.test(f.comment_id)){
      lines.push(`- 원 댓글: ${f.comment_id}`);
    }
    if(f.demoted_from==='blocking'&&f.demote_reason){
      lines.push(`- 비차단 전환 사유: ${f.demote_reason}`);
    }
    if(f.problem){
      lines.push('- 문제:');
      String(f.problem).trim().split('\n').forEach(l=>lines.push(`  ${l}`));
    }
    if(f.fix){
      lines.push('- 제안:');
      String(f.fix).trim().split('\n').forEach(l=>lines.push(`  ${l}`));
    }
    if(f.exit_criteria){
      lines.push(`- 종료 조건: ${String(f.exit_criteria).trim()}`);
    }
    if(f.decision_evidence&&(f.status==='dismiss_pending'||f.status==='defer_pending')){
      lines.push('- 작성자 답변:');
      String(f.decision_evidence).trim().split('\n').forEach(l=>lines.push(`  ${l}`));
    }
    if(idx<list.length-1)lines.push('');
  });
  return lines.join('\n').trim()+'\n';
}
async function copyTextWithFallback(text){
  if(!text)return false;
  let ok=false;
  if(navigator.clipboard&&navigator.clipboard.writeText){
    try{await navigator.clipboard.writeText(text);ok=true;}catch(e){}
  }
  if(!ok){
    const ta=document.createElement('textarea');
    ta.value=text;
    ta.setAttribute('readonly','');
    ta.style.position='fixed';ta.style.top='-9999px';ta.style.left='-9999px';
    document.body.appendChild(ta);ta.select();
    try{ok=document.execCommand('copy');}catch(e){}
    ta.remove();
  }
  return ok;
}
function _flashCopiedBtn(btn){
  if(!btn)return;
  const orig=btn.dataset.origLbl||btn.textContent;
  btn.dataset.origLbl=orig;
  btn.textContent='✓ 복사됨';
  clearTimeout(btn._copyTimer);
  btn._copyTimer=setTimeout(()=>{btn.textContent=orig;},1300);
}
async function copyFindingItem(e,fid,btn){
  if(e)e.stopPropagation();
  const c=window._OPEN_MODAL_CARD;
  const f=c&&Array.isArray(c.findings)?c.findings.find(x=>Number(x.id)===Number(fid)):null;
  if(!f){showToast('복사할 지적을 찾을 수 없습니다',false);return;}
  const text=buildFindingVerifyPrompt(c,[f]);
  const ok=await copyTextWithFallback(text);
  if(ok)_flashCopiedBtn(btn);
  showToast(ok?'지적 검증 프롬프트가 복사되었습니다':'클립보드 복사 실패',false);
}
async function copyAllFindings(e,btn){
  if(e)e.stopPropagation();
  const c=window._OPEN_MODAL_CARD;
  const items=Array.isArray(window._OPEN_COPY_FINDINGS)?window._OPEN_COPY_FINDINGS:[];
  if(!items.length){showToast('복사할 열린 지적이 없습니다',false);return;}
  const text=buildFindingVerifyPrompt(c,items);
  const ok=await copyTextWithFallback(text);
  if(ok)_flashCopiedBtn(btn);
  showToast(ok?`지적 ${items.length}건의 검증 프롬프트가 복사되었습니다`:'클립보드 복사 실패',false);
}
// F9: finding 결정 버튼은 인라인 onclick 문자열 대신 data-* 속성 + 위임 리스너로 연결한다.
function fadAttrs(f,c,action,foreign,grp){
  return `data-fad="${escA(action)}" data-finding-id="${escA(String(f.id))}" data-card-id="${escA(String(c.id))}" data-head="${escA(c.head_sha||'')}" data-status="${escA(f.status||'')}" data-cid="${escA(f.comment_id==null?'':String(f.comment_id))}" data-updated="${escA(f.updated_at==null?'':String(f.updated_at))}" data-bl="${escA(f.blocking_level||'')}" data-foreign="${foreign?1:0}" data-grp="${escA(grp||'')}"`;
}
document.addEventListener('click',e=>{
  const b=e.target&&e.target.closest?e.target.closest('[data-fad]'):null;
  if(!b)return;
  const d=b.dataset;
  acceptAuthorDecision(e,Number(d.findingId),d.fad,Number(d.cardId),d.head,d.status,d.foreign==='1',d.cid,d.updated,d.grp||'',d.bl||'');
});
async function acceptAuthorDecision(e,id,action,cardId,head,status,foreign,cid,updated,grp,bl){e.stopPropagation();
  const isNbDel=action==='dismiss_non_blocking';
  const isRestore=action==='restore_finding';
  const isWdr=action==='operator_dismiss';
  const isPostedUrl=typeof cid==='string'&&(/^https:\/\/github\.com\//.test(cid)||cid==='posted');
  let q='';
  if(isRestore){
    const isNb=(bl==='non_blocking'||bl==='nit');
    const curCard=window._OPEN_MODAL_CARD;
    if(!isNb&&curCard&&curCard.kind==='approve'){
      q='철회된 이 차단 지적을 되돌릴까요?\n활성 차단 지적으로 복원되며, 승인 대기가 보류되고 리뷰 카드로 돌아갑니다.';
    }else if(isNb){
      q='삭제·철회된 이 비차단 지적을 되돌릴까요?\n활성 목록과 승인·게시 예정 댓글에 다시 포함됩니다.';
    }else{
      q='철회된 이 차단 지적을 다시 활성 목록으로 되돌릴까요?';
    }
  }else if(isNbDel){
    q=foreign
      ?'이 타 리뷰어 중복 비차단 지적을 삭제할까요?\n원 리뷰어의 GitHub 댓글은 그대로 남고, 대시보드 활성 목록에서만 제외됩니다.'
      :(isPostedUrl
        ?'이 비차단 지적을 목록에서 삭제할까요?\n이미 GitHub에 게시된 댓글은 그대로 남고, 대시보드 활성 목록에서만 제외됩니다.'
        :'이 비차단 지적을 삭제할까요?\n승인·게시 예정 댓글과 지적 목록에서 제외됩니다.');
  }else{
    const fBv=foreign?_foreignReviewVerdict(_readyFindingReviewFor(id)):'';
    const fWarn=fBv==='keep_blocking'?'🛑 주의: 최신 코드 흐름 재검토 판정은 차단 유지 필요입니다.\n\n':(fBv==='needs_check'?'❓ 참고: 최신 코드 흐름 재검토 판정은 추가 확인 필요입니다.\n\n':'');
    q=foreign
      ?`${fWarn}다른 리뷰어가 올린 이 차단 지적을 로컬에서 수용(해제)할까요?\n코드 수정 확인이 아니라, 이 Lookout 인스턴스의 승인 차단에서만 제외합니다. 원 리뷰어의 GitHub 스레드는 그대로 남습니다.`
      :(isWdr?'이 의견을 철회할까요? 철회된 의견은 더 이상 머지(LGTM)를 막지 않습니다.':'작성자의 답변을 수용할까요? 이 코멘트는 더 이상 머지(LGTM)를 막지 않습니다.');
  }
  if(!confirm(q))return;
  const payload={action,finding_id:id};
  if(cardId)payload.card_id=cardId;
  if(head)payload.head_sha=head;
  if(status)payload.expected_status=status;
  if(cid!==undefined)payload.expected_comment_id=cid;
  if(updated!==undefined&&updated!=='')payload.expected_updated_at=Number(updated);
  const r=await fetch('/api/finding-action',{method:'POST',headers:{'Content-Type':'application/json','X-Lookout-Action':'1'},body:JSON.stringify(payload)});
  const j=await r.json();
  const verb=isRestore?'되돌림':(isNbDel?'삭제됨':(foreign?'로컬 해제됨':(isWdr?'철회됨':'수용됨')));
  const REJ={head_moved:'PR에 새 커밋이 올라와 처리하지 않았습니다 — 새 리뷰 카드에서 다시 확인하세요',newer_attempt:'같은 PR의 더 새 리뷰가 있어 처리하지 않았습니다',finding_changed:'그 사이 지적 상태가 바뀌어 처리하지 않았습니다 — 새로 고침 후 다시 확인하세요',card_changed:'그 사이 카드 상태가 바뀌어 처리하지 않았습니다',card_not_commented:'피드백 완료 카드에서만 처리할 수 있습니다',card_not_editable:'현재 카드 상태에서는 이 작업을 수행할 수 없습니다',not_non_blocking:'비차단 지적만 삭제할 수 있습니다',finding_in_flight:'댓글 전송이 진행 중이라 처리할 수 없습니다 — 잠시 후 다시 시도하세요',database_locked:'DB가 사용 중이라 처리하지 못했습니다 — 잠시 후 다시 시도하세요',card_required:'대상 리뷰 카드를 확인할 수 없어 처리하지 않았습니다 — 새로 고침 후 다시 시도하세요',card_mismatch:'대상 리뷰 카드가 이 지적과 맞지 않아 처리하지 않았습니다',not_on_board:'이 카드에서 처리할 수 있는 지적이 아니어서 처리하지 않았습니다 — 새로 고침 후 다시 확인하세요',head_mismatch:'화면의 커밋과 카드의 커밋이 달라 처리하지 않았습니다 — 새로 고침 후 다시 확인하세요',pr_view_failed:'PR 상태를 확인할 수 없어 처리하지 않았습니다',pr_not_open:'열린(비draft) PR이 아니라 처리하지 않았습니다'};
  let msg=REJ[j.reason]||(isRestore?'되돌릴 수 없습니다':(isNbDel?'비차단 지적을 삭제할 수 없습니다':(foreign?'로컬 해제할 수 없습니다':(isWdr?'철회할 수 없습니다':'수용할 수 없습니다'))));
  if(isRestore){
    if(j.ok){
      if(j.revived_card_id)msg='차단 지적이 되돌려졌습니다 — 승인 대기가 보류되고 리뷰 카드로 돌아갑니다';
      else if(j.is_non_blocking)msg='비차단 지적이 되돌려졌습니다 — 승인·게시 예정 댓글과 목록에 복원됨';
      else msg='철회된 차단 지적이 되돌려졌습니다';
    }
    showToast(msg,false);
    await load();
    const targetId=j.revived_card_id||cardId;
    const updatedCard=DATA.find(x=>Number(x.id)===Number(targetId));
    if(updatedCard&&document.getElementById('ov').classList.contains('show'))openModal(updatedCard,grp||'ours');
    else closeM();
    return;
  }
  if(isNbDel){
    if(j.ok){
      msg=j.was_posted
        ?'비차단 지적이 목록에서 삭제되었습니다 (기존 GitHub 댓글은 유지)'
        :'비차단 지적이 삭제되었습니다 — 승인·게시 예정 댓글에서 제외됨';
    }
    showToast(msg,false);
    await load();
    const updatedCard=DATA.find(x=>Number(x.id)===Number(cardId));
    if(updatedCard&&document.getElementById('ov').classList.contains('show'))openModal(updatedCard,grp||'ours');
    else closeM();
    return;
  }
  if(j.ok){
    const rest=[];
    if(j.remaining_open_blocking>0)rest.push(`내 미해결 차단 ${j.remaining_open_blocking}건`);
    if(j.remaining_foreign_blocking>0)rest.push(`타 리뷰어 차단 ${j.remaining_foreign_blocking}건`);
    if(j.remaining_pending_blocking>0)rest.push(`답변 확인 대기 ${j.remaining_pending_blocking}건`);
    if(j.transitioned)msg=`${verb} — 모든 차단 해소, LGTM/승인 단계로 이동합니다 ✅`;
    else if(rest.length)msg=`${verb} — 남은 차단(${rest.join(' · ')})이 있어 피드백 완료 유지`;
    else if((j.remaining_blockers||[]).length)msg=`${verb} — 남은 LGTM 차단 사유: ${j.remaining_blockers.map(b=>BLK_LABEL[b]||b).join(', ')}`;
    else msg=foreign?'타 리뷰어 차단을 로컬에서 해제했습니다':(isWdr?'의견이 철회되었습니다':'작성자 답변이 수용되었습니다');
  }
  showToast(msg,!!j.transitioned);closeM();load();}
async function refresh(){
  const b=document.getElementById('refreshBtn');
  const lbl=document.getElementById('refreshLbl');
  const old=lbl?lbl.textContent:'PR 동기화';
  if(lbl)lbl.textContent='동기화 중…';
  b.classList.add('busy');b.disabled=true;
  try{
    const r=await fetch('/api/refresh',{method:'POST',
      headers:{'Content-Type':'application/json','X-Lookout-Action':'1'},
      body:JSON.stringify({scope:isIssueView()?'issues':'review'})});const j=await r.json();
    await load();
    if(lbl)lbl.textContent=j.added>0?`+${j.added}건 추가`:'최신 상태';
  }catch(e){if(lbl)lbl.textContent='실패';}
  b.classList.remove('busy');
  setTimeout(()=>{if(lbl)lbl.textContent=old;b.disabled=false;updatePollCountdownUI();},1800);
}
// 알림을 누르면 #recap(/YYYY-MM-DD) 으로 열린다 — 날짜가 있으면 그날을 연다.
// Lookout.app 창이 이미 떠 있으면 페이지를 다시 읽지 않고 hash 만 바뀌므로 hashchange 도 본다.
function openFromHash(){const m=location.hash.match(/^#recap(?:\/(\d{4}-\d{2}-\d{2}))?$/);if(m){if(m[1])RC_WANT=m[1];setView('recap');}}
// 앱(macapp)이 화면 프로세스를 갈아 끼우기 전에 묻는다 — 저장 안 한 입력이 페이지 어디에든 있으면 미룬다.
// 글자 칸은 그려진 값(defaultValue)에서 바뀌었는지로 본다 — 접힌 패널에 숨은 칸도 다시 펼치면 그대로라 센다.
// 검색칸은 보기 상태라 빼고(앱이 검색어째 되살린다), 진단 초안은 코드가 서버 초안을 채워 넣는 칸이라 DIAG.edits 로 본다.
// 체크박스·라디오와 화면에 없는 초안은 각 기능의 dirty 판정으로 본다. 설정 창은 열려 있을 때만 — 닫으면 버린 것이다.
// 닫힌 모달(#ov) 안에 남은 글자 칸도 같은 이유로 뺀다(접힌 패널과 달리 다시 열면 새로 그린다).
// 검토 결정·보류 해제 폼의 select·체크박스는 사용자가 직접 바꾼 것만 센다 — 코드가 자동으로 고른 값은 기본값도 같이 맞춘다.
// 완화 요청의 대상 지적 선택(rlxCand_)은 폴링이 다시 그린 뒤 코드가 값을 되살리므로, 골라 둔 값이 있으면 센다.
document.addEventListener('change',e=>{const t=e.target;if(t&&t.dataset)t.dataset.lkTouched='1';},true); // 코드가 바꾼 값에는 change 가 안 난다
window.lookoutBusy=()=>{
  const shown=id=>{const e=document.getElementById(id);return !!e&&e.getClientRects().length>0;};
  return [...document.querySelectorAll('textarea,input')].some(e=>e.id!=='searchInput'&&e.id!=='diagDraft'
      &&!e.closest('#ov:not(.show)') // closeM 은 #ov 만 숨기고 #modal 내용은 남긴다 — 닫은 창의 칸은 버린 것이다
      &&(e.tagName==='TEXTAREA'||/^(text|search|url|email|number|tel)$/.test(e.type))&&e.value!==e.defaultValue)
    ||(shown('rdSave')&&rdDirty())||(shown('rcsSave')&&rcsDirty())||(shown('setSave')&&settingsDirty())
    ||[...document.querySelectorAll('[id^="dispForm_"] select,[id^="dispForm_"] input[type=checkbox],[id^="frelForm_"] select,[id^="frelForm_"] input[type=checkbox]')]
      .some(e=>e.dataset.lkTouched&&(e.tagName==='SELECT'?e.selectedIndex!==Math.max(0,[...e.options].findIndex(o=>o.defaultSelected)):e.checked!==e.defaultChecked))
    ||[...document.querySelectorAll('select[id^="rlxCand_"]')].some(e=>e.value!=='')
    ||!!(DIAG&&DIAG.edits&&DIAG.edits.size)||!!(window.glBusy&&window.glBusy());};
