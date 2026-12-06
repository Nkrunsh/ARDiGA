const form = document.querySelector('#ask-form');
const queryInput = document.querySelector('#query');
const submitButton = document.querySelector('#submit');
const usage = document.querySelector('#usage');
const errorBox = document.querySelector('#error');
const loading = document.querySelector('#loading');
const result = document.querySelector('#result');

function element(tag, className, text) {
  const node = document.createElement(tag);
  if (className) node.className = className;
  if (text !== undefined) node.textContent = text;
  return node;
}

async function updateUsage() {
  try {
    const response = await fetch('/api/usage');
    const data = await response.json();
    usage.textContent = `Consultas de hoy: ${data.used}/${data.limit} · ${data.remaining} disponibles`;
  } catch {
    usage.textContent = 'No se pudo leer el uso local';
  }
}

async function checkConnection() {
  const dot = document.querySelector('#connection-dot');
  const label = document.querySelector('#connection-text');
  try {
    const response = await fetch('/api/health');
    if (!response.ok) throw new Error('API no disponible');
    dot.className = 'dot ready';
    label.textContent = 'API de consulta conectada';
  } catch {
    dot.className = 'dot failed';
    label.textContent = 'Inicia la conexión gcloud proxy';
  }
}

function showCitations(items) {
  const list = document.querySelector('#citations');
  list.replaceChildren();
  document.querySelector('#citation-count').textContent = `${items.length} citas`;
  if (!items.length) {
    list.append(element('div', 'empty-citations', 'La respuesta no incluyó citas recuperadas.'));
    return;
  }
  for (const item of items) {
    const card = element('article', 'citation');
    const head = element('div', 'citation-head');
    head.append(element('span', 'doc', item.sourceFilename || item.documentId || 'Documento ICID'));
    if (item.decree) head.append(element('span', 'tag', `Res. ${item.decree}`));
    if (item.article) head.append(element('span', 'tag', `Art. ${item.article}`));
    if (item.page !== null && item.page !== undefined) head.append(element('span', 'tag', `Pág. ${item.page}`));
    card.append(head);
    card.append(element('p', '', item.text || 'La API no entregó texto para esta cita.'));
    if (item.validFrom || item.validTo || item.datePrecision) {
      const validity = [item.validFrom && `Desde ${item.validFrom}`, item.validTo && `hasta ${item.validTo}`, item.datePrecision && `precisión: ${item.datePrecision}`].filter(Boolean).join(' · ');
      card.append(element('div', 'tag', `Vigencia: ${validity}`));
    }
    if (item.graph_context && Object.keys(item.graph_context).length) {
      const details = element('details');
      details.append(element('summary', '', 'Ver contexto del grafo'));
      details.append(element('div', 'graph-context', JSON.stringify(item.graph_context, null, 2)));
      card.append(details);
    }
    list.append(card);
  }
}

function appendInlineText(parent, text) {
  const pattern = /(\*\*[^*]+\*\*|`[^`]+`)/g;
  let start = 0;
  for (const match of text.matchAll(pattern)) {
    parent.append(document.createTextNode(text.slice(start, match.index)));
    const token = match[0];
    const node = token.startsWith('**') ? document.createElement('strong') : document.createElement('code');
    node.textContent = token.startsWith('**') ? token.slice(2, -2) : token.slice(1, -1);
    parent.append(node);
    start = match.index + token.length;
  }
  parent.append(document.createTextNode(text.slice(start)));
}

function renderAnswer(container, text) {
  container.replaceChildren();
  let list = null;
  for (const line of String(text).split(/\r?\n/)) {
    const bullet = line.match(/^\s*[-*]\s+(.+)$/);
    if (bullet) {
      if (!list) {
        list = document.createElement('ul');
        container.append(list);
      }
      const item = document.createElement('li');
      appendInlineText(item, bullet[1]);
      list.append(item);
    } else if (line.trim()) {
      list = null;
      const paragraph = document.createElement('p');
      appendInlineText(paragraph, line);
      container.append(paragraph);
    } else {
      list = null;
    }
  }
}

form.addEventListener('submit', async (event) => {
  event.preventDefault();
  const query = queryInput.value.trim();
  if (query.length < 3) return;
  errorBox.hidden = true;
  result.hidden = true;
  loading.hidden = false;
  submitButton.disabled = true;
  try {
    const response = await fetch('/api/ask', {
      method: 'POST', headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({query, top_k: Number(document.querySelector('#top-k').value)}),
    });
    const payload = await response.json();
    if (!response.ok) throw new Error(payload.detail || `Error HTTP ${response.status}`);
    renderAnswer(document.querySelector('#answer'), payload.answer || 'No se recibió una respuesta.');
    showCitations(Array.isArray(payload.citations) ? payload.citations : []);
    result.hidden = false;
  } catch (error) {
    errorBox.textContent = error.message || 'No fue posible completar la consulta.';
    errorBox.hidden = false;
  } finally {
    loading.hidden = true;
    submitButton.disabled = false;
    await updateUsage();
  }
});

updateUsage();
checkConnection();
