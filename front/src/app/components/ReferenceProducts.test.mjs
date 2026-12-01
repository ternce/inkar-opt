import assert from 'node:assert/strict';
import { after, before, test } from 'node:test';
import { act, createElement } from 'react';
import { JSDOM } from 'jsdom';
import { createServer } from 'vite';

const dom = new JSDOM('<div id="root"></div>', { url: 'http://localhost' });
const container = dom.window.document.getElementById('root');
let server;
let ReferenceProducts;
let createRoot;

before(async () => {
  globalThis.window = dom.window;
  globalThis.document = dom.window.document;
  globalThis.IS_REACT_ACT_ENVIRONMENT = true;
  ({ createRoot } = await import('react-dom/client'));
  server = await createServer({
    server: { middlewareMode: true, hmr: false },
    optimizeDeps: { noDiscovery: true },
    appType: 'custom',
  });
  ({ ReferenceProducts } = await server.ssrLoadModule('/src/app/components/ReferenceProducts.tsx'));
});

after(async () => {
  await server?.close();
  dom.window.close();
});

async function exercise(canCreate, respond, run) {
  const originalFetch = globalThis.fetch;
  const calls = [];
  globalThis.fetch = async (url, options) => {
    calls.push({ url, ...options });
    const { body, status = 200 } = respond(url, options);
    return Response.json(body, { status });
  };
  const root = createRoot(container);
  try {
    await act(() => root.render(createElement(ReferenceProducts, { canCreate })));
    await run(calls);
  } finally {
    await act(() => root.unmount());
    globalThis.fetch = originalFetch;
  }
}

const button = (text) => [...container.querySelectorAll('button')].find((node) => node.textContent === text);
const click = async (text) => {
  const node = button(text);
  assert.ok(node && !node.disabled, text);
  await act(() => node.click());
};
const input = async (node, value) => {
  await act(() => {
    const setter = Object.getOwnPropertyDescriptor(dom.window.HTMLInputElement.prototype, 'value').set;
    setter.call(node, value);
    node.dispatchEvent(new dom.window.Event('input', { bubbles: true }));
  });
};
const createForm = async (manufacturer = '') => {
  await click('Добавить товар');
  await input(container.querySelector('input[inputmode="numeric"]'), '123');
  const [, nameInput, manufacturerInput] = container.querySelectorAll('form:first-of-type input');
  await input(nameInput, 'Aspirin');
  await input(manufacturerInput, manufacturer);
  await click('Сохранить');
};

const product = { productId: 17, sku: '000000000000000123', name: 'Aspirin' };

test('manual creation submits the manufacturer and displays the saved value', async () => {
  await exercise(true, (url, options) => {
    assert.equal(url, '/api/products');
    assert.deepEqual(JSON.parse(options.body), { sku: '123', name: 'Aspirin', manufacturer: 'Internal Maker' });
    return { body: { ...product, manufacturer: 'Internal Maker' }, status: 201 };
  }, async () => {
    await createForm('  Internal Maker  ');
    assert.match(container.querySelector('li').textContent, /Производитель · Internal Maker/);
    assert.equal(container.querySelector('section[aria-label="Сопоставление с Provisor"] p').textContent, 'Производитель · Internal Maker');
  });
});
const official = {
  candidateSource: 'provisor_api', sourceMatchKey: 'provisor:catalog:99',
  goodsId: 99, name: 'Aspirin', confidence: 85, dose: '100 mg', dosageForm: 'tablet', packageCount: 20,
};
const fallback = {
  candidateSource: 'local_fallback', itemId: 33, sourceMatchKey: 'provisor:row:v2:2:33:',
  sourceName: 'Aspirin', priceListName: 'Supplier B',
};

