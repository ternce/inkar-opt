import { useEffect, useState, type FormEvent } from 'react';
import { Button } from './ui/button';
import { Input } from './ui/input';

type CatalogProduct = { productId: number; sku: string; name: string };

type MatchingStatus = {
  matchingCache: { ready: boolean; sources: { pendingJobs?: number }[] } | null;
  canRequestRecovery: boolean;
  hasSavedPhysicalObservation: boolean;
  percentileObservationSources: string[];
  emitReadiness: { code: string; missingSources: { source: string }[] };
};

function ProductMatching({ product }: { product: CatalogProduct }) {
  const [formats, setFormats] = useState<{ id: number; code: string; name: string }[]>([]);
  const [formatId, setFormatId] = useState('');
  const [status, setStatus] = useState<MatchingStatus | null>(null);
  const [busy, setBusy] = useState(false);
  const [message, setMessage] = useState('');
  const url = `/api/admin/products/by-sku/${encodeURIComponent(product.sku)}/matching-status`;

  useEffect(() => {
    const controller = new AbortController();
    fetch(url, { signal: controller.signal })
      .then(async (response) => {
        if (!response.ok) throw new Error();
        setFormats((await response.json()).formats);
      })
      .catch(() => {
        if (!controller.signal.aborted) setMessage('Не удалось загрузить форматы прайсов');
      });
    return () => controller.abort();
  }, [url]);

  async function loadStatus(recover = false) {
    if (busy || !formatId) return;
    setBusy(true);
    setMessage('');
    try {
      if (recover) {
        const response = await fetch(`/api/admin/matching-cache/price-formats/${formatId}/recover`, { method: 'POST' });
        const result = await response.json();
        if (!response.ok) throw new Error(result.detail);
        const problems = [...result.errors, ...result.exhausted];
        setMessage(problems.length
          ? `Часть источников требует внимания. ${problems.join('. ')}`
          : 'Запрос обработан. Проверьте статус снимков перед расчётом.');
      }
      const response = await fetch(`${url}?price_format_id=${formatId}`);
      if (!response.ok) throw new Error();
      setStatus(await response.json());
    } catch (error) {
      setStatus(null);
      setMessage(error instanceof Error && error.message ? error.message : 'Не удалось обновить статус сопоставления');
    } finally {
      setBusy(false);
    }
  }

  const cachePending = status?.matchingCache?.sources.some((source) => (source.pendingJobs ?? 0) > 0);
  return (
    <section className="space-y-2 rounded-md border p-3 text-sm">
      <h4 className="font-semibold">Сопоставление SKU {product.sku}</h4>
      <div className="flex flex-wrap items-center gap-2">
        <select aria-label="Формат прайса" className="rounded-md border bg-white p-2" value={formatId} disabled={busy}
          onChange={(event) => { setFormatId(event.target.value); setStatus(null); setMessage(''); }}>
          <option value="">Выберите формат прайса</option>
          {formats.map((format) => <option key={format.id} value={format.id}>{format.code} · {format.name}</option>)}
        </select>
        <Button type="button" variant="outline" disabled={busy || !formatId} onClick={() => void loadStatus()}>
          Проверить статус
        </Button>
        {status?.canRequestRecovery && !status.matchingCache?.ready && (
          <Button type="button" disabled={busy} onClick={() => void loadStatus(true)}>Запросить обновление снимков</Button>
        )}
      </div>
      {status && (
        <ul className="space-y-1">
          <li>Снимки сопоставлений: {status.matchingCache?.ready ? 'актуальны' : cachePending ? 'ожидают обработки' : 'нет актуальных снимков'}</li>
          <li>Сохранённая цена конкурента для SKU: {status.hasSavedPhysicalObservation ? 'есть' : 'нет'}</li>
          <li>Источники процентилей для SKU: {status.percentileObservationSources.length || 'нет наблюдений'}</li>
          <li>Emit: {status.emitReadiness.missingSources.length ? 'требуется обновление данных формата' : status.emitReadiness.code === 'READY' ? 'данные формата проверены' : 'формат не требует Emit'}</li>
        </ul>
      )}
      {message && <p role="status">{message}</p>}
    </section>
  );
}

