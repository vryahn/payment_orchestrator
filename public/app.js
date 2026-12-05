// Payment routing orchestrator — demo UI.
// Talks to the FastAPI backend at the same origin under /api/.

const $ = (id) => document.getElementById(id);

/* ---------------- routing funnel ---------------- */

const demoUrl = new URL(location.href);
const fromCase = demoUrl.searchParams.get('from') === 'routing';
const pilot = demoUrl.searchParams.get('pilot') === '1';
if (fromCase) {
  demoUrl.searchParams.delete('from');
  history.replaceState(history.state, '', demoUrl);
}

const funnelEvents = new Set();
function countFunnel(event, { scenario, action } = {}) {
  if (pilot || navigator.globalPrivacyControl || ['1', 'yes'].includes(navigator.doNotTrack)) return;
  const body = new URLSearchParams({ event });
  if (scenario) body.set('scenario', scenario);
  if (action) body.set('action', action);
  const key = body.toString();
  if (funnelEvents.has(key)) return;
  funnelEvents.add(key);
  void fetch('/api/funnel', {
    method: 'POST', body, credentials: 'omit', referrerPolicy: 'no-referrer', keepalive: true,
  }).catch(() => {});
}

const completedScenarios = new Set();
function countScenario(index, kind) {
  if (index >= CASE_TITLES.length || !Object.hasOwn(ACTION_LABELS, kind) || completedScenarios.has(index)) return;
  completedScenarios.add(index);
  countFunnel('scenario_complete', { scenario: String(index + 1), action: kind });
  if (fromCase) countFunnel('journey_step', { action: 'first_scenario' });
}

function countDemoExit(event) {
  if (!event.isTrusted || event.defaultPrevented || (event.type === 'auxclick' && event.button !== 1)) return;
  const link = event.target instanceof Element && event.target.closest('a[data-funnel-exit]');
  if (!link) return;
  if (link.dataset.funnelExit === 'repo') countFunnel('repo_click', { action: 'demo' });
  if (link.dataset.funnelExit === 'linkedin') countFunnel('contact_click', { action: 'linkedin' });
  if (fromCase && completedScenarios.size) countFunnel('journey_step', { action: 'first_exit' });
}

/* ---------------- language toggle ---------------- */

let lang = 'en';

function initLangToggle() {
  const nodes = [...document.querySelectorAll('[data-es], [data-es-html], [data-es-label]')];
  nodes.forEach((n) => {
    if (n.dataset.esHtml !== undefined) n.dataset.enHtml = n.innerHTML;
    else if (n.dataset.esLabel !== undefined) n.dataset.enLabel = n.getAttribute('aria-label');
    else n.dataset.en = n.textContent;
  });
  const btnEN = $('lang-en');
  const btnES = $('lang-es');
  function setLang(l) {
    nodes.forEach((n) => {
      if (n.dataset.esHtml !== undefined) n.innerHTML = l === 'es' ? n.dataset.esHtml : n.dataset.enHtml;
      else if (n.dataset.esLabel !== undefined) n.setAttribute('aria-label', l === 'es' ? n.dataset.esLabel : n.dataset.enLabel);
      else n.textContent = l === 'es' ? n.dataset.es : n.dataset.en;
    });
    btnEN.classList.toggle('on', l === 'en');
    btnES.classList.toggle('on', l === 'es');
    btnEN.setAttribute('aria-pressed', String(l === 'en'));
    btnES.setAttribute('aria-pressed', String(l === 'es'));
    document.documentElement.lang = l;
    try { localStorage.setItem('orch-lang', l); } catch {}
    lang = l;
    window.currentLang = l;
    onLangChange(l);
  }
  window.setOrchLang = setLang;
  btnEN.addEventListener('click', () => setLang('en'));
  btnES.addEventListener('click', () => setLang('es'));
  // Inglés primero; español solo si el visitante lo pide y no eligió antes.
  let saved = null;
  try { saved = localStorage.getItem('orch-lang'); } catch {}
  if (!saved) saved = (navigator.language || '').toLowerCase().startsWith('es') ? 'es' : 'en';
  setLang(saved);
}

let engineDown = false;

// Re-render whatever is already on screen from cached API responses — never re-fetch.
function onLangChange() {
  if (engineDown) $('decision').innerHTML = `<p class="hint on-dark">${esc(t('The engine is not answering.'))}</p>`;
  renderLift();
  if (cases.length) renderCases();
  if (meta) {
    reflectDerivedUI();
    renderErrorOptions();
  }
  if (state.amount === null || state.attempt_number === null) showInvalidTransaction();
  if (samples?.length) renderNormalizeSamples();
  if (lastDecision) renderDecision(lastDecision);
  if (lastSimulate) renderSimulate(lastSimulate);
  if (lastNormalizeResult) renderNormalized(lastNormalizeResult, lastNormalizeSent);
  fitDiagramText();
}

