const state = { items: [], selected: null, detail: null, candidatePreview: null, changes: new Map(), saving: false };
const $ = (selector, root = document) => root.querySelector(selector);
const escapePointer = (value) => String(value).replaceAll('~', '~0').replaceAll('/', '~1');

function toast(message, error = false) {
  const el = $('#toast');
  el.textContent = message;
  el.classList.toggle('error', error);
  el.classList.add('show');
  window.clearTimeout(toast.timer);
  toast.timer = window.setTimeout(() => el.classList.remove('show'), 3600);
}

async function api(path, options = {}) {
  const response = await fetch(path, { credentials: 'same-origin', ...options, headers: { 'Content-Type': 'application/json', ...(options.headers || {}) } });
  const body = await response.json().catch(() => ({}));
  if (!response.ok) {
    const detail = body.detail;
    const message = typeof detail === 'string' ? detail
      : Array.isArray(detail) ? detail.map(item => {
        if (typeof item === 'string') return item;
        const location = Array.isArray(item?.loc) ? item.loc.filter(part => part !== 'body').join('.') : '';
        const reason = item?.msg || item?.message || JSON.stringify(item);
        return location ? `${location}: ${reason}` : reason;
      }).join(' · ')
      : detail && typeof detail === 'object' ? (detail.message || JSON.stringify(detail))
      : '';
    const error = new Error(message || `Error ${response.status}`);
    error.status = response.status;
    throw error;
  }
  return body;
}

function reasons(item) {
  try { return JSON.parse(item.reviewReasonsJson || '[]'); } catch { return []; }
}

function renderQueue() {
  const query = ($('#search').value || '').trim().toLocaleLowerCase('es');
  const items = state.items.filter(item => `${item.filename || ''} ${item.documentId || ''} ${item.sha256 || ''}`.toLocaleLowerCase('es').includes(query));
  $('#queue-count').textContent = String(state.items.length);
  const list = $('#queue-list');
  list.replaceChildren();
  if (!items.length) {
    const empty = document.createElement('div');
    empty.className = 'empty-state';
    empty.textContent = state.items.length ? 'No hay resultados para esa búsqueda.' : 'No hay documentos pendientes de revisión.';
    list.append(empty);
    return;
  }
  for (const item of items) {
    const button = document.createElement('button');
    button.className = `queue-item${item.sha256 === state.selected ? ' selected' : ''}`;
    button.type = 'button';
    const top = document.createElement('div'); top.className = 'queue-item-top';
    const name = document.createElement('strong'); name.textContent = item.filename || 'Documento sin nombre';
    const badge = document.createElement('span'); badge.className = 'badge pending'; badge.textContent = 'Pendiente';
    top.append(name, badge);
    const id = document.createElement('div'); id.className = 'doc-id'; id.textContent = item.documentId || 'Resolución por confirmar';
    const why = document.createElement('div'); why.className = 'queue-reason'; why.textContent = reasons(item).join(' · ') || 'Aprobación humana obligatoria.';
    button.append(top, id, why);
    button.addEventListener('click', () => loadDetail(item.sha256));
    list.append(button);
  }
}

function addEvidence(root, evidence) {
  if (!evidence || typeof evidence !== 'object') return;
  const entries = Array.isArray(evidence) ? evidence : [evidence];
  const valid = entries.filter(item => item && typeof item === 'object' && (item.quote || item.page || item.bbox));
  if (!valid.length) return;
  const box = document.createElement('div'); box.className = 'evidence';
  const label = document.createElement('div'); label.className = 'evidence-label'; label.textContent = 'Evidencia original · solo lectura'; box.append(label);
  for (const item of valid) {
    if (item.quote) { const quote = document.createElement('div'); quote.className = 'evidence-quote'; quote.textContent = `“${item.quote}”`; box.append(quote); }
    const meta = [item.page ? `Página ${item.page}` : '', Array.isArray(item.bbox) ? `bbox ${item.bbox.join(', ')}` : '', item.confidence != null ? `Confianza ${item.confidence}` : ''].filter(Boolean).join(' · ');
    if (meta) { const line = document.createElement('div'); line.className = 'evidence-meta'; line.textContent = meta; box.append(line); }
  }
  root.append(box);
}

function asText(value) { return value == null ? '—' : typeof value === 'string' ? value : JSON.stringify(value, null, 2); }

