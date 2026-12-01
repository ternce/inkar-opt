import { useState } from 'react';
import { Button } from './ui/button';
import {
  buildProductCatalogCandidateUrl,
  buildProductCatalogMappingPayload,
  canConfirmProductCatalogMapping,
  type ProductCatalogMappingCandidate,
} from '../productCatalogMapping';

type Candidate = ProductCatalogMappingCandidate & {
  candidateSource: 'provisor_api' | 'local_fallback';
  goodsId?: number | null;
  goodsIdText?: string | null;
  name?: string | null;
  dose?: string | null;
  dosageForm?: string | null;
  packageCount?: number | null;
  producer?: string | null;
  priceListName?: string | null;
  alreadyConfirmed?: boolean;
};

class ResponseError extends Error {}

async function readResponse(response: Response) {
  const body = await response.json().catch(() => null);
  if (!response.ok) {
    const message = response.status === 409 ? 'Сопоставление конфликтует с уже сохранённой связью. Повторите поиск.'
      : response.status === 401 || response.status === 403 ? 'Нет доступа к сопоставлению.'
      : '';
    throw new ResponseError(message);
  }
  return body;
}

export function ProductMatching({ product, manufacturerLabel }: {
  product: { productId: number; sku: string; name: string };
  manufacturerLabel: string;
}) {
  const [candidates, setCandidates] = useState<Candidate[] | null>(null);
  const [selected, setSelected] = useState<Candidate | null>(null);
  const [pending, setPending] = useState<'search' | 'confirm' | null>(null);
  const [error, setError] = useState('');
  const [confirmation, setConfirmation] = useState('');

  async function search() {
    setPending('search');
    setCandidates(null);
    setSelected(null);
    setError('');
    setConfirmation('');
    try {
      const url = buildProductCatalogCandidateUrl(product.productId, 'provisor');
      const result = await readResponse(await fetch(url + '&dictionary=true'));
      if (!Array.isArray(result)) throw new Error();
      setCandidates(result);
    } catch (err) {
      setError((err instanceof ResponseError && err.message) || 'Поиск Provisor недоступен. Повторите попытку.');
    } finally {
      setPending(null);
    }
  }

  async function confirm() {
    if (pending || !selected || selected.alreadyConfirmed) return;
    const payload = buildProductCatalogMappingPayload(product, selected, 'provisor');
    if (!payload) return;
    setPending('confirm');
    setError('');
    try {
      await readResponse(await fetch('/api/competitors/code-mappings', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ ...payload, dictionaryMatch: true, confidence: selected.confidence ?? 100 }),
      }));
      setConfirmation('Сопоставление с Provisor сохранено.');
      setCandidates((rows) => rows?.map((row) => row === selected ? { ...row, alreadyConfirmed: true } : row) ?? null);
      setSelected(null);
    } catch (err) {
      setError((err instanceof ResponseError && err.message) || 'Не удалось сохранить сопоставление.');
      setSelected(null);
    } finally {
      setPending(null);
    }
  }

  return (
    <section className="space-y-3 rounded-md border p-3 text-sm" aria-label="Сопоставление с Provisor">
      <div className="flex flex-wrap items-center justify-between gap-2">
        <div>
          <h4 className="font-semibold">Provisor · SKU {product.sku} · {product.name}</h4>
          <p className="text-gray-600">{manufacturerLabel}</p>
        </div>
        <Button type="button" size="sm" variant="outline" disabled={pending !== null} onClick={() => void search()}>
          {pending === 'search' ? 'Поиск…' : 'Найти в Provisor'}
        </Button>
      </div>
      {error && <p role="alert" className="text-red-700">{error}</p>}
      {confirmation && <p role="status" className="text-green-700">{confirmation}</p>}
      {candidates?.length === 0 && <p>Кандидаты Provisor не найдены.</p>}
      {!!candidates?.length && (
        <fieldset className="space-y-2">
          <legend className="mb-1">Выберите товар для подтверждения</legend>
          {candidates.map((candidate, index) => (
            <label key={candidate.sourceMatchKey ?? index} className="flex gap-2 rounded-md border p-2">
              <input type="radio" name="provisor-candidate" className="mt-1 self-start"
                checked={selected === candidate} onChange={() => { setSelected(candidate); setConfirmation(''); }}
                disabled={candidate.alreadyConfirmed || !canConfirmProductCatalogMapping(product, candidate, pending !== null)} />
              <span className="space-y-1">
                <strong className="block">{candidate.name || candidate.sourceName || 'Наименование недоступно'}</strong>
                <span className="block text-gray-600">
                  {candidate.candidateSource === 'provisor_api'
                    ? 'Официальный каталог Provisor'
                    : ['Локальный прайс', candidate.priceListName].filter(Boolean).join(' · ')}
                </span>
                <span className="block">
                  Дозировка {candidate.dose || '—'} · Форма {candidate.dosageForm || candidate.sourceDosageForm || '—'}
                  {' · '}Упаковка {candidate.packageCount ?? '—'}
                  {' · '}Производитель {candidate.sourceManufacturer || candidate.producer || '—'}
                </span>
                <span className="block">
                  Goods ID {candidate.goodsId ?? '—'} · Оценка {candidate.confidence == null ? '—' : `${candidate.confidence}%`}
                </span>
                {candidate.mappingConflict && <span className="block text-red-700">Конфликт с существующим сопоставлением</span>}
                {candidate.alreadyConfirmed && <span className="block text-green-700">Уже подтверждено для этого SKU</span>}
              </span>
            </label>
          ))}
          <Button type="button" size="sm" disabled={!selected || pending !== null} onClick={() => void confirm()}>
            {pending === 'confirm' ? 'Сохранение…' : 'Подтвердить сопоставление'}
          </Button>
        </fieldset>
      )}
    </section>
  );
}