// The pipeline diagram's box widths are fixed in the SVG, but translated labels
// aren't the same length as the English original — compress with textLength
// only the ones that actually overflow their box, in either language.
function fitDiagramText() {
  document.querySelectorAll('.diagram .dbox').forEach((g) => {
    const rect = g.querySelector('rect');
    if (!rect) return;
    const budget = rect.width.baseVal.value - 12;
    g.querySelectorAll('text').forEach((t) => {
      t.removeAttribute('textLength');
      t.removeAttribute('lengthAdjust');
      const width = t.getBBox().width;
      if (width > budget) {
        t.setAttribute('textLength', String(budget));
        t.setAttribute('lengthAdjust', 'spacingAndGlyphs');
      }
    });
  });
}

/* ---------------- helpers ---------------- */

const esc = (s) =>
  String(s ?? '').replace(/[&<>"']/g, (c) =>
    ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]));

const num = (v) => (typeof v === 'number' && isFinite(v) ? v : null);
const pct = (v) => (num(v) === null ? '—' : (v * 100).toFixed(2) + '%');
const money = (v) => num(v) === null ? '—' : v.toLocaleString(lang === 'es' ? 'es-MX' : 'en-US', {
  minimumFractionDigits: 2, maximumFractionDigits: 2, notation: Math.abs(v) >= 1e9 ? 'scientific' : 'standard',
});
const count = (v) => (num(v) === null ? '—' : Math.round(v).toLocaleString(lang === 'es' ? 'es-MX' : 'en-US'));

async function getJSON(path) {
  const r = await fetch(path, { headers: { Accept: 'application/json' } });
  const data = await r.json().catch(() => null);
  if (!r.ok) throw new Error((data && data.error) || `${r.status} ${r.statusText}`);
  return data;
}

async function postJSON(path, body) {
  const r = await fetch(path, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json', Accept: 'application/json' },
    body: JSON.stringify(body),
  });
  const data = await r.json().catch(() => null);
  if (!r.ok) throw new Error((data && data.error) || `${r.status} ${r.statusText}`);
  return data;
}

function debounce(fn, ms) {
  let t;
  return (...a) => {
    clearTimeout(t);
    t = setTimeout(() => fn(...a), ms);
  };
}

function showError(el, msg) {
  if (!msg) {
    el.hidden = true;
    el.textContent = '';
    return;
  }
  el.hidden = false;
  el.textContent = msg;
}

function fillSelect(sel, values, labeller) {
  sel.innerHTML = values
    .map((v) => `<option value="${esc(v)}">${esc(labeller ? labeller(v) : v)}</option>`)
    .join('');
}

/* ---------------- copy the UI owns ---------------- */

// One human line per curated case, in the order the API returns them.
const CASE_TITLES = [
  '250 units · prioritize approval',
  '250 units · favor a lower fee',
  'Insufficient funds · wait for the next billing window',
  'Authentication required · change channels',
  'Unconfirmed decline reason · review',
  'Fraud in prior attempts · stop',
  'Provider outage · reevaluate the available providers',
  'Unknown issuer at an amount-band boundary',
];

const CASE_TITLES_ES = [
  '250 unidades · priorizar la aprobación',
  '250 unidades · favorecer una comisión menor',
  'Fondos insuficientes · esperar al siguiente ciclo de cobro',
  'Autenticación requerida · cambiar de canal',
  'Motivo de rechazo sin confirmar · revisar',
  'Fraude en intentos previos · detener',
  'Proveedor caído · reevaluar los proveedores disponibles',
  'Emisor desconocido al límite de una banda de monto',
];

const ACTION_LABELS = {
  route: ['Route to', 'Enrutar a'],
  retry: ['Retry with', 'Reintentar con'],
  wait: ['Wait', 'Esperar'],
  authenticate: ['Authenticate with', 'Autenticar con'],
  change_channel: ['Change channel', 'Cambiar de canal'],
  stop: ['Stop', 'Detener'],
  review: ['Review required', 'Revisión necesaria'],
};

const ACTION_REASONS_ES = {
  "Fraud risk was reported in this transaction's history.": 'El historial de esta transacción registra riesgo de fraude.',
  'Card details are invalid. Ask for a different card.': 'Los datos de la tarjeta son inválidos. Solicita otra tarjeta.',
  'Prior attempt history is incomplete.': 'El historial de los intentos previos está incompleto.',
  'Prior attempt history is missing.': 'Falta el historial de los intentos previos.',
  'No eligible PSP with routing data is available.': 'No hay un proveedor elegible con datos de enrutamiento.',
  'Use the volume leader because segment support is insufficient.': 'Usar el proveedor con mayor volumen porque los datos del segmento son insuficientes.',
  'Select the cheapest PSP within the approval tolerance.': 'Elegir el proveedor de menor comisión dentro de la tolerancia de aprobación.',
  'A prior attempt has an unconfirmed outcome or decline reason.': 'El resultado o motivo de rechazo de un intento anterior sigue sin confirmarse.',
  'The PSP for the last attempt is unknown.': 'Se desconoce el proveedor del último intento.',
  'Ask the customer to authenticate in a user-present channel.': 'Pedir al cliente que se autentique en un canal con presencia del usuario.',
  'The authentication step has already been requested for this transaction.': 'La autenticación ya se solicitó para esta transacción.',
  'The original PSP is unavailable for authentication.': 'El proveedor original está indisponible para autenticar.',
  'Complete the authentication step on the original PSP.': 'Completar la autenticación con el proveedor original.',
  'Make one immediate failover after insufficient funds.': 'Hacer un único reintento inmediato con otro proveedor tras el rechazo por fondos insuficientes.',
  'The original PSP is unavailable for a later insufficient-funds retry.': 'El proveedor original está indisponible para un reintento posterior por fondos insuficientes.',
  'Wait for the next billing window before retrying on the same PSP.': 'Esperar al siguiente ciclo de cobro para reintentar con el mismo proveedor.',
  'The single failover for a generic decline or processing failure is exhausted.': 'Ya se agotó el único reintento con otro proveedor para un rechazo genérico o un fallo de procesamiento.',
  'No eligible alternative PSP is available for failover.': 'No hay un proveedor alternativo elegible para reintentar.',
  'Wait for the next billing window before the single failover.': 'Esperar al siguiente ciclo de cobro para el único reintento con otro proveedor.',
  'Make one failover after a generic decline or processing failure.': 'Hacer un único reintento con otro proveedor tras un rechazo genérico o fallo de procesamiento.',
};