function createEditor({ label, path, original, value, evidence, multiline = false }) {
  const wrapper = document.createElement('div'); wrapper.className = 'field';
  const title = document.createElement('div'); title.className = 'field-label'; title.textContent = label;
  const isEditable = path && value != null;
  let control;
  if (isEditable) {
    const complex = typeof value === 'object';
    control = document.createElement(complex || multiline ? 'textarea' : 'input');
    control.className = 'field-value';
    if (complex) { control.value = JSON.stringify(value, null, 2); control.rows = Math.min(7, Math.max(2, control.value.split('\n').length)); }
    else control.value = String(value);
    control.dataset.path = path;
    control.dataset.kind = complex ? 'json' : 'string';
    const initial = complex ? JSON.stringify(value) : String(value);
    control.addEventListener('input', () => {
      control.classList.add('changed');
      try {
        const edited = control.dataset.kind === 'json' ? JSON.parse(control.value) : control.value;
        const originalCurrent = getPointer(state.detail.manifest, path);
        const key = `${path}`;
        if (JSON.stringify(edited) === JSON.stringify(originalCurrent)) state.changes.delete(key);
        else state.changes.set(key, edited);
        control.setCustomValidity('');
      } catch { state.changes.set(path, { __invalid_json__: control.value }); control.setCustomValidity('Ingresa JSON válido.'); }
      renderActionState();
    });
    control.title = 'Valor editable; la evidencia se mantiene original.';
    if (initial === String(original)) control.classList.remove('changed');
  } else {
    control = document.createElement('div'); control.className = 'field-value readonly'; control.textContent = asText(value);
  }
  wrapper.append(title, control);
  if (isEditable && original !== undefined && JSON.stringify(original) !== JSON.stringify(value)) {
    const before = document.createElement('div'); before.className = 'original-value';
    const caption = document.createElement('strong'); caption.textContent = 'Original: ';
    const content = document.createElement('span'); content.textContent = asText(original);
    before.append(caption, content); wrapper.append(before);
  }
  addEvidence(wrapper, evidence);
  return wrapper;
}

function getPointer(root, path) {
  const parts = path.slice(1).split('/').map(part => part.replaceAll('~1', '/').replaceAll('~0', '~'));
  let current = root;
  for (const part of parts) current = Array.isArray(current) ? current[Number(part)] : current?.[part];
  return current;
}

function section(title, subtitle = '') {
  const card = document.createElement('section'); card.className = 'section-card';
  const head = document.createElement('div'); head.className = 'section-head';
  const labels = document.createElement('div'); const h = document.createElement('h3'); h.textContent = title; labels.append(h);
  if (subtitle) { const p = document.createElement('p'); p.textContent = subtitle; labels.append(p); }
  head.append(labels); card.append(head);
  const body = document.createElement('div'); body.className = 'section-body'; card.append(body);
  return { card, body };
}

const metadataLabels = {
  resolution_number_raw: 'Resolución literal', resolution_number_normalized: 'Resolución normalizada', issue_date: 'Fecha de emisión',
  legal_valid_from: 'Vigencia desde', legal_valid_to: 'Vigencia hasta', career_id: 'Código de carrera', career_name: 'Carrera',
  plan_id: 'Código de plan', plan_name: 'Plan de estudio', act_type: 'Tipo de acto', applies_to_cohorts: 'Cohortes aplicables',
  amends: 'Modifica', repeals: 'Deroga', supersedes: 'Reemplaza', title: 'Título oficial',
};
const assertionLabels = { subject: 'Sujeto', predicate: 'Relación', object: 'Objeto', value: 'Valor', valid_from: 'Vigencia desde', valid_to: 'Vigencia hasta', date_precision: 'Precisión temporal' };

