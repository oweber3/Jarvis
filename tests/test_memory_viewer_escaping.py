"""Memory viewer escapes stored, model-made and error text in every HTML and handler sink."""
from __future__ import annotations

import json
import re
import shutil
import subprocess

import pytest

flask = pytest.importorskip("flask")


@pytest.fixture
def page_html(tmp_path, monkeypatch):
    from desktop_app import memory_viewer
    db_path = str(tmp_path / "jarvis.db")
    monkeypatch.setattr(memory_viewer, "_get_db_path", lambda: db_path)
    memory_viewer.app.config["TESTING"] = True
    return memory_viewer.app.test_client().get("/").get_data(as_text=True)


def _extract_script(html: str) -> str:
    match = re.search(r"<script>(.*)</script>", html, re.DOTALL)
    assert match, "expected an inline <script> block in the memory viewer page"
    return match.group(1)


def _run_node(script: str) -> dict:
    node = shutil.which("node")
    if not node:
        pytest.skip("Node.js is not available")
    proc = subprocess.run([node], input=script, capture_output=True, text=True, encoding="utf-8", timeout=15)
    assert proc.returncode == 0, f"node failed:\nstdout: {proc.stdout}\nstderr: {proc.stderr}"
    return json.loads(proc.stdout)


@pytest.mark.unit
def test_no_unescaped_template_sinks_or_dynamic_inline_onclick(page_html):
    assert "<h3>${meal.description}</h3>" not in page_html
    assert "<span>${message}</span>" not in page_html
    assert "log.innerHTML += `<div>${msg.date}: ${detail}</div>`" not in page_html
    assert "log.innerHTML += `<div>${msg.node}:" not in page_html
    # No dynamic interpolation inside inline event handler attributes.
    dynamic_inline = re.findall(r'on[a-z]+\s*=\s*"[^"]*\$\{[^"]+\}[^"]*"', page_html, re.IGNORECASE)
    assert dynamic_inline == [], f"found dynamic inline event handlers: {dynamic_inline}"