const CLASS_LABELS = {
  insufficient_funds: ['Insufficient funds', 'Fondos insuficientes'],
  bank_auth_required: ['Authentication required', 'Autenticación requerida'],
  fraud_risk: ['Fraud risk', 'Riesgo de fraude'],
  invalid_card_info: ['Invalid card details', 'Datos de tarjeta inválidos'],
  generic_decline: ['Generic decline', 'Rechazo genérico'],
  other: ['Confirmed processing failure', 'Fallo de procesamiento confirmado'],
  unclassified: ['Cause unconfirmed', 'Causa sin confirmar'],
};

const localized = (values) => values[lang === 'es' ? 1 : 0];
const classLabel = (value) => Object.hasOwn(CLASS_LABELS, value)
  ? localized(CLASS_LABELS[value]) : value + t(' (unrecognized)');

function actionLabel(action) {
  return localized(ACTION_LABELS[action.kind]);
}

function actionTitle(action) {
  const related = ['wait', 'review', 'stop', 'change_channel'].includes(action.kind);
  return actionLabel(action) + (action.psp ? (related ? ' · ' : ' ') + action.psp : '');
}

function actionReason(action) {
  if (lang === 'en') return esc(action.reason);
  const limit = action.reason.match(/^The attempt limit \((\d+)\) has been reached\.$/);
  if (limit) return `Se alcanzó el límite de intentos (${limit[1]}).`;
  if (Object.hasOwn(ACTION_REASONS_ES, action.reason)) return esc(ACTION_REASONS_ES[action.reason]);
  return `<span lang="en">${esc(action.reason)}</span>`;
}

const I18N_ES = {
  'Could not load engine metadata: ': 'No se pudieron cargar los metadatos del motor. ',
  'The engine is not answering.': 'El motor no responde.',
  'Curated scenarios are unavailable; the controls below still work.':
    'Los escenarios no están disponibles. Puedes usar los controles.',
  'Replay unavailable': 'Repetición no disponible',
  'Enter an amount greater than zero.': 'Ingresa un monto mayor a cero.',
  'Enter a positive whole attempt number.': 'Ingresa un número de intento entero y mayor a cero.',
  'Select decline reason': 'Elige el motivo del rechazo',
  'Select provider': 'Elige el proveedor',
  'Deciding…': 'Calculando…',
  'issuer not seen in training': 'emisor sin datos de entrenamiento',
  'attempt ': 'intento ',
  'tolerance ': 'tolerancia ',
  ' down': ' caído(s)',
  ' (unrecognized)': ' (sin reconocer)',
  debit: 'débito',
  credit: 'crédito',
  prepaid: 'prepago',
  checkout: 'compra en línea',
  recurring: 'cobro recurrente',
  pos: 'punto de venta',
  unknown: 'desconocido',
  'Next action': 'Siguiente acción',
  'Prior declines': 'Rechazos anteriores',
  'View evidence': 'Ver evidencia',
  'Evidence candidate': 'Candidato según la evidencia',
  'Technical details': 'Detalle técnico (en inglés)',
  'Conservative approval': 'Aprobación conservadora',
  'observed': 'observada',
  'Fee': 'Comisión',
  'Expected net': 'Neto esperado',
  'level': 'nivel',
  'Thin evidence': 'Evidencia escasa',
  'excluded': 'excluido',
  'Approval leader': 'Mayor aprobación',
  'Lower fee': 'Menor comisión',
  'Selected': 'Elegido',
  'Provider': 'Proveedor',
  'Could not run the what-if sweep: ': 'No se pudo ejecutar la simulación. ',
  'Down: ': 'Caídos: ',
  'All providers are already down.': 'Todos los proveedores ya están caídos.',
  'Could not load the curated declines: ': 'No se pudieron cargar los ejemplos de rechazo. ',
  'Pick a curated decline, or type a code or message of your own.':
    'Elige un ejemplo o escribe un código o mensaje.',
  'Could not normalize that decline: ': 'No se pudo normalizar el rechazo. ',
  'Could not decide this transaction: ': 'No se pudo decidir esta transacción. ',
  'Decision unavailable': 'Decisión no disponible',
  'Normalized cause': 'Causa normalizada',
  'Table lookup': 'Consulta en tabla',
  'Review the decline before attempting another authorization.':
    'Revisa el rechazo antes de intentar otra autorización.',
  'Submitted example': 'Ejemplo enviado',
};