export function ReferenceProducts({ canCreate }: { canCreate: boolean }) {
  const [query, setQuery] = useState('');
  const [products, setProducts] = useState<CatalogProduct[] | null>(null);
  const [isCreating, setIsCreating] = useState(false);
  const [sku, setSku] = useState('');
  const [name, setName] = useState('');
  const [pending, setPending] = useState<'search' | 'save' | null>(null);
  const [searchError, setSearchError] = useState('');
  const [saveError, setSaveError] = useState('');
  const [duplicate, setDuplicate] = useState(false);
  const [success, setSuccess] = useState('');
  const [matchingProduct, setMatchingProduct] = useState<CatalogProduct | null>(null);

  async function search(event: FormEvent) {
    event.preventDefault();
    if (pending || !query.trim()) return;
    setPending('search');
    setSearchError('');
    setSuccess('');
    setProducts(null);
    setMatchingProduct(null);
    try {
      const params = new URLSearchParams({ q: query.trim() });
      const response = await fetch(`/api/products/search?${params}`);
      if (!response.ok) throw new Error();
      setProducts(await response.json());
    } catch {
      setSearchError('Не удалось выполнить поиск товаров');
    } finally {
      setPending(null);
    }
  }

  async function create(event: FormEvent) {
    event.preventDefault();
    if (pending || !canCreate) return;
    setSuccess('');
    setSaveError('');
    setDuplicate(false);
    if (!/^[0-9]{1,18}$/.test(sku.trim()) || !name.trim()) {
      setSaveError('Введите SKU (от 1 до 18 цифр) и наименование товара');
      return;
    }
    setPending('save');
    try {
      const response = await fetch('/api/products', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ sku: sku.trim(), name: name.trim() }),
      });
      if (!response.ok) {
        const body = await response.json().catch(() => null);
        setDuplicate(response.status === 409);
        setSaveError(typeof body?.detail === 'string' && [409, 422].includes(response.status)
          ? body.detail : 'Не удалось добавить товар');
        return;
      }
      const product: CatalogProduct = await response.json();
      setQuery(product.sku);
      setProducts([product]);
      setSearchError('');
      setSuccess(`Товар «${product.name}» добавлен. Статус сопоставления можно проверить по формату прайса.`);
      setMatchingProduct(product);
      setIsCreating(false);
      setSku('');
      setName('');
    } catch {
      setSaveError('Не удалось добавить товар');
    } finally {
      setPending(null);
    }
  }

  return (
    <div className="admin-card space-y-4 p-4">
      <div className="flex flex-wrap items-center justify-between gap-3">
        <h3 className="text-sm font-semibold text-gray-900">Товары</h3>
        {canCreate && !isCreating && (
          <Button onClick={() => setIsCreating(true)}>Добавить товар</Button>
        )}
      </div>
      {canCreate && isCreating && (
        <form onSubmit={create} className="space-y-3 rounded-md border p-4">
          <div className="grid gap-3 sm:grid-cols-2">
            <label className="space-y-1 text-sm">
              <span>SKU</span>
              <Input autoFocus required inputMode="numeric" value={sku} aria-invalid={duplicate} disabled={pending === 'save'}
                onChange={(event) => { setSku(event.target.value); setDuplicate(false); setSaveError(''); }} />
            </label>
            <label className="space-y-1 text-sm">
              <span>Наименование товара</span>
              <Input required value={name} disabled={pending === 'save'} onChange={(event) => setName(event.target.value)} />
            </label>
          </div>
          {saveError && <p role="alert" className="text-sm text-red-700">{saveError}</p>}
          <div className="flex gap-2">
            <Button type="submit" disabled={pending !== null}>{pending === 'save' ? 'Сохранение…' : 'Сохранить'}</Button>
            <Button type="button" variant="outline" disabled={pending === 'save'}
              onClick={() => { setIsCreating(false); setSku(''); setName(''); setSaveError(''); setDuplicate(false); }}>Отмена</Button>
          </div>
        </form>
      )}
      {success && <p role="status" className="text-sm text-green-700">{success}</p>}
      {canCreate && matchingProduct && <ProductMatching key={matchingProduct.productId} product={matchingProduct} />}
      <form onSubmit={search} className="flex gap-2">
        <Input aria-label="Поиск товаров" placeholder="SKU или наименование" value={query}
          disabled={pending !== null} onChange={(event) => setQuery(event.target.value)} />
        <Button type="submit" variant="outline" disabled={pending !== null || !query.trim()}>
          {pending === 'search' ? 'Поиск…' : 'Найти'}
        </Button>
      </form>
      {searchError && <p role="alert" className="text-sm text-red-700">{searchError}</p>}
      {products?.length === 0 && <p className="text-sm text-gray-600">Товары не найдены</p>}
      {!!products?.length && (
        <ul className="divide-y text-sm">
          {products.map((product) => (
            <li key={product.productId} className="flex flex-wrap gap-x-4 py-2">
              <span className="font-mono text-gray-600">{product.sku}</span>
              <span>{product.name}</span>
              {canCreate && <Button type="button" size="sm" variant="ghost"
                onClick={() => setMatchingProduct(product)}>Сопоставление</Button>}
            </li>
          ))}
        </ul>
      )}
    </div>
  );
}
