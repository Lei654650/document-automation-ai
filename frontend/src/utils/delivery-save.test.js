import assert from 'node:assert/strict';
import test from 'node:test';
import { chooseDeliveryDestination } from './delivery-save.js';

test('requests a picker immediately for an active user click', async () => {
  let options;
  const handle = {};
  const browser = {
    navigator: { userActivation: { isActive: true } },
    showSaveFilePicker: settings => {
      options = settings;
      return Promise.resolve(handle);
    },
  };
  const result = chooseDeliveryDestination(browser, 'order_delivery.zip');
  assert.equal(options.suggestedName, 'order_delivery.zip');
  assert.equal(await result, handle);
});

test('uses the browser download when the picker or transient activation is unavailable', async () => {
  assert.equal(await chooseDeliveryDestination({}, 'order_delivery.zip'), null);
  const browser = {
    navigator: { userActivation: { isActive: false } },
    showSaveFilePicker: () => assert.fail('An inactive picker must not be called'),
  };
  assert.equal(await chooseDeliveryDestination(browser, 'order_delivery.zip'), null);
});

test('falls back when the browser forbids the picker in the current context', async () => {
  const browser = { showSaveFilePicker: () => { throw new DOMException('Blocked', 'SecurityError'); } };
  assert.equal(await chooseDeliveryDestination(browser, 'order_delivery.zip'), null);
});

test('preserves user cancellation instead of silently downloading', async () => {
  const cancel = new DOMException('Cancelled', 'AbortError');
  const browser = { showSaveFilePicker: () => Promise.reject(cancel) };
  await assert.rejects(chooseDeliveryDestination(browser, 'order_delivery.zip'), { name: 'AbortError' });
});