// Translate a UI-owned copy string; data from the API (raw codes, PSP names, etc.) passes through untouched.
const t = (s) => (lang === 'es' ? I18N_ES[s] ?? s : s);

/* ---------------- state ---------------- */

const state = {
  amount: 250,
  bin6: '596546',
  funding: 'debit',
  gateway: 'checkout',
  attempt_number: 1,
  cost_bias: 0,
  psps_down: [],
  error_history: [],
};

let meta = null;
let cases = [];
let activeCase = -1;
let lastDeclineEdited = false;
let decideSeq = 0;
let simulateSeq = 0;
let lastDecision = null;
let lastSimulate = null;
let lastNormalizeResult = null;
let lastNormalizeSent = null;
let lastBacktest;

const payload = () => ({
  amount: state.amount,
  bin6: state.bin6,
  funding: state.funding,
  gateway: state.gateway,
  attempt_number: state.attempt_number,
  cost_bias: state.cost_bias,
  psps_down: state.psps_down,
  error_history: historyForDecision(),
});

/* ---------------- boot ---------------- */

async function boot() {
  initLangToggle();
  wireStaticHandlers();
  const navigation = performance.getEntriesByType('navigation')[0];
  if (navigation?.type !== 'reload' && navigation?.type !== 'back_forward') {
    countFunnel('demo_open', { action: fromCase ? 'case' : 'direct' });
  }

  const [metaRes, casesRes] = await Promise.allSettled([
    getJSON('/api/meta'),
    getJSON('/api/cases'),
  ]);

  if (metaRes.status !== 'fulfilled') {
    engineDown = true;
    showError($('decide-error'), `${t('Could not load engine metadata: ')}${metaRes.reason.message}`);
    $('decision').innerHTML = `<p class="hint on-dark">${esc(t('The engine is not answering.'))}</p>`;
    $('decision').setAttribute('aria-busy', 'false');
    return;
  }
  meta = metaRes.value;
  buildControls();

  if (casesRes.status === 'fulfilled' && Array.isArray(casesRes.value)) {
    cases = casesRes.value;
    renderCases();
    loadCase(0);
  } else {
    $('cases').innerHTML = `<p class="hint">${esc(t('Curated scenarios are unavailable; the controls below still work.'))}</p>`;
    syncFormFromState();
    clearResults(true);
    runDecide(decideSeq);
    runSimulate(simulateSeq);
  }

  loadBacktest();
  loadNormalizeSamples();
}

async function loadBacktest() {
  try {
    lastBacktest = await getJSON('/api/backtest');
  } catch {
    lastBacktest = null;
  }
  renderLift();
}

function renderLift() {
  if (lastBacktest === undefined) return;
  const bt = lastBacktest || {};
  const lift = num(bt.headline_lift_pp);
  const baseline = bt.by_cost_bias?.find((row) => row.cost_bias === 0);
  if (lift === null || !baseline || !bt.n_test_txns || !bt.test_days) {
    $('stat-lift').textContent = t('Replay unavailable');
    $('stat-replay').textContent = '';
    return;
  }
  const margin = `${lift > 0 ? '+' : ''}${lift.toFixed(2)} pp`;
  const modeled = pct(baseline.expected_approval_all);
  const historical = pct(bt.actual_approval_rate);
  $('stat-lift').textContent = lang === 'es' ? `${margin} modelados` : `${margin} modeled`;
  $('stat-replay').textContent = lang === 'es'
    ? `${modeled} estimado frente a ${historical} histórico. Repetición de ${count(bt.n_test_txns)} primeras autorizaciones sintéticas, días ${bt.test_days}, con 0 pp de tolerancia.`
    : `${modeled} modeled vs. ${historical} historical. Replay of ${count(bt.n_test_txns)} synthetic first authorizations, days ${bt.test_days}, at 0 pp tolerance.`;
}

/* ---------------- controls ---------------- */

function buildControls() {
  const bins = Array.isArray(meta.sample_bins) ? meta.sample_bins : [];
  $('bin6').innerHTML = bins
    .map((b) => `<option value="${esc(b.bin6)}">${esc(b.bin6)} — ${esc(b.issuer)}</option>`)
    .join('');

  renderErrorOptions();
  fillSelect($('own-psp'), meta.psps || []);

  $('psps-down').innerHTML = (meta.psps || [])
    .map(
      (p) => `<label class="check"><input type="checkbox" name="down" value="${esc(p)}">${esc(p)}</label>`
    )
    .join('');

  $('adjust').addEventListener('input', onControlInput);
  $('adjust').addEventListener('submit', (e) => e.preventDefault());
}

