import assert from 'node:assert/strict';
import { readFile } from 'node:fs/promises';
import { JSDOM, VirtualConsole } from 'jsdom';

const html = await readFile(new URL('../src/grimmlink_adapter/static/metadata.html', import.meta.url), 'utf8');
const virtualConsole = new VirtualConsole();
const errors = [];
virtualConsole.on('jsdomError', error => errors.push(error));
const response = data => ({ ok: true, status: 200, json: async () => data });
const library = { id: 9, name: 'หนังสือ', paths: [], policy: { mappings: [], fields: [], autoEnabled: true } };
const activity = {
  runs: [{ id: 1, requested_by: 'auto', state: 'completed', updated_at: 1800000000,
    result: { checked: 240, total: 240, historyComplete: true, counts: { in_sync: 230, blocked: 2, needs_review: 3, failed: 5 } } },
    { id: 2, requested_by: 'manual', state: 'running', updated_at: 1800000000,
      result: { checked: 4, total: 20, currentBook: { bookId: 700, title: 'เล่มที่กำลังตรวจ', number: 5 } } }],
  items: [
    { book_id: 646, result: { title: '<img src=x onerror=alert(1)>', state: 'failed', reason: 'book_file_not_found' } },
    { book_id: 647, result: { title: 'หนังสือ OPF เสีย', state: 'needs_review', reason: 'metadata_source_invalid' } },
  ], events: [],
};
const requests = [];
const dom = new JSDOM(html, {
  url: 'http://localhost/#metadata', runScripts: 'dangerously', virtualConsole,
  beforeParse(window) {
    window.sessionStorage.setItem('grimmlink.metadata.session', 'test-token');
    window.Element.prototype.scrollIntoView = () => {};
    window.scrollTo = () => {};
    window.confirm = () => true;
    window.setInterval = () => 0;
    window.fetch = async (url, options) => {
      requests.push([url, options?.method]);
      if (url.endsWith('/automation/libraries')) return response({ libraries: [library], roots: [], workerEnabled: true, accountConnected: true });
      if (url.includes('/automation/activity?')) return response(activity);
      if (url.includes('/automation/runs/1/results')) return response({ items: [{ book_id: 646, result: { title: 'เล่มจากรอบนี้', state: 'failed', reason: 'book_file_not_found' } }], total: 1, historyComplete: true });
      if (url.endsWith('/automation/runs/1/retry') && options?.method === 'POST') return response({ runId: 'retry-id' });
      if (url.endsWith('/capabilities')) return response({});
      if (url.endsWith('/local/readers/abc') && options.method === 'DELETE') {
        assert.equal(JSON.parse(options.body).username, 'reader');
        return response({revoked:true});
      }
      if (url.endsWith('/local/readers/pair')) return response({code:'006172'});
      if (url.endsWith('/local/readers')) return response({
        devices:[{id:'abc',name:'<img src=x>',lastSeen:1234,pending:1}],confirmLogin:true
      });
      if (url.endsWith('/local/devices')) return response({devices:[
        {name:'<img src=x onerror=alert(1)>',source:'koreader',outcome:'conflict',lastAttempt:1800000000,lastSuccess:null},
        {name:'Tablet',source:'readest',outcome:'failed',errorCode:502,lastAttempt:1800000000,lastSuccess:1700000000},
      ]});
      throw new Error(`Unexpected request: ${url}`);
    };
  },
});
const waitFor = async fn => {
  for (let i = 0; i < 100; i++) { if (fn()) return; await new Promise(resolve => setTimeout(resolve, 5)); }
  throw new Error('Timed out waiting for Metadata UI');
};
const doc = dom.window.document;
await waitFor(() => doc.querySelector('#automationLibrary option'));
doc.querySelector('#automationLibrary').onchange();
await waitFor(() => doc.querySelector('#automationResults').textContent.includes('หนังสือ OPF เสีย'));
const results = doc.querySelector('#automationResults');
assert.match(doc.querySelector('#automationRuns').textContent, /ต้องตรวจสอบ 5/);
assert.match(doc.querySelector('#automationRuns').textContent, /กำลังตรวจเล่มที่ 5: เล่มที่กำลังตรวจ/);
const runDetails = doc.querySelector('#automationRuns details[data-run-id="1"]');
runDetails.open = true;
await waitFor(() => runDetails.textContent.includes('เล่มจากรอบนี้'));
const retry = Array.from(doc.querySelectorAll('#automationRuns button')).find(button => button.textContent === 'ตรวจซ้ำเฉพาะเล่มที่มีปัญหา');
await retry.onclick();
await waitFor(() => requests.some(([url, method]) => url.endsWith('/automation/runs/1/retry') && method === 'POST'));
await waitFor(() => doc.querySelector('#automationMessage').textContent.includes('เข้าคิวตรวจซ้ำ'));
await waitFor(() => doc.querySelector('#automationRuns details[data-run-id="1"]')?.textContent.includes('เล่มจากรอบนี้'));
assert.match(results.textContent, /ปัญหาล่าสุดของ Library/);
assert.match(results.textContent, /ไม่พบไฟล์หนังสือหรือไฟล์ Metadata ที่ต้องใช้/);
assert.match(results.textContent, /อ่านไฟล์ OPF หรือ metadata sidecar ไม่ได้/);
assert.ok(results.textContent.includes('<img src=x onerror=alert(1)>'));
assert.equal(results.querySelector('img'), null, 'book titles must be displayed as text');
assert.equal(results.querySelector('details[open]'), null, 'issues are visible without opening details');
dom.window.location.hash = '#devices';
await waitFor(() => doc.querySelectorAll('#deviceList article').length === 2);
assert.match(doc.querySelector('#deviceList').textContent, /รอเลือกตำแหน่ง/);
assert.match(doc.querySelector('#deviceList').textContent, /HTTP 502/);
assert.equal(doc.querySelector('#deviceList img'),null);
assert.equal(doc.querySelector('#devices').hidden,false);
await waitFor(() => doc.querySelector('#readerGrants article'));
assert.equal(doc.querySelector('#readerGrants img'),null);
assert.match(doc.querySelector('#readerGrants').textContent, /รอส่ง 1/);
doc.querySelector('#readerUser').value = 'reader';
doc.querySelector('#readerPassword').value = 'example';
doc.querySelector('#readerPair').click();
await waitFor(() => doc.querySelector('#readerPin').textContent === '006172');
assert.ok(requests.some(([url, method]) => url.endsWith('/local/readers/pair') && method === 'POST'));
assert.equal(doc.querySelector('#readerPassword').value, '');
const revoke = doc.querySelector('#readerGrants button');
await revoke.onclick();
assert.ok(!requests.some(([,method]) => method === 'DELETE'));
doc.querySelector('#readerPassword').value = 'example';
await revoke.onclick();
assert.equal(doc.querySelector('#readerPassword').value, '');
assert.ok(requests.some(([url,method]) => method === 'DELETE' && url.endsWith('/local/readers/abc')));
assert.deepEqual(errors, []);
dom.window.close();
console.log('Metadata activity UI: ok');