@pytest.mark.unit
def test_rendered_html_and_logs_treat_xss_as_text_and_keep_unicode(page_html):
    js = _extract_script(page_html)
    # Build a harness that runs the actual functions extracted from the served page.
    harness = r"""
const htmlPayload = '<img src=x onerror="window.__xss=1">';
const attrPayload = `node' id="x" onclick="window.__xss=2" );window.__xss=3;//`;
const unicodeText = 'Café & "tea" <sweet> \'ok\' — 日本語 Привет';

class FakeEl {
  constructor(tag = 'div') {
    this.tagName = tag.toUpperCase();
    this._innerHTML = '';
    this.textContent = '';
    this.children = [];
    this.dataset = {};
    this.style = {};
    this.className = '';
    this.listeners = {};
    this.scrollTop = 0;
    this.scrollHeight = 0;
    this.disabled = false;
  }
  set innerHTML(val) {
    this._innerHTML = String(val);
    this.children = [];
  }
  get innerHTML() {
    return this._innerHTML;
  }
  appendChild(child) {
    this.children.push(child);
    return child;
  }
  querySelector(sel) {
    return this._map ? (this._map[sel] || new FakeEl()) : new FakeEl();
  }
  querySelectorAll(sel) {
    // Capture buttons/rows created via innerHTML so addEventListener calls work.
    if (this._queryAllMap && this._queryAllMap[sel]) return this._queryAllMap[sel];
    return [];
  }
  addEventListener(evt, fn) {
    this.listeners[evt] = fn;
  }
  remove() {}
  closest() { return null; }
  getContext() { return {}; }
}

const elements = {};
function getEl(id) {
  if (!elements[id]) elements[id] = new FakeEl();
  return elements[id];
}

const memoryList = new FakeEl();
const mealList = new FakeEl();
const listsList = new FakeEl();
const memoriesContent = memoryList;
const mealsContent = mealList;
const listsContent = listsList;
const memoriesPane = new FakeEl();
memoriesPane._map = { '.memory-list': memoryList };
const mealsPane = new FakeEl();
mealsPane._map = { '.memory-list': mealList };
const listsPane = new FakeEl();
listsPane._map = { '.memory-list': listsList };
const searchInput = getEl('search-input');
const fromDateInput = getEl('from-date');
const toDateInput = getEl('to-date');
const mealsFromDateInput = getEl('meals-from-date');
const mealsToDateInput = getEl('meals-to-date');
const tabs = [];
const topicsCloud = getEl('topics-cloud');

elements['memories-content'] = memoriesPane;
elements['meals-content'] = mealsPane;
elements['lists-content'] = listsPane;
elements['detail-sidebar'] = new FakeEl();
elements['import-log'] = new FakeEl();
elements['import-status'] = new FakeEl();
elements['import-count'] = new FakeEl();
elements['import-bar'] = new FakeEl();
elements['import-progress'] = new FakeEl();
elements['import-actions'] = new FakeEl();
elements['btn-start-import'] = new FakeEl();
elements['btn-cancel-import'] = new FakeEl();
elements['consolidate-log'] = new FakeEl();
elements['consolidate-status'] = new FakeEl();
elements['consolidate-count'] = new FakeEl();
elements['consolidate-bar'] = new FakeEl();
elements['consolidate-progress'] = new FakeEl();
elements['consolidate-actions'] = new FakeEl();
elements['btn-start-consolidate'] = new FakeEl();
elements['btn-cancel-consolidate'] = new FakeEl();

const bodyChildren = [];
const document = {
  getElementById: (id) => getEl(id),
  querySelector: (sel) => null,
  querySelectorAll: () => [],
  createElement: (tag) => new FakeEl(tag),
  body: {
    appendChild: (el) => { bodyChildren.push(el); return el; },
  },
  addEventListener: () => {},
};
const window = { __xss: 0, addEventListener: () => {} };
const matchMedia = () => ({ addEventListener: () => {} });
const PRESET_NODE_IDS = new Set(['root']);
const selectedTopics = new Set();
let activeStreamLines = [];
const fetch = async (url) => {
  if (url === '/api/graph/import-diary' || url === '/api/graph/consolidate-all') {
    const text = activeStreamLines.join('\n') + '\n';
    const bytes = new TextEncoder().encode(text);
    let sent = false;
    return {
      body: {
        getReader: () => ({
          read: async () => {
            if (sent) return { done: true, value: undefined };
            sent = true;
            return { done: false, value: bytes };
          },
        }),
      },
    };
  }
  if (url.startsWith('/api/graph/node/')) {
    return {
      json: async () => ({
        node: {
          id: attrPayload,
          name: htmlPayload + ' ' + unicodeText,
          description: htmlPayload,
          data: htmlPayload,
          last_accessed: '2026-01-01T00:00:00Z',
          access_count: 1,
          data_token_count: 2,
        },
        children: [{ id: attrPayload, name: htmlPayload, has_children: false, data_token_count: 0 }],
        ancestors: [{ id: attrPayload, name: htmlPayload }],
      }),
    };
  }
  return { json: async () => ({}) };
};
const setTimeout = () => {};
const setInterval = () => 0;
const confirm = () => false;

// Load only the function declarations from the page script, skipping startup listeners/calls.
const pageScript = """ + json.dumps(js) + r""";
const startMarker = 'function escapeHtml(';
const endMarker = '// Initial load';
const snippet = pageScript.slice(pageScript.indexOf(startMarker), pageScript.indexOf(endMarker));
eval(snippet);

(async () => {
  renderTopics([{ name: htmlPayload + ' ' + unicodeText, count: 3 }]);
  renderMemories([{ id: attrPayload, date_utc: '2026-01-01', summary: htmlPayload + ' ' + unicodeText, topics_list: [htmlPayload] }]);
  renderMeals([{ id: attrPayload, description: htmlPayload + ' ' + unicodeText, ts_utc: '2026-01-01T12:00:00Z', calories_kcal: 100 }]);
  renderListsNotes([{ list: htmlPayload, items: [{ text: htmlPayload + ' ' + unicodeText, done: false }] }], [{ text: htmlPayload + ' ' + unicodeText, created: '2026-01-01T12:00:00Z' }]);
  showToast(htmlPayload + ' ' + unicodeText, 'error');
  const toast = bodyChildren[bodyChildren.length - 1];

  renderNodeDetail({
    node: { id: attrPayload, name: htmlPayload + ' ' + unicodeText, description: htmlPayload, data: htmlPayload, last_accessed: '2026-01-01T00:00:00Z', access_count: 1, data_token_count: 2 },
    children: [{ id: attrPayload, name: htmlPayload, has_children: false, data_token_count: 0 }],
    ancestors: [{ id: attrPayload, name: htmlPayload }],
  });
  const detailHtml = elements['detail-sidebar'].innerHTML;

  await editNode(attrPayload);
  const editHtml = elements['detail-sidebar'].innerHTML;

  // Test import diary progress log
  showImportDiaryModal(false);
  activeStreamLines = [
    JSON.stringify({ type: 'start', total: 1 }),
    JSON.stringify({ type: 'progress', processed: 1, total: 1, date: htmlPayload, error: htmlPayload }),
  ];
  await getEl('btn-start-import').listeners.click();
  const importLogEl = getEl('import-log');

  // Test consolidate progress log
  showConsolidateAllModal();
  activeStreamLines = [
    JSON.stringify({ type: 'start', total: 1 }),
    JSON.stringify({ type: 'progress', node: htmlPayload, before: 2, after: 1, delta: -1 }),
  ];
  await getEl('btn-start-consolidate').listeners.click();
  const consolidateLogEl = getEl('consolidate-log');

  console.log(JSON.stringify({
    topicsHtml: topicsCloud.innerHTML,
    memoriesHtml: memoryList.innerHTML,
    mealsHtml: mealList.innerHTML,
    listsHtml: listsList.innerHTML,
    toastHtml: toast.innerHTML,
    toastTexts: toast.children.map(c => c.textContent),
    detailHtml,
    editHtml,
    importLogHtml: importLogEl.innerHTML,
    importLogTexts: importLogEl.children.map(c => c.textContent),
    consolidateLogHtml: consolidateLogEl.innerHTML,
    consolidateLogTexts: consolidateLogEl.children.map(c => c.textContent),
    xss: window.__xss,
    escapedZero: escapeHtml(0),
    escapedUnicode: escapeHtml(unicodeText),
  }));
})().catch(err => { console.error(err); process.exit(1); });
"""
    res = _run_node(harness)
    payload = '<img src=x onerror="window.__xss=1">'
    assert res["xss"] == 0
    for key in ("topicsHtml", "memoriesHtml", "mealsHtml", "listsHtml", "toastHtml", "detailHtml", "editHtml",
                "importLogHtml", "consolidateLogHtml"):
        assert "<img" not in res[key].lower(), f"{key} contained raw <img: {res[key]}"
        assert 'onclick="' not in res[key].lower(), f"{key} contained inline onclick: {res[key]}"
        assert payload not in res[key], f"{key} contained raw payload"
    # Stored text still appears as readable text (escaped in HTML or verbatim in textContent).
    assert "日本語 Привет" in res["mealsHtml"]
    assert "Café &amp; &quot;tea&quot; &lt;sweet&gt; &#039;ok&#039;" in res["mealsHtml"]
    assert any(payload in t and "日本語 Привет" in t for t in res["toastTexts"])
    assert any(payload in t for t in res["importLogTexts"])
    assert any(payload in t for t in res["consolidateLogTexts"])
    assert res["escapedZero"] == "0"
    assert res["escapedUnicode"] == "Café &amp; &quot;tea&quot; &lt;sweet&gt; &#039;ok&#039; — 日本語 Привет"