function renderErrorOptions(
  errorClass = $('last-error').value, provider = $('last-psp').value
) {
  fillSelect($('funding'), meta.funding || [], t);
  $('funding').value = state.funding;
  fillSelect($('gateway'), meta.gateways || [], t);
  $('gateway').value = state.gateway;
  const classes = meta.error_classes || [];
  const psps = meta.psps || [];
  const values = errorClass && !classes.includes(errorClass) ? [...classes, errorClass] : classes;
  const providers = provider && !psps.includes(provider) ? [...psps, provider] : psps;
  fillSelect($('last-error'), ['', ...values], (v) => v ? classLabel(v) : t('Select decline reason'));
  fillSelect($('last-psp'), ['', ...providers], (v) => v || t('Select provider'));
  $('last-error').value = errorClass;
  $('last-psp').value = provider;
}

function historyForDecision() {
  if (!lastDeclineEdited) return state.error_history;
  const errorClass = $('last-error').value;
  const psp = $('last-psp').value;
  const earlier = state.error_history.slice(0, -1);
  return errorClass && psp ? [...earlier, { psp, error_class: errorClass }] : earlier;
}

function showInvalidTransaction() {
  const msg = state.amount === null
    ? 'Enter an amount greater than zero.' : 'Enter a positive whole attempt number.';
  showError($('decide-error'), t(msg));
}

// /api/meta ships a short curated bin list, so a case (or a hand-typed bin) can
// reference a bin that is not in it. Add it unlabelled — only the engine knows
// whether it resolves to an issuer, and labelBinFromSegment fills that in.
function ensureBinOption(bin6) {
  const sel = $('bin6');
  if (![...sel.options].some((o) => o.value === bin6)) {
    const opt = document.createElement('option');
    opt.value = bin6;
    opt.textContent = bin6;
    sel.appendChild(opt);
  }
}

function labelBinFromSegment(si) {
  const opt = $('bin6').selectedOptions[0];
  if (!opt || opt.value !== state.bin6) return;
  if (si.issuer) opt.textContent = `${state.bin6} — ${si.issuer}`;
  else if (si.issuer_bucket === 'OTHER') opt.textContent = `${state.bin6} — ${t('issuer not seen in training')}`;
}

function onControlInput(event) {
  const amount = $('amount').valueAsNumber;
  const amountOk = Number.isFinite(amount) && amount > 0;
  state.amount = amountOk ? amount : null;
  $('amount').setAttribute('aria-invalid', String(!amountOk));

  state.bin6 = $('bin6').value;
  state.funding = $('funding').value;
  state.gateway = $('gateway').value;

  const attempt = $('attempt').valueAsNumber;
  const attemptOk = Number.isSafeInteger(attempt) && attempt >= 1;
  state.attempt_number = attemptOk ? attempt : null;
  $('attempt').setAttribute('aria-invalid', String(!attemptOk));

  state.cost_bias = parseFloat($('cost-bias').value);
  state.psps_down = [...$('psps-down').querySelectorAll('input:checked')].map((i) => i.value);

  if (event.target === $('attempt') && state.attempt_number === 1) {
    state.error_history = [];
    lastDeclineEdited = false;
    $('last-error').value = '';
    $('last-psp').value = '';
  } else if (event.target === $('last-error') || event.target === $('last-psp')) {
    lastDeclineEdited = true;
  }

  reflectDerivedUI();
  markCaseDirty();

  clearResults(amountOk && attemptOk);
  if (!amountOk || !attemptOk) {
    showInvalidTransaction();
    return;
  }
  scheduleDecide(decideSeq);
  scheduleSimulate(simulateSeq);
}

function reflectDerivedUI() {
  const multi = state.attempt_number > 1;
  $('last-error-field').hidden = !multi;
  $('last-psp-field').hidden = !multi;

  $('cost-bias-value').textContent = `${(state.cost_bias * 10).toFixed(1)} pp`;
}

function syncFormFromState() {
  $('amount').value = state.amount;
  $('amount').setAttribute('aria-invalid', 'false');
  ensureBinOption(state.bin6);
  $('bin6').value = state.bin6;
  $('funding').value = state.funding;
  $('gateway').value = state.gateway;
  $('attempt').value = state.attempt_number;
  $('attempt').setAttribute('aria-invalid', 'false');
  $('cost-bias').value = state.cost_bias;

  const last = state.error_history.at(-1);
  renderErrorOptions(last?.error_class ?? '', last?.psp ?? '');

  $('psps-down').querySelectorAll('input').forEach((i) => {
    i.checked = state.psps_down.includes(i.value);
  });

  reflectDerivedUI();
}

/* ---------------- cases ---------------- */