function renderTables(manifest, original) {
  const wrap = document.createElement('div');
  const tables = manifest.content?.tables || [];
  const oldTables = original.content?.tables || [];
  if (!tables.length) { wrap.textContent = 'La extracción no contiene tablas.'; return wrap; }
  tables.forEach((table, tableIndex) => {
    const oldTable = oldTables[tableIndex] || {};
    const card = document.createElement('div'); card.className = 'table-card';
    const meta = document.createElement('div'); meta.className = 'table-meta';
    const title = document.createElement('span'); const strong = document.createElement('strong'); strong.textContent = `Tabla ${Number(table.table_index ?? tableIndex) + 1}`; title.append(strong, document.createTextNode(` · ${table.table_type || 'tipo no identificado'} · página ${table.page ?? '—'}`));
    const source = document.createElement('span'); source.textContent = `${table.source || 'Docling'}${table.review_required ? ' · requiere atención' : ''}`;
    meta.append(title, source); card.append(meta);
    if (Array.isArray(table.review_reasons) && table.review_reasons.length) {
      const alert = document.createElement('div'); alert.className = 'warning'; alert.textContent = table.review_reasons.join(' · '); card.append(alert);
    }
    const scroll = document.createElement('div'); scroll.className = 'table-scroll';
    const grid = document.createElement('table'); grid.className = 'data-table';
    if (Array.isArray(table.columns) && table.columns.length) {
      const thead = document.createElement('thead'); const tr = document.createElement('tr');
      table.columns.forEach((column, columnIndex) => {
        const th = document.createElement('th');
        th.textContent = table.column_header_paths?.[columnIndex]?.join(' › ') || String(column ?? ''); tr.append(th);
      });
      thead.append(tr); grid.append(thead);
    }
    const tbody = document.createElement('tbody');
    (table.rows || []).forEach((row, rowIndex) => {
      const cells = Array.isArray(row) ? row : row.cells || [];
      const tr = document.createElement('tr');
      cells.forEach((cell, cellIndex) => {
        const td = document.createElement('td'); const objectCell = cell && typeof cell === 'object' ? cell : { text: cell };
        const originalRow = oldTable.rows?.[rowIndex]; const originalCells = Array.isArray(originalRow) ? originalRow : originalRow?.cells || [];
        const originalCell = originalCells[cellIndex]; const originalValue = originalCell && typeof originalCell === 'object' ? originalCell.text : originalCell;
        const value = objectCell.text ?? '';
        const path = `/content/tables/${tableIndex}/rows/${rowIndex}/cells/${cellIndex}/text`;
        const input = document.createElement('textarea'); input.className = 'cell-input'; input.value = String(value); input.dataset.path = path; input.dataset.kind = 'string';
        if (String(originalValue ?? '') !== String(value)) input.classList.add('changed');
        input.addEventListener('input', () => trackTableChange(input, path, value)); td.append(input);
        if (String(originalValue ?? '') !== String(value)) { const before = document.createElement('div'); before.className = 'original-value'; before.textContent = `Original: ${String(originalValue ?? '—')}`; td.append(before); }
        const evidence = document.createElement('div'); evidence.className = 'cell-evidence';
        evidence.textContent = [objectCell.page || table.page ? `Pág. ${objectCell.page || table.page}` : '', Array.isArray(objectCell.bbox) ? `bbox ${objectCell.bbox.join(', ')}` : '', objectCell.confidence != null ? `Confianza ${objectCell.confidence}` : ''].filter(Boolean).join(' · ');
        if (objectCell.bbox) td.append(evidence);
        else if (evidence.textContent) td.append(evidence);
        tr.append(td);
      });
      tbody.append(tr);
    });
    grid.append(tbody); scroll.append(grid); card.append(scroll); wrap.append(card);
  });
  return wrap;
}

function trackTableChange(input, path, original) {
  input.classList.add('changed');
  if (input.value === String(original ?? '')) state.changes.delete(path);
  else state.changes.set(path, input.value);
  renderActionState();
}

function tableStats(manifest) {
  const tables = manifest?.content?.tables || [];
  let rows = 0; let cells = 0; let filled = 0;
  for (const table of tables) for (const row of table.rows || []) {
    rows += 1;
    const values = Array.isArray(row) ? row : row.cells || [];
    cells += values.length;
    filled += values.filter(cell => String(cell && typeof cell === 'object' ? cell.text ?? '' : cell ?? '').trim()).length;
  }
  return { tables: tables.length, rows, cells, filled };
}

