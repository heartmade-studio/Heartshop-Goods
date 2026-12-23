"use strict";
// Thank-you page: a refunded order ends its checkout attempt; `confirming` does not claim payment.
// Production scripts, synthetic DOM/storage, no network.
const { test } = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');
const { webcrypto } = require('node:crypto');
const assets = path.resolve(__dirname, '../../public/heartshop/assets');
const ORDER = 'hs_' + 'a'.repeat(24);
const OTHER = 'hs_' + 'd'.repeat(24);
const PAYLOAD = { qty: 1, email: 'test@example.invalid' };

async function page(lang, status, boundOrder, type = 'shipping') {
  const nodes = new Map(), session = new Map();
  const $ = id => {
    if (!nodes.has(id)) nodes.set(id, { textContent: '', hidden: false, href: '' });
    return nodes.get(id);
  };
  const context = {
    URL, URLSearchParams, Date, JSON, crypto: webcrypto, Uint8Array, TextEncoder,
    location: { search: '?o=' + ORDER, pathname: lang === 'en' ? '/heartshop/en/thank-you.html' : '/heartshop/dziekujemy.html' },
    document: { documentElement: { lang, dataset: {} }, getElementById: $, querySelector: () => null },
    sessionStorage: { getItem: k => session.get(k) ?? null, setItem: (k, v) => session.set(k, v), removeItem: k => session.delete(k) },
    fetch: async () => ({ json: async () => ({ status, type, number: 'TEST-1001', total: 6299 }) }),
    setTimeout() {},
  };
  context.window = context;
  vm.createContext(context);
  const run = name => vm.runInContext(fs.readFileSync(path.join(assets, name), 'utf8'), context);
  run('i18n.js');
  run('attempt.js');
  const key = await context.HeartshopAttempt.begin(PAYLOAD);
  context.HeartshopAttempt.remember(key, boundOrder);
  run('thanks.js');
  await new Promise(setImmediate);
  return { $, key, attempt: context.HeartshopAttempt };
}

for (const lang of ['pl', 'en']) {
  test(`${lang}: refunded releases this order's attempt and offers the way back`, async () => {
    const p = await page(lang, 'refunded', ORDER);
    assert.equal(p.attempt.orderId(), null);
    assert.equal(p.$('action').hidden, false);
    assert.notEqual(await p.attempt.begin(PAYLOAD), p.key, 'the same purchase starts a new attempt');
  });

  test(`${lang}: refunded keeps the attempt of another order`, async () => {
    const p = await page(lang, 'refunded', OTHER);
    assert.equal(p.attempt.orderId(), OTHER);
    assert.equal(await p.attempt.begin(PAYLOAD), p.key);
  });

  for (const type of ['shipping', 'voucher']) {
    test(`${lang}: confirming ${type} does not claim the payment arrived`, async () => {
      const p = await page(lang, 'confirming', ORDER, type);
      assert.doesNotMatch(p.$('title').textContent, /przyjęta|otrzyman|received|accepted/i);
      assert.doesNotMatch(p.$('text').textContent, /^(Wystawiamy|We’re issuing)/);
      assert.equal(p.attempt.orderId(), ORDER, 'the attempt stays while confirming');
    });
  }
}