function renderCases() {
  $('cases').innerHTML = cases
    .map((c, i) => {
      const txn = c.txn || {};
      const down = c.psps_down ?? c.down ?? txn.psps_down ?? [];
      const bits = [
        money(num(txn.amount)),
        t(txn.funding),
        t(txn.gateway),
        `${t('attempt ')}${txn.attempt_number || 1}`,
        `${t('tolerance ')}${(Number(c.cost_bias || 0) * 10).toFixed(1)} pp`,
      ];
      if (down.length) bits.push(`${down.join(', ')}${t(' down')}`);
      const title = (lang === 'es' ? CASE_TITLES_ES[i] : CASE_TITLES[i]) || String(c.why_interesting || '').split('. ')[0];
      return `<button type="button" class="case" data-i="${i}" aria-pressed="${i === activeCase}">
        <span class="case-title">${esc(title)}</span>
        <span class="case-meta">${esc(bits.join(' · '))}</span>
      </button>`;
    })
    .join('');

}

function loadCase(i, explicitSelection = false) {
  const c = cases[i];
  if (!c) return;
  const t = c.txn || {};

  state.amount = num(t.amount) ?? 250;
  state.bin6 = String(t.bin6 ?? '596546');
  state.funding = t.funding || (meta.funding || [])[0];
  state.gateway = t.gateway || (meta.gateways || [])[0];
  state.attempt_number = t.attempt_number || 1;
  state.cost_bias = Number(c.cost_bias || 0);
  state.psps_down = (c.psps_down ?? c.down ?? t.psps_down ?? []).slice();
  state.error_history = (t.error_history || []).map((e) => ({ ...e }));

  activeCase = i;
  lastDeclineEdited = false;
  document.querySelectorAll('.case').forEach((b) => {
    b.setAttribute('aria-pressed', String(Number(b.dataset.i) === i));
  });

  syncFormFromState();
  clearResults(true);
  runDecide(decideSeq, explicitSelection ? i : null);
  runSimulate(simulateSeq);
}

function markCaseDirty() {
  if (activeCase < 0) return;
  activeCase = -1;
  document.querySelectorAll('.case').forEach((b) => b.setAttribute('aria-pressed', 'false'));
}

/* ---------------- decide ---------------- */

const scheduleDecide = debounce(runDecide, 220);
const scheduleSimulate = debounce(runSimulate, 420);

function clearResults(loading) {
  ++decideSeq;
  ++simulateSeq;
  lastDecision = null;
  lastSimulate = null;
  $('decision').hidden = !loading;
  $('decision').setAttribute('aria-busy', String(loading));
  $('decision').innerHTML = loading ? `<p class="hint on-dark">${esc(t('Deciding…'))}</p>` : '';
  $('decision-status').textContent = '';
  $('whatif').hidden = true;
  showError($('decide-error'), null);
  showError($('simulate-error'), null);
}

async function runDecide(seq, selectedScenario = null) {
  if (seq !== decideSeq || state.amount === null || state.attempt_number === null) return;
  const panel = $('decision');
  try {
    const d = await postJSON('/api/decide', payload());
    if (seq !== decideSeq) return;
    showError($('decide-error'), null);
    lastDecision = d;
    renderDecision(d);
    if (selectedScenario !== null) countScenario(selectedScenario, d.next_action?.kind);
  } catch (err) {
    if (seq !== decideSeq) return;
    lastDecision = null;
    showError($('decide-error'), `${t('Could not decide this transaction: ')}${err.message}`);
    panel.innerHTML = `<p class="hint on-dark">${esc(t('Decision unavailable'))}</p>`;
  } finally {
    if (seq === decideSeq) panel.setAttribute('aria-busy', 'false');
  }
}

