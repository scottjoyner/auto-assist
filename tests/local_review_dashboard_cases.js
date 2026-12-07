'use strict';
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
class Element {
  constructor() { this.children = []; this.value = ''; }
  set textContent(value) { this.children = []; this.value = String(value); }
  get textContent() { return this.value + this.children.map(c => c.textContent).join(' '); }
  set innerHTML(_) { throw new Error('history rendering must use textContent'); }
  appendChild(child) { this.children.push(child); return child; }
  createTHead() { return this.appendChild(new Element()); }
  createTBody() { return this.appendChild(new Element()); }
  insertRow() { return this.appendChild(new Element()); }
  insertCell() { return this.appendChild(new Element()); }
}
const wrap = new Element();
const live = new Element(); live.textContent = 'live session count unchanged';
const pending = [];
const context = {window: {}, document: {
  getElementById: id => id === 'local-review-observations' ? wrap : live,
  createElement: () => new Element(),
}, fetch: (url, opts) => {
  assert.equal(url, '/api/fleet/local-review-observations');
  assert.equal(opts.cache, 'no-store');
  return new Promise(resolve => pending.push(resolve));
}};
vm.runInNewContext(fs.readFileSync(process.argv[2], 'utf8'), context);
const ui = context.window.FleetDashboardUI;
const totals = {responses: 73, prompt_tokens: 23650, completion_tokens: 10539, total_tokens: 34189};
const data = {schema: 'assistx.local-review-summary.v1', historical_only: true,
  production_admission: false, engineering_acceptance_verified: false, status: 'recorded',
  totals, groups: [{host: '<img src=x>', model: 'model', queue_state: 'candidate', ...totals}]};
const empty = {...data, status: 'no_imported_evidence', groups: [], totals: {responses:0,prompt_tokens:0,completion_tokens:0,total_tokens:0}};
(async () => {
  ui.renderLocalReviewObservations(data);
  assert.match(wrap.textContent, /73 observed responses/);
  assert.match(wrap.textContent, /34,189 reported tokens/);
  assert.match(wrap.textContent, /<img src=x>/);
  assert.equal(live.textContent, 'live session count unchanged');
  ui.renderLocalReviewObservations(empty); assert.equal(wrap.textContent, 'No imported historical evidence');
  for (const bad of [null, {...data, production_admission:true}, {...data, historical_only:false},
    {...data, engineering_acceptance_verified:true}, {...data, totals:{...totals,responses:74}},
    {...data, groups:[{...data.groups[0],queue_state:'accepted'}]}, {...data, status:'no_imported_evidence'}]) {
    ui.renderLocalReviewObservations(bad); assert.equal(wrap.textContent, 'Historical evidence unavailable or unverified');
  }
  const older = ui.loadLocalReviewObservations(); const newer = ui.loadLocalReviewObservations();
  pending[1]({ok:true,json:async()=>data}); await newer;
  pending[0]({ok:true,json:async()=>empty}); await older;
  assert.match(wrap.textContent, /73 observed responses/);
  const failed = ui.loadLocalReviewObservations(); pending[2]({ok:false}); await failed;
  assert.equal(wrap.textContent, 'Historical evidence unavailable or unverified');
  console.log('historical panel: recorded, empty, malformed, unavailable, safe text, stale replay, live counters isolated PASS');
})().catch(error => {console.error(error);process.exitCode=1;});
