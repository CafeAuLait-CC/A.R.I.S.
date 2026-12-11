import assert from 'node:assert/strict';
import fs from 'node:fs';
import vm from 'node:vm';
import {Element} from './helpers/member_page.mjs';

const layouts = JSON.parse(fs.readFileSync(0, 'utf8'));
const script = fs.readFileSync(new URL('../../src/aris/interfaces/usage/static/usage-saved.js', import.meta.url), 'utf8');
for (const layout of layouts) {
  const elements = new Map([...layout.usage_html.matchAll(/\bid="([^"]+)"/g)].map(([, id]) => [id, new Element()]));
  const window = {}, document = {createElement: tag => new Element(tag)};
  vm.runInNewContext(script, {window, document, Intl, Date});
  const el = id => elements.get(id);
  const query = {node_id: 'node-a', timezone: 'UTC', start_at: '2026-11-15', end_at: '2026-11-16'};
  let response;
  const saved = window.createSavedUsage({
    el, timezone: () => 'UTC', isBusy: () => false, lock() {},
    message(value, error) {assert.ok(!error, value);},
    request: async () => ({json: async () => response}),
  });
  for (const source of ['intervals', 'daily_summary']) {
    for (const [mode, total] of [['node', 0], ['mine', null], ['mine', 0]]) {
      const snapshot = source === 'intervals';
      const view = {
        query, created_at: query.end_at, scope: mode, detail_scope: mode,
        coverage: total === null ? 'partial' : 'complete', recorded_microseconds: 0,
        verified_usage_microseconds: 0, total_usage_microseconds: total,
        covered_gpu_microseconds: 0, unknown_gpu_microseconds: 0, uncovered_gpu_microseconds: 0,
        verified_session_microseconds: null, verified_retained_gap_microseconds: null,
        session_evidence_state: 'not_assessed', cells: [], durations: [],
      };
      response = snapshot ? {view, labels: {}} : {summary: view, labels: {}, gpu_indices: {}};
      await saved.openDay({id: 'sample', source}, {node_id: query.node_id, mode});
      assert.equal(el(snapshot ? 'saved-verified' : 'saved-summary-usage').textContent, '0');
      assert.equal(el(snapshot ? 'saved-coverage' : 'saved-summary-coverage').open, mode === 'node');
      assert.equal(el(snapshot ? 'saved-total-unknown' : 'saved-summary-unknown').hidden, total !== null);
      assert.equal(el(snapshot ? 'saved-total' : 'saved-summary-total').textContent, total === null ? '未知' : '0 GPU 小时');
      if (!snapshot) assert.equal(el('saved-summary-session').textContent, '尚未评估');
    }
  }
}
console.log('Saved usage: personal and node disclosures preserve unknown totals, unassessed sessions and verified zero.');