function renderDecision(d) {
  const eligible = d.eligible_psps || {};
  const rows = Object.entries(eligible).sort(
    (a, b) => (num(b[1].expected_net) ?? 0) - (num(a[1].expected_net) ?? 0)
  );
  const excluded = (meta.psps || []).filter((p) => !(p in eligible));

  // "L1 (gateway_group/funding/issuer_bucket)" -> "L1", full text on hover.
  const level = (s) => {
    const full = String(s ?? '—');
    return `<span title="${esc(full)}">${esc(full.split(' ')[0])}</span>`;
  };

  const si = d.segment_inputs || {};
  labelBinFromSegment(si);
  const segLine = [t(si.gateway_group), t(si.funding), si.issuer_bucket, si.amount_band].filter(Boolean);
  const action = d.next_action;
  const title = actionTitle(action);
  const history = d.error_history || [];
  const historyHtml = history.length ? `<div class="decision-history">
      <p class="kicker">${esc(t('Prior declines'))}</p>
      <ol>${history.map((item) => `<li>${esc(item.psp ? item.psp + ' · ' : '')}${esc(classLabel(item.error_class))}</li>`).join('')}</ol>
    </div>` : '';
  const head = `<div class="route-head" data-action-kind="${esc(action.kind)}"
      data-action-psp="${esc(action.psp)}" data-route-psp="${esc(d.route_psp)}">
      <p class="kicker">${esc(t('Next action'))}</p>
      <h3 class="route-psp"><span>${esc(title)}</span></h3>
      <p class="action-reason">${actionReason(action)}</p>
      ${renderTradeoff(d)}
    </div>`;
  const list = rows
    .map(([psp, v]) => `<div class="psp ${psp === d.ranked_psp ? 'win' : ''}">
        <div class="psp-head"><span class="psp-id">${esc(psp)}</span><span>${esc(t('Expected net'))} ${money(v.expected_net)}</span></div>
        <dl class="psp-stats">
          <div><dt>Wilson</dt><dd>${pct(v.p_wilson)}</dd></div>
          <div><dt>${esc(t('observed'))}</dt><dd>${pct(v.p_hat)}</dd></div>
          <div><dt>${esc(t('Fee'))}</dt><dd>${pct(v.fee_pct)}</dd></div>
          <div><dt>${esc(t('level'))}</dt><dd>${level(v.segment_used)}</dd></div>
          <div><dt>n</dt><dd>${count(num(v.n_support))}</dd></div>
        </dl>
        ${v.insufficient_data ? `<p class="thin">${esc(t('Thin evidence'))}</p>` : ''}
      </div>`)
    .join('');

  const out = excluded
    .map(
      (p) => `<div class="psp out">
        <div class="psp-head"><span class="psp-id">${esc(p)}</span><span class="psp-net">${esc(t('excluded'))}</span></div>
      </div>`
    )
    .join('');

  const evidenceOpen = $('decision').querySelector('.evidence')?.open ? 'open' : '';
  const evidence = `<details class="trail evidence" ${evidenceOpen}>
      <summary>${esc(t('View evidence'))}</summary>
      ${d.ranked_psp ? `<p class="seg-line">${esc(t('Evidence candidate'))} · ${esc(d.ranked_psp)}</p>` : ''}
      ${segLine.length ? `<p class="seg-line">${esc(segLine.join(' · '))}</p>` : ''}
      <div class="psp-list">${list}${out}</div>
      <details class="trail">
        <summary>${esc(t('Technical details'))}</summary>
        <ol lang="en">${(d.reasoning || []).map((l) => `<li>${esc(l)}</li>`).join('')}</ol>
      </details>
    </details>`;

  $('decision').innerHTML = head + historyHtml + evidence;
  const status = $('decision-status');
  status.textContent = `${t('Next action')}. ${title}. ${$('decision').querySelector('.action-reason').textContent}`;
}

function renderTradeoff(d) {
  const tradeoff = d.cost_tradeoff;
  if (!tradeoff) return '';
  const { approval_leader, fee_alternative, selected, tolerance_pp } = tradeoff;
  const better = d.eligible_psps[approval_leader];
  const cheaper = d.eligible_psps[fee_alternative];
  const netDiff = cheaper.expected_net - better.expected_net;
  const netChange = (netDiff >= 0 ? '+' : '−') + money(Math.abs(netDiff));
  const gap = (better.p_wilson - cheaper.p_wilson) * 100;
  const feeDiff = (better.fee_pct - cheaper.fee_pct) * 100;
  const note = lang === 'es'
    ? `Con ${tolerance_pp.toFixed(1)} pp de tolerancia, ${selected} es la elección. ${fee_alternative} ahorra ${feeDiff.toFixed(2)} pp de comisión y cede ${gap.toFixed(2)} pp de aprobación conservadora frente a ${approval_leader}. El neto esperado cambia en ${netChange} unidades.`
    : `At ${tolerance_pp.toFixed(1)} pp tolerance, ${selected} is selected. ${fee_alternative} saves ${feeDiff.toFixed(2)} pp in fees and gives up ${gap.toFixed(2)} pp in conservative approval vs. ${approval_leader}. Expected net changes by ${netChange} units.`;
  const tableRow = (psp, label) => {
    const e = d.eligible_psps[psp];
    return `<tr>
      <th scope="row">${esc(psp)} <small>${esc(t(psp === selected ? 'Selected' : label))}</small></th>
      <td>${pct(e.p_wilson)}</td><td>${pct(e.fee_pct)}</td><td>${money(e.expected_net)}</td>
    </tr>`;
  };
  return `<p class="tradeoff-note">${esc(note)}</p>
    <table class="tradeoff">
      <thead><tr><th scope="col">${esc(t('Provider'))}</th><th scope="col">${esc(t('Conservative approval'))}</th><th scope="col">${esc(t('Fee'))}</th><th scope="col">${esc(t('Expected net'))}</th></tr></thead>
      <tbody>${tableRow(approval_leader, 'Approval leader')}${tableRow(fee_alternative, 'Lower fee')}</tbody>
    </table>`;
}

/* ---------------- simulate ---------------- */

async function runSimulate(seq) {
  if (seq !== simulateSeq || state.amount === null || state.attempt_number === null) return;
  try {
    const s = await postJSON('/api/simulate', payload());
    if (seq !== simulateSeq) return;
    showError($('simulate-error'), null);
    lastSimulate = s;
    renderSimulate(s);
  } catch (err) {
    if (seq !== simulateSeq) return;
    lastSimulate = null;
    $('whatif').hidden = true;
    showError($('simulate-error'), `${t('Could not run the what-if sweep: ')}${err.message}`);
  }
}

