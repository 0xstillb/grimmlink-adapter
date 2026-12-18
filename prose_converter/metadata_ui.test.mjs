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
const proofDialog = doc.querySelector('#readerProofDialog');
proofDialog.showModal = () => { proofDialog.open = true; };
proofDialog.close = () => { proofDialog.open = false; };
doc.querySelector('#readerPair').click();
await waitFor(() => proofDialog.open);
doc.querySelector('#readerUser').value = 'reader';
doc.querySelector('#readerPassword').value = 'example';
doc.querySelector('#readerProofForm').dispatchEvent(new dom.window.Event('submit',{cancelable:true}));
await waitFor(() => doc.querySelector('#readerPin').textContent === '006172');
assert.ok(requests.some(([url, method]) => url.endsWith('/local/readers/pair') && method === 'POST'));
assert.equal(doc.querySelector('#readerPassword').value, '');
const revoke = doc.querySelector('#readerGrants button');
const cancelled = revoke.onclick();
await waitFor(() => proofDialog.open);
doc.querySelector('#cancelReaderProof').click();
await cancelled;
assert.ok(!requests.some(([,method]) => method === 'DELETE'));
const revoked = revoke.onclick();
await waitFor(() => proofDialog.open);
doc.querySelector('#readerPassword').value = 'example';
doc.querySelector('#readerProofForm').dispatchEvent(new dom.window.Event('submit',{cancelable:true}));
await revoked;
assert.equal(doc.querySelector('#readerPassword').value, '');
assert.ok(requests.some(([url,method]) => method === 'DELETE' && url.endsWith('/local/readers/abc')));
assert.deepEqual(errors, []);
dom.window.close();
console.log('Metadata activity UI: ok');