function renderCandidatePanel(root) {
  const runs = state.detail.candidateRuns || [];
  const card = section('Ejecuciones de reproceso', 'Candidatos inmutables para comparar. No reemplazan el manifiesto ni publican en Neo4j.');
  if (!runs.length) {
    card.body.textContent = 'Aún no hay candidatos de reproceso para este documento.';
    root.append(card.card); return;
  }
  if (state.detail.selectedCandidate) {
    const selected = document.createElement('div'); selected.className = 'candidate-summary';
    selected.textContent = `Borrador basado en ETL ${state.detail.selectedCandidate.etl_version} · ejecución ${state.detail.selectedCandidate.run_id}. La revisión pendiente se conserva hasta la aprobación humana.`;
    card.body.append(selected);
  }
  const toolbar = document.createElement('div'); toolbar.className = 'candidate-toolbar';
  const select = document.createElement('select'); select.className = 'field-value'; select.id = 'candidate-run';
  for (const run of runs) {
    const option = document.createElement('option');
    option.value = JSON.stringify({ etl_version: run.etl_version, run_id: run.run_id });
    option.textContent = `ETL ${run.etl_version} · ${run.run_id} · ${run.table_count ?? 0} tablas · ${run.completed_at || 'fecha no disponible'}`;
    select.append(option);
  }
  const preview = document.createElement('button'); preview.type = 'button'; preview.className = 'button'; preview.textContent = 'Ver comparación';
  preview.addEventListener('click', async () => {
    try {
      const run = JSON.parse(select.value);
      state.candidatePreview = await api(`/ingestions/${encodeURIComponent(state.selected)}/runs/${encodeURIComponent(run.etl_version)}/${encodeURIComponent(run.run_id)}`);
      renderDetail();
    } catch (error) { toast(`No se pudo cargar la ejecución: ${error.message}`, true); }
  });
  toolbar.append(select, preview); card.body.append(toolbar);

  if (state.candidatePreview?.run) {
    const candidate = state.candidatePreview.manifest;
    const run = state.candidatePreview.run;
    const currentStats = tableStats(state.detail.manifest);
    const newStats = tableStats(candidate);
    const summary = document.createElement('div'); summary.className = 'candidate-summary';
    summary.textContent = `Actual: ${currentStats.tables} tablas, ${currentStats.rows} filas, ${currentStats.filled}/${currentStats.cells} celdas con texto. Candidato: ${newStats.tables} tablas, ${newStats.rows} filas, ${newStats.filled}/${newStats.cells} celdas con texto. Revisión pendiente en ${run.tables_requiring_review ?? '—'} tablas.`;
    card.body.append(summary);
    const note = document.createElement('p'); note.className = 'candidate-note'; note.textContent = 'La comparación de cantidades ayuda a localizar diferencias; el texto debe contrastarse con el documento fuente antes de aprobar.'; card.body.append(note);
    (candidate.content?.tables || []).forEach((table, index) => {
      const title = document.createElement('h4'); title.className = 'candidate-table-title'; title.textContent = `Tabla ${Number(table.table_index ?? index) + 1} · página ${table.page ?? '—'} · ${table.source || 'Docling'}`; card.body.append(title);
      const scroll = document.createElement('div'); scroll.className = 'table-scroll';
      const grid = document.createElement('table'); grid.className = 'data-table';
      if (table.columns?.length) {
        const head = document.createElement('thead'); const tr = document.createElement('tr');
        table.columns.forEach((column, columnIndex) => { const th = document.createElement('th'); th.textContent = table.column_header_paths?.[columnIndex]?.join(' › ') || String(column ?? ''); tr.append(th); });
        head.append(tr); grid.append(head);
      }
      const body = document.createElement('tbody');
      (table.rows || []).forEach(row => {
        const tr = document.createElement('tr'); const cells = Array.isArray(row) ? row : row.cells || [];
        cells.forEach(cell => { const td = document.createElement('td'); td.className = 'candidate-cell'; td.textContent = String(cell && typeof cell === 'object' ? cell.text ?? '∅' : cell ?? '∅'); tr.append(td); });
        body.append(tr);
      });
      grid.append(body); scroll.append(grid); card.body.append(scroll);
    });
    const adopt = document.createElement('button'); adopt.type = 'button'; adopt.className = 'button primary candidate-adopt'; adopt.textContent = 'Usar este candidato en el borrador';
    adopt.addEventListener('click', async () => {
      if (!window.confirm('Se conservará el borrador actual en el historial y el candidato pasará a ser la base editable. ¿Continuar?')) return;
      const request = { expected_generation: state.detail.draftGeneration, etl_version: run.etl_version, run_id: run.run_id, note: 'Candidato seleccionado desde comparación de revisión.' };
      try {
        await api(`/ingestions/${encodeURIComponent(state.selected)}/draft/from-run`, { method: 'POST', body: JSON.stringify(request) });
        toast('Candidato seleccionado. El borrador anterior quedó en el historial.');
        state.candidatePreview = null; await loadDetail(state.selected, false);
      } catch (error) {
        toast(error.status === 409 ? 'El borrador cambió en otra sesión. Recarga antes de continuar.' : `No se pudo seleccionar: ${error.message}`, true);
        if (error.status === 409) await loadDetail(state.selected, false);
      }
    });
    card.body.append(adopt);
  }
  root.append(card.card);
}