function cell(k, outcome, changed) {
  const action = outcome.next_action;
  return `<div class="cell ${changed ? 'changed' : ''}" data-action-kind="${esc(action.kind)}"
    data-action-psp="${esc(action.psp)}" data-route-psp="${esc(outcome.route_psp)}">
    <span class="cell-k">${esc(k)}</span>
    <span class="cell-v">${esc(actionTitle(action))}</span>
    ${outcome.expected_net === null ? '' : `<span class="cell-n">${money(outcome.expected_net)}</span>`}
  </div>`;
}

function renderSimulate(s) {
  const sweep = s.cost_bias_sweep || [];
  const base = sweep[0]?.next_action;
  $('sweep').innerHTML = sweep.map((x) => cell(
    `${(x.cost_bias * 10).toFixed(1)} pp`,
    x,
    x.next_action.kind !== base.kind || x.next_action.psp !== base.psp
  )).join('');

  const downs = s.psps_down_scenarios || [];
  $('down-scenarios').innerHTML = downs.length ? downs.map((x) => cell(
    `${t('Down: ')}${x.psps_down.join(', ')}`,
    x,
    false
  )).join('') : `<p class="hint">${esc(t('All providers are already down.'))}</p>`;

  $('whatif').hidden = !(sweep.length || downs.length);
}

/* ---------------- normalize ---------------- */

let samples = [];

async function loadNormalizeSamples() {
  try {
    samples = await getJSON('/api/normalize/samples');
  } catch (err) {
    showError($('normalize-error'), `${t('Could not load the curated declines: ')}${err.message}`);
    return;
  }
  renderNormalizeSamples();
}

function renderNormalizeSamples() {
  const selected = $('sample').value;
  const byPsp = new Map();
  const sampleTitles = [
    'ISO 8583 05 · rechazo genérico', 'ISO 8583 65 · autenticación requerida',
    'ISO 8583 1A · código fuera de la tabla', 'Stripe · fondos insuficientes',
    'Stripe · autenticación requerida', 'Stripe · código con error de escritura',
    'Adyen · cancelado por fraude', 'Adyen · tarjeta bloqueada',
    'Adyen · mensaje de tarjeta extraviada', 'Banco · fondos insuficientes',
    'Banco · explicación de saldo insuficiente', 'Banco · rechazo ambiguo',
  ];
  samples.forEach((s, i) => {
    if (!byPsp.has(s.psp)) byPsp.set(s.psp, []);
    byPsp.get(s.psp).push({ ...s, i });
  });
  $('sample').innerHTML = [...byPsp.entries()]
    .map(
      ([psp, items]) =>
        `<optgroup label="${esc(psp)}">` +
        items
          .map(
            (it) =>
              `<option value="${it.i}">${esc(lang === 'es' ? sampleTitles[it.i] : it.label)}</option>`
          )
          .join('') +
        `</optgroup>`
    )
    .join('');
  if (selected !== '') $('sample').value = selected;
}

function wireStaticHandlers() {
  document.addEventListener('click', countDemoExit);
  document.addEventListener('auxclick', countDemoExit);
  $('cases').addEventListener('click', (e) => {
    const btn = e.target.closest('.case');
    if (btn) loadCase(Number(btn.dataset.i), e.isTrusted);
  });
  // A typed code wins over the curated list, so picking from the list clears it
  // — otherwise a collapsed "type your own" would silently override the choice.
  $('sample').addEventListener('change', () => {
    $('own-code').value = '';
    $('own-message').value = '';
  });

  $('normalize-form').addEventListener('submit', async (e) => {
    e.preventDefault();
    const code = $('own-code').value.trim();
    const message = $('own-message').value.trim();
    let body;
    if (code || message) {
      body = { psp: $('own-psp').value, raw_code: code || null, raw_message: message || null };
    } else {
      const s = samples?.[Number($('sample').value)];
      if (!s) {
        showError($('normalize-error'), t('Pick a curated decline, or type a code or message of your own.'));
        return;
      }
      body = { psp: s.psp, raw_code: s.raw_code, raw_message: s.raw_message };
    }
    try {
      const res = await postJSON('/api/normalize', body);
      showError($('normalize-error'), null);
      lastNormalizeResult = res;
      lastNormalizeSent = body;
      renderNormalized(res, body);
    } catch (err) {
      lastNormalizeResult = null;
      $('norm-result').textContent = '';
      showError($('normalize-error'), `${t('Could not normalize that decline: ')}${err.message}`);
    }
  });
}

function renderNormalized(res, sent) {
  const raw = [sent.psp, sent.raw_code, sent.raw_message].filter(Boolean).join(' · ');
  const uncertain = res.error_class === 'unclassified';
  $('norm-result').innerHTML = `
    <p class="kicker">${esc(t('Normalized cause'))}</p>
    <p class="norm-class">${esc(classLabel(res.error_class))}</p>
    ${uncertain
      ? `<p class="norm-reason">${esc(t('Review the decline before attempting another authorization.'))}</p>`
      : `<p class="badge badge-table">${esc(t('Table lookup'))}</p>`}
    <p class="norm-raw">${esc(t('Submitted example'))} · <span lang="en">${esc(raw)}</span></p>`;
}

boot();