const libraryFixtures = [1, 2, 3, 4, 5].map(id => ({
  id, name: 'Library ' + id, paths: [],
  policy: id === 5 ? null : { mappings: [{localSubpath:'.'}], fields:[], autoEnabled:id < 3, intervalSeconds:900 }
}));
const submitted = [];
let snapshot = { schedules: [], reader: {} };
let scheduleReads = 0;
const dashboard = new JSDOM(html, {
  url:'http://localhost/?lang=en', runScripts:'dangerously', virtualConsole, pretendToBeVisual:true,
  beforeParse(window) {
    window.scrollTo = () => {};
    window.setInterval = () => 0;
    window.fetch = async (url, options) => {
      if (url.endsWith('/session/auto')) return response({accessToken:'demo', username:'Test'});
      if (url.endsWith('/capabilities')) return response({features:{firstSyncHashLookup:true}});
      if (url.endsWith('/libraries')) return response({libraries:libraryFixtures, roots:[], workerEnabled:true, accountConnected:true});
      if (url.endsWith('/schedule')) { scheduleReads++; return response(snapshot); }
      if (url.endsWith('/runs')) { submitted.push(JSON.parse(options.body)); return response({runIds:['test']}); }
      if (url.endsWith('/libraries/2')) { submitted.push(JSON.parse(options.body)); return response({policy:submitted.at(-1)}); }
      if (url.includes('/activity?')) return response({runs:[],items:[],events:[]});
      throw new Error('Unexpected dashboard request '+url);
    };
  }
});
try {
  const {document:d} = dashboard.window;
  const el = id => d.getElementById(id);
  const stage = el('stage');
  const select = selector => d.querySelector('[data-library="2"] ' + selector);
  const poll = async (state, reader = {}, rates = {}) => {
    snapshot = {schedules:[{libraryId:2,runId:'test',position:24,total:80,...state}],reader,rates};
    const before = scheduleReads;
    d.dispatchEvent(new dashboard.window.Event('visibilitychange'));
    await waitFor(() => scheduleReads > before);
    await new Promise(resolve => setTimeout(resolve, 0));
  };
  await waitFor(() => scheduleReads > 0);
  assert.equal(d.documentElement.lang, 'en');
  assert.equal(el('libraryRows').children.length, 5);
  assert.equal(el('overviewTitle').textContent,'GRIMMLINK');
  assert.equal(stage.dataset.state, 'idle');
  el('automaticLibraries').click();
  assert.equal(d.querySelectorAll('.gl-row:not([hidden])').length, 2);
  el('allLibraries').click();
  select('.gl-schedule button').click();
  select('.gl-edit select').value = '3600';
  select('.gl-edit button').click();
  await waitFor(() => select('.gl-edit').hidden);
  assert.equal(submitted[0].intervalSeconds, 3600);
  const sync = select('.gl-action');
  sync.click(); sync.click();
  await waitFor(() => stage.dataset.state === 'queue');
  assert.deepEqual(submitted.slice(1), [{libraryIds:[2],mode:'backfill_missing'}]);
  assert.equal(sync.disabled, true);
  await poll({state:'running',mode:'check'});
  assert.equal(stage.dataset.state,'scan');
  assert.equal(el('liveProgress').value,30);
  await poll({state:'running',mode:'backfill_missing'});
  assert.equal(stage.dataset.state,'sync');
  assert.match(el('glSummary').textContent,/Library 2/);
  await poll({state:'completed'}, {active:1});
  assert.match(el('activityName').textContent,/Syncing readers/);
  assert.equal(el('activityLink').hash,'#devices');
  await poll({state:'completed',issues:1});
  assert.equal(stage.dataset.state,'review');
  await poll({state:'completed'});
  assert.equal(stage.dataset.state,'idle');
  assert.equal(sync.disabled,false);
  assert.equal(el('liveProgress').hidden,true);
  const w=dashboard.window;
  const picker=el('syncDialog');
  picker.showModal = () => { picker.open = true; };
  picker.close = () => { picker.open = false; };
  el('stageSync').click();
  assert.ok(picker.open);
  assert.equal(el('syncTarget').options.length,4);
  el('dismissSync').click();
  assert.equal(submitted.length,2,'Opening the chooser never initiates work');
  el('stageSync').click();
  el('syncTarget').value='2';
  el('sendSync').click();
  await waitFor(()=>!picker.open);
  assert.deepEqual(submitted[2],{libraryIds:[2],mode:'backfill_missing'});

  // Inspect the actual inputs sent to the shader, with a fixed clock and reduced motion.
  const uniforms={};
  const gl = new Proxy({
    getShaderParameter:()=>true, getProgramParameter:()=>true, getUniformLocation:(_,k)=>k,
    uniform1f:(k,n)=>{uniforms[k]=n;}, drawArrays:(_,start,n)=>{uniforms.points=n;}
  },{get:(target,key)=>target[key] ?? (()=>{})});
  el('sculpture').getContext=()=>gl;
  for(const item of [stage,el('sculpture')]) {
    Object.defineProperties(item,{clientWidth:{value:1100},clientHeight:{value:700}});
  }
  let paint;
  w.requestAnimationFrame=fn=>{paint=fn;return 1;};
  w.matchMedia=()=>({matches:true,addEventListener(){}});
  w.ResizeObserver=w.IntersectionObserver=class {observe(){}};
  const visual=await readFile(new URL('../src/grimmlink_adapter/static/assets/live.js',import.meta.url),'utf8');
  assert.doesNotMatch(visual,/AudioContext|getUserMedia/);
  w.eval(visual);
  assert.ok(el('still').checked);
  const capture=async rates=>{
    await poll({state:'completed'}, {}, rates);
    paint(2500);
    return {...uniforms};
  };
  const baseline=await capture({});
  const scan=await capture({scan:4});
  const transfer=await capture({sync:1});
  const write=await capture({write:3});
  assert.equal(stage.dataset.visualActivity,'vortex');
  assert.equal(el('visualAuto').getAttribute('aria-pressed'),'true');
  await poll({state:'running',mode:'backfill_missing',phase:'processing'}, {}, {write:3});
  assert.equal(stage.dataset.visualActivity,'wire','Metadata sync has priority over its writes');
  w.document.querySelector('[data-visual="liquid"]').click();
  assert.equal(el('visualAuto').getAttribute('aria-pressed'),'false');
  await poll({state:'completed'}, {}, {write:3});
  assert.equal(w.document.querySelector('[data-visual="liquid"]').getAttribute('aria-pressed'),'true','Manual choice persists');
  el('visualAuto').click();
  assert.equal(el('visualAuto').getAttribute('aria-pressed'),'true');
  assert.ok(scan.size>baseline.size && scan.warp===baseline.warp);
  assert.ok(transfer.warp>baseline.warp && transfer.size===baseline.size);
  assert.ok(write.emission>baseline.emission && write.points>baseline.points);
  for(const phase of [scan,transfer,write]){
    assert.ok(phase.power>baseline.power && phase.power<1.5);
    assert.equal(phase.clock,0,'Reduced motion freezes animation time');
  }
  assert.deepEqual(errors,[]);
} finally { dashboard.window.close(); }
console.log('Live dashboard: ok');