function renderDetail() {
  const root = $('#workspace'); root.replaceChildren();
  const { manifest, originalManifest } = state.detail;
  const header = document.createElement('div'); header.className = 'document-header';
  const left = document.createElement('div');
  const eyebrow = document.createElement('p'); eyebrow.className = 'eyebrow'; eyebrow.textContent = 'DOCUMENTO EN REVISIÓN';
  const title = document.createElement('h2'); title.textContent = manifest.source?.filename || state.selected;
  const sub = document.createElement('p'); sub.className = 'document-subtitle'; sub.textContent = `${manifest.document_id || 'Identificador no confirmado'} · SHA-256 ${state.selected}`;
  left.append(eyebrow, title, sub); header.append(left); root.append(header);

  const reasons = manifest.review?.reasons || reasonsForSelected();
  if (reasons.length) {
    const alerts = document.createElement('div'); alerts.className = 'warning-list';
    reasons.forEach(reason => { const item = document.createElement('div'); item.className = 'warning'; item.textContent = reason; alerts.append(item); });
    root.append(alerts);
  }
  renderCandidatePanel(root);

  const meta = section('Metadatos', 'Corrige solo valores existentes. La evidencia y la extracción original se conservan.');
  const fields = document.createElement('div'); fields.className = 'field-list';
  for (const [key, label] of Object.entries(metadataLabels)) {
    if (!(key in (manifest.metadata || {}))) continue;
    fields.append(createEditor({ label, path: `/metadata/${escapePointer(key)}`, original: originalManifest.metadata?.[key], value: manifest.metadata[key], evidence: manifest.evidence?.[key] || (key.startsWith('resolution_number') ? manifest.evidence?.resolution_number : undefined), multiline: typeof manifest.metadata[key] === 'object' }));
  }
  meta.body.append(fields); root.append(meta.card);

  const assertions = section('Afirmaciones', 'Las relaciones y su temporalidad se guardan en el grafo tras la aprobación.');
  const assertionList = manifest.assertions || [];
  if (!assertionList.length) assertions.body.textContent = 'No se extrajeron afirmaciones normativas.';
  assertionList.forEach((item, index) => {
    const card = document.createElement('div'); card.className = 'assertion-card';
    const heading = document.createElement('div'); heading.className = 'assertion-heading'; heading.textContent = `AFIRMACIÓN ${index + 1}`;
    const grid = document.createElement('div'); grid.className = 'assertion-grid';
    for (const [key, label] of Object.entries(assertionLabels)) {
      if (!(key in item)) continue;
      grid.append(createEditor({ label, path: `/assertions/${index}/${escapePointer(key)}`, original: originalManifest.assertions?.[index]?.[key], value: item[key], multiline: typeof item[key] === 'object' }));
    }
    card.append(heading, grid); addEvidence(card, item.evidence); assertions.body.append(card);
  });
  root.append(assertions.card);

  const tables = section('Tablas y celdas', 'Se permite corregir texto existente. Filas, columnas, evidencia y coordenadas no se modifican.');
  tables.body.append(renderTables(manifest, originalManifest)); root.append(tables.card);

  const blocks = manifest.content?.blocks || [];
  if (blocks.length) {
    const context = section('Contexto textual extraído', `${blocks.length} bloques de texto · solo lectura`);
    const list = document.createElement('div'); list.className = 'context-list';
    blocks.slice(0, 160).forEach(block => {
      const line = document.createElement('div'); line.className = 'context-item';
      const page = document.createElement('strong'); page.textContent = `Pág. ${block.page ?? '—'}`;
      const text = document.createElement('span'); text.textContent = block.text || '';
      line.append(page, text); list.append(line);
    });
    context.body.append(list); root.append(context.card);
  }

  const panel = document.createElement('div'); panel.className = 'decision-panel';
  const note = document.createElement('div'); note.className = 'review-note';
  const label = document.createElement('label'); label.textContent = 'NOTA DE REVISIÓN'; label.htmlFor = 'review-note';
  const input = document.createElement('input'); input.id = 'review-note'; input.maxLength = 2000; input.placeholder = 'Explica brevemente las correcciones o la decisión';
  note.append(label, input);
  const buttons = document.createElement('div'); buttons.className = 'decision-buttons';
  const save = document.createElement('button'); save.className = 'button primary'; save.id = 'save-draft'; save.textContent = 'Guardar correcciones'; save.addEventListener('click', saveDraft);
  const approve = document.createElement('button'); approve.className = 'button approve'; approve.id = 'approve'; approve.textContent = 'Aprobar y publicar'; approve.addEventListener('click', approveDocument);
  buttons.append(save, approve); panel.append(note, buttons); root.append(panel);
  renderActionState();
}

