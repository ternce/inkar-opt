import { useState, type FormEvent } from 'react';
import { Button } from './ui/button';
import { Input } from './ui/input';
import { ProductMatching } from './ReferenceProductMatching';

type CatalogProduct = { productId: number; sku: string; name: string; manufacturer?: string | null };

function manufacturerLabel(product: CatalogProduct) {
  const manufacturer = product.manufacturer?.trim();
  return manufacturer ? `Производитель · ${manufacturer}` : 'Производитель не указан';
}

export function ReferenceProducts({ canCreate }: { canCreate: boolean }) {
  const [query, setQuery] = useState('');
  const [products, setProducts] = useState<CatalogProduct[] | null>(null);
  const [isCreating, setIsCreating] = useState(false);
  const [sku, setSku] = useState('');
  const [name, setName] = useState('');
  const [manufacturer, setManufacturer] = useState('');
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
        body: JSON.stringify({ sku: sku.trim(), name: name.trim(), manufacturer: manufacturer.trim() || undefined }),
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
      setManufacturer('');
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
            <label className="space-y-1 text-sm">
              <span>Производитель</span>
              <Input value={manufacturer} disabled={pending === 'save'} onChange={(event) => setManufacturer(event.target.value)} />
            </label>
          </div>
          {saveError && <p role="alert" className="text-sm text-red-700">{saveError}</p>}
          <div className="flex gap-2">
            <Button type="submit" disabled={pending !== null}>{pending === 'save' ? 'Сохранение…' : 'Сохранить'}</Button>
            <Button type="button" variant="outline" disabled={pending === 'save'}
              onClick={() => { setIsCreating(false); setSku(''); setName(''); setManufacturer(''); setSaveError(''); setDuplicate(false); }}>Отмена</Button>
          </div>
        </form>
      )}
      {success && <p role="status" className="text-sm text-green-700">{success}</p>}
      {canCreate && matchingProduct && (
        <ProductMatching key={matchingProduct.productId} product={matchingProduct} manufacturerLabel={manufacturerLabel(matchingProduct)} />
      )}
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
              <span className="text-gray-600">{manufacturerLabel(product)}</span>
              {canCreate && <Button type="button" size="sm" variant="ghost"
                onClick={() => setMatchingProduct(product)}>Сопоставление</Button>}
            </li>
          ))}
        </ul>
      )}
    </div>
  );
}