test('create opens matching, and a Provisor error leaves the created SKU visible', async () => {
  await exercise(true, (url, options) => {
    if (url === '/api/products') {
      assert.deepEqual(JSON.parse(options.body), { sku: '123', name: 'Aspirin' });
      return { body: product, status: 201 };
    }
    assert.match(url, /\/17\/candidates\?.*platform=provisor.*dictionary=true/);
    return { body: {}, status: 502 };
  }, async (calls) => {
    await createForm();
    assert.match(container.textContent, /товар «Aspirin» добавлен/i);
    assert.equal(container.querySelector('section[aria-label="Сопоставление с Provisor"] p').textContent, 'Производитель не указан');
    assert.equal(calls.length, 1);
    await click('Найти в Provisor');
    assert.match(container.querySelector('[role="alert"]').textContent, /Provisor недоступен/);
    assert.match(container.textContent, new RegExp(product.sku));
    assert.match(container.textContent, /товар «Aspirin» добавлен/i);
    assert.equal(calls.length, 2);
  });
});

test('duplicate creation keeps the form and shows the validation error', async () => {
  await exercise(true, () => ({ body: { detail: 'Товар с таким SKU уже существует' }, status: 409 }), async () => {
    await createForm();
    assert.equal(container.querySelector('[role="alert"]').textContent, 'Товар с таким SKU уже существует');
    assert.equal(container.querySelector('input[inputmode]').getAttribute('aria-invalid'), 'true');
    assert.equal(button('Найти в Provisor'), undefined);
  });
});

test('existing SKU search shows the internal manufacturer and saves only after explicit confirmation', async () => {
  await exercise(true, (url, options) => {
    if (url.startsWith('/api/products/search')) return { body: [{ ...product, manufacturer: 'Internal Maker' }] };
    if (url.includes('/candidates')) return { body: [{ ...official, producer: 'Provisor Maker' }, fallback] };
    assert.equal(url, '/api/competitors/code-mappings');
    assert.deepEqual(JSON.parse(options.body), {
      platform: 'provisor', status: 'mapped', itemId: 33, sourceMatchKey: fallback.sourceMatchKey,
      sourceName: 'Aspirin', ourProductId: 17, confidence: 100, dictionaryMatch: true,
    });
    return { body: { mappingId: 1 } };
  }, async (calls) => {
    await input(container.querySelector('input[aria-label="Поиск товаров"]'), '123');
    await click('Найти');
    assert.match(container.querySelector('li').textContent, /000000000000000123.*Aspirin.*Производитель · Internal Maker/);
    await click('Сопоставление');
    const panel = container.querySelector('section[aria-label="Сопоставление с Provisor"]');
    assert.equal(panel.querySelector('p').textContent, 'Производитель · Internal Maker');
    await click('Найти в Provisor');
    assert.match(panel.querySelector('fieldset').textContent, /Официальный каталог Provisor.*100 mg.*Производитель Provisor Maker.*Goods ID 99.*85%/);
    assert.match(container.textContent, /Локальный прайс · Supplier B.*Дозировка —.*Упаковка —.*Goods ID —.*Оценка —/);
    assert.equal(button('Подтвердить сопоставление').disabled, true);
    await act(() => container.querySelectorAll('input[type=radio]')[1].click());
    assert.equal(calls.length, 2);
    await click('Подтвердить сопоставление');
    assert.equal(calls.length, 3);
    assert.match(container.textContent, /сопоставление с Provisor сохранено/i);
  });
});

test('reported conflicts are unselectable and a stale confirmation shows a conflict', async () => {
  await exercise(true, (url) => {
    if (url === '/api/products') return { body: product, status: 201 };
    if (url.includes('/candidates')) return { body: [{ ...official, mappingConflict: true }, fallback] };
    return { body: {}, status: 409 };
  }, async () => {
    await createForm();
    await click('Найти в Provisor');
    const [conflict, available] = container.querySelectorAll('input[type=radio]');
    assert.equal(conflict.disabled, true);
    await act(() => available.click());
    await click('Подтвердить сопоставление');
    assert.match(container.querySelector('[role="alert"]').textContent, /конфликтует/);
    assert.equal(button('Подтвердить сопоставление').disabled, true);
  });
});

test('read-only users can search the dictionary but cannot create or match', async () => {
  await exercise(false, () => ({ body: [{ ...product, manufacturer: '   ' }] }), async (calls) => {
    assert.equal(button('Добавить товар'), undefined);
    await input(container.querySelector('input'), '123');
    await click('Найти');
    assert.match(container.querySelector('li').textContent, /Aspirin.*Производитель не указан/);
    assert.equal(button('Сопоставление'), undefined);
    assert.equal(calls.length, 1);
  });
});