function reasonsForSelected() {
  return reasons(state.items.find(item => item.sha256 === state.selected) || {});
}

function renderActionState() {
  const save = $('#save-draft'); const approve = $('#approve');
  if (!save || !approve) return;
  const invalidJson = [...document.querySelectorAll('.field-value[data-kind="json"]')].some(input => input.validationMessage);
  save.disabled = state.saving || state.changes.size === 0 || invalidJson;
  approve.disabled = state.saving || state.changes.size > 0;
}

async function loadQueue() {
  try {
    const [queue, session] = await Promise.all([api('/ingestions?status=REVIEW_REQUIRED'), api('/session')]);
    state.items = queue.items || [];
    $('#reviewer').textContent = session.email || 'Cuenta autorizada';
    renderQueue();
    if (state.selected && state.items.some(item => item.sha256 === state.selected)) await loadDetail(state.selected, false);
  } catch (error) {
    $('#queue-list').innerHTML = `<div class="error-state">No fue posible cargar la bandeja.<br>${escapeHtml(error.message)}</div>`;
  }
}

async function loadDetail(sha, rerenderQueue = true) {
  state.selected = sha; state.changes.clear(); state.candidatePreview = null;
  if (rerenderQueue) renderQueue();
  $('#workspace').innerHTML = '<div class="empty-state">Cargando elementos extraídos…</div>';
  try { state.detail = await api(`/ingestions/${encodeURIComponent(sha)}`); renderDetail(); }
  catch (error) { $('#workspace').innerHTML = `<div class="error-state">No fue posible cargar el documento.<br>${escapeHtml(error.message)}</div>`; }
}

async function saveDraft() {
  if (!state.detail || !state.changes.size) return;
  const changes = [...state.changes.entries()].map(([path, value]) => ({ path, value }));
  if (changes.some(change => change.value && typeof change.value === 'object' && change.value.__invalid_json__)) { toast('Corrige los campos JSON antes de guardar.', true); return; }
  state.saving = true; renderActionState();
  try {
    await api(`/ingestions/${encodeURIComponent(state.selected)}/draft`, { method: 'PATCH', body: JSON.stringify({ expected_generation: state.detail.draftGeneration, note: $('#review-note').value, changes }) });
    toast('Correcciones guardadas con registro de auditoría.');
    await loadDetail(state.selected, false);
  } catch (error) {
    toast(error.status === 409 ? 'El borrador cambió en otra sesión. Recarga antes de volver a guardar.' : `No se pudo guardar: ${error.message}`, true);
    if (error.status === 409) await loadDetail(state.selected, false);
  } finally { state.saving = false; renderActionState(); }
}

async function approveDocument() {
  if (!state.detail || state.changes.size) { toast('Guarda las correcciones antes de aprobar.', true); return; }
  const note = $('#review-note').value.trim();
  if (note.length < 2) { toast('Agrega una nota breve antes de publicar.', true); $('#review-note').focus(); return; }
  if (!window.confirm('La aprobación publicará esta versión en Neo4j. ¿Confirmas la revisión?')) return;
  state.saving = true; renderActionState();
  try {
    const result = await api(`/ingestions/${encodeURIComponent(state.selected)}/approve`, { method: 'POST', body: JSON.stringify({ expected_generation: state.detail.draftGeneration, note }) });
    toast(result.status === 'PUBLISHED' ? 'Documento aprobado y publicado en Neo4j.' : `Estado: ${result.status}`);
    state.selected = null; state.detail = null; await loadQueue();
  } catch (error) { toast(error.status === 409 ? error.message : `No se pudo aprobar: ${error.message}`, true); }
  finally { state.saving = false; renderActionState(); }
}

function escapeHtml(value) { const element = document.createElement('span'); element.textContent = String(value); return element.innerHTML; }

$('#search').addEventListener('input', renderQueue);
loadQueue();
